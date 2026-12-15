import CarPlay
import UIKit

/// Runs AretaCare on the CarPlay screen: in the car, and on HomeView, which shows CarPlay
/// apps from the iPhone at home (conversational apps since HomeView 27.3, Dec 2026). Nothing
/// tells an app which of the two it's on, so both get the same screens and rules.
///
/// Landing screen: a grid of six tiles in two rows under the title AretaCare. Row 1 holds
/// the app's own items as round tiles: the care session (its name and colored heart; opens
/// the list of care sessions), who can see it ("With Sarah", or "Only you"; opens the list of
/// people), and Talk. Row 2 holds the one-tap shortcuts as rounded squares: Catch me up,
/// Before a visit, After a visit. Six tiles make two even rows of three on HomeView, which
/// fills its grid three across, and in the car, where CarPlay balances a grid's rows
/// (columns = ceil(items ÷ rows), CarPlayUI's `gridItemLayoutInRect:numberOfItems:`); only
/// a screen wide enough for six columns shows them in one row, in the same order. The care
/// session and people used to be navigation-bar buttons, which HomeView doesn't show.
///
/// One layout for every screen: an app that isn't a navigation app can't measure the screen
/// (its `carWindow` is only laid out for navigation apps), and a list (or buttons pinned
/// above one) left a tall screen's lower half empty in the Subaru. A start opens the voice
/// screen and starts a Talk call. Apple's rules for the category (CarPlay Developer Guide,
/// Oct 2026): voice first, no text or images in answers, at most three templates deep, the
/// microphone only with the voice control template, and never a message telling the driver
/// to pick up the phone.
@available(iOS 26.4, *)
@MainActor
final class CarPlayCoordinator {
    private let interfaceController: CPInterfaceController
    private var sessionVM = SessionViewModel()
    private var landing: CPGridTemplate?
    /// Talk and the three shortcuts, made once. The care session and people tiles change
    /// with what they show, and are made again when it does.
    private var talkButton: CPGridButton?
    private var shortcutButtons: [CPGridButton] = []
    /// What the landing screen shows now, so an unchanged one isn't sent again (a new set of
    /// grid buttons reloads the whole grid).
    private var shownLanding: LandingState?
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

    /// What the landing screen shows: its title, and what the care session and people tiles
    /// carry (nil while there's no care session to show).
    private struct LandingState: Equatable {
        var title: String
        var tiles: SessionTiles?
    }

    private struct SessionTiles: Equatable {
        var name: String
        var colorKey: String?
        /// First names of everyone else who can see it, owner first.
        var others: [String]
    }

    /// The grid: row 1 the care session, its people and Talk; row 2 the shortcuts. Built for
    /// what the landing shows at connect, so the first screen needs no reload.
    private func makeLanding() -> CPGridTemplate {
        talkButton = CPGridButton(
            titleVariants: ["Talk"],
            image: CarPlayImages.itemTile("waveform", colors: CarPlayImages.talkColors, scale: carScale)
        ) { [weak self] _ in self?.startCall(opening: nil) }
        shortcutButtons = Self.shortcuts.map { shortcut in
            let image = CarPlayImages.shortcutTile(shortcut.symbol, colors: shortcut.colors, scale: carScale)
            return CPGridButton(titleVariants: shortcut.titles, image: image) { [weak self] _ in
                self?.startCall(opening: shortcut.opening)
            }
        }
        let state = landingState()
        shownLanding = state
        return CPGridTemplate(title: state.title, gridButtons: gridButtons(for: state.tiles))
    }

    /// One-tap starts that open the conversation a particular way. Titles list a shorter
    /// variant for narrow buttons.
    private struct Shortcut {
        let titles: [String]
        let symbol: String
        let colors: CarPlayImages.Gradient
        let opening: TalkOpening
    }

    private static let shortcuts = [
        Shortcut(titles: ["Catch me up", "Catch up"], symbol: "sun.horizon.fill",
                 colors: CarPlayImages.catchUpColors, opening: .catchUp),
        Shortcut(titles: ["Before a visit", "Before visit"], symbol: "list.clipboard.fill",
                 colors: CarPlayImages.visitPrepColors, opening: .visitPrep),
        Shortcut(titles: ["After a visit", "After visit"], symbol: "square.and.pencil",
                 colors: CarPlayImages.visitDebriefColors, opening: .visitDebrief),
    ]

