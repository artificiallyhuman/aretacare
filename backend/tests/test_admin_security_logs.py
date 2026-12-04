"""The admin Security Logs page: every event type the server logs can be filtered on."""
import pytest
from sqlalchemy import func

from app.models import SecurityLog

SECURITY_LOGS = "/api/admin/security-logs"


@pytest.fixture()
def admin(make_account, monkeypatch):
    """A verified user whose email is on the admin list for the length of the test."""
    from app.core.config import settings

    account = make_account("admin")
    monkeypatch.setattr(settings, "ADMIN_EMAILS", account.email)
    # These tests are about the route, not admin MFA (see
    # test_admin_access_requires_mfa_by_default).
    monkeypatch.setattr(settings, "ADMIN_REQUIRE_MFA", False)
    return account


def _counts(db):
    db.rollback()  # read what the route committed, not a stale snapshot
    return dict(
        db.query(SecurityLog.event_type, func.count(SecurityLog.id))
        .group_by(SecurityLog.event_type)
        .all()
    )


def _seed(db, user_id, event_types):
    """Rows keyed to a test account, so make_account's cleanup removes them."""
    rows = [
        SecurityLog(event_type=event_type, user_id=user_id, details="test row")
        for event_type in event_types
    ]
    db.add_all(rows)
    db.commit()
    return [row.id for row in rows]


def test_counts_cover_every_logged_type_and_the_filter_finds_refresh_token_reuse(
    client, db, admin, alice
):
    headers = admin.auth_headers(client)
    before = _counts(db)
    seeded = ["refresh_token_reuse", "refresh_token_reuse", "mfa_login_failed", "account_lockout"]
    reuse_ids = set(_seed(db, alice.user_id, seeded)[:2])

    response = client.get(SECURITY_LOGS, headers=headers)
    assert response.status_code == 200, response.text
    counts = response.json()["event_type_counts"]
    for event_type in set(seeded):
        assert counts[event_type] == before.get(event_type, 0) + seeded.count(event_type)
    assert counts == _counts(db)

    response = client.get(
        SECURITY_LOGS,
        params={"event_type": "refresh_token_reuse", "page_size": 200},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert {log["event_type"] for log in body["logs"]} == {"refresh_token_reuse"}
    assert reuse_ids <= {log["id"] for log in body["logs"]}
    assert body["total"] == counts["refresh_token_reuse"]


def test_non_admins_are_refused(client, alice):
    assert client.get(SECURITY_LOGS, headers=alice.auth_headers(client)).status_code == 403
