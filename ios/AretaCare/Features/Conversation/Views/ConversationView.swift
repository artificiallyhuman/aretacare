import SwiftUI
import PhotosUI
import UniformTypeIdentifiers

struct ConversationView: View {
    @State private var conversationVM = ConversationViewModel()
    @State private var documentsVM = DocumentsViewModel()
    @Bindable var sessionVM: SessionViewModel

    @Environment(\.colorScheme) private var colorScheme

    @State private var messageText = ""
    /// Unsent text of the other care sessions, by care-session id. A switch (possibly from
    /// CarPlay, unseen by whoever holds the phone) puts the draft away and brings back the
    /// new care session's, so text typed for one is never sent to another.
    @State private var drafts: [String: String] = [:]
    @State private var pendingDraftText: String?
    @State private var showingSessionSwitcher = false
    /// The care session the sharing screen is open for. It stays on that one: following
    /// a switch kept the typed email and the ticked consent box, and Share then shared the
    /// newly chosen care session. The sheet is presented by this item, not by a flag beside
    /// it: the flag's sheet was built before it saw the id (nothing else in the chat reads
    /// it), so it opened blank until something redrew the chat.
    @State private var collaborationTarget: SharingTarget?
    @State private var isNearBottom = true
    @State private var editingMessage: MessageResponse?
    @State private var editText = ""
    // Haptic feedback
    @State private var showCopiedToast = false
    @State private var copyHapticTrigger = 0
    @State private var sendHapticTrigger = 0
    @State private var resetHapticTrigger = 0

    // Network monitor for auto-retry
    private let networkMonitor = NetworkMonitor.shared

    // Audio recording state
    @State private var isRecordingAudio = false
    @State private var audioRecorder = AudioRecorderManager()
    @State private var showingMicPermissionAlert = false
    /// The care session a voice message is being recorded in; it is uploaded there even if
    /// something switches the chat before it finishes.
    @State private var recordingSessionId: String?

    // Attachment state
    @State private var showingCamera = false
    @State private var showingPhotoPicker = false
    @State private var showingFilePicker = false
    @State private var selectedPhotoItems: [PhotosPickerItem] = []
    @State private var pendingAttachment: PendingAttachment?
    /// The care session a camera, photo or file pick began in. A pick that finishes after a
    /// switch (a large photo or an iCloud file can take a while) is dropped, not staged in
    /// the other care session.
    @State private var importSessionId: String?
    @State private var showFileSizeAlert = false

    // Talk (live voice) mode
    @State private var mode: ConversationMode = .chat
    @State private var talkVM = TalkViewModel()
    @State private var showingAudioRecordings = false

    private var currentUserId: String {
        AuthManager.shared.currentUser?.id ?? ""
    }

    private var currentSessionId: String? {
        sessionVM.currentSession?.id
    }

