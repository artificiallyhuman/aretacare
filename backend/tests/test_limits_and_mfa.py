"""Request size limits, input length limits, the authenticator-setup guard, and step-up on MFA changes."""

import pytest

from app.models.user import User
from app.models.user_totp_secret import UserTOTPSecret
from app.services.mfa_service import MFAService

JARGON = "/api/tools/jargon-translator"


def test_oversized_request_body_is_refused(client):
    # Well over the default limit for JSON routes. Refused on size alone, before the
    # body is parsed or the route runs.
    payload = b'{"medical_term": "' + b"a" * (3 * 1024 * 1024) + b'"}'
    response = client.post(JARGON, content=payload, headers={"Content-Type": "application/json"})
    assert response.status_code == 413
    assert "detail" in response.json()


def test_overlong_tool_input_is_rejected(client):
    # Small enough to pass the body limit, too long for the field. Rejected before any
    # model call, so this test needs no network.
    response = client.post(JARGON, json={"medical_term": "a" * 5000})
    assert response.status_code in (400, 422)
    assert isinstance(response.json()["detail"], str)


def test_totp_setup_is_refused_when_an_authenticator_is_already_verified(client, db, alice):
    db.add(UserTOTPSecret(user_id=alice.user_id, secret_encrypted="placeholder", verified=True))
    db.commit()

    response = client.post("/api/mfa/totp/setup", headers=alice.auth_headers(client))
    assert response.status_code == 400

    # The stored secret was not replaced or un-verified by the attempt.
    db.expire_all()
    record = db.query(UserTOTPSecret).filter(UserTOTPSecret.user_id == alice.user_id).one()
    assert record.verified is True
    assert record.secret_encrypted == "placeholder"


# --- Step-up on adding a factor and turning MFA off ---------------------------------
#
# With MFA on, a stolen access token alone must not be able to add the attacker's own
# factor (which then passes every later step-up) or switch MFA off.

ADD_FACTOR_ROUTES = ["/api/mfa/passkey/register/options", "/api/mfa/totp/setup"]


def _signed_in_with_mfa_on(client, db, account):
    """Auth headers for a user whose MFA is on (signed in first: with MFA on, a plain
    password login returns a challenge instead of a token)."""
    headers = account.auth_headers(client)
    db.query(User).filter(User.id == account.user_id).update({"mfa_enabled": True})
    db.commit()
    return headers


def _with_action_token(db, account, headers):
    return {**headers, "X-MFA-Action-Token": MFAService.create_action_token(db, account.user_id)}


@pytest.mark.parametrize("path", ADD_FACTOR_ROUTES)
def test_adding_a_factor_needs_step_up_when_mfa_is_on(client, db, alice, path):
    headers = _signed_in_with_mfa_on(client, db, alice)

    refused = client.post(path, headers=headers)
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "MFA_REQUIRED"

    allowed = client.post(path, headers=_with_action_token(db, alice, headers))
    assert allowed.status_code == 200, allowed.text


@pytest.mark.parametrize("path", ADD_FACTOR_ROUTES)
def test_adding_the_first_factor_needs_no_step_up(client, alice, path):
    # MFA off: there is nothing to verify with yet.
    assert client.post(path, headers=alice.auth_headers(client)).status_code == 200


@pytest.mark.parametrize("app_version", [None, "1.0.9", "1.12.3", "2.0.0", "2.1"])
def test_no_ios_version_is_exempt_from_step_up(client, db, alice, app_version):
    """The version header is the caller's own claim, so it can't relax this."""
    headers = {**_signed_in_with_mfa_on(client, db, alice), "X-Client-Type": "ios"}
    if app_version:
        headers["X-App-Version"] = app_version

    for path in ADD_FACTOR_ROUTES:
        refused = client.post(path, headers=headers)
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "MFA_REQUIRED"
        # Builds that only show the server's message are pointed at an update.
        assert "update AretaCare" in refused.json()["detail"]["message"]

    refused = client.post("/api/mfa/disable", json={"password": alice.password}, headers=headers)
    assert refused.status_code == 403
    db.expire_all()
    assert db.get(User, alice.user_id).mfa_enabled is True


