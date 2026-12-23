"""The Daily Digest and the Health Profile hold no database connection while the model
runs (it can take minutes, and an instance has 18), and the profile's activity cursors
still move once the update is saved.

The model is scripted; the services and the database are real. Journal synthesis has the
same check in test_journal_synthesis.py.
"""

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest

from app.core.database import SessionLocal, engine
from app.models.conversation import Conversation, MessageRole
from app.models.journal import EntryType, JournalEntry
from app.models.profile import Profile
from app.services.daily_plan_service import DailyPlanService
from app.services.profile_service import ProfileService


@pytest.fixture()
def model(monkeypatch):
    """Scripted model for both services: returns `model.reply` (a dict is sent as JSON) and
    records the connections checked out while it "runs"."""
    state = SimpleNamespace(reply="", connections=[])

    async def scripted(*_args, **_kwargs):
        state.connections.append(engine.pool.checkedout())
        text = state.reply if isinstance(state.reply, str) else json.dumps(state.reply)
        return SimpleNamespace(output_text=text, usage=None, output=[])

    async def no_log(*_args, **_kwargs):
        return None

    for service in ("daily_plan_service", "profile_service"):
        monkeypatch.setattr(f"app.services.{service}.guarded_responses_create", scripted)
    monkeypatch.setattr("app.services.daily_plan_service._log_daily_plan_api_call", no_log)
    monkeypatch.setattr("app.services.profile_service._log_profile_api_call", no_log)
    return state


def _journal(db, session_id, title):
    entry = JournalEntry(session_id=session_id, entry_date=date.today(), entry_type=EntryType.OTHER,
                         title=title, content=f"{title} content", created_by="user")
    db.add(entry)
    db.commit()
    return entry.id


def _message(db, session_id, content):
    message = Conversation(session_id=session_id, role=MessageRole.USER, content=content)
    db.add(message)
    db.commit()
    return message.id


def _baseline(db):
    db.rollback()  # this fixture's own connection goes back to the pool
    return engine.pool.checkedout()


def _update_profile(session_id):
    """One profile update on its own session, as the route runs it."""
    session = SessionLocal()
    try:
        _profile, updated = asyncio.run(ProfileService.update_profile_from_activity(session, session_id))
        return updated
    finally:
        session.close()


def _profile(db, session_id):
    db.expire_all()
    return db.query(Profile).filter(Profile.session_id == session_id).one()


def test_a_digest_holds_no_connection_while_the_model_runs(db, alice, model):
    _journal(db, alice.session_id, "zz-visit")
    model.reply = "zz-digest"
    baseline = _baseline(db)

    session = SessionLocal()
    try:
        plan, created = asyncio.run(DailyPlanService.generate_daily_plan(
            session, alice.session_id, user_date=date.today().isoformat(), user_id=alice.user_id,
        ))
        content = plan.content
    finally:
        session.close()

    assert model.connections == [baseline]
    assert created and content == "zz-digest"


def test_a_new_profile_holds_no_connection_and_marks_the_activity_read(db, alice, model):
    # An empty profile with no cursors, as "Regenerate" leaves it.
    db.add(Profile(session_id=alice.session_id, profile_data={}, pending_changes=[]))
    db.commit()
    journal_id = _journal(db, alice.session_id, "zz-visit")
    message_id = _message(db, alice.session_id, "zz-message")
    model.reply = {"patient": {"full_name": "Alex Rivera"}, "caregivers": [], "providers": [],
                   "conditions": [], "medications": [], "allergies": [], "events": [], "preferences": None}
    baseline = _baseline(db)

    assert _update_profile(alice.session_id) is True

    assert model.connections == [baseline]
    profile = _profile(db, alice.session_id)
    assert profile.profile_data["patient"] == {"full_name": "Alex Rivera"}
    assert (profile.last_processed_journal_id, profile.last_processed_conversation_id) == (journal_id, message_id)

    # Nothing new since: the next update makes no model call.
    assert _update_profile(alice.session_id) is False
    assert len(model.connections) == 1


def test_a_profile_update_holds_no_connection_and_moves_its_cursors(db, alice, model):
    earlier_journal = _journal(db, alice.session_id, "zz-earlier")
    earlier_message = _message(db, alice.session_id, "zz-earlier")
    db.add(Profile(session_id=alice.session_id, pending_changes=[],
                   profile_data={"patient": {"full_name": "Alex Rivera"}},
                   last_processed_journal_id=earlier_journal,
                   last_processed_conversation_id=earlier_message))
    db.commit()
    journal_id = _journal(db, alice.session_id, "zz-new")
    message_id = _message(db, alice.session_id, "zz-new")
    model.reply = {"changes": [{
        "id": None, "change_type": "add", "field_path": "medications.new_item", "section": "medications",
        "item_id": None, "old_value": None, "reasoning": "x", "new_value": {"name": "Lisinopril", "dose": "10 mg"},
    }]}
    baseline = _baseline(db)

    assert _update_profile(alice.session_id) is True

    assert model.connections == [baseline]
    profile = _profile(db, alice.session_id)
    assert [c["new_value"] for c in profile.pending_changes] == [{"name": "Lisinopril", "dose": "10 mg"}]
    assert (profile.last_processed_journal_id, profile.last_processed_conversation_id) == (journal_id, message_id)

    # The same activity isn't read twice, so the suggestion isn't made again.
    assert _update_profile(alice.session_id) is False
    assert len(model.connections) == 1