    var body: some View {
        modeContent
            // In Talk the navigation bar keeps only the title; the tab bar goes.
            .toolbar(mode == .talk ? .hidden : .visible, for: .tabBar)
            .modifier(TalkModeModifier(
                mode: $mode,
                talkVM: talkVM,
                sessionId: currentSessionId,
                onCallSaved: {
                    guard let sessionId = currentSessionId else { return }
                    Task { await conversationVM.fetchHistory(sessionId: sessionId, forceRefresh: true) }
                },
                onCarCallSaved: {
                    guard let sessionId = currentSessionId else { return }
                    Task { await conversationVM.mergeLatest(sessionId: sessionId) }
                }
            ))
            .navigationDestination(isPresented: $showingAudioRecordings) {
                if let session = sessionVM.currentSession {
                    AudioRecordingsView(sessionId: session.id, sessionName: session.name)
                }
            }
            .overlay(alignment: .top) { copiedToast }
            .sensoryFeedback(.success, trigger: copyHapticTrigger)
            .sensoryFeedback(.success, trigger: sendHapticTrigger)
            .sensoryFeedback(.impact(flexibility: .rigid), trigger: resetHapticTrigger)
            .sessionBackground(
                colorKey: sessionVM.currentSession?.colorKey,
                colorScheme: colorScheme
            )
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .principal) {
                    // In Chat the title also says who can see the chat and opens sharing.
                    // Not mid-call: collaboration is unreachable during Talk.
                    if mode == .chat, let session = sessionVM.currentSession {
                        SessionTitleView(session: session, currentUserId: currentUserId) {
                            collaborationTarget = SharingTarget(id: session.id)
                        }
                    } else {
                        Text(sessionVM.currentSession?.name ?? "Chat")
                            .font(.headline)
                    }
                }
                // Switching care session or opening sharing mid-call would pull the session
                // out from under the call, so these exist only in Chat.
                if mode == .chat {
                    ToolbarItem(placement: .topBarLeading) {
                        Button {
                            showingSessionSwitcher = true
                        } label: {
                            Image(systemName: "list.bullet")
                        }
                        .accessibilityLabel("Switch care session")
                        // A voice message belongs to the care session it is recorded in.
                        .disabled(isRecordingAudio)
                    }
                    // Nothing on the right: sharing is the title's people line, and Talk is
                    // in the message bar with the other ways of talking to AretaCare.
                }
                // In Talk the bar holds only the title: End is the way out.
            }
            .sheet(isPresented: $showingSessionSwitcher) {
                SessionSwitcherView(sessionVM: sessionVM)
            }
            .sheet(item: $collaborationTarget) { target in
                if let session = collaborationSession(for: target.id) {
                    NavigationStack {
                        CollaborationView(session: session)
                    }
                } else {
                    // Deleted, or access removed, while open: nothing left to share.
                    Color.clear.onAppear { collaborationTarget = nil }
                }
            }
            .modifier(ConversationSheetsModifier(
                showingCamera: $showingCamera,
                showingPhotoPicker: $showingPhotoPicker,
                showingFilePicker: $showingFilePicker,
                selectedPhotoItems: $selectedPhotoItems,
                showingMicPermissionAlert: $showingMicPermissionAlert,
                showFileSizeAlert: $showFileSizeAlert,
                handleCameraImage: handleCameraImage,
                handlePhotoSelection: handlePhotoSelection,
                handleFileImport: handleFileImport
            ))
            .task {
                if let sessionId = currentSessionId {
                    conversationVM.show(sessionId: sessionId)
                    await conversationVM.fetchHistory(sessionId: sessionId)
                }
            }
            .task { await talkVM.refreshAvailability() }
            .onChange(of: sessionVM.currentSession?.id) { oldId, newId in
                guard let newId else { return }
                swapDraft(from: oldId, to: newId)
                // Nothing from the previous care session carries over: a pushed Audio
                // Recordings screen still holds its id, and a Talk save error is about it.
                showingAudioRecordings = false
                talkVM.saveErrorMessage = nil
                // A file staged in one care session isn't sent to another. The switch may
                // come from CarPlay, unseen by whoever is holding the phone.
                pendingAttachment = nil
                conversationVM.show(sessionId: newId)
                isNearBottom = true
                Task {
                    await conversationVM.fetchHistory(sessionId: newId)
                }
            }
            // Pick up what changed elsewhere: every 10 seconds in a shared care session, and
            // every 30 otherwise, for the same person on the web. (After time in the
            // background the first poll runs at once: the wait counts time asleep.) The task
            // id includes the collaborator count, so the pace changes when someone is
            // invited mid-session.
            .task(id: "\(currentSessionId ?? "")-\(sessionVM.currentSession?.collaborators.count ?? 0)") {
                guard let sessionId = currentSessionId else { return }
                let isShared = !(sessionVM.currentSession?.collaborators.isEmpty ?? true)
                while !Task.isCancelled {
                    try? await Task.sleep(for: .seconds(isShared ? 10 : 30))
                    guard !Task.isCancelled else { break }
                    await conversationVM.pollForNewMessages(sessionId: sessionId)
                }
            }
            .onChange(of: networkMonitor.isConnected) { wasConnected, isConnected in
                if !wasConnected && isConnected && !conversationVM.failedMessageIds.isEmpty {
                    guard let sessionId = currentSessionId else { return }
                    Task {
                        await conversationVM.retryAllFailed(sessionId: sessionId)
                    }
                }
            }
    }

    // MARK: - Chat / Talk

    @ViewBuilder
    private var modeContent: some View {
        if mode == .talk {
            TalkView(viewModel: talkVM) {
                Task { await talkVM.end() }
            }
        } else {
            conversationContent
        }
    }

    // MARK: - Extracted Views (type-checker workaround)

    private var conversationContent: some View {
        VStack(spacing: 0) {
            if let error = conversationVM.errorMessage {
                ErrorBannerView(message: error) {
                    conversationVM.dismissError()
                }
                .padding(.top, 4)
            }

            if let error = documentsVM.errorMessage {
                ErrorBannerView(message: error) {
                    documentsVM.dismissError()
                }
                .padding(.top, 4)
            }

            if let error = talkVM.saveErrorMessage {
                ErrorBannerView(message: error) {
                    talkVM.saveErrorMessage = nil
                }
                .padding(.top, 4)
            }

            messageList

            // Upload indicator — outside messageList so it shows even in empty sessions
            if documentsVM.isUploading {
                HStack {
                    HStack(spacing: 8) {
                        ProgressView()
                            .controlSize(.small)
                        Text(networkMonitor.isConnected ? "Uploading..." : WaitingForConnection.message)
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                    }
                    .padding(.horizontal, 14)
                    .padding(.vertical, 10)
                    .background(Color(.systemGray6))
                    .clipShape(RoundedRectangle(cornerRadius: 18))
                    Spacer()
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 4)
            }

            if isRecordingAudio {
                ConversationAudioRecorderView(
                    recorder: audioRecorder,
                    onCancel: {
                        isRecordingAudio = false
                        recordingSessionId = nil
                    },
                    onStop: { audioData, file in
                        isRecordingAudio = false
                        await sendVoiceMessage(audioData, file: file)
                    }
                )
            } else {
                MessageInputView(
                    text: $messageText,
                    isSending: conversationVM.isSending,
                    isUploading: documentsVM.isUploading,
                    hasMessages: !conversationVM.messages.isEmpty,
                    pendingAttachment: pendingAttachment,
                    onSend: sendMessage,
                    onTakePhoto: { importSessionId = currentSessionId; showingCamera = true },
                    onChoosePhoto: { importSessionId = currentSessionId; showingPhotoPicker = true },
                    onChooseFile: { importSessionId = currentSessionId; showingFilePicker = true },
                    onRecordAudio: { startAudioRecording() },
                    onRemoveAttachment: { pendingAttachment = nil },
                    onTalk: currentSessionId != nil && talkVM.isOffered ? { mode = .talk } : nil
                )
            }
        }
    }

    @ViewBuilder
    private var copiedToast: some View {
        if showCopiedToast {
            Text("Copied")
                .font(.subheadline.weight(.medium))
                .foregroundStyle(.white)
                .padding(.horizontal, 16)
                .padding(.vertical, 8)
                .background(Capsule().fill(.black.opacity(0.75)))
                .transition(.move(edge: .top).combined(with: .opacity))
                .padding(.top, 8)
                .accessibilityLabel("Copied to clipboard")
                .onAppear {
                    Task {
                        try? await Task.sleep(for: .seconds(1.5))
                        withAnimation(.easeOut(duration: 0.3)) {
                            showCopiedToast = false
                        }
                    }
                }
        }
    }

    // MARK: - Message List
    //
    // Uses a regular VStack (not LazyVStack) with defaultScrollAnchor(.bottom)
    // so the view starts at the newest messages. A regular VStack ensures all
    // child views exist immediately, so ScrollViewReader.scrollTo always finds
    // its target (LazyVStack caused blank screens because the target wasn't
    // materialized yet).

    @ViewBuilder
    private var messageList: some View {
        if conversationVM.isLoading && conversationVM.messages.isEmpty {
            SkeletonConversationView()
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if conversationVM.messages.isEmpty {
            ConversationOnboardingView(talkOffered: talkVM.isOffered)
        } else {
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(spacing: 8) {
                        // Load earlier messages — top of scroll content
                        if conversationVM.hasMore {
                            Button {
                                Task {
                                    if let sessionId = currentSessionId {
                                        await conversationVM.fetchHistory(
                                            sessionId: sessionId,
                                            loadMore: true
                                        )
                                    }
                                }
                            } label: {
                                if conversationVM.isLoading {
                                    ProgressView()
                                        .padding()
                                } else {
                                    Text("Load earlier messages")
                                        .font(.footnote)
                                        .foregroundStyle(.secondary)
                                        .padding()
                                }
                            }
                            .disabled(conversationVM.isLoading)
                        }

                        // Messages in chronological order
                        ForEach(conversationVM.messages, id: \.id) { message in
                            VStack(spacing: 0) {
                                // Date header above message
                                if dateHeaderMessageIds.contains(message.id) {
                                    Text(message.createdAt.chatDateLabel)
                                        .font(.caption2.weight(.medium))
                                        .foregroundStyle(.secondary)
                                        .padding(.horizontal, 12)
                                        .padding(.vertical, 4)
                                        .background(Color(.systemGray5).opacity(0.8))
                                        .clipShape(Capsule())
                                        .frame(maxWidth: .infinity)
                                        .padding(.vertical, 8)
                                }

                                if let summary = message.talkSummary {
                                    TalkSummaryCard(message: message, summary: summary) {
                                        showingAudioRecordings = true
                                    }
                                } else if editingMessage?.id == message.id {
                                    VStack(spacing: 8) {
                                        TextEditor(text: $editText)
                                            .frame(minHeight: 60, maxHeight: 150)
                                            .padding(8)
                                            .background(Color(.systemGray6))
                                            .clipShape(RoundedRectangle(cornerRadius: 12))
                                            .padding(.horizontal, 12)

                                        HStack {
                                            Button("Cancel") {
                                                editingMessage = nil
                                                editText = ""
                                            }
                                            .foregroundStyle(.secondary)

                                            Spacer()

                                            Button("Save") {
                                                let msgId = message.id
                                                let text = editText
                                                editingMessage = nil
                                                editText = ""
                                                Task {
                                                    if let sessionId = currentSessionId {
                                                        await conversationVM.editMessage(messageId: msgId, content: text, sessionId: sessionId)
                                                    }
                                                }
                                            }
                                            .fontWeight(.semibold)
                                            .disabled(editText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                                        }
                                        .padding(.horizontal, 16)
                                    }
                                } else {
                                    MessageBubbleView(
                                        message: message,
                                        currentUserId: currentUserId,
                                        isFailed: conversationVM.isMessageFailed(message.id),
                                        onEdit: { msg in
                                            editText = msg.content
                                            editingMessage = msg
                                        },
                                        onCopy: { _ in
                                            withAnimation(.snappy(duration: 0.25)) {
                                                showCopiedToast = true
                                            }
                                            copyHapticTrigger += 1
                                        },
                                        onReset: { msg in
                                            resetHapticTrigger += 1
                                            guard let sessionId = currentSessionId else { return }
                                            Task {
                                                await conversationVM.resetConversation(messageId: msg.id, sessionId: sessionId)
                                            }
                                        },
                                        onRetry: { msg in
                                            guard let sessionId = currentSessionId else { return }
                                            Task {
                                                await conversationVM.retryMessage(messageId: msg.id, sessionId: sessionId)
                                            }
                                        }
                                    )
                                }
                            }
                            .id("msg-\(message.id)")
                        }

                        // Typing indicator (or, offline, what the send is waiting for)
                        if conversationVM.isSending {
                            Group {
                                if networkMonitor.isConnected {
                                    TypingBubbleView()
                                } else {
                                    WaitingForConnectionBubble()
                                }
                            }
                            .padding(.horizontal, 12)
                            .padding(.bottom, 4)
                        }

                        // Bottom anchor
                        Color.clear.frame(height: 1)
                            .id("bottom")
                            .onAppear {
                                isNearBottom = true
                                // Reload latest messages if older-message loading trimmed the newest
                                if conversationVM.hasNewerTrimmed, let sid = currentSessionId {
                                    Task { await conversationVM.reloadLatestIfNeeded(sessionId: sid) }
                                }
                            }
                            .onDisappear {
                                guard !conversationVM.messages.isEmpty else { return }
                                isNearBottom = false
                            }
                    }
                    .padding(.vertical, 8)
                }
                .defaultScrollAnchor(.bottom)
                .scrollDismissesKeyboard(.immediately)
                // Scroll to bottom when a new message arrives (last message ID changes)
                .onChange(of: conversationVM.messages.last?.id) { _, newId in
                    guard newId != nil, isNearBottom else { return }
                    withAnimation(.easeOut(duration: 0.2)) {
                        proxy.scrollTo("bottom", anchor: .bottom)
                    }
                }
                // Scroll to bottom when AI starts responding (typing indicator)
                .onChange(of: conversationVM.isSending) { _, isSending in
                    if isSending && isNearBottom {
                        withAnimation(.easeOut(duration: 0.2)) {
                            proxy.scrollTo("bottom", anchor: .bottom)
                        }
                    }
                }
            }
        }
    }

    // MARK: - Actions

    private func sendMessage() {
        let text = messageText
        let attachment = pendingAttachment
        pendingAttachment = nil
        sendHapticTrigger += 1
        isNearBottom = true
        // Clear text on next run loop — by then MessageInputView.performSend()
        // has dismissed focus, so the TextField binding syncs correctly.
        Task { @MainActor in
            messageText = ""
        }
        guard let sessionId = currentSessionId else { return }

        if let attachment {
            Task {
                // Background task covers the full flow: upload + send message
                var backgroundTaskId: UIBackgroundTaskIdentifier = .invalid
                backgroundTaskId = UIApplication.shared.beginBackgroundTask {
                    UIApplication.shared.endBackgroundTask(backgroundTaskId)
                    backgroundTaskId = .invalid
                }
                defer {
                    if backgroundTaskId != .invalid {
                        UIApplication.shared.endBackgroundTask(backgroundTaskId)
                    }
                }

                if let response = await documentsVM.uploadDocument(
                    sessionId: sessionId,
                    fileData: attachment.data,
                    filename: attachment.filename,
                    contentType: attachment.contentType,
                    skipJournalSynthesis: true
                ) {
                    let messageType = attachment.contentType.hasPrefix("image/") ? "image" : "document"
                    let content = text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : text
                    await conversationVM.sendDocumentMessage(
                        sessionId: sessionId,
                        documentId: response.id,
                        filename: attachment.filename,
                        messageType: messageType,
                        mediaUrl: response.mediaUrl,
                        thumbnailUrl: response.thumbnailUrl,
                        content: content
                    )
                }
            }
        } else {
            Task {
                await conversationVM.sendMessage(text: text, sessionId: sessionId)
            }
        }
    }

    private func startAudioRecording() {
        Task {
            let granted = await audioRecorder.requestPermission()
            guard granted else {
                showingMicPermissionAlert = true
                return
            }
            guard let sessionId = currentSessionId else { return }
            let started = audioRecorder.start(maxDuration: AppConstants.maxRecordingDuration) {
                // Auto-stop and upload on max duration. stopAsync waits for
                // the file to be finalized and retains it until the upload
                // succeeds — the sync stop() deleted it up front, so a
                // failed upload lost the recording outright.
                Task {
                    guard let audioData = await audioRecorder.stopAsync() else {
                        isRecordingAudio = false
                        recordingSessionId = nil
                        return
                    }
                    let file = audioRecorder.takeRecordingFile()
                    isRecordingAudio = false
                    await sendVoiceMessage(audioData, file: file)
                }
            }
            guard started else {
                conversationVM.errorMessage = "Couldn't start recording. " + AudioRecorderManager.startFailedMessage
                return
            }
            recordingSessionId = sessionId
            isRecordingAudio = true
        }
    }

    /// Uploads a finished voice message to the care session it was recorded in. The file is
    /// held on the device for the whole upload and deleted once it succeeds; on failure it
    /// stays there for Audio Recordings to upload later. (During the upload it used to wait
    /// in the temporary directory, which the next launch sweeps, so iOS ending the app
    /// mid-upload lost it.)
    private func sendVoiceMessage(_ audioData: Data, file: URL?) async {
        guard let sessionId = recordingSessionId ?? currentSessionId else { return }
        recordingSessionId = nil
        let outcome = await PendingRecordingStore.shared.upload(
            file: file,
            sessionId: sessionId,
            filename: MultipartFormData.generatedRecordingFilename()
        ) {
            await conversationVM.uploadAudioMessage(data: audioData, sessionId: sessionId)
        }
        if outcome == .keptOnDevice, sessionId == currentSessionId {
            conversationVM.errorMessage = "Your voice message couldn't be sent. It's saved on this device: open Audio Recordings in Tools to upload it."
        }
    }

    /// IDs of messages that should display a date header.
    /// Pre-computed outside ForEach to avoid index-based array access in closures,
    /// which can crash when SwiftUI's lazy evaluation races with array mutations.
    private var dateHeaderMessageIds: Set<Int> {
        var ids = Set<Int>()
        let msgs = conversationVM.messages
        for i in msgs.indices {
            if i == 0 || !Calendar.current.isDate(msgs[i].createdAt, inSameDayAs: msgs[i - 1].createdAt) {
                ids.insert(msgs[i].id)
            }
        }
        return ids
    }

    // MARK: - Care-session switches

    /// What the sharing sheet is presented for (`collaborationTarget`).
    private struct SharingTarget: Identifiable {
        let id: String
    }

    /// The sharing screen's care session, kept current (sharing changes it) but never
    /// another one.
    private func collaborationSession(for id: String) -> SessionResponse? {
        if sessionVM.currentSession?.id == id { return sessionVM.currentSession }
        return sessionVM.sessions.first { $0.id == id }
    }

    private func swapDraft(from oldId: String?, to newId: String) {
        // A swap still waiting for the next run loop holds the text that belongs on screen.
        let text = pendingDraftText ?? messageText
        if let oldId {
            drafts[oldId] = text.isEmpty ? nil : text
        }
        let restored = drafts.removeValue(forKey: newId) ?? ""
        guard restored != messageText || pendingDraftText != nil else { return }
        pendingDraftText = restored
        // The field may be focused (someone typing while the car switches): a focused text
        // field doesn't reliably take a new value from its binding, so let go of the
        // keyboard first and change the text on the next run loop, as sending does.
        UIApplication.shared.sendAction(#selector(UIResponder.resignFirstResponder), to: nil, from: nil, for: nil)
        Task { @MainActor in
            guard let pending = pendingDraftText else { return }
            pendingDraftText = nil
            messageText = pending
        }
    }

    private func stage(_ attachment: PendingAttachment, pickedIn sessionId: String?) {
        guard let sessionId, sessionId == currentSessionId else { return }
        pendingAttachment = attachment
    }

    // MARK: - Attachment Handling

    private func handleCameraImage(_ image: UIImage) {
        guard let data = image.jpegData(compressionQuality: 0.85) else { return }
        if data.count > AppConstants.maxFileSizeBytes {
            showFileSizeAlert = true
            return
        }
        let filename = "photo_\(Date().apiDateString).jpg"
        stage(PendingAttachment(data: data, filename: filename, contentType: "image/jpeg"), pickedIn: importSessionId)
    }

    private func handlePhotoSelection(_ items: [PhotosPickerItem]) {
        guard let item = items.first else { return }
        selectedPhotoItems = []
        let pickedIn = importSessionId

        Task {
            // Re-encodes HEIC/TIFF/etc. to JPEG — the backend only accepts JPEG/PNG
            if let image = await item.loadUploadableImage() {
                if image.data.count > AppConstants.maxFileSizeBytes {
                    showFileSizeAlert = true
                    return
                }
                let filename = "photo_\(Date().apiDateString).\(image.ext)"
                stage(PendingAttachment(data: image.data, filename: filename, contentType: image.contentType),
                      pickedIn: pickedIn)
            }
        }
    }

    private func handleFileImport(_ result: Result<[URL], Error>) {
        switch result {
        case .success(let urls):
            guard let url = urls.first else { return }
            let filename = url.lastPathComponent
            let contentType = url.pathExtension.mimeTypeForExtension
            let pickedIn = importSessionId

            // Reading up to 30 MB — potentially from an iCloud-backed URL that
            // has to be materialised first — must not run on the main actor.
            Task {
                let data = await Task.detached(priority: .userInitiated) { () -> Data? in
                    guard url.startAccessingSecurityScopedResource() else { return nil }
                    defer { url.stopAccessingSecurityScopedResource() }
                    guard let mapped = try? Data(contentsOf: url, options: [.mappedIfSafe]) else { return nil }
                    // Copy off the mapping before relinquishing access to the
                    // provider's file — the upload reads these bytes much later.
                    return Data(mapped)
                }.value

                guard let data else { return }
                if data.count > AppConstants.maxFileSizeBytes {
                    showFileSizeAlert = true
                    return
                }
                stage(PendingAttachment(data: data, filename: filename, contentType: contentType), pickedIn: pickedIn)
            }

        case .failure:
            break
        }
    }

}

