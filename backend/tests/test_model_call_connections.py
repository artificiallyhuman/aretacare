"""The Daily Digest and the Health Profile hold no database connection while the model
runs (it can take minutes, and an instance has 18), and the profile's activity cursors
still move once the update is saved. Regenerating a profile replaces the old one only once
the new one is ready, and nothing someone saves in the meantime is lost.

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
from app.schemas.profile import ProfileData
from app.services.daily_plan_service import DailyPlanService
from app.services.profile_service import ProfileService


@pytest.fixture()
def model(monkeypatch):
    """Scripted model for both services: returns `model.reply` (a dict is sent as JSON, an
    exception is raised) and records the connections checked out while it "runs".
    `model.meanwhile`, if set, is called then: what someone else does during the call."""
    state = SimpleNamespace(reply="", connections=[], meanwhile=None)

    async def scripted(*_args, **_kwargs):
        state.connections.append(engine.pool.checkedout())
        if state.meanwhile:
            state.meanwhile()
        if isinstance(state.reply, Exception):
            raise state.reply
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
    # An empty profile with no cursors.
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


# ---- Regenerating a profile ----

OLD_PROFILE = {
    "patient": {"full_name": "Alex Rivera", "preferred_name": "Typed by hand"},
    "caregivers": [], "providers": [], "conditions": [], "events": [], "preferences": None,
    "medications": [{"id": "med_old", "name": "Lisinopril", "dose": "10 mg"}],
    "allergies": [{"id": "all_1", "substance": "Latex"}, {"id": "all_2", "substance": "Peanuts"}],
}
NEW_PROFILE = {
    "patient": {"full_name": "Alex Rivera"},
    "caregivers": [], "providers": [], "conditions": [], "events": [], "preferences": None,
    "medications": [{"id": "med_new", "name": "Metformin", "dose": "500 mg"}],
    "allergies": [{"id": "all_new", "substance": "Penicillin"}],
}
BLANK_PROFILE = {"patient": None, "caregivers": [], "providers": [], "conditions": [], "medications": [],
                 "allergies": [], "events": [], "preferences": None}


def _suggestion(change_id, name):
    return {"id": change_id, "change_type": "add", "field_path": "medications.new_item", "section": "medications",
            "item_id": None, "old_value": None, "new_value": {"name": name}, "reasoning": "x"}


def _old_profile(db, session_id, data=OLD_PROFILE):
    db.add(Profile(session_id=session_id, profile_data=data, pending_changes=[_suggestion("old", "Ibuprofen")]))
    db.commit()


def _regenerate(client, account):
    return client.post(f"/api/profile/{account.session_id}/regenerate", json={"confirm": True},
                       headers=account.auth_headers(client))


def _as_saved(section, value):
    """A section as the web app stores it: every field filled in."""
    return ProfileData.model_validate({section: value}).model_dump()[section]


def _edit_during_the_call(session_id, *, section, value, suggestion=None):
    """What another person's request does while the model runs. Saved as the web app saves
    it: the whole profile, every field filled in and the lists in another order."""
    def edit():
        other = SessionLocal()
        try:
            profile = other.query(Profile).filter(Profile.session_id == session_id).one()
            data = {**profile.profile_data, section: value}
            data = {k: v[::-1] if isinstance(v, list) else v for k, v in data.items()}
            ProfileService.update_profile_manually(other, profile, ProfileData.model_validate(data).model_dump())
            if suggestion:
                profile.pending_changes = [*(profile.pending_changes or []), suggestion]
                other.commit()
        finally:
            other.close()
    return edit


@pytest.mark.parametrize("reply", [
    RuntimeError("zz-timeout"),
    "",
    "not json",
    {"medications": "not a list"},
], ids=["model-error", "no-text", "not-json", "wrong-shape"])
def test_a_failed_regeneration_leaves_the_profile_as_it_was(client, db, alice, model, reply):
    _old_profile(db, alice.session_id)
    _journal(db, alice.session_id, "zz-visit")
    model.reply = reply

    response = _regenerate(client, alice)

    assert response.status_code == 500 and "wasn't changed" in response.json()["detail"]
    assert len(model.connections) == 1
    profile = _profile(db, alice.session_id)
    assert profile.profile_data == OLD_PROFILE
    assert [c["id"] for c in profile.pending_changes] == ["old"]


def test_the_old_profile_stays_readable_while_a_new_one_is_written(client, db, alice, model):
    _old_profile(db, alice.session_id)
    _journal(db, alice.session_id, "zz-visit")
    model.reply = NEW_PROFILE
    seen = []

    def read():
        other = SessionLocal()
        seen.append(other.query(Profile).filter(Profile.session_id == alice.session_id).one().profile_data)
        other.close()

    model.meanwhile = read
    assert _regenerate(client, alice).status_code == 200
    assert seen == [OLD_PROFILE]


def test_a_regeneration_replaces_the_profile_and_its_suggestions(client, db, alice, model):
    _old_profile(db, alice.session_id)
    journal_id = _journal(db, alice.session_id, "zz-visit")
    message_id = _message(db, alice.session_id, "zz-message")
    model.reply = NEW_PROFILE
    baseline = _baseline(db)

    session = SessionLocal()
    try:
        asyncio.run(ProfileService.regenerate_profile(session, alice.session_id))
    finally:
        session.close()

    assert model.connections == [baseline]
    profile = _profile(db, alice.session_id)
    assert profile.profile_data == NEW_PROFILE
    assert profile.pending_changes == []
    assert (profile.last_processed_journal_id, profile.last_processed_conversation_id) == (journal_id, message_id)
    assert _update_profile(alice.session_id) is False  # nothing new to read


def test_what_someone_saves_during_a_regeneration_is_kept(client, db, alice, model):
    _old_profile(db, alice.session_id)
    _journal(db, alice.session_id, "zz-visit")
    model.reply = NEW_PROFILE
    typed = [{"id": "med_typed", "name": "Lisinopril", "dose": "20 mg"}]
    model.meanwhile = _edit_during_the_call(alice.session_id, section="medications", value=typed,
                                            suggestion=_suggestion("during", "Acetaminophen"))

    response = _regenerate(client, alice)

    assert response.status_code == 200, response.text
    profile = _profile(db, alice.session_id)
    assert profile.profile_data == {**NEW_PROFILE, "medications": _as_saved("medications", typed)}
    assert [c["id"] for c in profile.pending_changes] == ["during"]


def test_what_someone_saves_while_the_first_profile_is_written_is_kept(db, alice, model):
    db.add(Profile(session_id=alice.session_id, profile_data=BLANK_PROFILE,
                   pending_changes=[_suggestion("waiting", "Ibuprofen")]))
    db.commit()
    _journal(db, alice.session_id, "zz-visit")
    model.reply = NEW_PROFILE
    typed = {"full_name": "Alexandra Rivera"}
    model.meanwhile = _edit_during_the_call(alice.session_id, section="patient", value=typed)

    assert _update_profile(alice.session_id) is True

    profile = _profile(db, alice.session_id)
    assert profile.profile_data == {**NEW_PROFILE, "patient": _as_saved("patient", typed)}
    assert [c["id"] for c in profile.pending_changes] == ["waiting"]  # only a regeneration clears these


@pytest.mark.parametrize("has_activity", [False, True], ids=["no-activity", "empty-reply"])
def test_with_nothing_to_build_from_the_profile_is_kept(client, db, alice, model, has_activity):
    _old_profile(db, alice.session_id)
    if has_activity:
        _message(db, alice.session_id, "zz-hello")
    model.reply = BLANK_PROFILE

    response = _regenerate(client, alice)

    assert response.status_code == 400 and "was kept" in response.json()["detail"]
    assert len(model.connections) == int(has_activity)
    profile = _profile(db, alice.session_id)
    assert profile.profile_data == OLD_PROFILE
    assert [c["id"] for c in profile.pending_changes] == ["old"]
