"""Login, protected routes, admin gating, refresh-token handling, sign-up consents and
email verification."""

import secrets
import uuid
from datetime import datetime, timedelta

import pytest

from app.core.auth import get_password_hash
from app.models import ConsentRecord, ConsentType, CONSENT_VERSIONS
from app.models.session import Session as CareSession
from app.models.user import User
from tests.conftest import TEST_PASSWORD, cookie_header, refresh_cookie_from

REFRESH = "/api/auth/refresh"
NATIVE = {"X-Client-Type": "ios"}


def test_login_succeeds_with_correct_password(client, alice):
    body = alice.login(client).json()
    assert body["access_token"]
    assert body["user"]["email"] == alice.email


def test_login_fails_with_wrong_password(client, alice):
    response = client.post(
        "/api/auth/login", json={"email": alice.email, "password": "not-the-password"}
    )
    assert response.status_code == 401
    assert "access_token" not in response.json()


def test_protected_route_requires_authentication(client):
    # Starlette's bearer scheme has answered a missing header with 403 in older
    # releases and 401 in newer ones; either way the request is refused.
    assert client.get("/api/sessions/").status_code in (401, 403)
    assert client.get(
        "/api/sessions/", headers={"Authorization": "Bearer not-a-real-token"}
    ).status_code == 401


def test_admin_routes_refuse_non_admin(client, alice):
    headers = alice.auth_headers(client)
    assert client.get("/api/admin/metrics", headers=headers).status_code == 403
    assert client.get("/api/admin/users/search?q=test", headers=headers).status_code == 403
    assert client.get("/api/health/detailed", headers=headers).status_code == 403


def test_admin_access_requires_mfa_by_default(client, db, make_account, monkeypatch):
    """ADMIN_REQUIRE_MFA is on unless a deployment turns it off: an admin without MFA is
    refused every admin route, and the same admin is let in once MFA is on."""
    from app.core.auth import create_user_access_token
    from app.core.config import Settings, settings

    assert Settings.model_fields["ADMIN_REQUIRE_MFA"].default is True

    account = make_account("admin")
    monkeypatch.setattr(settings, "ADMIN_EMAILS", account.email)
    monkeypatch.setattr(settings, "ADMIN_REQUIRE_MFA", True)
    user = db.get(User, account.user_id)

    # A token minted directly: signing in with MFA on would stop at the second factor,
    # and the route check is what's under test.
    headers = {"Authorization": f"Bearer {create_user_access_token(user)}"}
    refused = client.get("/api/admin/notices", headers=headers)
    assert refused.status_code == 403
    assert "multi-factor" in refused.json()["detail"]

    user.mfa_enabled = True
    db.commit()
    assert client.get("/api/admin/notices", headers=headers).status_code == 200


# --- Refresh tokens -----------------------------------------------------------------
#
# Browsers hold the refresh token in an HttpOnly cookie and must never be handed it in
# a response body. Native clients hold it themselves and present it in the request body.
# A native client can also be carrying a cookie (its HTTP stack keeps a cookie jar), and
# that cookie must never take precedence over the token it actually presented.


def test_browser_login_sets_cookie_and_keeps_token_out_of_body(client, alice):
    response = alice.login(client)
    assert refresh_cookie_from(response)
    assert not response.json().get("refresh_token")


def test_native_refresh_rotates_and_returns_token_in_body(client, alice):
    first = alice.login(client, native=True).json()["refresh_token"]
    assert first

    rotated = client.post(REFRESH, json={"refresh_token": first}, headers=NATIVE)
    assert rotated.status_code == 200
    second = rotated.json()["refresh_token"]
    assert second and second != first

    # The token that was just rotated away is spent.
    replay = client.post(REFRESH, json={"refresh_token": first}, headers=NATIVE)
    assert replay.status_code == 401


def test_native_refresh_returns_body_token_even_when_a_cookie_is_present(client, alice):
    body_token = alice.login(client, native=True).json()["refresh_token"]
    stray_cookie = refresh_cookie_from(alice.login(client))

    response = client.post(
        REFRESH,
        json={"refresh_token": body_token},
        headers={**NATIVE, **cookie_header(stray_cookie)},
    )
    assert response.status_code == 200
    assert response.json()["refresh_token"]
    # No new cookie for a native client: it would shadow the stored token next time.
    assert not any(
        header.startswith("refresh_token=") and "Max-Age=0" not in header
        and 'refresh_token=""' not in header
        for header in response.headers.get_list("set-cookie")
    )


