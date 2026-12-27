# AretaCare API Reference

Base URL: `http://localhost:8000/api` (dev) or `https://api.yourdomain.com/api` (prod)

Interactive docs: `/docs` (Swagger) or `/redoc` (ReDoc)

> **Caching:** All `/api` responses are returned with `Cache-Control: no-store` because they carry personal data. Clients must not rely on HTTP caching of API responses; cache deliberately on the client side instead.

> **Request size:** Request bodies are limited to 2MB. The two upload routes allow more: `POST /documents/upload` (30MB file) and `POST /conversation/transcribe` (100MB file), each plus multipart overhead. Larger requests receive `413 {"detail": "Request is too large. ..."}` before the body is read.

## Authentication

JWT-based auth with access tokens (1 hour) + refresh tokens (7 days max, session cookie that expires on browser close). iOS clients receive tokens in the response body (stored in Keychain) via the `X-Client-Type: ios` header.

Email addresses are case-insensitive everywhere (sign-up, sign-in, password reset, sharing, invitations): the server trims and lowercases every email it receives, and new accounts are stored lowercase.

### Register
```bash
POST /api/auth/register
```
```json
{
  "name": "John Doe",
  "email": "john@example.com",
  "password": "securepassword123",
  "acknowledge_not_medical_advice": true,
  "acknowledge_hipaa": true,
  "acknowledge_ai_processing": true,
  "agree_to_terms": true,
  "acknowledge_age_and_use": true,
  "invitation_token": null
}
```
Requires email verification before login. `invitation_token` is optional (for users invited as care session collaborators — bypasses waitlist).

### Login
```bash
POST /api/auth/login
```
Returns `access_token` + sets HttpOnly refresh cookie. If MFA enabled and device is not trusted, returns `requires_mfa: true` with `mfa_token` and `mfa_methods` array.

iOS clients (with `X-Client-Type: ios` header) also receive `refresh_token` in the response body. Web clients receive `null`.

### Verify MFA (when required)
```bash
POST /api/auth/login/mfa-verify
```
```json
{
  "mfa_token": "temporary-mfa-token",
  "method": "totp",
  "code": "123456",
  "trust_device": true
}
```
Supported methods: `totp`, `passkey`, `backup_code`.

