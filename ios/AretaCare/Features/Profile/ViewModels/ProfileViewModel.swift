import Foundation
import Observation

@Observable @MainActor
final class ProfileViewModel {
    private(set) var profile: ProfileResponse?
    private(set) var pendingChanges: [PendingChange] = []
    private(set) var isLoading = false
    private(set) var isRegenerating = false
    private(set) var isUpdating = false
    private(set) var needsUpdate = false
    private(set) var newActivityCount = 0
    private(set) var newConversationCount = 0
    private(set) var newJournalCount = 0
    private(set) var errorMessage: String?
    /// The background check for profile suggestions (`checkForUpdatesIfNeeded`): running,
    /// or failed, when the screen offers Try Again.
    private(set) var isCheckingForUpdates = false
    private(set) var updateCheckFailed = false
    private var updateCheckTask: Task<Void, Never>?

    var profileData: ProfileData? {
        profile?.profileData
    }

    var hasPendingChanges: Bool {
        !pendingChanges.isEmpty
    }

    // MARK: - Section Completeness

    /// One row per profile section, in display order. Single source of truth for
    /// the completeness percentage, the "what's missing" caption, the empty-section
    /// placeholders, and `isProfileEmpty`. These were three separate copies of the
    /// same eight checks and had drifted: the score counted a `patient` object with
    /// every field nil, and counted `preferences` only when a field inside it was
    /// populated while the card rendered on `!= nil`. A section is complete iff it
    /// has content the card can actually display, which is the same rule a reader
    /// applies looking at the screen.
    var sectionStatuses: [ProfileSectionStatus] {
        let data = profileData
        let patient = data?.patient
        let prefs = data?.preferences

        let hasPatient = [
            patient?.fullName, patient?.preferredName, patient?.dateOfBirth,
            patient?.age, patient?.contactInfo, patient?.location
        ].contains { !($0 ?? "").isEmpty }

        let hasPreferences = !(prefs?.emergencyInstructions ?? "").isEmpty
            || !(prefs?.communicationPreferences ?? []).isEmpty
            || !(prefs?.caregivingGuidelines ?? []).isEmpty
            || !(prefs?.importantContext ?? []).isEmpty
            || !(prefs?.additionalNotes ?? "").isEmpty

        return [
            ProfileSectionStatus(
                key: "patient", label: "Patient Information",
                emptyText: "No patient information yet", isComplete: hasPatient
            ),
            ProfileSectionStatus(
                key: "caregivers", label: "Caregivers",
                emptyText: "No caregivers added yet",
                isComplete: !(data?.caregivers ?? []).isEmpty
            ),
            ProfileSectionStatus(
                key: "providers", label: "Healthcare Providers",
                emptyText: "No providers added yet",
                isComplete: !(data?.providers ?? []).isEmpty
            ),
            ProfileSectionStatus(
                key: "conditions", label: "Conditions",
                emptyText: "No conditions recorded yet",
                isComplete: !(data?.conditions ?? []).isEmpty
            ),
            ProfileSectionStatus(
                key: "medications", label: "Medications",
                emptyText: "No medications recorded yet",
                isComplete: !(data?.medications ?? []).isEmpty
            ),
            ProfileSectionStatus(
                key: "allergies", label: "Allergies",
                emptyText: "No allergies recorded yet",
                isComplete: !(data?.allergies ?? []).isEmpty
            ),
            ProfileSectionStatus(
                key: "events", label: "Key Events",
                emptyText: "No events recorded yet",
                isComplete: !(data?.events ?? []).isEmpty
            ),
            ProfileSectionStatus(
                key: "preferences", label: "Preferences",
                emptyText: "No preferences set yet", isComplete: hasPreferences
            )
        ]
    }

    /// 0-100. Each of the eight sections is worth 12.5%.
    var completionPercentage: Double {
        let statuses = sectionStatuses
        let completed = statuses.filter(\.isComplete).count
        return Double(completed) / Double(statuses.count) * 100
    }

    /// Status for one section by `ProfileSectionStatus.key`. Keys are the same
    /// strings `ProfileEditSection` uses to open the edit sheet.
    func sectionStatus(_ key: String) -> ProfileSectionStatus {
        sectionStatuses.first { $0.key == key }
            ?? ProfileSectionStatus(key: key, label: key, emptyText: "Nothing here yet", isComplete: false)
    }

    var missingSectionLabels: [String] {
        sectionStatuses.filter { !$0.isComplete }.map(\.label)
    }

    var isProfileEmpty: Bool {
        profileData == nil || sectionStatuses.allSatisfy { !$0.isComplete }
    }

    // MARK: - Fetch Profile

    /// `isRefresh` is the pull-to-refresh path. It must not touch observed state
    /// before the request returns: `.refreshable` shows its own spinner, and a view
    /// update triggered mid-refresh makes SwiftUI cancel the refresh task, which
    /// cancels the request and surfaced as "Network error: cancelled".
    func fetchProfile(sessionId: String, isRefresh: Bool = false) async {
        if !isRefresh {
            isLoading = true
            errorMessage = nil
        }
        defer { if !isRefresh { isLoading = false } }

        do {
            let response: ProfileResponse = try await APIClient.shared.get(
                APIEndpoints.Profile.get(sessionId)
            )
            profile = response
            pendingChanges = response.pendingChanges ?? []
            errorMessage = nil
        } catch let error as APIError {
            if case .notFound = error {
                profile = nil
                pendingChanges = []
            } else if Self.isCancellation(error) {
                // The view went away or the refresh was superseded; not a failure.
            } else {
                errorMessage = error.localizedDescription
            }
        } catch {
            if !Self.isCancellation(error) {
                errorMessage = error.localizedDescription
            }
        }
    }

