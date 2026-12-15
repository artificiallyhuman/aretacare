import AVFoundation
import Observation

@Observable @MainActor
final class AudioRecorderManager: NSObject, AVAudioRecorderDelegate {
    private var audioRecorder: AVAudioRecorder?
    private var timer: Timer?
    private var onMaxDuration: (() -> Void)?
    private var stopContinuation: CheckedContinuation<Data?, Never>?
    private var meterTickCount = 0

    private(set) var isRecording = false
    private(set) var isPaused = false
    /// Paused because CarPlay connected (`pauseForCarPlay`). It can still be stopped and
    /// uploaded; it resumes only once the car has gone.
    private(set) var isPausedForCarPlay = false
    /// `pauseForCarPlay` let go of the audio session; `resume` takes it back.
    private var releasedSessionForCarPlay = false

    /// True from a successful `start` until the recording is stopped (paused counts as in
    /// progress). Navigation that would change care session checks it, because a recording
    /// is uploaded to the session it was made in.
    private(set) static var isRecordingInProgress = false

    /// Why `start` returned false, for the recorder screens.
    static var startFailedMessage: String {
        if CarPlayConnection.shared.isConnected {
            return CarPlaySettings.isEnabled
                ? "Recording isn't available while your iPhone is connected to CarPlay or HomeView. You can use Talk on that screen."
                : "Recording isn't available while your iPhone is connected to CarPlay or HomeView."
        }
        if TalkViewModel.isCallInProgress || TalkViewModel.isUsingAudioSession {
            return "A Talk conversation is using the microphone. Try again when it ends."
        }
        return "The microphone may be in use by a call or another app. Try again in a moment."
    }
    /// The recorder capturing now, so signing out can stop it (`stopActiveRecording`).
    private static weak var active: AudioRecorderManager?
    private(set) var elapsedTime: TimeInterval = 0
    private(set) var audioLevel: Float = 0

    /// On-disk copy of the last finished recording. Retained until the caller
    /// confirms the upload landed — reading the bytes into memory and deleting
    /// the file immediately meant a background-task expiry mid-upload destroyed
    /// the only copy. The file is `.completeUnlessOpen`-protected and swept at
    /// next launch by `TempFileCleanup` if it is never claimed. Callers that upload take it
    /// with `takeRecordingFile()` straight after `stopAsync()`, so a second recording made
    /// while the first uploads can't be confused with it.
    private(set) var lastRecordingURL: URL?

    private var maxDuration: TimeInterval = AppConstants.maxRecordingDuration

    var formattedDuration: String {
        let mins = Int(elapsedTime) / 60
        let secs = Int(elapsedTime) % 60
        return String(format: "%02d:%02d", mins, secs)
    }

    func requestPermission() async -> Bool {
        await withCheckedContinuation { continuation in
            AVAudioApplication.requestRecordPermission { granted in
                continuation.resume(returning: granted)
            }
        }
    }

    /// Starts recording. Returns false when the microphone couldn't start (a phone call, or
    /// another app holding the input): the caller must say so, not show a running timer.
    func start(maxDuration: TimeInterval, onMaxDuration: @escaping () -> Void) -> Bool {
        // A Talk call (from CarPlay, say, while the phone's chat is open) holds the microphone,
        // and Apple's CarPlay rules allow recording only through the car's voice screen.
        // Callers show `startFailedMessage`. A call that just ended may still be releasing the
        // audio session (`isUsingAudioSession`): its teardown would deactivate the session
        // under the new recording.
        guard !TalkViewModel.isCallInProgress, !TalkViewModel.isUsingAudioSession,
              !CarPlayConnection.shared.isConnected else { return false }
        self.maxDuration = maxDuration
        self.onMaxDuration = onMaxDuration

        try? AudioSessionManager.shared.activateForRecording()

        let tempURL = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString)
            .appendingPathExtension(AppConstants.audioFileExtension)

        let settings: [String: Any] = [
            AVFormatIDKey: Int(kAudioFormatMPEG4AAC),
            AVSampleRateKey: 44100.0,
            AVNumberOfChannelsKey: 1,
            AVEncoderAudioQualityKey: AVAudioQuality.high.rawValue
        ]

