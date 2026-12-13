"""Uploading a document, with storage and the AI stubbed.

The slow steps (S3, OCR, categorization) hold no database connection, the access check is
repeated before the save, a file whose save fails doesn't stay in storage, and the
uploaded file's name stays out of logs.
"""

import logging
import re

import pytest

from app.api import documents as documents_api
from app.core.database import SessionLocal, engine
from app.models import Document
from app.models.error_log import ErrorLog
from app.models.security_log import SecurityLog
from app.models.session import Session as CareSession
from app.models.session_collaborator import SessionCollaborator

FILENAME = "zz-synthetic-file-name.txt"


class _Storage:
    def __init__(self):
        self.uploaded, self.deleted, self.connections = [], [], []

    async def upload_file(self, _content, key, _content_type, _filename=None):
        self.connections.append(engine.pool.checkedout())
        self.uploaded.append(key)
        return True

    async def delete_files(self, keys):
        self.deleted.extend(keys)
        return len(keys)


@pytest.fixture()
def storage(monkeypatch):
    fake = _Storage()
    monkeypatch.setattr(documents_api.s3_service, "upload_file", fake.upload_file)
    monkeypatch.setattr(documents_api.s3_service, "delete_files", fake.delete_files)
    return fake


@pytest.fixture()
def categorize(monkeypatch):
    """Replace the AI step; `set(during)` runs `during()` in the middle of it."""
    state = {"during": lambda: None}

    async def fake(**_kwargs):
        state["during"]()
        return {"category": "other", "description": "A synthetic note"}

    monkeypatch.setattr(documents_api.openai_service, "categorize_document", fake)
    return lambda during: state.update(during=during)


def _upload(client, headers, session_id, content=b"A short synthetic note.", name=FILENAME,
            content_type="text/plain", skip="true"):
    return client.post(
        "/api/documents/upload",
        params={"session_id": session_id, "skip_journal_synthesis": skip},
        files={"file": (name, content, content_type)},
        headers=headers,
    )


def _documents(db, session_id):
    db.expire_all()
    return db.query(Document).filter(Document.session_id == session_id).all()


def test_no_connection_is_held_while_the_file_is_processed(client, db, alice, storage, categorize):
    headers = alice.auth_headers(client)
    db.rollback()  # this fixture's own connection goes back to the pool
    baseline = engine.pool.checkedout()
    categorize(lambda: storage.connections.append(engine.pool.checkedout()))

    response = _upload(client, headers, alice.session_id)

    assert response.status_code == 200, response.text
    assert storage.connections == [baseline, baseline]
    assert storage.deleted == []
    (document,) = _documents(db, alice.session_id)
    assert document.filename == FILENAME
    assert document.uploaded_by_user_id == alice.user_id


def test_the_stored_key_never_contains_the_file_name(client, alice, storage, categorize):
    response = _upload(client, alice.auth_headers(client), alice.session_id, name="zz-visit. zz-reason for it")
    assert response.status_code == 200, response.text
    (key,) = storage.uploaded
    assert re.search(r"/[0-9a-f-]{36}\.txt$", key)


def test_losing_access_during_the_upload_saves_nothing(client, db, alice, bob, storage, categorize):
    db.add(SessionCollaborator(session_id=alice.session_id, user_id=bob.user_id))
    db.commit()
    headers = bob.auth_headers(client)

    def revoke():
        with SessionLocal() as other:
            other.query(SessionCollaborator).filter(SessionCollaborator.user_id == bob.user_id).delete()
            other.commit()

    categorize(revoke)
    response = _upload(client, headers, alice.session_id)

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "SESSION_ACCESS_DENIED"
    assert _documents(db, alice.session_id) == []
    assert len(storage.uploaded) == 1 and storage.deleted == storage.uploaded


def test_a_care_session_deleted_during_the_upload_is_a_404(client, db, alice, storage, categorize):
    def delete_session():
        with SessionLocal() as other:
            other.query(CareSession).filter(CareSession.id == alice.session_id).delete()
            other.commit()

    categorize(delete_session)
    response = _upload(client, alice.auth_headers(client), alice.session_id)

    assert response.status_code == 404
    assert len(storage.uploaded) == 1 and storage.deleted == storage.uploaded


def test_a_failed_save_removes_the_file_and_logs_no_content(client, db, alice, storage, categorize, monkeypatch, caplog):
    async def extract(*_args):
        return "zz-synthetic-content \x00"  # Postgres text can't hold a NUL

    monkeypatch.setattr(documents_api.document_processor, "extract_text", extract)
    with caplog.at_level(logging.DEBUG):
        response = _upload(client, alice.auth_headers(client), alice.session_id)

    assert response.status_code == 500
    assert len(storage.uploaded) == 1 and storage.deleted == storage.uploaded
    row = db.query(ErrorLog).filter(ErrorLog.user_id == alice.user_id).one()
    try:
        logged = f"{row.message} {row.stack_trace} {row.details} {caplog.text}"
        assert "zz-synthetic" not in logged
        assert row.source == "api.documents.upload_document"
        assert row.details["content_type"] == "text/plain"
    finally:
        db.delete(row)
        db.commit()


def test_the_file_name_stays_out_of_every_log(client, db, alice, storage, monkeypatch, caplog):
    async def fail(*_args, **_kwargs):
        raise RuntimeError("the model is unavailable")

    monkeypatch.setattr(documents_api.openai_service, "categorize_document", fail)
    monkeypatch.setattr("app.services.journal_service.JournalService.synthesize_from_document", fail)
    headers = alice.auth_headers(client)
    with caplog.at_level(logging.DEBUG):
        # Accepted, with the AI steps failing; then one refusal of each kind.
        assert _upload(client, headers, alice.session_id, skip="false").status_code == 200
        assert _upload(client, headers, alice.session_id, name="zz-synthetic.zip").status_code == 400
        assert _upload(client, headers, alice.session_id, content_type="application/zip").status_code == 400
        assert _upload(client, headers, alice.session_id, content_type="text/csv").status_code == 400
        assert _upload(client, headers, alice.session_id, content_type="image/png").status_code == 400
        assert _upload(client, headers, alice.session_id, content_type="application/pdf").status_code == 400

    assert "AI categorization of a document failed" in caplog.text
    assert "zz-synthetic" not in caplog.text
    details = [d for (d,) in db.query(SecurityLog.details).filter(SecurityLog.user_id == alice.user_id)]
    assert len([d for d in details if d]) >= 5
    assert not any("zz-synthetic" in (d or "") for d in details)