def test_cookie_only_caller_never_gets_token_in_body(client, alice):
    cookie = refresh_cookie_from(alice.login(client))

    # Claiming to be a native client is not enough to be treated as one.
    response = client.post(REFRESH, headers={**NATIVE, **cookie_header(cookie)})
    assert response.status_code == 200
    assert response.json()["access_token"]
    assert not response.json().get("refresh_token")
    assert refresh_cookie_from(response)


def test_made_up_body_token_is_rejected(client, alice):
    cookie = refresh_cookie_from(alice.login(client))

    without_cookie = client.post(
        REFRESH, json={"refresh_token": "not-a-token-this-server-issued"}, headers=NATIVE
    )
    assert without_cookie.status_code == 401

    # A valid browser cookie does not rescue a body token the server never issued.
    with_cookie = client.post(
        REFRESH,
        json={"refresh_token": "not-a-token-this-server-issued"},
        headers={**NATIVE, **cookie_header(cookie)},
    )
    assert with_cookie.status_code == 401


def test_body_token_wins_over_another_users_cookie(client, alice, bob):
    alice_cookie = refresh_cookie_from(alice.login(client))
    bob_token = bob.login(client, native=True).json()["refresh_token"]

    response = client.post(
        REFRESH,
        json={"refresh_token": bob_token},
        headers={**NATIVE, **cookie_header(alice_cookie)},
    )
    assert response.status_code == 200
    assert response.json()["user"]["email"] == bob.email


def test_spent_token_cannot_be_revived_by_another_users_cookie(client, alice, bob):
    alice_token = alice.login(client, native=True).json()["refresh_token"]
    # Spend alice's token.
    assert client.post(REFRESH, json={"refresh_token": alice_token}, headers=NATIVE).status_code == 200
    bob_cookie = refresh_cookie_from(bob.login(client))

    response = client.post(
        REFRESH,
        json={"refresh_token": alice_token},
        headers={**NATIVE, **cookie_header(bob_cookie)},
    )
    assert response.status_code == 401


def test_logout_revokes_the_presented_token(client, alice):
    token = alice.login(client, native=True).json()["refresh_token"]
    assert client.post("/api/auth/logout", json={"refresh_token": token}).status_code == 200
    assert client.post(REFRESH, json={"refresh_token": token}, headers=NATIVE).status_code == 401


def test_refresh_tokens_are_stored_only_as_hashes(client, db, alice):
    # The default since Dec 2026: the legacy column holds the hash, never the raw token,
    # so read access to the table yields no usable session. Refresh and logout still work.
    from app.core.auth import find_refresh_token, hash_refresh_token
    from app.models.refresh_token import RefreshToken

    first = alice.login(client, native=True).json()["refresh_token"]
    row = find_refresh_token(db, first)
    assert row.token == row.token_hash == hash_refresh_token(first)
    assert db.query(RefreshToken).filter(RefreshToken.token == first).count() == 0

    second = client.post(REFRESH, json={"refresh_token": first}, headers=NATIVE).json()["refresh_token"]
    db.expire_all()
    assert find_refresh_token(db, second).token == hash_refresh_token(second)

    assert client.post("/api/auth/logout", json={"refresh_token": second}).status_code == 200
    assert client.post(REFRESH, json={"refresh_token": second}, headers=NATIVE).status_code == 401


# --- registration consent records ----------------------------------------------

def _register(client, email, headers=None):
    return client.post(
        "/api/auth/register",
        json={
            "name": "Test Signup",
            "email": email,
            "password": TEST_PASSWORD,
            "acknowledge_not_medical_advice": True,
            "acknowledge_hipaa": True,
            "acknowledge_ai_processing": True,
            "agree_to_terms": True,
            "acknowledge_age_and_use": True,
        },
        headers=headers or {},
    )


@pytest.fixture()
def open_signups(monkeypatch, db):
    """Signups without an invitation, no verification email; removes the users it made."""
    from app.api import auth as auth_api

    monkeypatch.setattr(auth_api.settings, "CONTROL_SIGNUPS", False)
    monkeypatch.setattr(auth_api.email_service, "send_registration_verification", lambda **_: None)
    emails = []
    yield emails
    db.rollback()
    if emails:
        db.query(User).filter(User.email.in_(emails)).delete(synchronize_session=False)
        db.commit()