### Other Auth Endpoints
| Endpoint | Method | Description |
|----------|--------|-------------|
| `/auth/me` | GET | Get current user |
| `/auth/refresh` | POST | Refresh access token |
| `/auth/logout` | POST | End current session |
| `/auth/logout-everywhere` | POST | End all active sign-ins |
| `/auth/verify-email?token=` | GET | Verify email (opening the link again reports success; an expired link keeps saying so) |
| `/auth/resend-verification` | POST | Resend verification (1/min; sends the same link with a fresh hour while it's still valid) |
| `/auth/password/reset-request` | POST | Request password reset |
| `/auth/password/reset` | POST | Complete password reset |
| `/auth/email` | PUT | Request email change (requires MFA if enabled) |
| `/auth/email/verify?token=` | POST | Complete email change |
| `/auth/consent/ai-data-sharing` | POST | Record AI data sharing consent (one-time, returns `{status: "consented"}`) |

**Token Usage:** Include `Authorization: Bearer <token>` header on all authenticated requests.

### Refresh and Logout

`POST /auth/refresh` exchanges a refresh token for a new access token and a new refresh token (rotation: each refresh token is good for one exchange).

- **Web:** send the request with credentials; the HttpOnly cookie carries the token. The rotated token comes back as a cookie and `refresh_token` in the body is `null`.
- **Native (iOS):** send `X-Client-Type: ios` and `{"refresh_token": "..."}` in the body. The body token is used, the rotated token is returned in `refresh_token`, and no cookie is set. Store the new token before discarding the old one.
- A token that was rotated within the last 30 seconds (configurable) can be exchanged again, so a retry after a lost response succeeds. A rotated token presented later returns `401`.
- `401` means the session is over and the user must sign in again. Network errors and `5xx` are not a rejection; keep the stored token and retry.

`POST /auth/logout` revokes every refresh token presented, cookie and body alike. Native clients should send their stored token in the body: `{"refresh_token": "..."}`.

`POST /auth/logout-everywhere`, a password change or reset, and an email change revoke all of the user's refresh tokens **and** invalidate access tokens already issued; those return `401` on their next use. Registered push device tokens are removed at the same time.

`PUT /auth/name`, `PUT /auth/email`, `PUT /auth/password` and `DELETE /auth/account` re-check the account password and are limited to 10 requests per minute.

---

## Multi-Factor Authentication

### MFA Status
```bash
GET /api/mfa/status
```
Returns: `mfa_enabled`, `has_passkey`, `passkey_count`, `has_totp`, `backup_code_count`, `trusted_device_count`

### Setup TOTP
```bash
POST /api/mfa/totp/setup     # Returns QR code
POST /api/mfa/totp/verify-setup  # Body: {"code": "123456"}
```
`/totp/setup` returns `400` when an authenticator app is already configured. To replace it, remove the existing one first (`DELETE /mfa/totp`, which requires step-up) and then run setup again. When MFA is already on (adding a second factor), `/totp/setup` requires step-up.

### Passkeys
```bash
POST /api/mfa/passkey/register/options  # Get WebAuthn options
POST /api/mfa/passkey/register/verify   # Complete registration
GET  /api/mfa/passkeys                  # List passkeys
DELETE /api/mfa/passkeys/{id}           # Delete passkey
```

### Backup Codes
```bash
POST /api/mfa/backup-codes/generate  # Returns 10 codes (invalidates previous)
GET  /api/mfa/backup-codes/count     # Get remaining count
```

### Trusted Devices
```bash
GET    /api/mfa/trusted-devices       # List devices
DELETE /api/mfa/trusted-devices/{id}  # Revoke device
DELETE /api/mfa/trusted-devices       # Revoke all
```

### Enable/Disable MFA
```bash
POST /api/mfa/enable   # Body: {"preferred_method": "passkey"}
POST /api/mfa/disable  # Body: {"password": "..."}  (removes all MFA data; 5/minute)
```

### Verify for Sensitive Actions
```bash
POST /api/mfa/verify-for-action
```
```json
{
  "method": "totp",
  "code": "123456",
  "action_type": "password_change"
}
```
Action types: `password_change`, `email_change`, `account_delete`

Returns `action_token` — include as `X-MFA-Action-Token` header when performing the action. Single-use, expires in 5 minutes.

Limited to 5 attempts per minute. A wrong code returns `400 {"detail": "MFA verification failed"}` (not `401`, which clients treat as an expired session). Failed attempts count toward the same MFA lockout as failed MFA logins (10 failures in an hour); while locked the route returns `429`.

**Which routes require it.** `PUT /auth/email`, `PUT /auth/password` and `DELETE /auth/account`
require step-up whenever the account has MFA enabled; the check runs *before* the password is
verified, so a missing token 403s regardless of the password supplied. Failures return
`403 {"detail": {"code": "MFA_REQUIRED" | "MFA_INVALID", "message": ...}}`.

The MFA factor-management routes (`DELETE /mfa/totp`, `DELETE /mfa/passkeys/{id}`,
`POST /mfa/backup-codes/generate`) **also require step-up**. Regenerating backup codes is
included because it returns ten usable second factors in the response body, so it is at
least as sensitive as removing one.

While MFA is on, **adding a factor and turning MFA off** require step-up too:
`POST /mfa/totp/setup`, `POST /mfa/passkey/register/options` (the follow-up verify calls
only complete what these started) and `POST /mfa/disable` (password checked first, so a
wrong password returns `400 {"detail": "Incorrect password"}` without a verification prompt). Otherwise a stolen access
token could add the attacker's own factor, which then passes every later step-up. No client
version is exempt; iOS builds before 2.0.0 cannot answer the demand and need an update (or
the web app) for these actions.

Step-up runs *before* the last-factor check, so removing your only remaining factor returns
`403` until you verify and `400` afterwards. That `400` carries a plain-string detail
(`"This is your only remaining two-factor method…"`) rather than the `{code, message}` shape.

**Admin routes.** When the signed-in admin has MFA enabled, the destructive admin routes also
require step-up: `POST /admin/users/{id}/reset-password`, `POST /admin/users/{id}/reset-mfa`,
`DELETE /admin/users/{id}`, `POST /admin/users/{id}/tokens/revoke-all`,
`DELETE /admin/tokens/{id}`, `POST /admin/sessions/{id}/transfer`,
`DELETE /admin/sessions/{id}`, `DELETE /admin/s3/orphans`,
`POST /admin/accounts/inactive/email`, `POST /admin/email/campaigns` (create,
`/resume` and `/retry`), and `POST /admin/notices` (publish and `/end`). They return the same
`403 MFA_REQUIRED` shape without a token.

Clients that understand `MFA_REQUIRED` never surface the message — they present their
step-up UI and replay the call with a token. For that reason the message sent to iOS callers
(`X-Client-Type: ios`) additionally suggests updating the app, since the only iOS clients
that display it are builds older than 1.0.9, which cannot satisfy the challenge.

## AI data sharing consent

Seven routes require a recorded `AI_DATA_SHARING` consent because they send content to OpenAI:
`POST /conversation/message`, `POST /conversation/transcribe`,
`POST /audio-recordings/{session_id}/{recording_id}/retranscribe`, `POST /documents/upload`,
`POST /daily-plans/{id}/generate`, `POST /profile/{id}/update`, `POST /profile/{id}/regenerate`.

Without it they return `403 {"detail": {"code": "AI_DATA_SHARING_CONSENT_REQUIRED", ...}}`.
Record it via `POST /auth/consent/ai-data-sharing`. Read, export and delete routes are never
gated — a user must always be able to see and remove their own data.

---

## Care Sessions

### List/Create Care Sessions
```bash
GET  /api/sessions/          # List all (owned + shared)
POST /api/sessions/          # Create new care session
POST /api/sessions/primary   # Get or create primary care session
```

### Care Session Management
```bash
GET    /api/sessions/{id}           # Get care session details
PUT    /api/sessions/{id}           # Rename: {"name": "New Name"}
DELETE /api/sessions/{id}           # Delete (owner only, removes all data + S3)
```

### Sharing
```bash
POST   /api/sessions/{id}/check-user                   # Check if user can be added
POST   /api/sessions/{id}/share                        # Add existing user as collaborator
DELETE /api/sessions/{id}/collaborators/{user_id}      # Remove collaborator
POST   /api/sessions/{id}/leave                        # Leave shared care session
POST   /api/sessions/{id}/send-invitation              # Invite non-user (sends registration email, bypasses waitlist)
GET    /api/sessions/{id}/pending-invitations          # List pending invitations
DELETE /api/sessions/{id}/pending-invitations/{id}     # Cancel invitation
POST   /api/sessions/{id}/transfer                     # Transfer ownership
```

Rate limits: `/share` and `/send-invitation` 10/hour, `/transfer` 10/hour, `/check-user` 30/minute.

---

## Documents

### Upload
```bash
POST /api/documents/upload?session_id={uuid}&user_date=2025-01-15&skip_journal_synthesis=false
Content-Type: multipart/form-data
```
The multipart body contains only `file`. Parameters `session_id`, `user_date`, and `skip_journal_synthesis` are **query parameters** (not form fields).

Supported: PDF, PNG, JPG, TXT (30MB max). Auto-categorizes into 14 categories.

The request answers within about 90 seconds (the edge proxy gives up at ~100). Scanned PDFs
are OCR'd within a 75-second budget (`extraction_method: "partial_ocr"` when it ran out); the
thumbnail and AI categorization then share what is left, so on a very large scan the
thumbnail may be skipped and the category may fall back to `other` with a plain description,
which can be edited with `PATCH /api/documents/{id}`.

### Check for Duplicates
```bash
POST /api/documents/check-duplicate
```
```json
{"session_id": "uuid", "filenames": ["lab_results.pdf", "scan.png"]}
```
Returns matching documents within the care session:
```json
{"duplicates": [{"id": 42, "filename": "lab_results.pdf", "uploaded_at": "...", "category": "lab_results"}]}
```

### Manage
```bash
GET    /api/documents/session/{session_id}              # List documents (?category=&search=&date=YYYY-MM-DD)
GET    /api/documents/session/{session_id}/dates         # Dates with document counts (for calendar)
GET    /api/documents/{id}                               # Get document
PATCH  /api/documents/{id}                               # Update category/description
DELETE /api/documents/{id}                               # Delete
GET    /api/documents/{id}/media-url                     # Get presigned URL
GET    /api/documents/{id}/thumbnail-url                 # Get thumbnail URL (PDFs)
```

---

## Audio Recordings

### Upload/Record
```bash
POST /api/conversation/transcribe
Content-Type: multipart/form-data
```
Parameters: `audio`, `session_id`, `skip_journal_synthesis` (`"true"` for conversation recordings), `background` (`"true"` — see below)

Supported: MP3, M4A, WAV, WebM, OGG (100MB max, 4 hours max duration). The original upload is
stored in S3 and the recording row committed as `processing` **before the response**, so a
worker death never loses an upload. Transcoding to MP3, transcription (20-minute chunks), AI
categorization and journal synthesis then run in a background job — the request itself takes
seconds regardless of recording length (Cloudflare drops any request without an origin response
after ~100s, and transcoding an hour-long file alone can take that long).

- `background=true` → **202** `{recording_id, filename, duration, audio_s3_key, transcription_status: "processing", transcribed_text: null}`.
  Poll `GET /api/audio-recordings/{session_id}/{recording_id}` until `transcription_status` is
  `completed` (transcript in `transcribed_text`) or `failed`. `duration` is null until the job
  has probed the MP3 for containers without metadata (MediaRecorder webm).
- `background` omitted → legacy synchronous contract kept for iOS ≤ 1.0.9 (which cannot be
  updated ahead of App Store review): waits inline for the same job up to ~80s and returns
  `{transcribed_text, audio_s3_key, filename, recording_id, duration, transcription_status: "completed"}`.
  If the recording needs longer, **400** *"This recording is long and is still being
  transcribed…"* while the job carries on. Will be removed once those builds are gone from
  Sentry's release breakdown.

`failed` means the recording is saved and playable but has no transcript — retry it with
`/retranscribe` below. A `processing` row whose job died (deploy, instance kill) is reported as
`failed` once its heartbeat is 20 minutes old. Until the job has swapped in the MP3, the playback
URL serves the original container with its own content type.

### Manage
```bash
GET    /api/audio-recordings/{session_id}                       # List (?category=&search=&date=YYYY-MM-DD)
GET    /api/audio-recordings/{session_id}/dates                  # Dates with recording counts (for calendar)
GET    /api/audio-recordings/{session_id}/{recording_id}         # Get recording
PATCH  /api/audio-recordings/{session_id}/{recording_id}         # Update category/summary (absent field = no change; explicit null clears)
DELETE /api/audio-recordings/{session_id}/{recording_id}         # Delete (with its journal entries, and a Talk call's chat card)
GET    /api/audio-recordings/{session_id}/{recording_id}/url     # Get playback URL
POST   /api/audio-recordings/{session_id}/{recording_id}/retranscribe  # Retry a failed transcription → 202 (409 unless failed); audio-upload rate limit
```

`/retranscribe` answers 202 immediately (the job fetches the stored audio itself) and its
`audio_s3_key` is the key the recording ends up under after the MP3 swap. Exactly one retry
wins per recording: a concurrent second request gets the 409.

---

## Conversation

### Send Message
```bash
POST /api/conversation/message
```
```json
{
  "session_id": "uuid",
  "content": "Your message",
  "document_id": null,
  "audio_recording_id": null,
  "entry_date": "2025-01-15",
  "user_timezone": "America/New_York",
  "current_time": "2:30 PM"
}
```
Returns `message` (the assistant reply), `journal_suggestion` (entries created from the exchange, or `null`) and `processing_warning`. In shared sessions, also sends push notifications to collaborators.

- `content` is limited to 100,000 characters (also on edit).
- Attachments are referenced by `document_id` / `audio_recording_id`, which must belong to the same care session. The server derives media URLs from those IDs; a client-supplied `media_url` is ignored.
- `user_timezone` must be an IANA zone name and `current_time` a short date/time string; other values are ignored.
- `processing_warning` (string or `null`) is set when the reply was generated but a follow-up step did not complete, for example journal synthesis. The reply is still returned and stored; show the warning rather than treating the request as failed.
- The request answers within about 90 seconds. The reply has its own time limit (lookups and a document's text fallback included); journal synthesis then runs only while time remains, and if it is still running the reply is returned with `journal_suggestion: null` and synthesis finishes in the background.

### History & Edit
```bash
GET   /api/conversation/{session_id}/history?limit=50&offset=0              # Get messages (offset pagination)
GET   /api/conversation/{session_id}/history?limit=50&before_id=1234        # Get messages older than ID 1234 (cursor pagination, preferred for "load more")
PATCH /api/conversation/{message_id}                                         # Edit message: {"content": "..."}
```
The `before_id` parameter enables O(1) keyset pagination — use it instead of high `offset` values for deep pagination. When `before_id` is provided, the API returns messages with `id < before_id`.

### Reset to Message
```bash
POST /api/conversation/{message_id}/reset
```
Deletes all messages after the specified message, along with any documents, audio recordings, and journal entries linked to the deleted messages. S3 files are also removed.

Returns:
```json
{
  "deleted_messages": 5,
  "deleted_documents": 1,
  "deleted_audio": 0,
  "deleted_journal_entries": 2
}
```

---

## Journal

```bash
GET    /api/journal/{session_id}                  # Paginated entries (?limit=&offset=&entry_type=)
GET    /api/journal/{session_id}/date/{date}      # Entries for a specific date (YYYY-MM-DD)
GET    /api/journal/{session_id}/dates             # Dates with entry counts (for calendar)
POST   /api/journal/{session_id}                  # Create entry
PATCH  /api/journal/{entry_id}                    # Update entry
DELETE /api/journal/{entry_id}                    # Delete entry
```

Entry types: `MEDICAL_UPDATE`, `TREATMENT_CHANGE`, `APPOINTMENT`, `INSIGHT`, `MILESTONE`, `OTHER`

Create and update are limited to 30/minute.

---

## Daily Plans (Digests)

```bash
GET  /api/daily-plans/{session_id}              # List all
GET  /api/daily-plans/{session_id}/latest       # Get latest
GET  /api/daily-plans/{session_id}/check        # Check if should generate
POST /api/daily-plans/{session_id}/generate     # Generate (?user_date=YYYY-MM-DD)
PUT  /api/daily-plans/{id}                      # Update: {"user_edited_content": "..."}
PUT  /api/daily-plans/{id}/mark-viewed          # Mark viewed: {"viewed": true}
DELETE /api/daily-plans/{id}                    # Delete
```

`/generate` is limited to 6/minute and 30/hour. `user_date` is today's date in the caller's
timezone, so it must be within one day of the server's UTC date; anything else returns `400`.
Clients should always send it: without it the server uses its own UTC date.

---

## Profile

```bash
GET    /api/profile/{session_id}                        # Get profile
GET    /api/profile/{session_id}/check                  # Check if AI update available
POST   /api/profile/{session_id}/update                 # AI profile update (the apps run it when the profile is opened with new activity; one at a time per care session: a second request waits up to 45 s for the first and returns the finished profile, or 409 if it is still running)
PUT    /api/profile/{session_id}                        # Manual full profile update
PATCH  /api/profile/{session_id}/section                # Update a single section (see valid sections below)
GET    /api/profile/{session_id}/pending-changes        # Get pending AI-suggested changes
POST   /api/profile/{session_id}/pending-changes/review # Accept/reject pending changes
POST   /api/profile/{session_id}/regenerate             # Regenerate from scratch (the current profile is replaced only once the new one is ready; 400 if there is nothing to build from)
DELETE /api/profile/{session_id}                        # Delete profile
GET    /api/profile/{session_id}/export                 # Export as JSON or PDF (PDF carries a disclaimer)
```

`/update` and `/regenerate` are limited to 6/minute and 30/hour.

Pending changes never repeat what the profile already has or what is already waiting for
review, whichever source suggests them (the AI update or Talk). Two list items count as the
same thing when the field that names them matches with case, spacing and punctuation
ignored. For caregivers, providers, medications, conditions and allergies, a name in
parentheses also matches ("Acetaminophen (Tylenol)" = Tylenol; not for conditions, where
parentheses can name a cause or a site; and only when one item says
everything the other's name says, so a merge loses nothing: "Levothyroxine 100 mcg" and
"Levothyroxine (Synthroid)" stay two items), and so does a medication
with its strength or pill form ("Ibuprofen 600 mg tablet" = Ibuprofen), or a provider with a
title or credentials ("Dr. Avery Patel" = "Avery Patel, MD"). A release form is part of a
medication's name (Metformin ER is not Metformin), and two medications that state different
strengths, in the name or the `dose`, are two medications. Events also need dates that
don't differ. A caregiver with the same `relationship` whose name adds a surname ("Priya" /
"Priya Shah") or whose first name is one letter off ("Priya" / "Preya", four letters or
more) counts as the same person, since names from Talk and recordings are often misheard; such a match only fills in
what the listed caregiver lacks. No other list allows a spelling difference.
- A suggested `add` of something already in the profile becomes an `edit` carrying only
  what's new, or is dropped. A strength, or words in parentheses on the same name, that only
  the new name states count as new: the `edit` renames the item ("Levothyroxine" →
  "Levothyroxine 100 mcg", "Insulin" → "Insulin (Lantus)").
- An `add` of something already waiting is merged into the waiting change, which gets a new
  `id`, so a review screen can't accept values it didn't show.
- An `add` that could be either of two different items, listed or waiting ("Levothyroxine"
  with 100 mcg and 25 mcg listed), is queued as it is unless it adds nothing to one of them.
  Talk asks the person which one instead.
- An `edit` or `delete` that changes nothing is dropped, and so is one whose item is gone.
- A second `edit` of the same item or field is merged into the waiting one, and a second
  `delete` is dropped.

On `/pending-changes/review`, accepting an `add` that repeats an existing item updates that
item instead of adding a second one, and the accepted values win (a misheard-looking
caregiver name only fills gaps).

A new or regenerated profile is written with no review, so only plain repeats within each
list are merged there: the same name, and nothing that disagrees. A misheard-looking
caregiver name or a conflicting value stays as its own item for the person to see, and a
generic name that could be several items ("Insulin" beside "Insulin (Lantus)" and
"Insulin (Humalog)") is merged with none of them.

`/section` accepts exactly the eight sections the clients edit — `patient` and `preferences`
(objects), and `caregivers`, `providers`, `conditions`, `medications`, `allergies`, `events`
(arrays). An unknown section name or a wrong-typed body is a 400; previously it stored anyway
and broke every subsequent profile read for the session.

---

## Tools

Both tools are **publicly accessible** (no authentication required). When authenticated with a `session_id`, responses are personalized with journal context, provided the user has recorded AI data sharing consent; otherwise the tool answers from the typed input alone. Rate limited to 10/minute per IP.

Input limits: `medical_term` 200 characters, `context` 4,000, `situation` 8,000. Longer input returns `400` with a readable message.

Responses include citations from a fixed list of trusted health sites (`TRUSTED_HEALTH_DOMAINS` in `backend/app/config/ai_config.py`: MedlinePlus, the NIH institutes, CDC, FDA, Mayo Clinic, Cleveland Clinic, national patient organizations), found with OpenAI's web search restricted to that list (cached index only). The source list holds up to three pages the search returned, each under the page's own title; when none fit, it links a Mayo Clinic search for the term (Jargon Translator) or MedlinePlus health topics (Conversation Coach). Links to any other site are removed server-side. `WEB_SEARCH_ENABLED=FALSE` turns the search off; the tools then cite from the same list without searching.

### Jargon Translator
```bash
POST /api/tools/jargon-translator
```
```json
{"medical_term": "tachycardia", "context": "optional context", "session_id": null}
```

### Conversation Coach
```bash
POST /api/tools/conversation-coach
```
```json
{"situation": "Meeting with cardiologist", "session_id": null}
```

---

## Talk (iOS live voice)

Live voice conversations on OpenAI's GPT-Live API. iOS app only: starting a session requires
`TALK_ENABLED=TRUE` on the backend, a recorded AI data sharing consent, a recorded Talk
consent, and an active iOS subscription (verified server-side with RevenueCat).

The phone never receives an OpenAI credential. It creates a WebRTC offer, the backend
exchanges it for OpenAI's answer, and audio then flows directly between the phone and OpenAI.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/talk/status` | `{enabled, has_consent, remaining_seconds_today, max_session_seconds, carplay}`. `carplay: true` means the server applies the driving rules; the CarPlay app won't start a call without it |
| POST | `/talk/consent` | Record the one-time Talk consent |
| POST | `/talk/sessions` | Start a call. Body: `{session_id, sdp, user_timezone?, current_time?, surface?, opening?}` → `201 {talk_id, sdp, max_seconds}`. `surface`: `app` (default) or `carplay` (the CarPlay screen, in a car or on HomeView: shorter turns, nothing that needs a screen). `opening`: `catch_up` or `share_update` (CarPlay's one-tap starts; `visit_prep` and `visit_debrief` are still accepted from older builds); any other value is a 400 |
| POST | `/talk/sessions/{talk_id}/end` | End a call (idempotent). Saving continues in the background |
| POST | `/talk/sessions/{talk_id}/surface` | A call started on the phone moved to CarPlay (a car, or HomeView). Body: `{surface: "carplay"}` (the only value) → `{surface}`. The driving rules apply from the next few seconds; 404 for someone else's call, 409 `TALK_NOT_ACTIVE` once it has ended |
| GET | `/talk/sessions/{talk_id}` | `{talk_id, status, outcome, audio_recording_id, duration_seconds, journal_entries_created}` |

`status` is `active`, `finalizing`, `completed` or `failed`. `outcome` is `audio` (the
recording is in Audio Recordings), `transcript_only` (the audio could not be saved, so the
turns were posted to the chat) or `discarded` (nothing was said).

Start errors carry `detail.code`: `TALK_DISABLED` (404), `TALK_CONSENT_REQUIRED` and
`TALK_SUBSCRIPTION_REQUIRED` (403), `TALK_ALREADY_ACTIVE` (409, one live call per user),
`TALK_DAILY_LIMIT` (429), `TALK_UNAVAILABLE` (503).

A kept call gets one assistant message in the conversation, posted as soon as saving
starts: `message_metadata = {"kind": "talk_summary", "status": "saving", "talk_id",
"duration_seconds"}`. When saving finishes, the same message is updated in place to
`{"kind": "talk_summary", "outcome", "talk_id", "audio_recording_id", "duration_seconds",
"journal_entries"}` (no `status`). If saving fails the message is deleted (unless the
recording was already stored: then it says so); if the audio could not be saved, the turns
are posted to the chat and the summary follows them. A message still `saving` after 15
minutes whose save is no longer running (no heartbeat for 15 minutes) is returned by the
history endpoint with `status: "failed"` and a "could not be saved" `content`; a save still
queued behind other work keeps its `saving` message. `content` is always a plain
sentence, so a client that does not know the kind shows it as an ordinary message.
Deleting the call's recording (`DELETE /audio-recordings/{session_id}/{recording_id}`)
also deletes this message.

`POST /talk/mcp` is not a client endpoint. OpenAI calls it on behalf of the voice
assistant's backend model, authenticated by a per-call token; access tokens are rejected.

---

## Push Notifications (iOS)

Device tokens for APNs push notifications. Only functional when `PUSH_NOTIFICATIONS_ENABLED=True` on the backend.

```bash
POST   /api/notifications/device-token    # Register token
DELETE /api/notifications/device-token    # Unregister on logout
```
```json
{"token": "apns-device-token", "platform": "ios", "app_version": "1.0.0"}
```

Notifications are sent automatically for: new messages in shared sessions, session sharing invitations, and daily digest generation.

---

## Waitlist (when CONTROL_SIGNUPS=TRUE)

Random visitors must join the waitlist and wait for admin approval. However, users invited as collaborators via `/api/sessions/{id}/send-invitation` can register directly using the invitation link.

```bash
GET  /api/waitlist/signup-mode  # Check if waitlist mode active
POST /api/waitlist/join         # Join waitlist: {"email": "...", "captcha_token": "..."}
```

`captcha_token` is optional. iOS clients (with `X-Client-Type: ios` header) skip hCaptcha verification — the existing rate limit provides anti-spam protection. Web clients must provide the token.

---

## Feedback

```bash
POST /api/feedback/submit
```
```json
{
  "name": "John",
  "email": "john@example.com",
  "feedback_type": "bug",
  "message": "...",
  "captcha_token": "hcaptcha_token"
}
```
Types: `bug`, `improvement`, `feature`, `other`. Authentication optional. Rate limited: 3/hour per IP. `captcha_token` is optional — skipped for authenticated users (e.g., iOS); required for unauthenticated web submissions.

---

## Health Check

```bash
GET /api/health             # Simple check for load balancers
GET /api/health/detailed    # Comprehensive (DB, S3, OpenAI, OpenAI Embeddings connectivity) - ADMIN ONLY
```
Simple returns: `{"status": "healthy", "service": "AretaCare API"}`

---

## Admin: Embedding Backfill

Backfills semantic embeddings for existing journal entries. Required after initial deployment to enable semantic retrieval for pre-existing data. Admin-only.

```bash
POST /api/admin/embeddings/backfill
```
Parameters: `batch_size` (1-200, default 50), `session_id` (optional, scope to one session)

Call repeatedly until `remaining` reaches 0.

Response:
```json
{
  "status": "completed",
  "stats": {"total": 50, "embedded": 48, "skipped": 0, "failed": 2, "remaining": 150},
  "message": "Backfill complete. Embedded: 48, Skipped: 0, Failed: 2, Remaining: 150"
}
```

---

## Admin: Email Campaigns

Product-update emails composed in the admin console. Admin-only except where noted.

```bash
GET  /api/admin/email/users                    # All users + engagement metrics (last login, last activity, last emailed,
                                               # content counts, unsubscribed flag, and product-level
                                               # features_used: documents, audio, profile,
                                               # session_customization, collaboration — derived from DB
                                               # state, all-time). Frontend filters/sorts client-side.
POST /api/admin/email/campaigns                # Create + start sending in the background. Returns 202.
GET  /api/admin/email/campaigns                # Campaign history (page, limit)
GET  /api/admin/email/campaigns/{id}           # Status polling. ?include_recipients=true for per-recipient outcomes
POST /api/admin/email/campaigns/{id}/resume    # Resume a campaign stalled by a deploy/restart. Returns 202.
POST /api/admin/email/campaigns/{id}/retry     # Re-send a finished campaign to its retryable failures. Returns 202.
```

Create body: `{"subject": "...", "body_html": "<p>...</p>", "user_ids": ["..."]}`.
The HTML body is sanitized server-side with an allowlist (nh3) before storage and send.
Every selected user must be eligible (active, email verified, not unsubscribed) or the
request 400s with the offending emails. 409 while another campaign is sending.
Rate limited: 20/hour (Admin Email).

Campaign `status`: `pending | sending | stalled | completed | completed_with_errors | failed`
(`stalled` = the sending instance died; resume finishes only pending recipients — sent ones
are never re-emailed). While a send waits out a mail-server rate limit, `paused_until` says
when it tries again.

Recipient outcomes (`include_recipients=true`): `status` is `sent | failed | skipped`, `error`
the reason (`smtp_throttled`, `smtp_auth_failed`, `smtp_rejected`, `recipient_rejected`,
`interrupted`, `unsubscribed`, `user_deleted`, `user_ineligible`, `smtp_not_configured`;
failures recorded before `/retry` existed say `smtp_send_failed` and are never retried),
`error_detail` the mail server's reply, and `retryable` whether `/retry` would send to it again. `/retry` is allowed on a `completed_with_errors` or
`failed` campaign: 409 while it or another campaign is sending (a `stalled` one needs
`/resume`), 400 when nothing can be retried. Step-up gated and rate limited like create.

## In-App Notice

One admin-published notice at a time, shown to every signed-in user (web banner; iOS 2.0.0+
banner that opens the full text). It is the breach-notification channel next to email
(`docs/BREACH_RESPONSE.md`).

```bash
GET  /api/notice                     # Authenticated, any user. {"notice": {id, title, body, link_url,
                                     # link_label, created_at}} or {"notice": null}. No AI-consent or
                                     # subscription gate.
GET  /api/admin/notices              # Admin. Every notice ever published, newest first (max 100)
POST /api/admin/notices              # Admin, step-up. Publish; ends the active one. Returns 201,
                                     # or 409 if another admin published at the same moment.
POST /api/admin/notices/{id}/end     # Admin, step-up. Stop showing it. 409 if already ended.
```

Publish body: `{"title": "...", "body": "...", "link_url": "https://aretacare.com/...", "link_label": "Learn more"}`.
Title ≤ 120 chars, body ≤ 2,000, plain text. `link_url` is optional and must be `https://` on
aretacare.com or a subdomain (a notice reaches every user, so it can't link elsewhere);
`link_label` defaults to "Learn more". Rows are never deleted. Rate limited: 10/hour (Admin Sensitive).

## Email Preferences & Unsubscribe

```bash
POST /api/email/unsubscribe                    # Public. Body: {"token": "..."} from the emailed link
POST /api/email/unsubscribe/one-click?token=   # Public. RFC 8058 one-click target (List-Unsubscribe-Post)
GET  /api/email/preferences                    # Authenticated. {"product_updates": true|false}
PUT  /api/email/preferences                    # Authenticated. Body: {"product_updates": true|false}
```

Unsubscribing affects only admin product-update emails — transactional email (password
resets, security alerts, invitations) is unaffected. Both unsubscribe endpoints are
idempotent; the token has no expiry. The preferences pair backs the Settings toggle
("Receive updates", on by default; web and iOS) and can also opt back in.

---

## Error Handling

Standard HTTP status codes: `200` OK, `201` Created, `400` Bad Request, `401` Unauthorized, `403` Forbidden, `404` Not Found, `413` Request Too Large, `429` Rate Limited, `500` Server Error

Error format: `{"detail": "Error message"}`

`detail` is usually a string, but some responses carry an object with a machine-readable code (`{"detail": {"code": "MFA_REQUIRED", "message": "..."}}`, also `MFA_INVALID`, `AI_DATA_SHARING_CONSENT_REQUIRED`) and validation errors (`422`) carry a list. Clients should branch on the code and never render `detail` without checking its type.

---

## Rate Limits

| Endpoint | Limit |
|----------|-------|
| Login | 6/minute |
| Registration | 3/hour |
| Password Reset | 3/hour |
| MFA Verification | 3/minute |
| File Upload | 10/minute (docs), 10/minute (audio, incl. `/retranscribe`) |
| Presigned URL | 30/minute (document download, thumbnail, audio playback URLs) |
| AI Chat | 30/minute |
| AI Tools | 10/minute (Jargon Translator, Conversation Coach — public) |
| AI Generation | 6/minute and 30/hour (profile update/regenerate, digest generate) |
| Journal Write | 30/minute (create/update) |
| Talk Start | 6/minute and 30/hour (`POST /talk/sessions`), plus per-user limits: one live call, 30 minutes per call, 60 minutes per rolling 24 hours (calls in a care session deleted since still count) |
| Sharing | 10/hour (share, send-invitation), 10/hour (transfer), 30/minute (check-user) |
| Password Re-Entry | 10/minute (name, email, password, account deletion) |
| MFA Disable / Step-up Verify | 5/minute each |
| Token Refresh | 20/minute |
| Feedback | 3/hour |
| Waitlist | 5/hour |
| Admin Destructive | 5/hour (delete user, delete session, S3 cleanup) |
| Admin Sensitive | 10/hour (reset password, reset MFA, transfer) |
| Admin Email | 20/hour (invitations, notifications, campaign create/resume/retry) |
| Unsubscribe | 20/minute (public unsubscribe endpoints) |
| General API | 100/minute |

All limits are per client IP. A `429` response includes how long to wait.

---

## JavaScript Quick Start

```javascript
import axios from 'axios';

const api = axios.create({
  baseURL: '/api',
  withCredentials: true  // Required for refresh token cookies
});

// Keep the access token in memory, not in web storage
let accessToken = null;

// Auto-add auth header
api.interceptors.request.use(config => {
  if (accessToken) config.headers.Authorization = `Bearer ${accessToken}`;
  return config;
});

// Login (handles MFA)
const login = async (email, password) => {
  const res = await api.post('/auth/login', { email, password });
  if (res.data.requires_mfa) {
    return { requiresMfa: true, mfaToken: res.data.mfa_token, methods: res.data.mfa_methods };
  }
  accessToken = res.data.access_token;
  return { user: res.data.user };
};

// Upload document (session_id is a query param, not form field)
const uploadDoc = async (file, sessionId) => {
  const formData = new FormData();
  formData.append('file', file);
  return api.post(`/documents/upload?session_id=${sessionId}`, formData);
};

// Send message
const sendMessage = async (content, sessionId) => {
  return api.post('/conversation/message', { content, session_id: sessionId });
};
```