def test_turning_mfa_off_needs_the_password_and_then_step_up(client, db, alice):
    headers = _signed_in_with_mfa_on(client, db, alice)

    # The password is checked first, so a wrong one fails without a verification prompt.
    wrong = client.post("/api/mfa/disable", json={"password": "not-the-password"}, headers=headers)
    # 400, not 401: clients read a 401 as an expired session.
    assert wrong.status_code == 400
    assert wrong.json()["detail"] == "Incorrect password"

    refused = client.post("/api/mfa/disable", json={"password": alice.password}, headers=headers)
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "MFA_REQUIRED"
    db.expire_all()
    assert db.get(User, alice.user_id).mfa_enabled is True

    done = client.post(
        "/api/mfa/disable",
        json={"password": alice.password},
        headers=_with_action_token(db, alice, headers),
    )
    assert done.status_code == 200, done.text
    db.expire_all()
    assert db.get(User, alice.user_id).mfa_enabled is False


def test_a_wrong_step_up_code_is_a_400_counted_once(client, db, alice):
    """A 401 made clients refresh the session and replay the same wrong code (two failures
    toward the MFA lockout per attempt), and iOS then said the session had expired."""
    from app.models.security_log import SecurityLog

    headers = _signed_in_with_mfa_on(client, db, alice)
    wrong = client.post(
        "/api/mfa/verify-for-action", json={"method": "totp", "code": "000000"}, headers=headers
    )
    assert wrong.status_code == 400
    assert wrong.json()["detail"] == "MFA verification failed"
    db.expire_all()
    failures = db.query(SecurityLog).filter(
        SecurityLog.user_id == alice.user_id, SecurityLog.event_type == "mfa_action_verification_failed"
    ).count()
    assert failures == 1


# --- authenticator (TOTP) secret keys and startup settings ----------------------------

TOTP_SECRET = "JBSWY3DPEHPK3PXP"


def _old_code_fernet():
    """The cipher TOTP secrets used before MFA_ENCRYPTION_KEYS existed, rebuilt here
    independently so a change to the derivation fails these tests."""
    import base64
    import hashlib

    from cryptography.fernet import Fernet

    from app.core.config import settings

    key = hashlib.pbkdf2_hmac(
        "sha256", settings.SECRET_KEY.encode(), b"aretacare_mfa_totp_encryption_v1",
        iterations=100000, dklen=32,
    )
    return Fernet(base64.urlsafe_b64encode(key))


def _written_by_the_old_code(secret):
    return _old_code_fernet().encrypt(secret.encode()).decode()


@pytest.fixture()
def mfa_keys(monkeypatch):
    """Sets MFA_ENCRYPTION_KEYS to two fresh keys; returns them, newest first."""
    from cryptography.fernet import Fernet

    from app.core.config import settings

    keys = [Fernet.generate_key().decode(), Fernet.generate_key().decode()]
    monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEYS", ",".join(keys))
    return keys


def test_totp_secrets_from_before_the_key_setting_still_decrypt(monkeypatch):
    from app.core.config import settings
    from app.core.mfa_config import decrypt_totp_secret, encrypt_totp_secret

    monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEYS", "")
    old = _written_by_the_old_code(TOTP_SECRET)
    assert decrypt_totp_secret(old) == TOTP_SECRET
    # With no key configured, new secrets are still under the derived key, readable by
    # an instance on the previous release.
    assert _old_code_fernet().decrypt(encrypt_totp_secret(TOTP_SECRET).encode()).decode() == TOTP_SECRET


def test_configured_keys_encrypt_with_the_first_and_still_read_the_old_ones(mfa_keys):
    from cryptography.fernet import Fernet

    from app.core.mfa_config import decrypt_totp_secret, encrypt_totp_secret

    new = encrypt_totp_secret(TOTP_SECRET)
    assert Fernet(mfa_keys[0]).decrypt(new.encode()).decode() == TOTP_SECRET
    assert decrypt_totp_secret(_written_by_the_old_code(TOTP_SECRET)) == TOTP_SECRET
    second_key = Fernet(mfa_keys[1]).encrypt(TOTP_SECRET.encode()).decode()
    assert decrypt_totp_secret(second_key) == TOTP_SECRET


