import CarPlay
import UIKit

/// Runs AretaCare on the CarPlay screen: in the car, and on HomeView, which shows CarPlay
/// apps from the iPhone at home (conversational apps since HomeView 27.3, Dec 2026). Nothing
/// tells an app which of the two it's on, so both get the same screens and rules.
///
/// Landing screen (Rob's brief, Dec 14, 2026): a list titled AretaCare with three one-tap
/// starts above it, Talk (bright teal), Catch me up and Share an update (deep teal), and two
/// rows: the care session (its name and colored heart; opens the list of care sessions to
/// switch to) and who can see it ("Shared with Sarah", "Shared with 3 people" or "Only you";
/// opens the list of people). Two rows and two screens, like the name button and people
/// icon before them: one screen holding both read oddly (Rob, Dec 14). It replaced a
/// six-tile grid that held the care session and its people as tiles, which had replaced
/// navigation-bar buttons that HomeView doesn't show. The starts are the list's header buttons; a screen that shows fewer than
/// three of them (`CPListTemplate.maximumHeaderGridButtonCount`) gets them as the list's
/// first rows instead. "Before a visit" and "After a visit" are gone from the screen: plain
/// Talk prepares a visit (the backend's question rules apply on every call), and Share an
/// update covers a visit and anything else. One layout for every screen: an app that isn't
/// a navigation app can't measure the screen (its `carWindow` is only laid out for
/// navigation apps).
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
    /// The starts are the list's first rows, not header buttons: this screen shows fewer
    /// than three header buttons. Decided when the landing screen is made.
    private var startsAsRows = false
    /// The care session and people rows last shown, so an unchanged screen isn't sent again.
    private var shownRows: LandingRows?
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
        preparing = nil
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

    /// "Use in CarPlay & HomeView" changed on the phone. Off: whatever is under way stops (a tap's
    /// checks, a list, a call started here) and the care sessions held for this screen are
    /// dropped, so nothing that finishes late can show a name. A call started on the phone
    /// keeps its voice screen: its audio is already in the car, and Mute and End are all it
    /// shows. On: the landing screen loads again.
    private func carPlaySettingChanged() {
        guard isConnected else { return }
        if CarPlaySettings.isEnabled {
            updateLanding()
            Task { await loadSessions() }
            return
        }
        // Only a tap's checks are cancelled, as in `disconnect()`: once the call has begun,
        // cancelling would also cancel its start request, and a call the server had already
        // created would lose its id (and with it the /end that frees the account's one live
        // call). Ending it below lets that request finish; its late response ends the call.
        if isPreparing { startTask?.cancel() }
        startTask = nil
        preparing = nil
        replaceSessions()
        updateLanding()
        interfaceController.popToRootTemplate(animated: false) { _, _ in }
        if let live = TalkViewModel.current, live.surface == .carPlay, live.isActive {
            Task { await live.end() }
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
        /// The second is shorter, for a narrow button.
        let titles: [String]
        let symbol: String
        /// Talk: the bright button. The shortcuts are deep teal, so Talk leads.
        let primary: Bool
        let opening: TalkOpening?
    }

    private static let starts = [
        Start(titles: ["Talk"], symbol: "waveform", primary: true, opening: nil),
        Start(titles: ["Catch me up", "Catch up"], symbol: "sun.horizon.fill", primary: false, opening: .catchUp),
        Start(titles: ["Share an update", "Share update"], symbol: "square.and.pencil", primary: false,
              opening: .shareUpdate),
    ]

    /// What the two rows under the starts show.
    private struct LandingRows: Equatable {
        var session: Row
        var people: Row
    }

    /// One row. Without a care session both rows are disabled and carry no names: the care
    /// session row says what's missing ("Not signed in", "No care session yet", "AretaCare
    /// is off"), since a list's title can't change once it's made, and a tap on a start then
    /// says what to do. Both rows stay, so the screen keeps its shape while it loads.
    private struct Row: Equatable {
        var text: String
        var detail: String?
        /// Set when there's a care session: the row opens its list.
        var isEnabled = false
        /// The care session's heart color (nil: navy).
        var colorKey: String?
    }

    /// Built for what the screen shows at connect, so the first screen needs no reload.
    private func makeLanding() -> CPListTemplate {
        startsAsRows = CPListTemplate.maximumHeaderGridButtonCount < Self.starts.count
        let rows = landingRows()
        shownRows = rows
        return CPListTemplate(title: "AretaCare", sections: sections(for: rows),
                              assistantCellConfiguration: nil,
                              headerGridButtons: startsAsRows ? nil : headerButtons())
    }

    private func landingRows() -> LandingRows {
        let auth = AuthManager.shared
        let noPeople = Row(text: "Shared with")
        // Turned off: no care-session name or people, whatever finished loading.
        guard CarPlaySettings.isEnabled else {
            return LandingRows(session: Row(text: "AretaCare is off"), people: noPeople)
        }
        if auth.isAuthenticated, let session = sessionVM.currentSession {
            return LandingRows(
                session: Row(text: session.name, detail: "Care session", isEnabled: true, colorKey: session.colorKey),
                people: Row(text: Self.sharedWithLine(otherPeople(in: session)), isEnabled: true))
        }
        let session: Row
        if !hasLoadedOnce || (auth.isAuthenticated && isLoadingSessions) {
            session = Row(text: "Care session", detail: "Loading…")
        } else if auth.startupErrorMessage != nil {
            session = Row(text: "Care session", detail: "Can't connect right now")
        } else if !auth.isAuthenticated {
            session = Row(text: "Not signed in")
        } else if sessionVM.sessions.isEmpty, sessionVM.errorMessage == nil {
            session = Row(text: "No care session yet")
        } else {
            session = Row(text: "Care session", detail: "Can't load right now")
        }
        return LandingRows(session: session, people: noPeople)
    }

    private func updateLanding() {
        guard let landing else { return }
        let rows = landingRows()
        guard rows != shownRows else { return }
        shownRows = rows
        landing.updateSections(sections(for: rows))
    }

    private func headerButtons() -> [CPGridButton] {
        Self.starts.map { start in
            let image = CarPlayImages.headerButton(start.symbol, primary: start.primary, scale: carScale)
            return CPGridButton(titleVariants: start.titles, image: image) { [weak self] _ in
                self?.startCall(opening: start.opening)
            }
        }
    }

    /// The care session and people rows, after the starts when they're rows.
    private func sections(for rows: LandingRows) -> [CPListSection] {
        var sections: [CPListSection] = []
        if startsAsRows {
            let items = Self.starts.map { start -> CPListItem in
                let item = CPListItem(text: start.titles[0], detailText: nil, image: CarPlayImages.startRowIcon(
                    start.symbol, primary: start.primary, scale: carScale))
                item.handler = { [weak self] _, completion in
                    self?.startCall(opening: start.opening)
                    completion()
                }
                return item
            }
            sections.append(CPListSection(items: items))
        }
        let session = listItem(rows.session, image: rows.session.isEnabled
            ? CarPlayImages.sessionIcon(colorKey: rows.session.colorKey, scale: carScale)
            : CarPlayImages.placeholderIcon("heart.fill", scale: carScale)) { [weak self] in self?.showSessionList() }
        let people = listItem(rows.people, image: rows.people.isEnabled
            ? CarPlayImages.peopleIcon(scale: carScale)
            : CarPlayImages.placeholderIcon("person.2.fill", scale: carScale)) { [weak self] in self?.showPeople() }
        sections.append(CPListSection(items: [session, people]))
        return sections
    }

    private func listItem(_ row: Row, image: UIImage, open: @escaping () -> Void) -> CPListItem {
        let item = CPListItem(text: row.text, detailText: row.detail, image: image, accessoryImage: nil,
                              accessoryType: row.isEnabled ? .disclosureIndicator : .none)
        if row.isEnabled {
            item.handler = { _, completion in
                open()
                completion()
            }
        } else {
            item.isEnabled = false
        }
        return item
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

    /// Who else can see a care session: "Shared with Sarah", "Shared with Sarah & Tom", a
    /// count when the names would make it long ("Shared with 3 people"), or "Only you".
    static func sharedWithLine(_ others: [String]) -> String {
        switch others.count {
        case 0: return "Only you"
        case 1 where others[0].count <= 20: return "Shared with \(others[0])"
        case 1: return "Shared with 1 person"
        case 2 where others[0].count + others[1].count <= 17: return "Shared with \(others[0]) & \(others[1])"
        default: return "Shared with \(others.count) people"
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

    /// The people row: everyone who can see the current care session, owner first, with the
    /// owner and you marked. Read-only: sharing is managed in the app.
    private func showPeople() {
        AuthManager.shared.recordActivity()
        // Already open (a tap delivered twice over a wireless link).
        guard CarPlaySettings.isEnabled, interfaceController.topTemplate === landing,
              let session = sessionVM.currentSession else { return }
        let me = AuthManager.shared.currentUser?.id
        var people: [(name: String, detail: String?)] = [
            (session.ownerName, session.ownerId == me ? "Owner · You" : "Owner"),
        ]
        people += session.collaborators
            .filter { $0.userId != session.ownerId }
            .sorted { $0.addedAt < $1.addedAt }
            .map { ($0.name, $0.userId == me ? "You" : nil) }
        // A care session holds at most 10 people, but a car may show fewer rows: the last
        // row that fits says how many more there are.
        if people.count > rowLimit {
            people = Array(people.prefix(rowLimit - 1)) + [("\(people.count - rowLimit + 1) more", nil)]
        }
        let icon = UIImage(systemName: "person.crop.circle.fill")
        let items = people.map { CPListItem(text: $0.name, detailText: $0.detail, image: icon) }
        let list = CPListTemplate(title: "Shared With", sections: [CPListSection(items: items)])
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

    private func startCall(opening: TalkOpening?) {
        AuthManager.shared.recordActivity()
        if let live = TalkViewModel.current, live.isActive {
            showCallScreen(for: live)
            return
        }
        guard CarPlaySettings.isEnabled else {
            showAlert(Self.turnedOffInCar, shorter: "AretaCare is turned off here.")
            return
        }
        guard !isPreparing else { return }
        let token = UUID()
        preparing = token
        startTask = Task { [weak self] in
            await self?.prepareAndStart(opening: opening, token: token)
        }
        Task { [weak self] in
            try? await Task.sleep(for: .seconds(Self.prepareTimeoutSeconds))
            guard let self, self.preparing == token else { return }
            self.startTask?.cancel()  // every await in the checks is followed by a cancel check
            self.preparing = nil
            // A call started on the phone meanwhile has its voice screen up; don't cover it.
            guard !TalkViewModel.isCallInProgress else { return }
            self.showAlert("AretaCare can't connect right now. Try again in a moment.")
        }
    }

    private func prepareAndStart(opening: TalkOpening?, token: UUID) async {
        defer { if preparing == token { preparing = nil } }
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
        if sessionVM.currentSession == nil {
            await sessionVM.fetchSessions()
            guard isConnected, !Task.isCancelled, CarPlaySettings.isEnabled else { return }
            updateLanding()
        }
        guard let sessionId = sessionVM.currentSession?.id else {
            showAlert(sessionVM.errorMessage == nil
                      ? TalkViewModel.noCareSessionInCar
                      : "AretaCare couldn't load your care sessions. Try again in a moment.")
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
        if preparing == token { preparing = nil }
        await talk.begin(sessionId: sessionId, opening: opening)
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
        if let callScreen, callScreen.talk === talk {
            setModal(callScreen.template)  // already built; make sure it's the one up
            return
        }
        callScreen?.detach()
        let traits = interfaceController.carTraitCollection
        let screen = CarPlayCallScreen(talk: talk, scale: traits.displayScale, style: traits.userInterfaceStyle) {
            [weak self] screen, notice in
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
        preparing = nil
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