    /// True for a request that was cancelled rather than one that failed.
    private static func isCancellation(_ error: Error) -> Bool {
        if error is CancellationError { return true }
        if let urlError = error as? URLError, urlError.code == .cancelled { return true }
        if case APIError.networkError(let underlying) = error {
            return isCancellation(underlying)
        }
        return false
    }

    // MARK: - Check Profile

    func checkProfile(sessionId: String) async {
        do {
            let response: ProfileCheckResponse = try await APIClient.shared.get(
                APIEndpoints.Profile.check(sessionId)
            )
            needsUpdate = response.needsUpdate
            newActivityCount = response.newActivityCount
            newConversationCount = response.newConversationCount
            newJournalCount = response.newJournalCount
        } catch {
            // Non-fatal; just skip the badge
        }
    }

    // MARK: - Fetch Pending Changes

    func fetchPendingChanges(sessionId: String) async {
        do {
            let response: PendingChangesResponse = try await APIClient.shared.get(
                APIEndpoints.Profile.pendingChanges(sessionId)
            )
            pendingChanges = response.pendingChanges
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    // MARK: - Update Section

    /// Returns whether the PATCH landed — the edit sheet must not dismiss with a
    /// "Saved" toast (and drop the user's edits) when it didn't.
    func updateSection(sessionId: String, section: String, data: AnyCodableValue) async -> Bool {
        errorMessage = nil

        do {
            let request = ProfileSectionUpdateRequest(section: section, data: data)
            let response: ProfileResponse = try await APIClient.shared.patch(
                APIEndpoints.Profile.updateSection(sessionId),
                body: request
            )
            profile = response
            pendingChanges = response.pendingChanges ?? []
            return true
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    // MARK: - Review Pending Changes

    func reviewPendingChanges(sessionId: String, decisions: [String: AnyCodableValue]) async {
        errorMessage = nil

        do {
            let request = PendingChangesReviewRequest(decisions: decisions)
            let response: ProfileResponse = try await APIClient.shared.post(
                APIEndpoints.Profile.reviewPendingChanges(sessionId),
                body: request
            )
            profile = response
            pendingChanges = response.pendingChanges ?? []
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    // MARK: - Regenerate Profile

    func regenerateProfile(sessionId: String) async {
        isRegenerating = true
        errorMessage = nil
        defer { isRegenerating = false }

        do {
            let request = ProfileRegenerateRequest(confirm: true)
            let response: ProfileResponse = try await APIClient.shared.post(
                APIEndpoints.Profile.regenerate(sessionId),
                body: request
            )
            profile = response
            pendingChanges = response.pendingChanges ?? []
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    // MARK: - Check for Updates (automatic)

    /// Opening the profile with new activity (chats and journal entries since the last
    /// update) runs the update by itself, and its suggestions join the review list beside
    /// Talk's. The screen used to show a "New activity available" bar with an Update button
    /// next to the "pending changes" button: two prompts for one thing, and nothing new
    /// reached the review list until someone knew to tap Update. Never for an empty
    /// profile: the first one is built on purpose, from the empty state's button.
    ///
    /// Its own task, so the state change doesn't cancel a pull-to-refresh (see the
    /// pull-to-refresh rule in CLAUDE.md) and leaving the screen doesn't cancel the request.
    /// No error banner for a check nobody asked for; the screen offers Try Again.
    func checkForUpdatesIfNeeded(sessionId: String) {
        guard needsUpdate, !isProfileEmpty, updateCheckTask == nil, !isUpdating, !isRegenerating else { return }
        updateCheckTask = Task { [weak self] in
            await self?.runUpdateCheck(sessionId: sessionId)
        }
    }

    private func runUpdateCheck(sessionId: String) async {
        isCheckingForUpdates = true
        updateCheckFailed = false
        defer {
            isCheckingForUpdates = false
            updateCheckTask = nil
        }
        do {
            let response: ProfileResponse = try await APIClient.shared.post(
                APIEndpoints.Profile.update(sessionId)
            )
            profile = response
            pendingChanges = response.pendingChanges ?? []
            needsUpdate = false
            newActivityCount = 0
            newConversationCount = 0
            newJournalCount = 0
        } catch {
            updateCheckFailed = true
        }
    }

    // MARK: - Update Profile (the first one, from the empty state)

    func updateProfile(sessionId: String) async {
        isUpdating = true
        errorMessage = nil
        defer { isUpdating = false }

        do {
            let response: ProfileResponse = try await APIClient.shared.post(
                APIEndpoints.Profile.update(sessionId)
            )
            profile = response
            pendingChanges = response.pendingChanges ?? []
            needsUpdate = false
            newActivityCount = 0
            newConversationCount = 0
            newJournalCount = 0
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    // MARK: - Export Profile

    func exportProfile(sessionId: String, format: String) async throws -> URL {
        let path = APIEndpoints.Profile.export(sessionId)
        let queryItems = [URLQueryItem(name: "format", value: format)]
        let data = try await APIClient.shared.downloadData(path, queryItems: queryItems)

        let ext = format == "pdf" ? "pdf" : "json"
        let filename = "health_profile.\(ext)"
        let tempURL = FileManager.default.temporaryDirectory.appendingPathComponent(filename)

        // Protect at rest: exported health profile is unreadable while locked.
        try data.write(to: tempURL, options: [.atomic, .completeFileProtection])
        return tempURL
    }

    func setError(_ message: String) {
        errorMessage = message
    }

    func dismissError() {
        errorMessage = nil
    }
}
