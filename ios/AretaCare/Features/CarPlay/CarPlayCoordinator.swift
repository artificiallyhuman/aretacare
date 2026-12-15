import CarPlay
import UIKit

/// Runs AretaCare on the CarPlay screen: in the car, and on HomeView, which shows CarPlay
/// apps from the iPhone at home (conversational apps since HomeView 27.3, Dec 2026). Nothing
/// tells an app which of the two it's on, so both get the same screens and rules.
///
/// Landing screen (Rob's brief, Dec 14, 2026): a list titled AretaCare in two groups. First
/// the three one-tap starts as rows, each with a square icon and a short line saying what it
/// does: Talk (bright teal), Catch me up and Share an update (deep teal). Then, under a "Care
/// session" header, one row: the care session's name and colored heart, with who can see it
/// on the second line ("Shared with Sarah & Tom", or "Only you"), opening the list of care
/// sessions to switch to. Who can see it was a row and a screen of its own for a few hours
/// on Dec 14 (Rob: nothing to do with that list in the car, so a tap for nothing).
///
/// Rows, because they're what HomeView passes on. Buttons above the list
/// (`headerGridButtons`) looked right there, but HomeView drops their taps: it tells
/// CarPlay it supports none (`preferredListMaximumHeaderGridButtonCount` 0, in its
/// `pebbleplayd` log, Dec 14, 2026), and CarPlay reads 0 as "not set" and reports 9, so the
/// app can't tell. Before that: a six-tile grid with the care session and people as tiles,
/// and before it navigation-bar buttons, which HomeView doesn't show. "Before a visit" and
/// "After a visit" are gone from the screen: plain Talk prepares a visit (the backend's
/// question rules apply on every call), and Share an update covers a visit and anything
/// else. One layout for every screen: an app that isn't a navigation app can't measure the
/// screen (its `carWindow` is only laid out for navigation apps).
///
/// A start opens the voice screen and starts a Talk call. Apple's rules for the category
/// (CarPlay Developer Guide, Oct 2026): voice first, no text or images in answers, at most
/// three templates deep, the microphone only with the voice control template, and never a
/// message telling the driver to pick up the phone.
@available(iOS 26.4, *)
@MainActor
final class CarPlayCoordinator {
    private let interfaceController: CPInterfaceController
    private var sessionVM = SessionViewModel()
    private var landing: CPListTemplate?
    /// The three start rows, made once and reused when the care session rows change.
    private var startItems: [CPListItem] = []
    /// The care session row last shown, so an unchanged screen isn't sent again.
    private var shownRow: Row?
    /// Hears when the system closes the voice screen itself (its navigation bar button).
    private let templateEvents = TemplateEvents()
    private var callScreen: CarPlayCallScreen?
    private var observers: [NSObjectProtocol] = []
    /// False once the car disconnects: work that was waiting on the network must not start
    /// a call (with an open microphone) after the car's screen is gone.
    private var isConnected = false
    private var startTask: Task<Void, Never>?
    /// A tap's checks are running (network, sign-in, care session). Cleared before the call
    /// itself begins: from then on the voice screen (and its End) represents the attempt.
    /// The checks themselves wait on the network (a sign-in restore, the care session list),
    /// so they give up after `prepareTimeoutSeconds` and say so, rather than leave the
    /// landing screen ignoring taps.
    private var preparing: UUID?
    /// The tapped start row's completion: CarPlay shows a spinner on the row until it's
    /// called. Called once, when the checks end (`endPreparing`): the voice screen is up, an
    /// alert says why not, or the checks were cancelled. Calling it at once left the row
    /// looking idle for up to `prepareTimeoutSeconds` while further taps were ignored.
    private var rowDone: (() -> Void)?
    private static let prepareTimeoutSeconds: Double = 15
    private var isPreparing: Bool { preparing != nil }
    private var isLoadingSessions = false
    /// Bumped when `sessionVM` is replaced (turned off, signed out).
    private var sessionsGeneration = 0
    /// Counts care-session choices made while connected (here, or followed from the phone),
    /// so a refresh that was waiting on the network doesn't undo a newer one.
    private var choiceCount = 0
    /// The first load (sign-in restore included) has finished: until then the landing
    /// screen can't say whether someone is signed in.
    private var hasLoadedOnce = false