def test_registration_records_every_consent_with_its_current_text_and_ip(client, db, open_signups):
    email = f"test-signup-{uuid.uuid4().hex[:12]}@example.com"
    open_signups.append(email)

    response = _register(client, email, headers={"X-Forwarded-For": "203.0.113.7"})
    assert response.status_code == 201, response.text

    user = db.query(User).filter(User.email == email).one()
    records = {r.consent_type: r for r in db.query(ConsentRecord).filter(ConsentRecord.user_id == user.id)}
    assert set(records) == {
        ConsentType.MEDICAL_ADVICE, ConsentType.HIPAA, ConsentType.DATA_PROCESSING,
        ConsentType.TERMS_PRIVACY, ConsentType.AGE_USE,
    }
    for consent_type, record in records.items():
        assert record.consent_version == CONSENT_VERSIONS[consent_type]["version"]
        assert record.consent_text == CONSENT_VERSIONS[consent_type]["text"]
        assert record.ip_address == "203.0.113.7"
    assert "health information" in records[ConsentType.DATA_PROCESSING].consent_text


@pytest.mark.parametrize("app_version, expected_version", [
    (None, "1.1"),        # iOS builds before 1.0.9 send no version
    ("1.0.9", "1.1"),
    ("1.12.3", "1.1"),
    ("2.0.0", None),      # None: the current text
    ("2.1", None),
])
def test_ios_registration_records_the_text_that_build_showed(client, db, open_signups, app_version, expected_version):
    from app.models.consent_record import LEGACY_IOS_REGISTRATION_CONSENTS

    email = f"test-signup-{uuid.uuid4().hex[:12]}@example.com"
    open_signups.append(email)
    headers = {"X-Client-Type": "ios"}
    if app_version:
        headers["X-App-Version"] = app_version

    response = _register(client, email, headers=headers)
    assert response.status_code == 201, response.text

    user = db.query(User).filter(User.email == email).one()
    records = {r.consent_type: r for r in db.query(ConsentRecord).filter(ConsentRecord.user_id == user.id)}
    expected = (
        LEGACY_IOS_REGISTRATION_CONSENTS[ConsentType.DATA_PROCESSING]
        if expected_version else CONSENT_VERSIONS[ConsentType.DATA_PROCESSING]
    )
    assert records[ConsentType.DATA_PROCESSING].consent_version == expected["version"]
    assert records[ConsentType.DATA_PROCESSING].consent_text == expected["text"]
    if expected_version:
        assert expected["version"] == expected_version
    # Checkboxes whose wording didn't change are recorded as current on every build.
    assert records[ConsentType.AGE_USE].consent_text == CONSENT_VERSIONS[ConsentType.AGE_USE]["text"]


def test_a_failed_consent_write_leaves_no_user_behind(client, db, open_signups, monkeypatch):
    from app.api import auth as auth_api

    def broken_consent_record(**_):
        raise RuntimeError("consent write failed")

    monkeypatch.setattr(auth_api, "ConsentRecord", broken_consent_record)
    email = f"test-signup-{uuid.uuid4().hex[:12]}@example.com"
    open_signups.append(email)

    with pytest.raises(RuntimeError):
        _register(client, email)

    db.expire_all()
    assert db.query(User).filter(User.email == email).first() is None


# --- email addresses ignore case ------------------------------------------------
#
# iOS lowercases the address before sending it; the web sends it as typed. Accounts
# created before addresses were normalized can hold mixed case, so every lookup has to
# match regardless of case or a web sign-up can't sign in on iOS.

def _mixed_case(email):
    local, _, domain = email.partition("@")
    return f"{local[:1].upper()}{local[1:]}@{domain.upper()}"


def test_login_ignores_case_for_an_account_stored_in_mixed_case(client, db, alice):
    stored = _mixed_case(alice.email)
    db.query(User).filter(User.id == alice.user_id).update({"email": stored})
    db.commit()

    for typed in (alice.email, stored, alice.email.upper()):
        response = client.post(
            "/api/auth/login", json={"email": typed, "password": alice.password}, headers=NATIVE
        )
        assert response.status_code == 200, (typed, response.text)
        assert response.json()["user"]["email"] == stored


def test_registration_stores_the_address_lowercased_and_matches_case_variants(client, db, open_signups):
    email = f"test-signup-{uuid.uuid4().hex[:12]}@example.com"
    open_signups.append(email)

    first = _register(client, _mixed_case(email))
    assert first.status_code == 201, first.text
    assert db.query(User).filter(User.email == email).count() == 1

    # A second sign-up in another case gets the same answer (no account enumeration)
    # and creates nothing.
    second = _register(client, email.upper())
    assert second.status_code == 201, second.text
    assert second.json() == first.json()
    from sqlalchemy import func
    assert db.query(User).filter(func.lower(User.email) == email).count() == 1


