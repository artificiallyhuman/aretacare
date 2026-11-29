import SwiftUI

struct SessionDetailView: View {
    let sessionId: String
    let viewModel: SettingsViewModel

    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var colorScheme

    @State private var showRenameAlert = false
    @State private var renameText = ""
    @State private var showColorPicker = false
    @State private var showCollaboration = false
    @State private var showDeleteConfirmation = false
    /// Set by the delete sheet's confirm; the delete runs once the sheet has closed.
    @State private var deleteConfirmed = false
    @State private var showLeaveConfirmation = false
    @State private var saveHapticTrigger = 0
    // Covers both destructive paths — deleting (owner) and leaving (collaborator) — so
    // there is one overlay and one disabled/dismiss rule rather than two parallel ones.
    @State private var isProcessing = false
    @State private var processingMessage = ""

    private var session: SessionResponse? {
        viewModel.sessions.first { $0.id == sessionId }
    }

    var body: some View {
        content
            .disabled(isProcessing)
            .overlay {
                if isProcessing {
                    UploadingOverlay(
                        message: processingMessage,
                        accessibilityLabel: processingMessage
                    )
                }
            }
            .overlay(alignment: .top) {
                if let error = viewModel.errorMessage {
                    ErrorBannerView(message: error) {
                        viewModel.dismissError()
                    }
                    .padding(.top, 8)
                }
            }
    }