    /// The modal template that should be up (an alert or the voice screen), reconciled one
    /// step at a time: CarPlay presents one modal at a time, and `presentedTemplate` isn't
    /// updated until an animated present finishes.
    private var desiredModal: CPTemplate?
    private var isChangingModal = false
    /// The present or dismiss in flight. Its completion is expected, but CarPlay doesn't
    /// promise one for every case, and a change that never finished would block every later
    /// alert and voice screen: after `modalChangeTimeoutSeconds` the next one goes ahead.
    private var modalChange: UUID?
    private static let modalChangeTimeoutSeconds: Double = 4
    /// Dismisses CarPlay refused in a row. Retried after a moment, at most
    /// `maxDismissRetries` times, then left until the next `setModal`.
    private var dismissRefusals = 0
    private static let maxDismissRetries = 2

    /// Calls started from CarPlay that are still waiting for their result. The view model's
    /// result poll (which reloads the phone's chat card and reports a failed save) holds it
    /// weakly, and `TalkViewModel.current` lets go when the call ends.
    private static var callsAwaitingResult: [TalkViewModel] = []

    /// The person turned AretaCare off here (Settings → Use in CarPlay & HomeView). Said in
    /// "later" form, like the other things that need the phone: it fits the car (where it
    /// must never send the driver to the phone now) and HomeView at home alike.
    static let turnedOffInCar = "AretaCare is turned off for CarPlay and HomeView. You can turn it back on later in AretaCare's Settings."

    init(interfaceController: CPInterfaceController) {
        self.interfaceController = interfaceController
    }

    // MARK: - Connection