def test_startup_reencrypts_totp_secrets_under_the_first_key(db, alice, bob, mfa_keys):
    from cryptography.fernet import Fernet

    from app.core.migrations import run_migrations

    db.add(UserTOTPSecret(user_id=alice.user_id, secret_encrypted=_written_by_the_old_code(TOTP_SECRET), verified=True))
    db.add(UserTOTPSecret(user_id=bob.user_id, secret_encrypted="placeholder", verified=True))
    db.commit()

    run_migrations()

    db.expire_all()
    rows = {r.user_id: r.secret_encrypted for r in db.query(UserTOTPSecret).all()}
    assert Fernet(mfa_keys[0]).decrypt(rows[alice.user_id].encode()).decode() == TOTP_SECRET
    # A secret no key can read is left as it was, without stopping the pass.
    assert rows[bob.user_id] == "placeholder"

    # Already under the first key: a later start writes nothing.
    run_migrations()
    db.expire_all()
    again = db.query(UserTOTPSecret).filter(UserTOTPSecret.user_id == alice.user_id).one()
    assert again.secret_encrypted == rows[alice.user_id]


def test_an_authenticator_set_up_before_a_key_keeps_working_after(client, db, alice, monkeypatch):
    # The whole path through the API: set up and confirm an authenticator with no key
    # configured, add keys, restart (re-encryption), then use a code for a step-up.
    import time

    import pyotp

    from cryptography.fernet import Fernet

    from app.core.config import settings
    from app.core.migrations import run_migrations

    monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEYS", "")
    headers = alice.auth_headers(client)
    secret = client.post("/api/mfa/totp/setup", headers=headers).json()["secret"]
    confirmed = client.post(
        "/api/mfa/totp/verify-setup", json={"code": pyotp.TOTP(secret).now()}, headers=headers
    )
    assert confirmed.status_code == 200, confirmed.text
    db.query(User).filter(User.id == alice.user_id).update({"mfa_enabled": True})
    db.commit()

    key = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEYS", key)
    run_migrations()
    db.expire_all()
    stored = db.query(UserTOTPSecret).filter(UserTOTPSecret.user_id == alice.user_id).one()
    assert Fernet(key).decrypt(stored.secret_encrypted.encode()).decode() == secret

    # The setup code's time step is spent (replay protection): use the next one.
    next_code = pyotp.TOTP(secret).at(time.time() + 30)
    step_up = client.post(
        "/api/mfa/verify-for-action", json={"method": "totp", "code": next_code}, headers=headers
    )
    assert step_up.status_code == 200, step_up.text


def test_a_totp_secret_no_key_can_read_refuses_the_code(db, alice):
    # Once raised InvalidToken (a 500). Expected briefly while a deploy adds a key.
    db.add(UserTOTPSecret(user_id=alice.user_id, secret_encrypted="placeholder", verified=True))
    db.commit()
    assert MFAService.verify_totp(db, alice.user_id, "123456") is False


@pytest.mark.parametrize("overrides", [
    {"DB_SSLMODE": "requre"},
    {"DB_SSLMODE": "REQUIRE"},
    {"MFA_ENCRYPTION_KEYS": "not-a-fernet-key"},
])
def test_malformed_security_settings_stop_startup(overrides):
    from app.core.config import Settings

    with pytest.raises(ValueError) as refused:
        Settings(**overrides)
    for value in overrides.values():
        assert value not in str(refused.value)  # never echo a key


def test_valid_security_settings_are_accepted():
    from cryptography.fernet import Fernet

    from app.core.config import Settings

    keys = f"{Fernet.generate_key().decode()}, {Fernet.generate_key().decode()}"
    built = Settings(DB_SSLMODE="require", MFA_ENCRYPTION_KEYS=keys)
    assert len(built.mfa_encryption_keys) == 2
