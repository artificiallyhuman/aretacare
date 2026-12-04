from pydantic_settings import BaseSettings
from typing import List

# Values libpq accepts for sslmode; empty = libpq's own default.
_LIBPQ_SSLMODES = ("", "disable", "allow", "prefer", "require", "verify-ca", "verify-full")


class Settings(BaseSettings):
    # Database
    DATABASE_URL: str
    # Connection pool, per instance. (DB_POOL_SIZE + DB_MAX_OVERFLOW) x the maximum
    # number of instances must stay under the Postgres plan's connection limit — see
    # core/database.py.
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 8
    DB_POOL_TIMEOUT: int = 10  # Seconds to wait for a free connection before failing the request
    # libpq sslmode for every database connection. Empty leaves libpq's default, `prefer`:
    # TLS when the server offers it, plaintext without a word when it doesn't. Set
    # `require` in production once `pg_stat_ssl` shows the connection already uses TLS
    # (on a server without TLS, `require` refuses to connect). The local docker database
    # has no TLS, so leave it empty there.
    DB_SSLMODE: str = ""

    # Refresh tokens are looked up by SHA-256 hash. False (the default since Dec 2026, when
    # every instance had run the hashed release for three weeks): new rows store only the
    # hash and startup replaces any raw value still in the table, so read access to the
    # table yields no usable sessions. True also keeps the raw value in the legacy `token`
    # column; it existed only for the rolling deploy of the hashed release (Nov 2026),
    # when instances on the release before could still be serving.
    REFRESH_TOKEN_STORE_RAW: bool = False
    # A token that was just rotated is accepted again for this long. Covers a client
    # that never received the rotation response (lost connection) and two browser tabs
    # refreshing at the same moment; without it both cases end in a forced logout.
    REFRESH_TOKEN_ROTATION_GRACE_SECONDS: int = 30
    # Presenting a rotated token after the grace window is always logged as a
    # `refresh_token_reuse` security event. When True (the default since Dec 4, 2026) it
    # also revokes every session of that user, the standard response to a token that may
    # have been stolen. It was off from Nov 11 until the clients that could hold a
    # legitimately stale token had aged out (refresh tokens live 7 days); production then
    # logged no such event. Set False to only log it.
    REFRESH_REUSE_REVOKES_ALL: bool = True

    # When True (the default since Dec 2026), an admin account must have MFA enabled to
    # use any admin route. Destructive admin routes require a fresh MFA step-up whenever
    # the admin has MFA, regardless of this flag. Set FALSE only for local development.
    ADMIN_REQUIRE_MFA: bool = True

    # Adding an MFA factor and turning MFA off need a fresh MFA step-up when MFA is on.
    # iOS builds before 2.0.0 cannot answer that demand, so while this is TRUE they are let
    # through without it (the X-App-Version header is self-declared, so this is a gap, not a
    # control). Set FALSE once Sentry's release breakdown shows no iOS builds below 2.0.0.
    STEP_UP_EXEMPT_LEGACY_IOS: bool = True

    # OpenAI
    OPENAI_API_KEY: str
    OPENAI_TIMEOUT_SECONDS: int = 60  # Timeout for API requests
    OPENAI_SYNTHESIS_TIMEOUT_SECONDS: int = 120  # Timeout for large-context calls (journal synthesis, profile, digest)
    OPENAI_MAX_RETRIES: int = 3  # Max retry attempts for transient failures
    OPENAI_RETRY_DELAY: int = 1  # Initial retry delay in seconds (doubles each attempt)
    OPENAI_MAX_RETRY_DELAY: int = 16  # Maximum retry delay in seconds
    OPENAI_TRANSCRIPTION_TIMEOUT_SECONDS: int = 300  # Per transcription chunk: upload ~19MB + transcribe 20 min of audio
    # Chat may look up the care session's records (read-only, services/chat_tools.py).
    # Kill switch: set FALSE in the Render dashboard. Not in render.yaml, whose values
    # are re-applied on every Blueprint sync.
    CHAT_TOOLS_ENABLED: bool = True
    # Chat, Talk, the Jargon Translator and the Conversation Coach may search a fixed list of
    # trusted health sites (ai_config.TRUSTED_HEALTH_DOMAINS), OpenAI's cached index only.
    # Kill switch for all four: set FALSE in the Render dashboard (not in render.yaml).
    WEB_SEARCH_ENABLED: bool = True

    # Audio transcription runs as a background job after the upload response
    # (services/audio_transcription_service.py)
    AUDIO_TRANSCRIBE_LEGACY_INLINE_SECONDS: int = 80  # Sync-contract clients (iOS <= 1.0.9): answer before Cloudflare's 100s origin timeout
    AUDIO_TRANSCRIPTION_CONCURRENCY: int = 2  # Background jobs per instance in the ffmpeg/OpenAI stage
    AUDIO_TRANSCRIPTION_STALE_SECONDS: int = 20 * 60  # No heartbeat for this long => reported as 'failed' (retryable)

    # AWS S3
    AWS_ACCESS_KEY_ID: str
    AWS_SECRET_ACCESS_KEY: str
    AWS_REGION: str = "us-east-1"
    S3_BUCKET_NAME: str
    S3_KEY_PREFIX: str = ""  # Environment prefix (e.g., "dev/" or "prod/") to separate files in shared bucket

    # Application
    SECRET_KEY: str
    # Keys for authenticator-app (TOTP) secrets, comma-separated, newest first; each is a
    # Fernet key (`Fernet.generate_key()`). New secrets are encrypted with the first.
    # Secrets are also still read with the key derived from SECRET_KEY (all there was
    # before Dec 2026), and startup re-encrypts those under the first key, after which
    # SECRET_KEY can be rotated without breaking authenticator apps. Once set, never
    # remove a key that secrets may still be under: they could no longer be read. To
    # rotate, put the new key first, deploy (startup re-encrypts), then drop the old one.
    MFA_ENCRYPTION_KEYS: str = ""
    DEBUG: bool = False
    CORS_ORIGINS: str = "http://localhost:3000"

    # Shared storage for rate limiting. Empty falls back to per-process memory, which is
    # correct for local dev but wrong for any multi-instance deployment: counters would be
    # per-instance, so the effective limit becomes (instances x configured limit) and every
    # deploy resets them. Set this whenever more than one instance can serve traffic.
    REDIS_URL: str = ""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._validate_secret_key()
        self._validate_db_sslmode()
        self._validate_mfa_encryption_keys()

    def _validate_db_sslmode(self):
        # Checked here, before main.py's migrations open the first connection.
        if self.DB_SSLMODE.strip() not in _LIBPQ_SSLMODES:
            raise ValueError(
                f"DB_SSLMODE must be empty or one of {', '.join(_LIBPQ_SSLMODES[1:])}."
            )

    def _validate_mfa_encryption_keys(self):
        # A malformed key must stop startup rather than leave authenticator secrets
        # unreadable. The message never includes the value.
        from cryptography.fernet import Fernet
        for position, key in enumerate(self.mfa_encryption_keys, start=1):
            try:
                Fernet(key)
            except (ValueError, TypeError):
                raise ValueError(
                    f"MFA_ENCRYPTION_KEYS entry {position} is not a valid Fernet key "
                    "(32 url-safe base64-encoded bytes, from Fernet.generate_key())."
                ) from None

    @property
    def mfa_encryption_keys(self) -> List[str]:
        return [k.strip() for k in self.MFA_ENCRYPTION_KEYS.split(",") if k.strip()]

    def _validate_secret_key(self):
        """Validate SECRET_KEY is secure for production use."""
        insecure_defaults = [
            "secret", "changeme", "your-secret-key", "your_secret_key",
            "development", "dev", "test", "password", "123456"
        ]
        key_lower = self.SECRET_KEY.lower()

        # Check for known insecure defaults
        if key_lower in insecure_defaults:
            raise ValueError(
                "SECRET_KEY is set to an insecure default value. "
                "Please set a secure random key (at least 32 characters) in production."
            )

        # Check minimum length (32 chars = 256 bits for HS256)
        if len(self.SECRET_KEY) < 32:
            raise ValueError(
                f"SECRET_KEY is too short ({len(self.SECRET_KEY)} chars). "
                "Please use at least 32 characters for secure JWT signing."
            )

    # Admin
    ADMIN_EMAILS: str = ""  # Comma-separated list of admin email addresses
    CONTROL_SIGNUPS: bool = True  # When True, registration requires admin invitation (waitlist mode)
    AUDIT_LOG_RETENTION_DAYS: int = 90  # Auto-delete audit logs older than this
    ERROR_LOG_RETENTION_DAYS: int = 30  # Auto-delete error logs older than this
    API_LOG_RETENTION_DAYS: int = 30  # Auto-delete API logs older than this
    SECURITY_LOG_RETENTION_DAYS: int = 90  # Auto-delete security logs older than this
    ADMIN_REPORT_RETENTION_DAYS: int = 30  # Auto-delete admin reports older than this

    @property
    def admin_emails_list(self) -> List[str]:
        if not self.ADMIN_EMAILS:
            return []
        return [email.strip().lower() for email in self.ADMIN_EMAILS.split(",") if email.strip()]

    # Email (for password reset and notifications)
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USER: str = "notification@aretacare.com"
    SMTP_PASSWORD: str = ""  # Gmail App Password
    SMTP_FROM_EMAIL: str = "notification@aretacare.com"
    SMTP_FROM_NAME: str = "AretaCare"
    FRONTEND_URL: str = "http://localhost:3001"
    FEEDBACK_EMAIL: str = "feedback@aretacare.com"  # Email address to receive feedback submissions

    # Admin email campaigns (product-update emails with per-user unsubscribe links)
    # Public base URL of the API (e.g. https://api.aretacare.com). Enables the RFC 8058
    # List-Unsubscribe-Post one-click header, which must point at the API — the static
    # frontend cannot process a mail provider's POST. Empty = plain RFC 2369 header only.
    API_PUBLIC_URL: str = ""
    # Postal address for campaign email footers. CAN-SPAM expects commercial email
    # to carry a valid postal address — a USPS PO box or registered commercial
    # mailbox (CMRA/virtual mailbox) counts; it does not have to be a street
    # address. Empty = the footer's address line is omitted entirely.
    COMPANY_POSTAL_ADDRESS: str = ""
    EMAIL_CAMPAIGN_RETENTION_DAYS: int = 365  # Auto-delete campaign send records older than this

    # Security Alerts
    SECURITY_ALERT_EMAIL: str = "security@aretacare.com"  # Email address to receive security alerts
    SECURITY_ALERT_EVENTS: str = "account_lockout,blocked_file_upload,email_changed,unauthorized_access"  # Comma-separated event types

    @property
    def security_alert_events_list(self) -> List[str]:
        """Parse security alert events from comma-separated string."""
        if not self.SECURITY_ALERT_EVENTS:
            return []
        return [event.strip().lower() for event in self.SECURITY_ALERT_EVENTS.split(",") if event.strip()]

    # Push Notifications (APNs)
    PUSH_NOTIFICATIONS_ENABLED: bool = False  # Feature flag — disabled by default
    APNS_KEY_PATH: str = ""         # Path to .p8 key file from Apple Developer
    APNS_KEY_CONTENT: str = ""      # Raw .p8 key content (alternative to KEY_PATH for container deploys)
    APNS_KEY_ID: str = ""           # 10-character Key ID from Apple Developer
    APNS_TEAM_ID: str = ""          # Apple Developer Team ID
    APNS_TOPIC: str = "com.aretacare.ios"  # iOS bundle ID
    APNS_USE_SANDBOX: bool = True   # True for development, False for production

    # Talk mode (iOS live voice, services/talk_session_service.py). Every session costs
    # per-minute voice time plus backend model usage, so it is off by default and gated
    # on the iOS subscription entitlement.
    TALK_ENABLED: bool = False
    TALK_MAX_SESSION_SECONDS: int = 30 * 60      # Hard cap on one call
    TALK_DAILY_SECONDS_PER_USER: int = 60 * 60   # Rolling 24h allowance per user
    TALK_SILENCE_TIMEOUT_SECONDS: int = 180      # No user speech for this long ends the call
    TALK_STALE_SECONDS: int = 120                # 'active' row with no heartbeat this long = its instance died
    TALK_MAX_TOOL_CALLS: int = 300               # Per call; bounds a runaway backend model
    # RevenueCat secret API key (sk_...), used to verify the subscription server-side.
    # Empty is only tolerated with DEBUG=True (simulator / local development).
    REVENUECAT_SECRET_API_KEY: str = ""
    REVENUECAT_ENTITLEMENT_ID: str = "AretaCare LLC Pro"

    # hCaptcha (for spam prevention)
    HCAPTCHA_SECRET_KEY: str = ""  # hCaptcha secret key

    # Sentry error monitoring (empty DSN disables Sentry entirely)
    SENTRY_DSN: str = ""
    SENTRY_ENVIRONMENT: str = "production"
    SENTRY_TRACES_SAMPLE_RATE: float = 0.1

    @property
    def cors_origins_list(self) -> List[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",")]

    class Config:
        env_file = ".env"
        case_sensitive = True
        extra = "ignore"


settings = Settings()