    func connect() {
        isConnected = true
        templateEvents.didDisappear = { [weak self] template in self?.templateDidDisappear(template) }
        templateEvents.didAppear = { [weak self] template in
            // Back from another CarPlay app: bring the voice screen up to date.
            if let callScreen = self?.callScreen, callScreen.template === template {
                callScreen.didAppear()
            }
        }
        interfaceController.delegate = templateEvents
        let landing = makeLanding()
        self.landing = landing
        updateLanding()
        // A completion, even an empty one: without it a refusal throws.
        interfaceController.setRootTemplate(landing, animated: false) { _, _ in }

        let center = NotificationCenter.default
        observers.append(center.addObserver(
            forName: TalkViewModel.callDidStartNotification, object: nil, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated { self?.showLiveCallIfAny() }
        })
        observers.append(center.addObserver(forName: .userDidLogout, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.signedOut() }
        })
        observers.append(center.addObserver(forName: .sessionsDidChange, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.refresh() }
        })
        // The owner stopped sharing a care session with this person (a request got
        // SESSION_ACCESS_DENIED). The phone's window drops it too, but iOS may have launched
        // the app for CarPlay alone, and every tap on the old care session would then fail.
        observers.append(center.addObserver(forName: .sessionAccessRevoked, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.accessRevoked() }
        })
        observers.append(center.addObserver(
            forName: CarPlaySettings.didChangeNotification, object: nil, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated { self?.carPlaySettingChanged() }
        })
        observers.append(center.addObserver(forName: .activeSessionDidChange, object: nil, queue: .main) {
            [weak self] notification in
            let chooser = (notification.object as AnyObject?).map(ObjectIdentifier.init)
            let sessionId = notification.userInfo?[SessionViewModel.sessionIdKey] as? String
            MainActor.assumeIsolated { self?.follow(sessionId: sessionId, chosenBy: chooser) }
        })

        Task { await loadSessions() }
        // Draw the voice screen's images now, so the first tap doesn't wait on them.
        Task { await CarPlayImages.prepareVoiceScreen(scale: carScale, dark: carIsDark) }
        observeSignIn()
        // A call started on the phone before the car connected: its audio has moved to the
        // car, so the driver needs its Mute and End.
        showLiveCallIfAny()
    }

    /// Signing in on the phone while connected: the care session row follows.
    private func observeSignIn() {
        withObservationTracking {
            _ = AuthManager.shared.isAuthenticated
        } onChange: { [weak self] in
            Task { @MainActor in
                guard let self, self.isConnected else { return }
                if AuthManager.shared.isAuthenticated { await self.loadSessions() }
                self.observeSignIn()
            }
        }
    }

    /// The car disconnected (or the driver unplugged). A call started here ends rather than
    /// carrying on through the phone's speaker; a call started on the phone is left alone.
    func disconnect() {
        isConnected = false
        // Only the checks before a call are cancelled. Once the call has begun, cancelling
        // would also cancel its start request: if the server had already created the call,
        // its id would be lost, and with it the /end that frees the account's one live call
        // (a retry got "already in progress" until the server timed it out). Ending the call
        // below lets that request finish, and its late response ends the call by its id.
        if isPreparing { startTask?.cancel() }
        startTask = nil
        endPreparing()
        observers.forEach(NotificationCenter.default.removeObserver)
        observers = []
        templateEvents.didDisappear = nil
        templateEvents.didAppear = nil
        callScreen?.detach()
        callScreen = nil
        if let live = TalkViewModel.current, live.surface == .carPlay, live.isActive {
            Task { await live.end() }
        }
    }

    /// "Use in CarPlay & HomeView" changed on the phone. Off: whatever is under way stops (a
    /// tap's checks, a list, a call started here) and the care sessions held for this screen
    /// are dropped, so nothing that finishes late can show a name. A call started on the
    /// phone keeps a voice screen with End only: in a car its audio has moved there and the
    /// driver needs a way to end it, but nobody at a household screen should be able to unmute
    /// someone's call (review, Dec 14, 2026). On: the landing screen loads again, and a phone
    /// call's screen gets its Mute back.
    private func carPlaySettingChanged() {
        guard isConnected else { return }
        if CarPlaySettings.isEnabled {
            updateLanding()
            Task { await loadSessions() }
            showLiveCallIfAny()  // a phone call's screen gets its Mute back
            return
        }
        // Only a tap's checks are cancelled, as in `disconnect()`: once the call has begun,
        // cancelling would also cancel its start request, and a call the server had already
        // created would lose its id (and with it the /end that frees the account's one live
        // call). Ending it below lets that request finish; its late response ends the call.
        if isPreparing { startTask?.cancel() }
        startTask = nil
        endPreparing()
        replaceSessions()
        updateLanding()
        interfaceController.popToRootTemplate(animated: false) { _, _ in }
        if let live = TalkViewModel.current, live.surface == .carPlay, live.isActive {
            Task { await live.end() }
        } else {
            showLiveCallIfAny()  // a phone call's screen, rebuilt with End only
        }
    }

    /// Drops the care sessions this screen holds (turned off, signed out). A load still
    /// under way belongs to the old ones; `loadSessions` sees the generation change.
    private func replaceSessions() {
        sessionVM = SessionViewModel()
        sessionsGeneration += 1
    }

    /// The CarPlay screen came back to the foreground.
    func refresh() {
        Task { await loadSessions() }
        showLiveCallIfAny()
    }

    private func accessRevoked() {
        guard isConnected, CarPlaySettings.isEnabled else { return }
        let vm = sessionVM
        Task { [weak self] in
            await vm.handleSessionAccessRevoked()
            guard let self, self.isConnected, CarPlaySettings.isEnabled, vm === self.sessionVM else { return }
            self.updateLanding()
        }
    }

    // MARK: - Landing screen

    private struct Start {
        let title: String
        /// What it does, in a few words under the title.
        let detail: String
        let symbol: String
        /// Talk: the bright icon. The shortcuts are deep teal, so Talk leads.
        let primary: Bool
        let opening: TalkOpening?
    }

    private static let starts = [
        Start(title: "Talk", detail: "Start a conversation", symbol: "waveform", primary: true, opening: nil),
        Start(title: "Catch me up", detail: "Hear what's new", symbol: "sun.horizon.fill", primary: false,
              opening: .catchUp),
        Start(title: "Share an update", detail: "A visit, a medication, a symptom", symbol: "square.and.pencil",
              primary: false, opening: .shareUpdate),
    ]

    /// The care session row. Without a care session it's disabled, carries no names and says
    /// what's missing ("Loading…", "Not signed in", "No care session yet", "AretaCare is
    /// off"), since a list's title can't change once it's made; a tap on a start then says
    /// what to do. The row stays, so the screen keeps its shape while it loads.
    private struct Row: Equatable {
        var text: String
        var detail: String?
        /// Set when there's a care session: the row opens the list of care sessions.
        var isEnabled = false
        /// The care session's heart color (nil: navy).
        var colorKey: String?
        /// The care session shown, and the accounts that can see it (owner and
        /// collaborators, sorted): what a start checks against the server (`prepareAndStart`).
        var sessionId: String?
        var audience: [String] = []
    }

    /// Built for what the screen shows at connect, so the first screen needs no reload.
    private func makeLanding() -> CPListTemplate {
        startItems = Self.starts.map { start in
            let item = CPListItem(text: start.title, detailText: start.detail, image: CarPlayImages.startRowIcon(
                start.symbol, primary: start.primary, scale: carScale))
            item.handler = { [weak self] _, completion in
                guard let self else { return completion() }
                self.startCall(opening: start.opening, done: completion)
            }
            return item
        }
        let row = sessionRow()
        shownRow = row
        return CPListTemplate(title: "AretaCare", sections: sections(for: row))
    }

    /// Everyone who can see a care session, by account (first names can repeat).
    private static func audience(of session: SessionResponse) -> [String] {
        Set([session.ownerId] + session.collaborators.map(\.userId)).sorted()
    }

    private func sessionRow() -> Row {
        let auth = AuthManager.shared
        // Turned off: no care-session name or people, whatever finished loading.
        guard CarPlaySettings.isEnabled else { return Row(text: "AretaCare is off") }
        if auth.isAuthenticated, let session = sessionVM.currentSession {
            return Row(text: session.name, detail: Self.sharedWithLine(otherPeople(in: session)),
                       isEnabled: true, colorKey: session.colorKey, sessionId: session.id,
                       audience: Self.audience(of: session))
        }
        if !hasLoadedOnce || (auth.isAuthenticated && isLoadingSessions) { return Row(text: "Loading…") }
        if auth.startupErrorMessage != nil { return Row(text: "Can't connect right now") }
        if !auth.isAuthenticated { return Row(text: "Not signed in") }
        if sessionVM.sessions.isEmpty, sessionVM.errorMessage == nil { return Row(text: "No care session yet") }
        return Row(text: "Can't load right now")
    }

    private func updateLanding() {
        guard let landing else { return }
        let row = sessionRow()
        guard row != shownRow else { return }
        shownRow = row
        landing.updateSections(sections(for: row))
    }

    /// The starts, then the care session under a "Care session" header. CarPlay draws the
    /// rows itself (no colors of our own), so the header, the round heart and the arrow are
    /// what set the care session apart from the three square actions (Rob, Dec 14, 2026).
    /// Who can see it is the row's second line: there's nothing to do with that list in the
    /// car, so a screen of its own was a tap for nothing (Rob, Dec 14).
    private func sections(for row: Row) -> [CPListSection] {
        let item = CPListItem(text: row.text, detailText: row.detail,
                              image: row.isEnabled
                                ? CarPlayImages.sessionIcon(colorKey: row.colorKey, scale: carScale)
                                : CarPlayImages.placeholderIcon("heart.fill", scale: carScale),
                              accessoryImage: nil, accessoryType: row.isEnabled ? .disclosureIndicator : .none)
        if row.isEnabled {
            item.handler = { [weak self] _, completion in
                self?.showSessionList()
                completion()
            }
        } else {
            item.isEnabled = false
        }
        return [CPListSection(items: startItems),
                CPListSection(items: [item], header: "Care session", sectionIndexTitle: nil)]
    }

    // MARK: - Lists (template depth 2)

    /// First names of everyone else who can see a care session, owner first: the people the
    /// phone's chat title lists (`SessionTitleView`).
    private func otherPeople(in session: SessionResponse) -> [String] {
        let me = AuthManager.shared.currentUser?.id
        var names: [String] = []
        if session.ownerId != me { names.append(session.ownerName) }
        names += session.collaborators.filter { $0.userId != me }.map(\.name)
        return names.map(SessionTitleView.firstName)
    }

    /// Who else can see a care session, by first name, owner first: "Shared with Sarah",
    /// "Shared with Sarah & Tom", "Shared with Sarah, Tom & Ana", "Shared with Sarah, Tom &
    /// 2 others", or "Only you". CarPlay cuts a line too long for the screen.
    static func sharedWithLine(_ others: [String]) -> String {
        switch others.count {
        case 0: return "Only you"
        case 1: return "Shared with \(others[0])"
        case 2: return "Shared with \(others[0]) & \(others[1])"
        case 3: return "Shared with \(others[0]), \(others[1]) & \(others[2])"
        default: return "Shared with \(others[0]), \(others[1]) & \(others.count - 2) others"
        }
    }

    /// Some cars show only 12 rows and cut the rest from the end.
    private var rowLimit: Int { max(1, Int(CPListTemplate.maximumItemCount)) }

    /// The care session row: every care session, the current one first and marked, then the
    /// rest by latest activity, each saying who can see it. Choosing one makes it current and
    /// goes back to the landing screen; the current one just goes back.
    private func showSessionList() {
        AuthManager.shared.recordActivity()
        // Already open (a tap delivered twice over a wireless link).
        guard CarPlaySettings.isEnabled, interfaceController.topTemplate === landing,
              let current = sessionVM.currentSession else { return }
        let sessions = [current] + sessionVM.sessions
            .filter { $0.id != current.id }
            .sorted { $0.lastActivity > $1.lastActivity }
        let items: [CPListItem] = sessions.prefix(rowLimit).map { session in
            let shared = Self.sharedWithLine(otherPeople(in: session))
            let item = CPListItem(text: session.name,
                                  detailText: session.id == current.id ? "Current · \(shared)" : shared,
                                  image: CarPlayImages.sessionIcon(colorKey: session.colorKey, scale: carScale))
            item.handler = { [weak self] _, completion in
                self?.choose(session)
                completion()
            }
            return item
        }
        let list = CPListTemplate(title: "Care Sessions", sections: [CPListSection(items: items)])
        interfaceController.pushTemplate(list, animated: true) { _, _ in }  // a refusal without one throws
    }

    private var carScale: CGFloat { interfaceController.carTraitCollection.displayScale }
    /// Dark unless the car says light (the voice screen's background follows it).
    private var carIsDark: Bool { interfaceController.carTraitCollection.userInterfaceStyle != .light }

    private func loadSessions() async {
        // Connect and the scene's first foreground both ask; one load is enough.
        guard !isLoadingSessions else { return }
        isLoadingSessions = true
        defer {
            isLoadingSessions = false
            hasLoadedOnce = true
            updateLanding()
        }
        // The care sessions were replaced while a load waited (CarPlay turned off and back
        // on, or signed out and in again): its result was dropped, and the load asked for
        // meanwhile was skipped because this one was running. Load again for the new ones.
        var generation: Int
        repeat {
            generation = sessionsGeneration
            await loadSessionsOnce()
        } while generation != sessionsGeneration && isConnected && CarPlaySettings.isEnabled
            && AuthManager.shared.isAuthenticated
    }

    private func loadSessionsOnce() async {
        await AppBootstrap.shared.start()
        guard isConnected, CarPlaySettings.isEnabled else { return }
        guard AuthManager.shared.isAuthenticated else { return }
        // Follow the care session most recently chosen on either screen. Read it before the
        // fetch: a first fetch restores from the sign-in-time server value and records that
        // here, overwriting a newer choice made on the phone.
        let chosen = UserDefaults.standard.string(forKey: "lastSessionId")
        let choicesBefore = choiceCount
        let vm = sessionVM
        await vm.fetchSessions()
        // Turned off or signed out meanwhile (both replace `sessionVM`): nothing more.
        guard isConnected, CarPlaySettings.isEnabled, vm === sessionVM else { return }
        // Someone chose a care session during the fetch (here or on the phone): that's the
        // newer choice. Switching back would also tell the phone to follow.
        guard choiceCount == choicesBefore else { return }
        if let chosen, chosen != sessionVM.currentSession?.id,
           let session = sessionVM.sessions.first(where: { $0.id == chosen }) {
            sessionVM.switchSession(to: session)
        }
    }

    /// A care session chosen on the phone: the car's row follows. (A choice made here is
    /// followed by the phone the same way, in `MainTabView`.)
    private func follow(sessionId: String?, chosenBy chooser: ObjectIdentifier?) {
        guard isConnected, CarPlaySettings.isEnabled, let sessionId,
              chooser != ObjectIdentifier(sessionVM) else { return }
        choiceCount += 1
        if sessionVM.follow(sessionId: sessionId) {
            updateLanding()
        } else if sessionVM.currentSession?.id != sessionId {
            // Not in this list yet (just created on the phone): fetch, then follow, unless
            // another care session was chosen meanwhile (on either screen).
            let vm = sessionVM
            Task { [weak self] in
                await vm.fetchSessions()
                guard let self, self.isConnected, CarPlaySettings.isEnabled, vm === self.sessionVM,
                      SessionViewModel.latestChoice == sessionId else { return }
                vm.follow(sessionId: sessionId)
                self.updateLanding()
            }
        }
    }

    private func choose(_ picked: SessionResponse) {
        // A pick delivered late from a list that was open (CarPlay turned off, signed out,
        // or the care session gone since) must not move either screen: the phone follows a
        // choice made here. The list's copy may be older than this screen's, so use this one.
        guard isConnected, CarPlaySettings.isEnabled, AuthManager.shared.isAuthenticated,
              let session = sessionVM.sessions.first(where: { $0.id == picked.id }) else { return }
        AuthManager.shared.recordActivity()
        if session.id != sessionVM.currentSession?.id {
            // A recording on the phone belongs to the care session it started in, and the
            // phone's recorders stop (and discard) when the chosen care session changes.
            guard !AudioRecorderManager.isRecordingInProgress else {
                showAlert("AretaCare is recording on your iPhone.")
                return
            }
            choiceCount += 1
            sessionVM.switchSession(to: session)
        }
        updateLanding()
        interfaceController.popToRootTemplate(animated: true) { _, _ in }
    }

    // MARK: - Calls

    /// `done` ends the tapped row's spinner: at once when nothing is started, otherwise when
    /// the checks end. A tap while turned off doesn't count as activity for the idle sign-out.
    private func startCall(opening: TalkOpening?, done: @escaping () -> Void = {}) {
        if let live = TalkViewModel.current, live.isActive {
            if CarPlaySettings.isEnabled { AuthManager.shared.recordActivity() }
            showCallScreen(for: live)
            return done()
        }
        guard CarPlaySettings.isEnabled else {
            showAlert(Self.turnedOffInCar, shorter: "AretaCare is turned off here.")
            return done()
        }
        AuthManager.shared.recordActivity()
        guard !isPreparing else { return done() }
        let token = UUID()
        preparing = token
        rowDone = done
        // What the care session row showed when the start was tapped: the call checks it.
        let seen = shownRow
        startTask = Task { [weak self] in
            await self?.prepareAndStart(opening: opening, seen: seen, token: token)
        }
        Task { [weak self] in
            try? await Task.sleep(for: .seconds(Self.prepareTimeoutSeconds))
            guard let self, self.preparing == token else { return }
            self.startTask?.cancel()  // every await in the checks is followed by a cancel check
            self.endPreparing()
            // A call started on the phone meanwhile has its voice screen up; don't cover it.
            guard !TalkViewModel.isCallInProgress else { return }
            self.showAlert("AretaCare can't connect right now. Try again in a moment.")
        }
    }

    /// The checks before a call are over (the call began, or they failed, timed out or were
    /// cancelled): taps start calls again and the tapped row stops its spinner. Safe to call
    /// more than once.
    private func endPreparing() {
        preparing = nil
        let done = rowDone
        rowDone = nil
        done?()
    }

    private func prepareAndStart(opening: TalkOpening?, seen: Row?, token: UUID) async {
        defer { if preparing == token { endPreparing() } }
        guard NetworkMonitor.shared.isConnected else {
            showAlert("Talk needs an internet connection.")
            return
        }
        // Recording on the phone (the visit itself, say): Talk would take its microphone. One
        // the car paused when it connected holds none.
        guard !AudioRecorderManager.isRecordingInProgress || AudioRecorderManager.isHeldForCarPlay else {
            showAlert("AretaCare is recording on your iPhone.")
            return
        }
        await AppBootstrap.shared.start()
        // Turning CarPlay off cancels this task too; the setting is checked as well, so
        // nothing that was waiting can go on to start a call.
        guard isConnected, !Task.isCancelled, CarPlaySettings.isEnabled else { return }
        let auth = AuthManager.shared
        guard auth.isAuthenticated else {
            showAlert(auth.startupErrorMessage == nil
                      ? TalkViewModel.signedOutInCar
                      : "AretaCare can't connect right now. Try again in a moment.")
            return
        }
        guard auth.hasAcceptedAIDataSharing else {
            showAlert(TalkViewModel.notSetUpInCar)
            return
        }
        // Which care session, and who can see it, as the server has them now, not as the row
        // showed them: a call's recording and journal entries go to everyone in the care
        // session, and sharing can change on the web or the phone while this screen sits
        // there (review, Dec 14, 2026). One list request, compared by account. If it can't
        // be checked, nothing starts.
        let vm = sessionVM
        await vm.fetchSessions()
        guard isConnected, !Task.isCancelled, CarPlaySettings.isEnabled, vm === sessionVM else { return }
        updateLanding()
        guard vm.errorMessage == nil else {
            showAlert("AretaCare couldn't load your care sessions. Try again in a moment.")
            return
        }
        guard let sessionId = vm.currentSession?.id else {
            showAlert(TalkViewModel.noCareSessionInCar)
            return
        }
        // The person tapped with the row as it was. If the care session or its people
        // changed (including a care session they lost, which the list replaces with another),
        // the row now shows the new ones and the call waits for another tap.
        let now = sessionRow()
        if now.sessionId != seen?.sessionId || now.audience != seen?.audience {
            showAlert(Self.changedMessage(now, sameSession: now.sessionId == seen?.sessionId),
                      shorter: "Tap again to start.")
            return
        }
        // A call started on the phone during the checks above: show that one instead.
        if let live = TalkViewModel.current, live.isActive {
            showCallScreen(for: live)
            return
        }
        guard isConnected, !Task.isCancelled, CarPlaySettings.isEnabled, preparing == token else { return }
        let talk = TalkViewModel(surface: .carPlay)
        Self.callsAwaitingResult.removeAll { !$0.isActive && !$0.isAwaitingResult }
        Self.callsAwaitingResult.append(talk)
        showCallScreen(for: talk)
        // `begin` claims `TalkViewModel.current` before its first await, so a tap from here on
        // shows this call's voice screen instead of starting another.
        if preparing == token { endPreparing() }
        await talk.begin(sessionId: sessionId, opening: opening)
    }

    /// What a start says when the care session row changed before the call could start.
    private static func changedMessage(_ row: Row, sameSession: Bool) -> String {
        let line = (row.detail ?? "").prefix(1).lowercased() + (row.detail ?? "").dropFirst()
        return sameSession
            ? "Sharing for \(row.text) has changed: \(line). Tap again to start."
            : "Talk will use \(row.text), \(line). Tap again to start."
    }

    /// A call is live (started here, or on the phone): show the voice screen for it, so the
    /// driver can mute or end it.
    private func showLiveCallIfAny() {
        guard isConnected, let live = TalkViewModel.current, live.isActive else { return }
        showCallScreen(for: live)
    }

    private func showCallScreen(for talk: TalkViewModel) {
        // A call started on the phone is now the driver's: the server adds its driving rules.
        talk.moveToCar()
        // Turned off: End only (see `carPlaySettingChanged`). A screen built the other way is
        // replaced; its states and buttons are fixed when it's made.
        let endOnly = !CarPlaySettings.isEnabled
        if let callScreen, callScreen.talk === talk, callScreen.endOnly == endOnly {
            setModal(callScreen.template)  // already built; make sure it's the one up
            return
        }
        callScreen?.detach()
        let traits = interfaceController.carTraitCollection
        let screen = CarPlayCallScreen(talk: talk, scale: traits.displayScale, style: traits.userInterfaceStyle,
                                       endOnly: endOnly) { [weak self] screen, notice in
            self?.callScreenClosed(screen, notice: notice)
        }
        callScreen = screen
        setModal(screen.template)
    }

    private func callScreenClosed(_ screen: CarPlayCallScreen, notice: TalkViewModel.Notice?) {
        if callScreen === screen { callScreen = nil }
        if let notice {
            showAlert(notice.message, shorter: notice.title)
        } else if desiredModal === screen.template {
            setModal(nil)
        }
    }

    private func signedOut() {
        // AuthManager already ended any call; its voice screen closes on its own. Say why,
        // if the driver was starting or in a call: otherwise it would just disappear.
        let wasInCall = isPreparing || callScreen != nil
        // A call that has begun was ended by AuthManager; cancelling its start request
        // would lose a call the server had already created (see `disconnect()`).
        if isPreparing { startTask?.cancel() }
        startTask = nil
        endPreparing()
        for talk in Self.callsAwaitingResult { talk.cancelResultPolling() }
        Self.callsAwaitingResult = []
        replaceSessions()
        updateLanding()
        interfaceController.popToRootTemplate(animated: false) { _, _ in }
        if wasInCall { showAlert(TalkViewModel.signedOutInCar) }
    }

    /// The voice screen went away while this coordinator still wanted it up and CarPlay no
    /// longer shows it: the driver closed it with the navigation bar button (Done, or the
    /// system's own close button if a car ignores Done). That ends the conversation. Leaving
    /// it running would hide its Mute and End. A switch to another CarPlay app also hides
    /// the screen, but it stays presented, so that call carries on.
    private func templateDidDisappear(_ template: CPTemplate) {
        guard let callScreen, callScreen.template === template, desiredModal === template,
              interfaceController.presentedTemplate !== template else { return }
        desiredModal = nil
        let talk = callScreen.talk
        if talk.isActive { Task { await talk.end() } }
    }

    // MARK: - Modal templates

    private func setModal(_ template: CPTemplate?) {
        desiredModal = template
        dismissRefusals = 0
        reconcileModal()
    }

    private func reconcileModal() {
        guard isConnected, !isChangingModal else { return }
        let shown = interfaceController.presentedTemplate
        if shown === desiredModal { return }
        isChangingModal = true
        let change = UUID()
        modalChange = change
        Task { [weak self] in
            try? await Task.sleep(for: .seconds(Self.modalChangeTimeoutSeconds))
            guard let self, self.modalChange == change else { return }
            self.finishModalChange(change)
        }
        // Each completion first checks that its change is still the current one. A late
        // completion (after the timeout let the next change go) mustn't act: `desiredModal`
        // may have gone A → B → A since, and an identity check alone would pass. The
        // timeout already reconciled from what CarPlay actually shows.
        if shown != nil {
            interfaceController.dismissTemplate(animated: desiredModal == nil) { [weak self] dismissed, _ in
                Task { @MainActor in
                    guard let self, self.modalChange == change else { return }
                    if dismissed {
                        self.dismissRefusals = 0
                        self.finishModalChange(change)
                    } else {
                        self.dismissRefused(change)
                    }
                }
            }
        } else if let desired = desiredModal {
            interfaceController.presentTemplate(desired, animated: true) { [weak self] presented, _ in
                Task { @MainActor in
                    guard let self, self.modalChange == change else { return }
                    if !presented, self.desiredModal === desired {
                        self.desiredModal = nil  // don't retry a template CarPlay refused
                        // A refused voice screen is rebuilt on the next tap, not kept unseen.
                        if let callScreen = self.callScreen, callScreen.template === desired {
                            callScreen.detach()
                            self.callScreen = nil
                            // A call started here would have an open microphone and no Mute or
                            // End: end it. One started on the phone has its own there.
                            let talk = callScreen.talk
                            if talk.surface == .carPlay, talk.isActive { Task { await talk.end() } }
                        }
                    }
                    if presented, let callScreen = self.callScreen, callScreen.template === desired {
                        callScreen.didAppear()
                    }
                    self.finishModalChange(change)
                }
            }
        } else {
            isChangingModal = false
            modalChange = nil
        }
    }

    /// CarPlay refused to dismiss what it shows. Retried a moment later, a couple of times;
    /// retrying at once, every time, could loop for as long as CarPlay kept refusing. After
    /// that the modal is left as it is until the next `setModal`, except that a call started
    /// here whose voice screen still isn't up is ended: never an open microphone without
    /// Mute and End.
    private func dismissRefused(_ change: UUID) {
        dismissRefusals += 1
        guard dismissRefusals > Self.maxDismissRetries else {
            Task { [weak self] in
                try? await Task.sleep(for: .seconds(0.5))
                self?.finishModalChange(change)
            }
            return
        }
        let wanted = desiredModal
        desiredModal = interfaceController.presentedTemplate
        if let callScreen, callScreen.template === wanted {
            callScreen.detach()
            self.callScreen = nil
            let talk = callScreen.talk
            if talk.surface == .carPlay, talk.isActive { Task { await talk.end() } }
        }
        finishModalChange(change)
    }

    /// A present or dismiss finished (or timed out): the next one may go. A late completion
    /// from a change that already timed out is ignored.
    private func finishModalChange(_ change: UUID) {
        guard modalChange == change else { return }
        modalChange = nil
        isChangingModal = false
        reconcileModal()
    }

    /// A short message with OK. Wording rule: say what's wrong, never tell the driver to use
    /// the phone. `shorter` is used where the screen has less room.
    private func showAlert(_ message: String, shorter: String? = nil) {
        guard isConnected else { return }
        weak var shownAlert: CPAlertTemplate?
        let ok = CPAlertAction(title: "OK", style: .cancel) { [weak self] _ in
            guard let self else { return }
            // Only this alert's OK: a late tap mustn't take down a voice screen that has
            // replaced it. And a call that's live (one an alert covered) gets its screen back.
            if self.desiredModal == nil || self.desiredModal === shownAlert { self.setModal(nil) }
            self.showLiveCallIfAny()
        }
        let alert = CPAlertTemplate(titleVariants: [message] + (shorter.map { [$0] } ?? []), actions: [ok])
        shownAlert = alert
        setModal(alert)
    }
}

/// `CPInterfaceControllerDelegate` needs an NSObject; the coordinator isn't one.
@available(iOS 26.4, *)
@MainActor
private final class TemplateEvents: NSObject, CPInterfaceControllerDelegate {
    var didAppear: ((CPTemplate) -> Void)?
    var didDisappear: ((CPTemplate) -> Void)?

    func templateDidAppear(_ aTemplate: CPTemplate, animated: Bool) {
        didAppear?(aTemplate)
    }

    func templateDidDisappear(_ aTemplate: CPTemplate, animated: Bool) {
        didDisappear?(aTemplate)
    }
}
