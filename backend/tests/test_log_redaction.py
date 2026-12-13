"""Log lines carry no email addresses and no query-string values beyond counts and dates.

Also: system writes to a chat message don't mark it "(edited)".
"""

import asyncio
import logging
import time

import pytest
from pydantic import BaseModel, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from uvicorn.logging import AccessFormatter

import app.main  # noqa: F401  (installs the log-record factory)
from app.core.log_redaction import mask_emails, redact_query, scrub_text
from app.models.api_log import ApiLog
from app.models.conversation import Conversation, MessageRole
from app.models.error_log import ErrorLog
from app.services import talk_session_service
from app.services.audio_transcription_service import build_audio_keys
from app.services.error_logger import DatabaseErrorLogger
from app.services.openai_service import openai_service
from app.services.s3_service import loggable_key


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _capture(logger_name):
    handler = _Capture()
    logger = logging.getLogger(logger_name)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return logger, handler


def test_mask_emails():
    assert mask_emails("Invitation sent to pat.example@example.com") == "Invitation sent to p***@example.com"
    assert mask_emails("from a@b.example.org and z_9@example.co") == "from a***@b.example.org and z***@example.co"
    assert mask_emails("no address here, just text @ noon") == "no address here, just text @ noon"


def test_urls_lose_their_query_and_s3_urls_their_path():
    assert (
        scrub_text("Error while downloading https://b.s3.us-east-2.amazonaws.com/prod/documents/1/x.pdf?X-Amz-Signature=abc.")
        == "Error while downloading https://b.s3.us-east-2.amazonaws.com/[redacted]"
    )
    assert (
        scrub_text('{"url": "https://api.example.com/v1/files?key=abc", "next": "https://www.example.com/a#frag"}')
        == '{"url": "https://api.example.com/v1/files?[redacted]", "next": "https://www.example.com/a?[redacted]"}'
    )
    plain = "POST https://api.openai.com/v1/responses 200, see https://docs.example.com/page"
    assert scrub_text(plain) == plain


@pytest.mark.parametrize("statement, value, kept", [
    # The row quoted by a NOT NULL violation, newlines included.
    ("INSERT INTO error_logs (timestamp, level, source, message) VALUES (now(), :v, 'x', NULL)",
     "zz-first\nzz-second", "violates not-null constraint"),
    # The value itself, the DETAIL and CONTEXT under it, and the "LINE 1:" excerpt.
    ("SELECT CAST(:v AS jsonb)", "zz-first zz-second", "type json"),
    ("SELECT CAST(:v AS integer)", "zz-first zz-second", "invalid input syntax"),
    ("SELECT CAST(:v AS date)", "zz-first zz-second", "invalid input syntax"),
    ("SELECT CAST(:v AS date)", "2026-99-99", "out of range"),
])
def test_database_errors_do_not_quote_the_values(db, statement, value, kept):
    with pytest.raises(DBAPIError) as caught:
        db.execute(text(statement), {"v": value})
    db.rollback()

    raw = str(caught.value)
    assert value.split("\n")[0] in raw, "this error no longer quotes the value; the case tests nothing"
    scrubbed = scrub_text(raw)
    for part in value.split("\n"):
        assert part not in scrubbed
    assert "[SQL:" in scrubbed, "the statement (placeholders only) stays"
    assert kept in raw


def test_validation_errors_do_not_quote_the_input():
    class Shape(BaseModel):
        age: int
        name: int

    with pytest.raises(ValidationError) as caught:
        Shape.model_validate({"age": "zz-secret one", "name": "zz-secret two"})
    raw = str(caught.value)
    assert raw.count("zz-secret") == 2
    scrubbed = scrub_text(raw)
    assert "zz-secret" not in scrubbed
    assert scrubbed.count("input_value=[redacted], input_type=str") == 2


def test_ordinary_messages_are_left_alone():
    for message in (
        "Talk 42: tool search_journal ok",
        "S3 batch delete: 3/3 object(s) deleted",
        "Shutdown: stopping 1 Talk call(s) or save(s); their transcripts are kept",
        "DEADLINE 3: nothing to see",
        "",
    ):
        assert scrub_text(message) == message
    assert scrub_text(None) is None


