import SwiftUI

/// Confirms deleting a care session (owner only). It lists what goes with it, counted;
/// names the people it's shared with, who lose it too; and asks for the care session's
/// name, which also confirms which one is being deleted. This replaced a one-line
/// confirmation menu that never mentioned the people it was shared with.
///
/// The sheet only confirms: `onConfirm` runs before it closes, and the presenting screen
/// deletes once it has closed (its overlay and pop then aren't under a sheet).
struct DeleteCareSessionSheet: View {
    let session: SessionResponse
    /// Nil until the counts have loaded; the list then names what goes, without numbers.
    let statistics: SessionStatistics?
    let onConfirm: () -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var typedName = ""
    @FocusState private var nameFieldFocused: Bool

    private var name: String {
        session.name.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// Case and accents don't matter; which care session it names does.
    private var nameMatches: Bool {
        let typed = Self.plainPunctuation(typedName.trimmingCharacters(in: .whitespacesAndNewlines))
        return !typed.isEmpty
            && typed.compare(Self.plainPunctuation(name),
                             options: [.caseInsensitive, .diacriticInsensitive]) == .orderedSame
    }

    /// The keyboard's Smart Punctuation turns a typed ' into ’ (and -- into —), which
    /// `.autocorrectionDisabled()` doesn't stop; stored names use the plain characters.
    private static func plainPunctuation(_ text: String) -> String {
        text.replacingOccurrences(of: "[‘’ʼ]", with: "'", options: .regularExpression)
            .replacingOccurrences(of: "[“”]", with: "\"", options: .regularExpression)
            .replacingOccurrences(of: "[–—]", with: "-", options: .regularExpression)
    }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    VStack(spacing: 10) {
                        Image(systemName: "exclamationmark.triangle.fill")
                            .font(.largeTitle)
                            .foregroundStyle(.red)
                            .accessibilityHidden(true)
                        Text("Delete “\(name)”?")
                            .font(.title3.weight(.semibold))
                            .multilineTextAlignment(.center)
                        Text("This can't be undone. Your account stays active.")
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                            .multilineTextAlignment(.center)
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 6)
                    .accessibilityElement(children: .combine)
                }

                Section("This permanently deletes") {
                    if let statistics {
                        countRow(statistics.conversations, "message", "messages", icon: "bubble.left")
                        countRow(statistics.journalEntries, "journal entry", "journal entries", icon: "book")
                        countRow(statistics.documents, "document", "documents", icon: "doc")
                        countRow(statistics.audioRecordings, "audio recording", "audio recordings", icon: "mic")
                    } else {
                        Label("All messages, journal entries, documents and audio recordings",
                              systemImage: "tray.full")
                    }
                    Label("The Health Profile and every Daily Digest", systemImage: "heart.text.square")
                }

                if !session.collaborators.isEmpty {
                    Section {
                        ForEach(session.collaborators) { person in
                            Label(person.name.isEmpty ? person.email : person.name,
                                  systemImage: "person.crop.circle")
                        }
                    } header: {
                        Text("Shared with")
                    } footer: {
                        Text(session.collaborators.count == 1
                             ? "They'll lose access to all of it too."
                             : "They'll all lose access to all of it too.")
                    }
                }

                Section {
                    TextField("Care session name", text: $typedName)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .submitLabel(.done)
                        .focused($nameFieldFocused)
                } header: {
                    // Not uppercased: this is the text to type.
                    Text("Type “\(name)” to confirm")
                        .textCase(nil)
                }

                Section {
                    Button(role: .destructive) {
                        nameFieldFocused = false
                        onConfirm()
                        dismiss()
                    } label: {
                        Text("Delete Care Session")
                            .fontWeight(.semibold)
                            .frame(maxWidth: .infinity)
                    }
                    .disabled(!nameMatches)
                    .accessibilityHint(nameMatches ? "" : "Type the care session's name first")
                }
            }
            .navigationTitle("Delete Care Session")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
            }
        }
    }

    /// One counted kind of record; none of a kind isn't worth a line.
    @ViewBuilder
    private func countRow(_ count: Int, _ singular: String, _ plural: String, icon: String) -> some View {
        if count > 0 {
            Label("\(count.formatted()) \(count == 1 ? singular : plural)", systemImage: icon)
        }
    }
}
