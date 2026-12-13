"""
Sentry initialization with strict PII/PHI scrubbing.

AretaCare handles sensitive health information. Nothing that could contain
user content (request bodies, headers, cookies, query strings, emails) may
be sent to Sentry. Error events and performance traces carry only: exception
type/stack trace, route path, HTTP method, status, SQL statements without
their values, and timings.

Disabled entirely when SENTRY_DSN is empty (the local-dev default).
"""

import logging
import os

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.openai import OpenAIIntegration
from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber

from app.core.config import settings
from app.core.log_redaction import scrub_text

logger = logging.getLogger(__name__)

# The only request headers an event keeps. An allowlist, so a header added later
# (a credential, or an edge header with the caller's address) stays out by default.
ALLOWED_HEADERS = frozenset({
    "user-agent",
    "content-type",
    "content-length",
    "x-client-type",
    "x-app-version",
})

# Request fields that never leave: bodies, cookies, query strings (one-time tokens,
# search terms) and the WSGI-style environment (remote address).
DROPPED_REQUEST_FIELDS = ("data", "cookies", "query_string", "env")

# Where the SDK copies the part of a URL it cut off, on spans and breadcrumbs.
URL_LEFTOVER_KEYS = frozenset({"http.query", "http.fragment", "url.query", "url.fragment"})

# Field names scrubbed anywhere they appear in event payloads. Extends
# Sentry's defaults with AretaCare-specific content fields (journal text,
# chat messages, transcripts) and identity fields.
SCRUB_DENYLIST = DEFAULT_DENYLIST + [
    "email",
    "name",
    "content",
    "message",
    "text",
    "transcript",
    "journal",
    "body",
    "token",
    "refresh_token",
    "access_token",
]


def _scrub_values(value):
    """Every string in an event through `scrub_text`, and no copied URL queries."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        return {k: _scrub_values(v) for k, v in value.items() if k not in URL_LEFTOVER_KEYS}
    if isinstance(value, (list, tuple)):
        return [_scrub_values(v) for v in value]
    return value


def _scrub_event(event, hint):
    """Used for errors and for performance traces alike.

    The SDK attaches the same request data to both but calls `before_send` for errors
    only; traces go through `before_send_transaction`. Register this for both.
    """
    request = event.get("request")
    if request:
        for field in DROPPED_REQUEST_FIELDS:
            request.pop(field, None)
        request["headers"] = {
            k: v for k, v in (request.get("headers") or {}).items() if k.lower() in ALLOWED_HEADERS
        }
    # send_default_pii=False already prevents user context; belt-and-braces
    # in case a scope ever sets it explicitly.
    event.pop("user", None)
    # Exception messages, breadcrumbs, and the URLs on outbound-request spans.
    return _scrub_values(event)


def _before_breadcrumb(crumb, hint):
    # httpx/boto3 breadcrumbs can carry presigned-S3/OpenAI URLs with tokens
    # in the query string — keep only scheme://host/path (host only for S3).
    return _scrub_values(crumb)


def _traces_sampler(sampling_context):
    # Render pings /api/health constantly — those transactions would
    # dominate a 10% sample.
    asgi_scope = sampling_context.get("asgi_scope") or {}
    if asgi_scope.get("path") == "/api/health":
        return 0.0
    return settings.SENTRY_TRACES_SAMPLE_RATE


def client_options() -> dict:
    """Everything passed to `sentry_sdk.init`, shared with the scrubbing tests."""
    return dict(
        dsn=settings.SENTRY_DSN,
        environment=settings.SENTRY_ENVIRONMENT,
        release=os.getenv("RENDER_GIT_COMMIT") or None,
        send_default_pii=False,
        max_request_body_size="never",
        # Stack-frame locals hold the raw ASGI scope (Authorization header,
        # refresh-token cookie, X-MFA-Action-Token, query-string tokens) and
        # parsed request bodies — none of which before_send or the key-based
        # EventScrubber can reach. Never attach them.
        include_local_variables=False,
        traces_sampler=_traces_sampler,
        before_send=_scrub_event,
        before_send_transaction=_scrub_event,
        before_breadcrumb=_before_breadcrumb,
        event_scrubber=EventScrubber(denylist=SCRUB_DENYLIST, recursive=True),
        integrations=[
            # ERROR-level log lines become breadcrumbs, not events — formatted
            # log strings may embed user data. Events come only from unhandled
            # exceptions and explicit capture_exception calls.
            LoggingIntegration(level=logging.INFO, event_level=None),
        ],
        # Auto-enabled because `openai` is installed. It wraps every SDK call
        # and reports each OpenAI exception as unhandled before our code can
        # catch it — retries, truncation fallbacks and non-fatal embedding
        # failures all paged. Genuinely unhandled errors still reach the
        # global exception handler's explicit capture.
        disabled_integrations=[OpenAIIntegration()],
    )


def init_sentry() -> None:
    if not settings.SENTRY_DSN:
        logger.info("Sentry disabled (no SENTRY_DSN)")
        return

    sentry_sdk.init(**client_options())
    logger.info(f"✓ Sentry initialized (environment: {settings.SENTRY_ENVIRONMENT})")