def test_failed_logins_in_any_case_count_toward_one_lockout(client, db, alice):
    from app.models.security_log import SecurityLog

    client.post("/api/auth/login", json={"email": alice.email.upper(), "password": "wrong-password-1"})
    client.post("/api/auth/login", json={"email": _mixed_case(alice.email), "password": "wrong-password-2"})

    failures = db.query(SecurityLog).filter(
        SecurityLog.event_type == "failed_login", SecurityLog.email == alice.email
    ).count()
    assert failures == 2


def test_sharing_finds_a_collaborator_whatever_case_is_typed(client, alice, bob):
    response = client.post(
        f"/api/sessions/{alice.session_id}/check-user",
        json={"email": bob.email.upper()},
        headers=alice.auth_headers(client),
    )
    assert response.status_code == 200, response.text
    assert response.json()["exists"] is True


def test_accounts_differing_only_by_case_resolve_to_the_lowercase_one(db):
    from app.core.auth import get_password_hash
    from app.core.email_address import find_user_by_email

    email = f"test-dup-{uuid.uuid4().hex[:12]}@example.com"
    accounts = []
    for stored in (_mixed_case(email), email.upper(), email):  # oldest first
        user = User(name="Test Duplicate", email=stored, password_hash=get_password_hash(TEST_PASSWORD))
        db.add(user)
        db.commit()
        accounts.append(user)
    oldest, _, lowercase = accounts
    try:
        assert find_user_by_email(db, email.upper()).id == lowercase.id
        db.delete(lowercase)
        db.commit()
        # Without a lowercase account, the oldest wins.
        assert find_user_by_email(db, email).id == oldest.id
        assert find_user_by_email(db, f"test-nobody-{uuid.uuid4().hex[:8]}@example.com") is None
    finally:
        db.rollback()
        from sqlalchemy import func
        db.query(User).filter(func.lower(User.email) == email).delete(synchronize_session=False)
        db.commit()


def test_signing_out_everywhere_ends_the_rotation_grace(client, alice, monkeypatch):
    """A token rotated moments before a sign-out-everywhere (or a password change) was
    still inside its grace window, so it could be exchanged for a new session afterwards."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "REFRESH_TOKEN_ROTATION_GRACE_SECONDS", 30)
    login = alice.login(client, native=True).json()
    old_token = login["refresh_token"]
    rotated = client.post(REFRESH, json={"refresh_token": old_token}, headers=NATIVE)
    assert rotated.status_code == 200
    # Inside the grace window the rotated-away token still works (a lost response)...
    assert client.post(REFRESH, json={"refresh_token": old_token}, headers=NATIVE).status_code == 200

    headers = {"Authorization": f"Bearer {rotated.json()['access_token']}"}
    assert client.post("/api/auth/logout-everywhere", headers=headers).status_code == 200

    # ...but not once every session has been revoked.
    assert client.post(REFRESH, json={"refresh_token": old_token}, headers=NATIVE).status_code == 401


def _reuse_a_rotated_token(client, db, account, monkeypatch, revokes_all):
    """Two signed-in devices; device A rotates its token, then presents the old one again
    a minute later (past the default 30 s grace). Returns both devices' current tokens."""
    from app.core.auth import find_refresh_token
    from app.core.config import settings

    monkeypatch.setattr(settings, "REFRESH_TOKEN_ROTATION_GRACE_SECONDS", 30)
    monkeypatch.setattr(settings, "REFRESH_REUSE_REVOKES_ALL", revokes_all)
    device_a = account.login(client, native=True).json()["refresh_token"]
    device_b = account.login(client, native=True).json()["refresh_token"]
    rotated = client.post(REFRESH, json={"refresh_token": device_a}, headers=NATIVE)
    assert rotated.status_code == 200

    record = find_refresh_token(db, device_a)
    record.replaced_at = record.replaced_at - timedelta(seconds=60)
    db.commit()

    assert client.post(REFRESH, json={"refresh_token": device_a}, headers=NATIVE).status_code == 401
    return rotated.json()["refresh_token"], device_b


def _reuse_events(db, account):
    from app.models.security_log import SecurityLog

    db.rollback()
    return db.query(SecurityLog).filter(
        SecurityLog.user_id == account.user_id,
        SecurityLog.event_type == "refresh_token_reuse",
    ).count()


def test_a_reused_refresh_token_is_logged_and_signs_out_only_that_device_by_default(
    client, db, alice, monkeypatch
):
    """The admin console's count of these events is what REFRESH_REUSE_REVOKES_ALL is
    decided on, so the event must be recorded even though the request ends in a 401."""
    device_a_now, device_b = _reuse_a_rotated_token(client, db, alice, monkeypatch, revokes_all=False)

    assert _reuse_events(db, alice) == 1
    assert client.post(REFRESH, json={"refresh_token": device_b}, headers=NATIVE).status_code == 200
    assert client.post(REFRESH, json={"refresh_token": device_a_now}, headers=NATIVE).status_code == 200