    /// The title is AretaCare. Without a care session it says what's missing before anyone
    /// taps: "Not signed in" or "No care session" ("AretaCare is off" when turned off in
    /// Settings); AretaCare while sign-in is still being restored or can't reach the server.
    /// A tap on a start then says what to do. The title is fixed and short, so it fits any
    /// screen; the care session's name is on its tile.
    private func landingState() -> LandingState {
        let auth = AuthManager.shared
        let enabled = CarPlaySettings.isEnabled
        // Turned off: no care-session name or people, whatever finished loading.
        let session = auth.isAuthenticated && enabled ? sessionVM.currentSession : nil
        let title: String
        if !enabled {
            title = "AretaCare is off"
        } else if session != nil || !hasLoadedOnce || auth.startupErrorMessage != nil {
            title = "AretaCare"
        } else if !auth.isAuthenticated {
            title = "Not signed in"
        } else if sessionVM.sessions.isEmpty, sessionVM.errorMessage == nil, !isLoadingSessions {
            title = "No care session"
        } else {
            title = "AretaCare"
        }
        let tiles = session.map {
            SessionTiles(name: $0.name, colorKey: $0.colorKey, others: otherPeople(in: $0))
        }
        return LandingState(title: title, tiles: tiles)
    }

    private func updateLanding() {
        guard let landing else { return }
        let state = landingState()
        guard state != shownLanding else { return }
        let previous = shownLanding
        shownLanding = state
        if landing.title != state.title { landing.updateTitle(state.title) }
        // Only when the tiles change: new grid buttons reload the whole grid.
        if previous?.tiles != state.tiles {
            landing.updateGridButtons(gridButtons(for: state.tiles))
        }
    }

    /// Six tiles in every state: the grid keeps its shape while the care session loads.
    private func gridButtons(for tiles: SessionTiles?) -> [CPGridButton] {
        [sessionButton(tiles), peopleButton(tiles)] + [talkButton].compactMap { $0 } + shortcutButtons
    }

    /// The care session: its name and colored heart. Opens the list of care sessions.
    /// Before there is one: "Care session", grey and disabled.
    private func sessionButton(_ tiles: SessionTiles?) -> CPGridButton {
        guard let tiles else {
            return placeholderButton(title: "Care session", symbol: "heart.fill")
        }
        return CPGridButton(
            titleVariants: [tiles.name],
            image: CarPlayImages.sessionTile(colorKey: tiles.colorKey, scale: carScale)
        ) { [weak self] _ in self?.showSessionList() }
    }

    /// Who can see the care session ("With Sarah", or "Only you"). Opens the list of people.
    /// Before there's a care session: "Shared with", grey and disabled.
    private func peopleButton(_ tiles: SessionTiles?) -> CPGridButton {
        guard let tiles else {
            return placeholderButton(title: "Shared with", symbol: "person.2.fill")
        }
        return CPGridButton(
            titleVariants: Self.sharedWithVariants(tiles.others),
            image: CarPlayImages.peopleTile(scale: carScale)
        ) { [weak self] _ in self?.showPeople() }
    }

    private func placeholderButton(title: String, symbol: String) -> CPGridButton {
        let button = CPGridButton(titleVariants: [title],
                                  image: CarPlayImages.placeholderTile(symbol, scale: carScale),
                                  handler: nil)
        button.isEnabled = false
        return button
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

    /// Who else can see a care session, for its row in the list: "With Sarah",
    /// "With Sarah & Tom", or a count when names would make it long. Nil when only you can.
    static func sharedWithText(_ others: [String]) -> String? {
        guard !others.isEmpty else { return nil }
        let names = others.count == 1 ? others[0] : others.count == 2 ? "\(others[0]) & \(others[1])" : nil
        if let names, names.count <= 14 { return "With \(names)" }
        return peopleCount(others)
    }

    /// The people tile's title: names when they're short, with the count as the variant for
    /// a narrow tile; "Only you" when nobody else can see it.
    static func sharedWithVariants(_ others: [String]) -> [String] {
        guard let text = sharedWithText(others) else { return ["Only you"] }
        let count = peopleCount(others)
        return text == count ? [text] : [text, count]
    }

    private static func peopleCount(_ others: [String]) -> String {
        others.count == 1 ? "With 1 person" : "With \(others.count) people"
    }

    /// Some cars show only 12 rows and cut the rest from the end.
    private var rowLimit: Int { max(1, Int(CPListTemplate.maximumItemCount)) }

    /// The care session tile: every care session, the current one first and marked,
    /// then the rest by latest activity, each saying who else can see it. Choosing one makes
    /// it current and goes back to the landing screen.
    private func showSessionList() {
        AuthManager.shared.recordActivity()
        // Already open (a tap delivered twice over a wireless link).
        guard CarPlaySettings.isEnabled, interfaceController.topTemplate === landing,
              let current = sessionVM.currentSession else { return }
        let sessions = [current] + sessionVM.sessions
            .filter { $0.id != current.id }
            .sorted { $0.lastActivity > $1.lastActivity }
        let items: [CPListItem] = sessions.prefix(rowLimit).map { session in
            let detail = [session.id == current.id ? "Current" : nil,
                          Self.sharedWithText(otherPeople(in: session))]
                .compactMap { $0 }.joined(separator: " · ")
            let item = CPListItem(text: session.name, detailText: detail.isEmpty ? nil : detail,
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

    /// The people tile: everyone who can see the current care session, owner first, with
    /// the owner and you marked. Read-only: sharing is managed in the app.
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
