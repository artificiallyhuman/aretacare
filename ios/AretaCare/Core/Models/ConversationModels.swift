import Foundation

// MARK: - Enums

enum MessageRole: String, Codable, Sendable {
    case user
    case assistant
}

enum MessageType: String, Codable, Sendable {
    case text
    case document
    case image
    case audio

    /// An unknown type decodes as `.text` instead of throwing: one unrecognised value
    /// would otherwise fail the decode of the whole history page, so a message type
    /// added on the server would blank the chat on every build that predates it.
    init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = MessageType(rawValue: raw) ?? .text
    }
}

// MARK: - Source Tag

struct SourceTagInfo: Codable, Sendable, Equatable {
    let userId: String
    let name: String
    let initials: String
}

// MARK: - Message

struct MessageResponse: Codable, Identifiable, Sendable, Equatable {
    let id: Int
    let sessionId: String
    let role: MessageRole
    let content: String
    let createdAt: Date
    let updatedAt: Date?
    let messageType: MessageType?
    let documentId: Int?
    let mediaUrl: String?
    let thumbnailUrl: String?
    let extractedText: String?
    let createdBy: SourceTagInfo?
    let lastEditedBy: SourceTagInfo?
    /// Structured extras for messages rendered specially (the Talk summary card).
    /// A `var` with a default so the memberwise initialiser used for optimistic
    /// messages is unchanged.
    var messageMetadata: [String: AnyCodableValue]? = nil
    /// The attached file's name (document and image messages). `content` is what the
    /// user typed with the file, so it can't stand in for the name. Defaulted like
    /// `messageMetadata`; servers before this field leave it nil.
    var documentFilename: String? = nil
}

struct ConversationHistory: Codable {
    let messages: [MessageResponse]
    let totalCount: Int
    let hasMore: Bool
}

// MARK: - Sync

extension MessageResponse {
    /// Whether a fresh copy from the server says the same thing. Covers what can change after
    /// a message was first shown: an edit, its document being deleted, a Talk card being
    /// filled in, name tags once the care session is shared. Not the media URLs: every fetch
    /// signs new ones.
    func saysTheSame(as fresh: MessageResponse) -> Bool {
        content == fresh.content
            && updatedAt == fresh.updatedAt
            && documentId == fresh.documentId
            && createdBy == fresh.createdBy
            && lastEditedBy == fresh.lastEditedBy
            && messageMetadata == fresh.messageMetadata
    }
}

extension Array where Element == MessageResponse {
    /// These messages (oldest first) brought in line with the server's newest page.
    ///
    /// Within the stretch of conversation the page covers, the page is the truth: what's
    /// missing from it was deleted ("Reset from here" deletes everything after a message).
    /// Older messages loaded by scrolling up are outside it and stay, unless the page
    /// doesn't reach back to any of them: that would leave a gap, so only the page is kept.
    /// Failed sends (negative ids) always stay, for their Retry. Kept messages are left as
    /// they are, which preserves the chat's row identity and scroll position.
    ///
    /// The web client's `syncWithLatestPage` follows the same rules; change them together.
    func synced(with history: ConversationHistory) -> [MessageResponse] {
        let page = history.messages
        let pageById = Dictionary(page.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        let overlaps = contains { pageById[$0.id] != nil }
        let oldestCovered = history.hasMore && overlaps ? (page.map(\.id).min() ?? .min) : .min

        let kept: [MessageResponse] = compactMap { message in
            if message.id < 0 { return message }
            if let fresh = pageById[message.id] {
                return message.saysTheSame(as: fresh) ? message : fresh
            }
            return message.id < oldestCovered ? message : nil
        }
        let keptIds = Set(kept.map(\.id))
        return kept + page.filter { !keptIds.contains($0.id) }
    }
}

// MARK: - Requests

struct SendMessageRequest: Codable {
    let content: String
    let sessionId: String
    let messageType: String
    let documentId: Int?
    let audioRecordingId: Int?
    let mediaUrl: String?
    let entryDate: String?
    let userTimezone: String?
    let currentTime: String?

    init(content: String, sessionId: String, messageType: String = "text",
         documentId: Int? = nil, audioRecordingId: Int? = nil, mediaUrl: String? = nil,
         entryDate: String? = nil, userTimezone: String? = nil, currentTime: String? = nil) {
        self.content = content
        self.sessionId = sessionId
        self.messageType = messageType
        self.documentId = documentId
        self.audioRecordingId = audioRecordingId
        self.mediaUrl = mediaUrl
        self.entryDate = entryDate
        self.userTimezone = userTimezone
        self.currentTime = currentTime
    }
}

struct UpdateMessageRequest: Codable {
    let content: String
}

struct UpdateMessageResponse: Codable {
    let id: Int
    let content: String
    let updatedAt: Date
    let lastEditedBy: SourceTagInfo?
}

// MARK: - Tools

struct JargonTranslationRequest: Codable {
    let medicalTerm: String
    let context: String
    let sessionId: String?

    init(medicalTerm: String, context: String = "", sessionId: String? = nil) {
        self.medicalTerm = medicalTerm
        self.context = context
        self.sessionId = sessionId
    }
}

struct JargonTranslationResponse: Codable {
    let term: String
    let explanation: String
    let contextNote: String
}

struct ConversationCoachRequest: Codable {
    let situation: String
    let sessionId: String?

    init(situation: String, sessionId: String? = nil) {
        self.situation = situation
        self.sessionId = sessionId
    }
}

struct ConversationCoachResponse: Codable {
    let content: String
}