// MARK: - Sheets & Alerts Modifier (extracted for type-checker)

private struct ConversationSheetsModifier: ViewModifier {
    @Binding var showingCamera: Bool
    @Binding var showingPhotoPicker: Bool
    @Binding var showingFilePicker: Bool
    @Binding var selectedPhotoItems: [PhotosPickerItem]
    @Binding var showingMicPermissionAlert: Bool
    @Binding var showFileSizeAlert: Bool
    let handleCameraImage: (UIImage) -> Void
    let handlePhotoSelection: ([PhotosPickerItem]) -> Void
    let handleFileImport: (Result<[URL], Error>) -> Void

    func body(content: Content) -> some View {
        content
            .fullScreenCover(isPresented: $showingCamera) {
                CameraPickerView { image in
                    handleCameraImage(image)
                }
                .ignoresSafeArea()
            }
            .photosPicker(isPresented: $showingPhotoPicker, selection: $selectedPhotoItems, maxSelectionCount: 1, matching: .images)
            .onChange(of: selectedPhotoItems) { _, items in
                handlePhotoSelection(items)
            }
            .fileImporter(isPresented: $showingFilePicker, allowedContentTypes: [.pdf, .plainText, .jpeg, .png], allowsMultipleSelection: false) { result in
                handleFileImport(result)
            }
            .alert("Microphone Access Required", isPresented: $showingMicPermissionAlert) {
                Button("Open Settings") {
                    if let url = URL(string: UIApplication.openSettingsURLString) {
                        UIApplication.shared.open(url)
                    }
                }
                Button("Cancel", role: .cancel) {}
            } message: {
                Text("Please allow microphone access in Settings to record voice messages.")
            }
            .alert("File Too Large", isPresented: $showFileSizeAlert) {
                Button("OK", role: .cancel) {}
            } message: {
                Text("File too large. Maximum file size is 30 MB.")
            }
    }
}