        guard let recorder = try? AVAudioRecorder(url: tempURL, settings: settings) else {
            AudioSessionManager.shared.deactivate()
            return false
        }
        recorder.delegate = self
        recorder.isMeteringEnabled = true
        // record() reports whether capture actually began. Ignoring it showed a running
        // timer over a recording that contained nothing.
        guard recorder.record() else {
            recorder.deleteRecording()
            AudioSessionManager.shared.deactivate()
            return false
        }

        // Protect the recording at rest. Use completeUnlessOpen (not complete)
        // so recording can continue if the device locks — the app has the audio
        // background mode.
        try? FileManager.default.setAttributes(
            [.protectionKey: FileProtectionType.completeUnlessOpen],
            ofItemAtPath: tempURL.path
        )

        audioRecorder = recorder
        isRecording = true
        isPaused = false
        elapsedTime = 0
        audioLevel = 0
        meterTickCount = 0
        Self.isRecordingInProgress = true
        Self.active = self
        setupInterruptionHandling()
        startTimer()
        return true
    }

    func pause() {
        audioRecorder?.pause()
        isPaused = true
        isRecording = false
        audioLevel = 0
        stopTimer()
    }

    /// Stays paused, and returns false, if capture can't restart: CarPlay is connected or a
    /// Talk call holds the microphone (the same rule as `start`; callers show
    /// `startFailedMessage`), or an interruption is still holding the input.
    @discardableResult
    func resume() -> Bool {
        guard !CarPlayConnection.shared.isConnected, !TalkViewModel.isCallInProgress,
              !TalkViewModel.isUsingAudioSession else { return false }
        if releasedSessionForCarPlay {
            try? AudioSessionManager.shared.activateForRecording()
        }
        guard audioRecorder?.record() == true else { return false }
        releasedSessionForCarPlay = false
        isPausedForCarPlay = false
        isPaused = false
        isRecording = true
        meterTickCount = 0
        startTimer()
        return true
    }

    /// CarPlay connected. Apple's CarPlay rules: no recording while CarPlay is active, except
    /// a voice app's voice screen, because a recording audio session affects the car's own
    /// microphone use (Siri, phone calls). A recording in progress is paused, not ended (it
    /// may be a visit), and its audio session released; it can still be stopped and
    /// uploaded, and resumes once the car has gone.
    static func pauseForCarPlay() {
        guard let active, active.audioRecorder != nil else { return }
        if active.isRecording { active.pause() }
        active.isPausedForCarPlay = true
        AudioSessionManager.shared.deactivate()
        active.releasedSessionForCarPlay = true
    }

    /// A recording is in progress but paused by `pauseForCarPlay`: it holds no microphone, so
    /// a Talk call in the car may start. (Changing care session still waits: the recording
    /// is uploaded to the one it was made in.)
    static var isHeldForCarPlay: Bool { active?.isPausedForCarPlay == true }

    /// The car went: the recording stays paused until the person resumes it.
    static func carPlayDisconnected() {
        active?.isPausedForCarPlay = false
    }

    /// Stops recording and waits for the file to be finalized before returning data.
    /// Times out after 3 seconds and reads directly from the file if the delegate doesn't fire.
    ///
    /// Implemented as one continuation with two possible resumers — the delegate
    /// or the timeout task — each of which takes-and-nils `stopContinuation` on
    /// the MainActor, so exactly one resumes. (An earlier task-group version
    /// deadlocked on the timeout branch: the group implicitly awaits the
    /// continuation child, which nothing could resume until the group returned,
    /// so the "3s timeout" never actually capped anything and a delegate that
    /// never fired hung the recorder sheet until force-quit.)
    func stopAsync() async -> Data? {
        stopTimer()
        audioLevel = 0
        guard let recorder = audioRecorder else { return nil }
        let fileURL = recorder.url
        isRecording = false
        isPaused = false

        let timeoutTask = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(3))
            guard !Task.isCancelled, let self, let continuation = self.stopContinuation else { return }
            self.stopContinuation = nil
            // Delegate hasn't fired — read directly from the file as fallback
            continuation.resume(returning: try? Data(contentsOf: fileURL))
        }

        let result = await withCheckedContinuation { continuation in
            stopContinuation = continuation
            recorder.stop()
        }
        timeoutTask.cancel()

        audioRecorder = nil
        finishRecording()
        AudioSessionManager.shared.deactivate()

        // Keep the file until the caller confirms the upload succeeded, then
        // it calls `discardRecording()`. Deleting it here lost the recording
        // outright whenever the background assertion expired mid-upload.
        lastRecordingURL = fileURL

        return result
    }

    /// Hands over the file of the recording `stopAsync()` just finished and forgets it, so
    /// `discardRecording()` can no longer delete it. The caller then deletes it after a
    /// successful upload or keeps it in `PendingRecordingStore`.
    func takeRecordingFile() -> URL? {
        defer { lastRecordingURL = nil }
        return lastRecordingURL
    }

    /// Deletes the retained on-disk recording. Call once the audio is safely
    /// uploaded, or when the user discards it.
    func discardRecording() {
        guard let url = lastRecordingURL else { return }
        lastRecordingURL = nil
        try? FileManager.default.removeItem(at: url)
    }

    /// Synchronous stop for cancel actions where data isn't needed.
    @discardableResult
    func stop() -> Data? {
        stopTimer()
        audioLevel = 0
        guard let recorder = audioRecorder else { return nil }
        let url = recorder.url
        recorder.stop()
        isRecording = false
        isPaused = false
        audioRecorder = nil
        finishRecording()

        AudioSessionManager.shared.deactivate()

        let data = try? Data(contentsOf: url)
        // Clean up temp recording file
        try? FileManager.default.removeItem(at: url)
        return data
    }

    /// A recording is capturing now (not paused). The idle sign-out treats it as activity,
    /// the way a live Talk call is: recording is hands-free, and capture is capped at the
    /// maximum duration.
    static var isCapturing: Bool { active?.isRecording == true }

    /// Signing out: a recording left running (its screen torn down with the signed-in UI)
    /// would carry on capturing with nothing on screen to stop it. Stopped and deleted,
    /// since its upload can't succeed without the signed-in user.
    static func stopActiveRecording() {
        if let active {
            active.stop()
        }
        isRecordingInProgress = false
    }

    /// Bookkeeping for a recording that has ended, however it ended. Also drops the
    /// max-duration callback, which captures the screen that started the recording.
    private func finishRecording() {
        isPausedForCarPlay = false
        releasedSessionForCarPlay = false
        Self.isRecordingInProgress = false
        if Self.active === self { Self.active = nil }
        onMaxDuration = nil
    }

    private func startTimer() {
        meterTickCount = 0
        timer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
            guard let self else { return }
            Task { @MainActor in
                self.meterTickCount += 1

                // Update audio level every tick (0.1s)
                self.audioRecorder?.updateMeters()
                let power = self.audioRecorder?.averagePower(forChannel: 0) ?? -160
                self.audioLevel = max(0, min(1, (power + 50) / 50))

                // Update elapsed time every 10 ticks (1s)
                if self.meterTickCount % 10 == 0 {
                    self.elapsedTime += 1
                    if self.elapsedTime >= self.maxDuration {
                        self.onMaxDuration?()
                    }
                }
            }
        }
    }

    private func stopTimer() {
        timer?.invalidate()
        timer = nil
    }

    private func setupInterruptionHandling() {
        AudioSessionManager.shared.onInterruptionBegan = { [weak self] in
            self?.pause()
        }
        AudioSessionManager.shared.onInterruptionEnded = { [weak self] shouldResume in
            if shouldResume {
                self?.resume()
            }
        }
    }

    // Delegate callback may arrive on a non-main thread, so dispatch to @MainActor
    // to safely access stopContinuation and other mutable state.
    nonisolated func audioRecorderDidFinishRecording(_ recorder: AVAudioRecorder, successfully flag: Bool) {
        let data: Data? = flag ? (try? Data(contentsOf: recorder.url)) : nil
        Task { @MainActor in
            audioRecorder = nil
            finishRecording()
            AudioSessionManager.shared.deactivate()

            if let continuation = stopContinuation {
                stopContinuation = nil
                continuation.resume(returning: data)
            } else {
                isRecording = false
                isPaused = false
            }
        }
    }
}
