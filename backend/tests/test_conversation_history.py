"""Conversation history: what the clients need to render each message."""

from sqlalchemy import event

from app.api import conversation as conversation_api
from app.core.database import SessionLocal
from app.models import Conversation, Document
from app.models.conversation import MessageRole, MessageType
from app.schemas.journal import JournalSynthesisResult


def test_document_message_carries_the_file_name_not_the_users_text(client, db, alice):
    # The app labelled an attached file with the text typed alongside it, because the
    # history had no file name to show. It must come from the document itself.
    document = Document(
        session_id=alice.session_id,
        filename="example-visit-summary.pdf",
        s3_key="test/documents/does-not-exist.pdf",
        content_type="application/pdf",
        uploaded_by_user_id=alice.user_id,
    )
    db.add(document)
    db.flush()
    db.add(Conversation(
        session_id=alice.session_id,
        role=MessageRole.USER,
        content="Can you summarize this for me?",
        message_type=MessageType.DOCUMENT,
        document_id=document.id,
        created_by_user_id=alice.user_id,
    ))
    db.add(Conversation(
        session_id=alice.session_id,
        role=MessageRole.USER,
        content="A plain message",
        message_type=MessageType.TEXT,
        created_by_user_id=alice.user_id,
    ))
    db.commit()

    response = client.get(
        f"/api/conversation/{alice.session_id}/history",
        headers=alice.auth_headers(client),
    )
    assert response.status_code == 200
    by_content = {m["content"]: m for m in response.json()["messages"]}
    assert by_content["Can you summarize this for me?"]["document_filename"] == "example-visit-summary.pdf"
    assert by_content["A plain message"]["document_filename"] is None


def test_another_persons_message_saved_in_between_does_not_shift_the_history(client, db, alice, bob, monkeypatch):
    """Two people send at once: the model must get each message once, and only what came
    before the one it is answering."""
    db.add(Conversation(session_id=alice.session_id, role=MessageRole.USER, content="Earlier question"))
    db.commit()
    db.add(Conversation(session_id=alice.session_id, role=MessageRole.ASSISTANT, content="Earlier answer"))
    db.commit()
    headers = alice.auth_headers(client)
    asked = {}

    async def fake_chat(**kwargs):
        asked.update(kwargs)
        return "A reply."

    async def no_synthesis(self, **_kwargs):
        return JournalSynthesisResult(should_create=False, reasoning="test", suggested_entries=[])

    monkeypatch.setattr(conversation_api.openai_service, "chat_with_journal", fake_chat)
    monkeypatch.setattr("app.services.journal_service.JournalService.assess_and_synthesize", no_synthesis)

    def save_the_other_message(_mapper, _connection, target):
        if target.content == "My question":
            pending.append(target.session_id)

    def after_commit(session):
        if pending:
            session_id = pending.pop()
            with SessionLocal() as other:
                other.add(Conversation(session_id=session_id, role=MessageRole.USER,
                                       content="Their question", created_by_user_id=bob.user_id))
                other.commit()

    pending = []
    event.listen(Conversation, "after_insert", save_the_other_message)
    event.listen(SessionLocal, "after_commit", after_commit)
    try:
        response = client.post(
            "/api/conversation/message", headers=headers,
            json={"content": "My question", "session_id": alice.session_id},
        )
    finally:
        event.remove(Conversation, "after_insert", save_the_other_message)
        event.remove(SessionLocal, "after_commit", after_commit)

    assert response.status_code == 200, response.text
    db.expire_all()
    stored = [m.content for m in db.query(Conversation).filter(Conversation.session_id == alice.session_id)]
    assert "Their question" in stored
    assert asked["message"] == "My question"
    assert [m["content"] for m in asked["conversation_history"]] == ["Earlier question", "Earlier answer"]