    /// Split out of `body` so the deleting overlay and error banner stay attached
    /// even after the session disappears from the view model (see `else` branch).
    @ViewBuilder
    private var content: some View {
        if let session {
            // Renaming and deleting are owner-only on the backend. Without this the screen
            // offered a collaborator two actions that always fail with 403.
            let isOwner = session.isOwner

            Form {
                // Session info
                Section {
                    if isOwner {
                        Button {
                            renameText = session.name
                            showRenameAlert = true
                        } label: {
                            HStack {
                                Label("Name", systemImage: "textformat")
                                Spacer()
                                Text(session.name)
                                    .foregroundStyle(.secondary)
                                Image(systemName: "chevron.right")
                                    .font(.caption)
                                    .foregroundStyle(.tertiary)
                                    .accessibilityHidden(true)
                            }
                        }
                        .buttonStyle(.plain)
                        .accessibilityHint("Rename this care session")
                    } else {
                        // Read-only: the name is useful context, but only the owner can change it.
                        HStack {
                            Label("Name", systemImage: "textformat")
                            Spacer()
                            Text(session.name)
                                .foregroundStyle(.secondary)
                        }
                    }

                    Button { showColorPicker = true } label: {
                        HStack {
                            Label("Color", systemImage: "paintpalette")
                            Spacer()
                            Circle()
                                .fill(swatchColor(for: session))
                                .frame(width: 20, height: 20)
                                .accessibilityHidden(true)
                            Image(systemName: "chevron.right")
                                .font(.caption)
                                .foregroundStyle(.tertiary)
                                .accessibilityHidden(true)
                        }
                    }
                    .buttonStyle(.plain)
                    .accessibilityHint("Change the color for this care session")

                    HStack {
                        Label("Created", systemImage: "calendar")
                        Spacer()
                        Text(session.createdAt, style: .date)
                            .foregroundStyle(.secondary)
                    }
                }

                // Statistics
                if let stats = viewModel.sessionStatistics[sessionId] {
                    Section("Statistics") {
                        statisticRow(label: "Messages", count: stats.conversations, icon: "bubble.left")
                        statisticRow(label: "Journal Entries", count: stats.journalEntries, icon: "book")
                        statisticRow(label: "Documents", count: stats.documents, icon: "doc")
                        statisticRow(label: "Audio Recordings", count: stats.audioRecordings, icon: "mic")
                    }
                }

                // Collaboration
                Section {
                    HStack {
                        Label("Collaboration", systemImage: "person.2")
                        Spacer()
                        if !session.collaborators.isEmpty {
                            Text("\(session.collaborators.count)")
                                .foregroundStyle(.secondary)
                        }
                        Image(systemName: "chevron.right")
                            .font(.caption)
                            .foregroundStyle(.tertiary)
                    }
                    .contentShape(Rectangle())
                    .onTapGesture {
                        showCollaboration = true
                    }
                }

                // Delete (owner) / Leave (collaborator)
                Section {
                    if isOwner {
                        Button(role: .destructive) {
                            showDeleteConfirmation = true
                            // The counts on this screen may be from when it opened.
                            Task { await viewModel.fetchStatistics(sessionId: sessionId) }
                        } label: {
                            HStack {
                                Label("Delete Care Session", systemImage: "trash")
                                Spacer()
                            }
                        }
                    } else {
                        // Collaborators can't delete someone else's care session, but they
                        // can remove their own access. Same wording as the Collaboration sheet.
                        Button(role: .destructive) {
                            showLeaveConfirmation = true
                        } label: {
                            HStack {
                                Label("Leave Care Session", systemImage: "rectangle.portrait.and.arrow.right")
                                Spacer()
                            }
                        }
                        .confirmationDialog("Leave Care Session", isPresented: $showLeaveConfirmation, titleVisibility: .visible) {
                            Button("Leave", role: .destructive) {
                                Task {
                                    processingMessage = "Leaving care session…"
                                    isProcessing = true
                                    if await viewModel.leaveSession(id: sessionId) {
                                        dismiss()
                                    } else {
                                        isProcessing = false
                                    }
                                }
                            }
                            Button("Cancel", role: .cancel) {}
                        } message: {
                            Text("You will lose access to all data in this care session.")
                        }
                    }
                } footer: {
                    Text(isOwner
                         ? (session.collaborators.isEmpty
                            ? "Permanently deletes everything in this care session."
                            : "Permanently deletes everything in this care session, for everyone it's shared with.")
                         : "Removes your access to this care session. Only \(session.ownerName) can delete it.")
                }
            }
            .navigationTitle(session.name)
            .navigationBarTitleDisplayMode(.inline)
            .task {
                if viewModel.sessionStatistics[sessionId] == nil {
                    await viewModel.fetchStatistics(sessionId: sessionId)
                }
            }
            .alert("Rename Care Session", isPresented: $showRenameAlert) {
                TextField("Care session name", text: $renameText)
                Button("Rename") {
                    Task {
                        await viewModel.renameSession(id: sessionId, name: renameText)
                        saveHapticTrigger += 1
                    }
                }
                Button("Cancel", role: .cancel) {}
            } message: {
                Text("Enter a new name (max \(AppConstants.sessionNameMaxLength) characters).")
            }
            .sheet(isPresented: $showColorPicker) {
                SessionColorPickerView(session: session, viewModel: viewModel)
            }
            .sheet(isPresented: $showDeleteConfirmation, onDismiss: deleteIfConfirmed) {
                DeleteCareSessionSheet(session: session, statistics: viewModel.sessionStatistics[sessionId]) {
                    deleteConfirmed = true
                }
            }
            .sheet(isPresented: $showCollaboration) {
                NavigationStack {
                    CollaborationView(session: session)
                }
            }
            .onChange(of: showCollaboration) { _, isShowing in
                if !isShowing {
                    Task { await viewModel.fetchSessions() }
                }
            }
            .sensoryFeedback(.success, trigger: saveHapticTrigger)
        } else {
            // A successful delete removes the session from the view model before
            // `dismiss()` takes effect. Render a matching backdrop rather than
            // collapsing to nothing, which would flash blank under the overlay.
            Color(.systemGroupedBackground)
                .ignoresSafeArea()
        }
    }

    // MARK: - Helpers

    /// Runs after the delete sheet has closed, so the overlay and the pop aren't under it.
    private func deleteIfConfirmed() {
        guard deleteConfirmed else { return }
        deleteConfirmed = false
        Task {
            processingMessage = "Deleting care session…"
            isProcessing = true
            if await viewModel.deleteSession(id: sessionId) {
                // Leave the overlay up through the pop so the empty state never shows.
                dismiss()
            } else {
                isProcessing = false
            }
        }
    }

    private func swatchColor(for session: SessionResponse) -> Color {
        if let colorKey = session.colorKey,
           let sessionColor = SessionColors.color(forKey: colorKey) {
            return sessionColor.swatch(for: colorScheme)
        }
        return Color(.systemGray4)
    }

    private func statisticRow(label: String, count: Int, icon: String) -> some View {
        HStack {
            Label(label, systemImage: icon)
            Spacer()
            Text("\(count)")
                .foregroundStyle(.secondary)
        }
    }
}
