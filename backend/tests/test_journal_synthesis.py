"""Journal synthesis: no database connection held while the model runs, and nothing the
model wrote ends up in the logs.

The model is scripted; the synthesis code and the database are real.
"""

import asyncio
import json
import logging
import uuid
from datetime import date
from types import SimpleNamespace

import pytest

from app.core.database import SessionLocal, engine
from app.models.error_log import ErrorLog
from app.models.journal import EntryType, JournalEntry
from app.schemas.journal import JournalEntryCreate
from app.services.journal_service import JournalService

MARKER = "zz-model-wrote-this"


def _reply(**entry):
    return SimpleNamespace(usage=None, output=[], output_text=json.dumps({
        "should_create": True,
        "reasoning": "new information",
        "suggested_entries": [{
            "title": "zz-title", "content": "zz-content", "entry_type": "OTHER", **entry,
        }],
    }))


@pytest.fixture()
def model(monkeypatch):
    """Scripted model: returns `model.reply` and records the connections checked out
    while it "runs"."""
    state = SimpleNamespace(reply=_reply(), connections=[])

    async def scripted(*_args, **_kwargs):
        state.connections.append(engine.pool.checkedout())
        return state.reply

    async def no_log(*_args, **_kwargs):
        return None

    async def no_embedding(self, _entry):
        return None

    monkeypatch.setattr("app.services.journal_service.guarded_responses_create", scripted)
    monkeypatch.setattr("app.services.journal_service._log_journal_api_call", no_log)
    monkeypatch.setattr("app.services.embedding_service.EmbeddingService.embed_journal_entry", no_embedding)
    return state


def _run(method, **kwargs):
    """Run one synthesis method on its own session, as the callers do."""
    session = SessionLocal()
    try:
        return asyncio.run(getattr(JournalService(session), method)(**kwargs))
    finally:
        session.close()


def _synthesis_calls(session_id, user_id):
    return {
        "assess_and_synthesize": dict(
            user_message="zz-user-message", ai_response="zz-ai-response",
            session_id=session_id, user_id=user_id,
        ),
        "synthesize_from_document": dict(
            filename="zz-note.txt", ai_description="", session_id=session_id,
            content_type="text/plain", extracted_text="zz-note-text", user_id=user_id,
        ),
        "synthesize_from_audio": dict(
            filename="zz-clip.m4a", transcribed_text="zz-transcript", ai_summary="",
            duration=12.0, session_id=session_id, user_id=user_id,
        ),
    }


def _entries(db, session_id):
    db.expire_all()
    return db.query(JournalEntry).filter(JournalEntry.session_id == session_id).all()


@pytest.mark.parametrize("method", ["assess_and_synthesize", "synthesize_from_document"])
def test_no_connection_is_held_while_the_model_runs(db, alice, model, method):
    # Something in the recent journal, so the context queries return rows.
    db.add(JournalEntry(session_id=alice.session_id, entry_date=date.today(),
                        entry_type=EntryType.OTHER, title="zz-earlier", content="zz-earlier",
                        created_by="user"))
    db.commit()
    db.rollback()  # this fixture's own connection goes back to the pool
    baseline = engine.pool.checkedout()

    result = _run(method, **_synthesis_calls(alice.session_id, alice.user_id)[method])

    assert model.connections == [baseline]
    assert len(result.created_entries) == 1
    assert sorted(e.title for e in _entries(db, alice.session_id)) == ["zz-earlier", "zz-title"]


@pytest.mark.parametrize("method", ["assess_and_synthesize", "synthesize_from_document", "synthesize_from_audio"])
def test_an_unparseable_reply_is_not_logged(db, alice, model, method, caplog):
    model.reply = SimpleNamespace(usage=None, output=[], output_text=f"Sorry, {MARKER} is not JSON")

    with caplog.at_level(logging.DEBUG):
        result = _run(method, **_synthesis_calls(alice.session_id, alice.user_id)[method])

    assert result.reasoning == "Error parsing AI response"
    assert "Unparseable reply" in caplog.text
    assert MARKER not in caplog.text
    assert _entries(db, alice.session_id) == []


def test_an_invalid_entry_date_is_not_logged(db, alice, model, caplog):
    model.reply = _reply(entry_date=MARKER)

    with caplog.at_level(logging.DEBUG):
        result = _run("assess_and_synthesize", **_synthesis_calls(alice.session_id, alice.user_id)["assess_and_synthesize"])

    assert result.suggested_entries[0].entry_date == date.today()
    assert "Invalid entry_date" in caplog.text
    assert MARKER not in caplog.text


def test_a_failed_save_records_no_title(db):
    missing_session = str(uuid.uuid4())  # no such care session: the insert fails
    service_db = SessionLocal()
    try:
        with pytest.raises(Exception):
            asyncio.run(JournalService(service_db).create_entry(
                session_id=missing_session,
                entry_data=JournalEntryCreate(title=MARKER, content="zz-content", entry_type=EntryType.OTHER),
                created_by="ai",
            ))
        rows = db.query(ErrorLog).filter(ErrorLog.session_id == missing_session).all()
        assert [row.source for row in rows] == ["services.journal.create_entry"]
        assert MARKER not in json.dumps(rows[0].details) + rows[0].message + (rows[0].stack_trace or "")
    finally:
        service_db.close()
        db.query(ErrorLog).filter(ErrorLog.session_id == missing_session).delete(synchronize_session=False)
        db.commit()