def test_with_revoke_all_a_reused_refresh_token_signs_the_user_out_everywhere(
    client, db, alice, monkeypatch
):
    device_a_now, device_b = _reuse_a_rotated_token(client, db, alice, monkeypatch, revokes_all=True)

    assert _reuse_events(db, alice) == 1
    assert client.post(REFRESH, json={"refresh_token": device_b}, headers=NATIVE).status_code == 401
    assert client.post(REFRESH, json={"refresh_token": device_a_now}, headers=NATIVE).status_code == 401


# --- Email verification -------------------------------------------------------------
#
# The link is often opened before the person sees it: an email security scanner that
# runs the page, the iOS app taking the universal link, the page loading twice, a
# second tap. Each of those used to spend the token, and the person's own click then
# read "Invalid or expired verification link" on an account that was verified.

VERIFY = "/api/auth/verify-email"
RESEND = "/api/auth/resend-verification"


@pytest.fixture()
def unverified(db):
    """Factory for signed-up accounts that haven't verified; removes them (and the care
    session verification creates) afterwards."""
    user_ids = []

    def _make(expires_in=timedelta(hours=1)):
        token = secrets.token_urlsafe(32)
        user = User(
            name="Test Unverified",
            email=f"test-unverified-{uuid.uuid4().hex[:12]}@example.com",
            password_hash=get_password_hash(TEST_PASSWORD),
            is_email_verified=False,
            email_verification_token=token,
            email_verification_token_expires=datetime.utcnow() + expires_in,
        )
        db.add(user)
        db.commit()
        user_ids.append(user.id)
        return user.id, user.email, token

    yield _make
    db.rollback()
    if user_ids:
        db.query(User).filter(User.id.in_(user_ids)).delete(synchronize_session=False)
        db.commit()


@pytest.fixture()
def sent_links(monkeypatch):
    """The tokens of the verification emails sent (none really go out)."""
    from app.api import auth as auth_api

    sent = []
    monkeypatch.setattr(
        auth_api.email_service, "send_registration_verification",
        lambda **kwargs: sent.append(kwargs["verification_token"]),
    )
    return sent


def test_a_used_verification_link_still_reports_success(client, db, unverified):
    user_id, _, token = unverified()

    first = client.get(VERIFY, params={"token": token})
    assert first.status_code == 200, first.text
    again = client.get(VERIFY, params={"token": token})
    assert again.status_code == 200, again.text
    assert again.json()["verified"] is True

    db.expire_all()
    user = db.get(User, user_id)
    assert user.is_email_verified
    # Verifying twice didn't make a second first care session.
    sessions = db.query(CareSession).filter(CareSession.owner_id == user_id).all()
    assert len(sessions) == 1
    assert user.last_active_session_id == sessions[0].id


def test_an_unknown_verification_link_is_refused(client):
    response = client.get(VERIFY, params={"token": secrets.token_urlsafe(32)})
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid or expired verification link"


def test_an_expired_link_keeps_saying_it_expired(client, db, unverified):
    user_id, _, token = unverified(expires_in=timedelta(minutes=-1))

    for _ in range(2):
        response = client.get(VERIFY, params={"token": token})
        assert response.status_code == 400
        assert response.json()["detail"] == "Verification link has expired. Please request a new one."

    db.expire_all()
    assert not db.get(User, user_id).is_email_verified


def test_resend_sends_the_same_link_while_it_is_valid(client, db, unverified, sent_links):
    user_id, email, token = unverified(expires_in=timedelta(minutes=10))

    response = client.post(RESEND, json={"email": email})
    assert response.status_code == 200, response.text
    assert sent_links == [token]

    db.expire_all()
    user = db.get(User, user_id)
    assert user.email_verification_token == token
    assert user.email_verification_token_expires > datetime.utcnow() + timedelta(minutes=50)
    # The first email's link still works.
    assert client.get(VERIFY, params={"token": token}).status_code == 200


def test_resend_replaces_an_expired_link(client, unverified, sent_links):
    _, email, token = unverified(expires_in=timedelta(minutes=-1))

    response = client.post(RESEND, json={"email": email})
    assert response.status_code == 200, response.text
    assert len(sent_links) == 1 and sent_links[0] != token

    assert client.get(VERIFY, params={"token": token}).status_code == 400
    assert client.get(VERIFY, params={"token": sent_links[0]}).status_code == 200