@pytest.mark.parametrize("chunk", [
    "https://", "://", "a", "a@", "input_value=", "DETAIL:", "LINE 1:", "\nLINE ",
    "invalid input syntax for ", "https://a.amazonaws.com/", "x.",
])
def test_scrubbing_reads_the_text_once(chunk):
    """Repeats of every marker: quadratic work on these would take minutes."""
    long_text = chunk * (1_000_000 // len(chunk))
    began = time.monotonic()
    scrub_text(long_text)
    assert time.monotonic() - began < 5


def test_tracebacks_are_scrubbed_too():
    logger, handler = _capture("app.test_log_redaction.traceback")
    try:
        try:
            raise ValueError("no reply for sam.q@example.org at https://api.example.com/x?key=zz-secret")
        except ValueError as error:
            logger.error(f"Job failed: {error}", exc_info=True)
    finally:
        logger.removeHandler(handler)
    line = logging.Formatter("%(levelname)s %(message)s").format(handler.records[0])
    assert "Traceback (most recent call last)" in line and "ValueError: no reply" in line
    assert "sam.q" not in line and "zz-secret" not in line
    assert line.count("ValueError: no reply for s***@example.org at https://api.example.com/x?[redacted]") == 1


def test_error_and_api_logs_are_scrubbed_when_written(db):
    message = "failed for sam.q@example.org: https://b.s3.amazonaws.com/a/zz-name.mp3?X-Amz-Signature=zz-sig"
    try:
        raise ValueError(message)
    except ValueError as error:
        DatabaseErrorLogger(db).log_error("tests.log_redaction", str(error), exception=error)
    row = db.query(ErrorLog).filter(ErrorLog.source == "tests.log_redaction").one()
    try:
        assert row.message == "failed for s***@example.org: https://b.s3.amazonaws.com/[redacted]"
        assert "Traceback" in row.stack_trace and "ValueError" in row.stack_trace
        assert "sam.q" not in row.stack_trace and "zz-" not in row.stack_trace
    finally:
        db.delete(row)
        db.commit()
    assert ApiLog(error_message=message).error_message == scrub_text(message) != message


def test_storage_keys_in_logs_never_show_a_file_name():
    generated = "prod/audio/1/20261213_101500_0b9f6a52-3f0a-4c39-9d55-0c2f3a1b7e11.original.m4a"
    assert loggable_key(generated) == generated
    assert loggable_key("prod/audio/1/20261101_101500_0b9f6a52_zz-visit.mp3") == "prod/audio/1/[redacted]"
    for key in build_audio_keys("1", ".m4a"):
        assert loggable_key(key) == key


def test_a_model_reply_that_is_not_json_is_not_logged(monkeypatch, caplog):
    async def not_json(*_args, **_kwargs):
        return "zz-synthetic reply about the document"

    monkeypatch.setattr(openai_service, "_create_chat_completion", not_json)
    with caplog.at_level(logging.DEBUG):
        document = asyncio.run(openai_service.categorize_document(
            filename="a.txt", content_type="text/plain", document_url=None, extracted_text="text"))
        recording = asyncio.run(openai_service.categorize_audio_recording("text"))
    assert document["category"] and recording["category"]
    assert caplog.text.count("categorization response (37 chars)") == 2
    assert "zz-synthetic" not in caplog.text


def test_redact_query_keeps_names_and_safe_values():
    assert redact_query("/api/auth/verify-email?token=synthetic-secret") == "/api/auth/verify-email?token=[redacted]"
    assert (
        redact_query("/api/journal/abc?search=chemo+side+effects&limit=20&offset=0")
        == "/api/journal/abc?search=[redacted]&limit=20&offset=0"
    )
    assert redact_query("/api/health") == "/api/health"


def test_app_log_lines_mask_email_addresses():
    logger, handler = _capture("app.test_log_redaction")
    try:
        logger.info(f"Invitation email sent successfully to {'pat@example.com'}")
        logger.info("Verification email resent to: %s", "sam.q@example.org")
        logger.info("Nothing personal, %d items", 3)
    finally:
        logger.removeHandler(handler)
    messages = [r.getMessage() for r in handler.records]
    assert messages == [
        "Invitation email sent successfully to p***@example.com",
        "Verification email resent to: s***@example.org",
        "Nothing personal, 3 items",
    ]


def test_access_log_redacts_query_values_and_still_formats():
    logger, handler = _capture("uvicorn.access")
    try:
        logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "10.0.0.1:5000", "GET", "/api/auth/verify-email?token=abc123", "1.1", 200,
        )
    finally:
        logger.removeHandler(handler)
    line = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s').format(handler.records[0])
    assert "abc123" not in line
    assert "/api/auth/verify-email?token=[redacted]" in line


def test_filling_in_a_talk_card_does_not_mark_it_edited(client, db, alice):
    card = Conversation(session_id=alice.session_id, role=MessageRole.ASSISTANT, content="Saving…")
    db.add(card)
    db.commit()

    talk_session_service._update_card(card.id, alice.session_id, "Talk conversation (24 sec).", {"kind": "talk_summary"})

    db.refresh(card)
    assert card.content == "Talk conversation (24 sec)."
    assert card.updated_at is None


def test_a_user_edit_still_marks_the_message_edited(client, db, alice):
    message = Conversation(session_id=alice.session_id, role=MessageRole.USER, content="First draft")
    db.add(message)
    db.commit()

    response = client.patch(
        f"/api/conversation/{message.id}",
        json={"content": "Second draft"},
        headers=alice.auth_headers(client),
    )
    assert response.status_code == 200, response.text
    assert response.json()["updated_at"] is not None