#Preview {
    ConversationView(sessionVM: SessionViewModel())
}

// MARK: - Talk mode wiring

/// Everything that connects Chat/Talk mode to a live call, kept out of
/// `ConversationView.body` so that chain stays within the type-checker's reach.
private struct TalkModeModifier: ViewModifier {
    @Binding var mode: ConversationMode
    @Bindable var talkVM: TalkViewModel
    let sessionId: String?
    let onCallSaved: () -> Void
    /// A CarPlay call's card: the phone may be in use, so it's merged in, not reloaded.
    let onCarCallSaved: () -> Void

    func body(content: Content) -> some View {
        content
            .onAppear {
                talkVM.onExit = { mode = .chat }
            }
            .onChange(of: mode) { _, newMode in
                switch newMode {
                case .talk:
                    guard let sessionId else {
                        mode = .chat
                        return
                    }
                    Task { await talkVM.begin(sessionId: sessionId) }
                case .chat:
                    // Switching back to Chat ends the call, like the End button.
                    if talkVM.isActive {
                        Task { await talkVM.end() }
                    }
                }
            }
            .onChange(of: sessionId) { _, _ in
                // The care session changed underneath a call (e.g. access revoked). Results
                // of earlier calls belong to the previous session's chat, and so does this
                // call's: polling for it would reload, and report a failed save in, the
                // chat now on screen.
                talkVM.cancelResultPolling()
                if talkVM.isActive {
                    Task { await talkVM.end(pollForResult: false) }
                }
            }
            .onChange(of: talkVM.savedCallToken) { _, _ in
                onCallSaved()
            }
            .onReceive(NotificationCenter.default.publisher(for: TalkViewModel.callSavedNotification)) { note in
                // A call made in CarPlay: its card lands in this chat if it's the same care session.
                if let saved = note.userInfo?["sessionId"] as? String, saved == sessionId {
                    if note.userInfo?["failed"] as? Bool == true {
                        talkVM.saveErrorMessage = TalkViewModel.saveFailedMessage
                    }
                    onCarCallSaved()
                }
            }
            .onDisappear {
                // Never leave a call or the mic open. Signed out: just tear down. Still
                // signed in (Chat left some other way mid-call): end it as the End button
                // does, so the result is polled and the card fills in, and say so.
                if AuthManager.shared.isAuthenticated, talkVM.isActive {
                    if talkVM.phase.isLive {
                        talkVM.notice = TalkViewModel.Notice(
                            title: "Conversation Ended",
                            message: "Your Talk conversation has ended and is being saved."
                        )
                    }
                    Task { await talkVM.end() }
                } else {
                    talkVM.abandon()
                }
                mode = .chat
            }
            .sheet(isPresented: $talkVM.showingConsent) {
                TalkConsentSheet(
                    maxSessionSeconds: talkVM.maxSessionSeconds,
                    onAgree: { Task { await talkVM.acceptConsent() } },
                    onDecline: { talkVM.declineConsent() }
                )
            }
            .alert("Microphone Access Required", isPresented: $talkVM.showingMicDenied) {
                Button("Open Settings") {
                    if let url = URL(string: UIApplication.openSettingsURLString) {
                        UIApplication.shared.open(url)
                    }
                }
                Button("Cancel", role: .cancel) {}
            } message: {
                Text("Please allow microphone access in Settings to have voice conversations in Talk mode.")
            }
            .alert(
                talkVM.notice?.title ?? "",
                isPresented: Binding(
                    get: { talkVM.notice != nil },
                    set: { if !$0 { talkVM.notice = nil } }
                ),
                presenting: talkVM.notice
            ) { _ in
                Button("OK", role: .cancel) {}
            } message: { notice in
                Text(notice.message)
            }
    }
}
