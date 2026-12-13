"""What reaches Sentry, checked on the payload the SDK would send.

Runs real requests through the real app with the SDK's own client and the options
production uses, except for the transport, which keeps the envelopes here. Every value a
request could carry is synthetic and unique, so finding one anywhere in a payload means it
got out. Errors and performance traces are separate event types with separate hooks in the
SDK; both are covered, and an SDK upgrade that renames a hook fails here.
"""

import json

import httpx
import pytest
import sentry_sdk
from sentry_sdk.transport import Transport

from app.api import documents as documents_api
from app.core import sentry as sentry_config

SECRETS = {
    "search": "zz-search-term",
    "token": "zz-query-token",
    "trusted_device": "zz-trusted-device",
    "mfa_token": "zz-mfa-action-token",
    "ip": "203.0.113.77",
    "referer": "zz-referer",
    "cookie": "zz-cookie",
    "new_header": "zz-header-added-later",
    "signature": "zz-presigned-signature",
    "filename": "zz-uploaded-file-name",
    "email_name": "zz.person",
}


class _Captured(Transport):
    def __init__(self):
        super().__init__()
        self.events = []

    def capture_envelope(self, envelope):
        for item in envelope.items:
            if item.payload.json is not None:
                self.events.append(item.payload.json)

    def of_type(self, kind):
        return [e for e in self.events if e.get("type") == kind]


@pytest.fixture()
def sentry():
    """The production configuration with a kept payload and every request traced."""
    transport = _Captured()
    options = sentry_config.client_options()
    options.update(
        dsn="https://public@sentry.example.invalid/1",
        transport=transport,
        traces_sampler=lambda _context: 1.0,
    )
    scope = sentry_sdk.get_global_scope()
    previous = scope.client
    sentry_sdk.init(**options)
    yield transport
    scope.set_client(previous)


def _request(client, account, path="/api/documents/session/{}"):
    return client.get(
        path.format(account.session_id),
        params={"search": SECRETS["search"], "token": SECRETS["token"]},
        headers={
            **account.auth_headers(client),
            "X-Trusted-Device": SECRETS["trusted_device"],
            "X-MFA-Action-Token": SECRETS["mfa_token"],
            "CF-Connecting-IP": SECRETS["ip"],
            "X-Forwarded-For": SECRETS["ip"],
            "Referer": f"https://www.example.com/reset?token={SECRETS['referer']}",
            "Cookie": f"anything={SECRETS['cookie']}",
            "X-Some-Future-Header": SECRETS["new_header"],
            "User-Agent": "AretaCare-Tests/1.0",
            "X-App-Version": "2.1.1",
        },
    )


def _assert_clean(event):
    payload = json.dumps(event, default=str)
    leaked = sorted(name for name, value in SECRETS.items() if value in payload)
    assert leaked == []
    assert "Bearer " not in payload


def test_a_performance_trace_carries_no_request_content(client, alice, sentry):
    assert _request(client, alice).status_code == 200

    traces = [t for t in sentry.of_type("transaction") if "/documents/session/" in t["transaction"]]
    assert len(traces) == 1
    _assert_clean(traces[0])

    # What is worth having is still there.
    request = traces[0]["request"]
    assert request["method"] == "GET"
    assert request["url"].endswith(f"/api/documents/session/{alice.session_id}")
    assert request["headers"]["user-agent"] == "AretaCare-Tests/1.0"
    assert request["headers"]["x-app-version"] == "2.1.1"
    assert traces[0]["spans"], "the SQL spans should still be recorded"


def test_outbound_requests_in_a_trace_lose_queries_and_s3_paths(client, alice, sentry, monkeypatch):
    real_check = documents_api.check_session_access

    def check_and_call_out(*args, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200))) as outbound:
            outbound.get(
                f"https://bucket.s3.us-east-2.amazonaws.com/prod/audio/x_{SECRETS['filename']}.mp3"
                f"?X-Amz-Signature={SECRETS['signature']}"
            )
            outbound.get(f"https://api.example.com/v1/things?key={SECRETS['token']}#{SECRETS['referer']}")
        return real_check(*args, **kwargs)

    monkeypatch.setattr(documents_api, "check_session_access", check_and_call_out)
    assert _request(client, alice).status_code == 200

    trace = next(t for t in sentry.of_type("transaction") if "/documents/session/" in t["transaction"])
    _assert_clean(trace)
    outbound = [s["description"] for s in trace["spans"] if s.get("op") == "http.client"]
    assert any("bucket.s3.us-east-2.amazonaws.com" in d for d in outbound)
    assert any("https://api.example.com/v1/things" in d for d in outbound)


def test_an_error_carries_no_request_content(client, alice, sentry, monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError(
            f"could not fetch https://bucket.s3.amazonaws.com/a/{SECRETS['filename']}.mp3"
            f"?X-Amz-Signature={SECRETS['signature']} for {SECRETS['email_name']}@example.com"
        )

    monkeypatch.setattr(documents_api, "check_session_access", fail)
    with pytest.raises(RuntimeError):
        _request(client, alice)

    errors = [e for e in sentry.events if e.get("exception")]
    assert len(errors) == 1
    _assert_clean(errors[0])
    exception = errors[0]["exception"]["values"][-1]
    assert exception["type"] == "RuntimeError"
    assert exception["value"].startswith("could not fetch https://bucket.s3.amazonaws.com/")
    assert exception["stacktrace"]["frames"]
