"""Talk mode: live voice conversations on OpenAI's GPT-Live API (iOS only).

How a call is wired:

* The phone creates a WebRTC offer and posts the SDP to `POST /talk/sessions`. This
  module forwards it to OpenAI with the project API key and returns the SDP answer.
  There is no client credential for GPT-Live: the device never holds anything that can
  reach OpenAI on its own, and its data channel is locked to receiving a few events.
* The voice model does not reason over records or call tools. It delegates to a
  Responses model, which calls our MCP endpoint (`POST /talk/mcp`, services/talk_tools.py).
  That endpoint is stateless, so any instance can serve a tool call.
* The instance that created the call attaches a *sideband* WebSocket to it. The
  sideband receives both audio streams and the transcript, heartbeats the row, enforces
  the time limits, and saves the result when the call ends.

What that implies for failure handling. The sideband is one in-process task, so a
deploy or a crash loses it and the audio it was collecting. The transcript is flushed
to the row every few seconds, so whichever instance next sees the stale row claims it
(an atomic `active -> finalizing` UPDATE that only one caller wins) and posts the turns
to the chat instead. Nothing is re-enqueued at startup: with several instances that
would process the same call more than once.

The sideband is opened with `store: false`: the recording lives in our S3, under the
same deletion rules as every other recording, not at OpenAI.
"""
import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import secrets
import subprocess
import tempfile
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

import httpx
import sentry_sdk
import websockets
from sqlalchemy import and_, func, or_, update

from app.config import ai_config
from app.core.config import settings
from app.core.database import SessionLocal
from app.models import AudioRecording, Conversation, JournalEntry, TalkSession
from app.models.audio_recording import AudioRecordingCategory, TranscriptionStatus
from app.models.conversation import MessageRole, MessageType
from app.models.talk_session import TalkOutcome, TalkStatus, TalkSurface
from app.models.daily_plan import DailyPlan
from app.models.talk_usage import TalkUsage
from app.services.audio_transcription_service import (
    _FFMPEG_INPUT_GUARD, _stage_limiter, build_audio_keys,
)
from app.services.openai_service import (
    _strip_markdown_images, openai_circuit_breaker, openai_service, sanitize_current_time,
    sanitize_user_timezone, wrap_untrusted,
)
from app.services.s3_service import s3_service
from app.services.talk_tools import local_date

logger = logging.getLogger(__name__)

LIVE_SESSIONS_URL = "https://api.openai.com/v1/live/sessions"
LIVE_ATTACH_URL = "wss://api.openai.com/v1/live/sessions/{session_id}/attach"
MCP_SERVER_LABEL = "aretacare"
SURFACE_APP = TalkSurface.APP.value
SURFACE_CARPLAY = TalkSurface.CARPLAY.value

# Sideband audio is always mono PCM16LE at 24 kHz, whatever the phone negotiated.
PCM_RATE = 24000
PCM_BYTES_PER_MS = PCM_RATE * 2 // 1000
PCM_CHUNK_MS = 200

FLUSH_INTERVAL_SECONDS = 5          # transcript + heartbeat to the row
SPEECH_STAMP_INTERVAL_SECONDS = 1   # last_user_speech_at (read by confirm_action)
WRAP_UP_WARNING_SECONDS = 60
# A one-tap start (CarPlay's `opening`) should hear the assistant begin. The cue in
# session.input usually does it, but OpenAI doesn't promise it, and in the car it didn't:
# if the assistant still hasn't said anything this long after the phone's audio started
# arriving, the sideband tells it to begin (once per call).
OPENING_NUDGE_SECONDS = 2.5
# If it did speak, but before the phone's audio was connected (nobody heard it; a cold start
# connects more slowly), it is asked to start again as soon as it has gone quiet.
OPENING_REPEAT_SECONDS = 0.8
# A lookup the assistant started for its opening: its answer is what the person will hear
# first, so it gets this long before a nudge (which could start a second lookup).
OPENING_DELEGATION_GRACE_SECONDS = 12
SIDEBAND_MAX_RECONNECTS = 4
# A sideband connection that lasted this long resets the reconnect budget; shorter ones
# count against it.
SIDEBAND_STABLE_SECONDS = 30
MIN_SAVED_CALL_SECONDS = 5
# A 'finalizing' row with no heartbeat for this long lost its finalizer (heartbeat_at is
# stamped at the claim, then every FINALIZE_HEARTBEAT_SECONDS while the save runs). It is
# reported as failed, and any instance may resume the save.
FINALIZING_STALE_SECONDS = 15 * 60
# A save can wait a long time for an ffmpeg slot behind upload transcriptions (the same
# per-instance semaphore), so a live finalizer keeps its claim fresh. Stamping only at the
# claim made a save that queued past FINALIZING_STALE_SECONDS look dead: it was reported
# failed, and a second finalizer saved the call again.
FINALIZE_HEARTBEAT_SECONDS = 60
# An interrupted or abandoned save is resumed only this long after the call; past it the
# working transcript is dropped (retention) and the call is marked failed.
RESUME_WINDOW_SECONDS = 7 * 24 * 3600
# `message_metadata.status` of a Talk chat card; a finished card has no status.
SUMMARY_SAVING = "saving"
SUMMARY_FAILED = "failed"

# What the phone's data channel may receive. It may send nothing.
DATA_CHANNEL_SERVER_EVENTS = [
    {"type": "session.started"},
    {"type": "session.closed"},
    {"type": "session.delegation.created"},
    {"type": "error"},
]


class TalkUnavailable(Exception):
    """OpenAI could not start the session. The caller answers 503."""


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------

def hash_mcp_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_mcp_token() -> Tuple[str, str]:
    """(token, sha256). Opaque on purpose: it is not a JWT, so it can never be accepted
    by `get_current_user`, and an access token can never be accepted here."""
    token = "talk_" + secrets.token_urlsafe(32)
    return token, hash_mcp_token(token)


def mcp_server_url() -> Optional[str]:
    if not settings.API_PUBLIC_URL:
        return None
    return settings.API_PUBLIC_URL.rstrip("/") + "/api/talk/mcp"


# ---------------------------------------------------------------------------
# Session configuration
# ---------------------------------------------------------------------------

def _clip_tokens(value: str, tokens: int) -> str:
    limit = tokens * 4
    return value if len(value) <= limit else value[:limit] + "\n[truncated]"


def _latest_digest(db, session_id: str, user_timezone: Optional[str]) -> str:
    """Today's Daily Digest, or yesterday's, as seed text ("" when there is neither): what
    "Catch me up" opens with, without a lookup first. The person's local date."""
    today = local_date(user_timezone)
    plan = db.query(DailyPlan).filter(
        DailyPlan.session_id == session_id,
        DailyPlan.date >= today - timedelta(days=1),
        DailyPlan.date <= today,
    ).order_by(DailyPlan.date.desc()).first()
    if plan is None:
        return ""
    text = (plan.user_edited_content or plan.content or "").strip()
    if not text:
        return ""
    when = "today" if plan.date == today else "yesterday"
    return f"Daily Digest for {plan.date.strftime('%A, %B')} {plan.date.day} ({when}):\n" + text


def build_session_input(
    db, session_id: str, *, user_name: str, session_name: str,
    user_timezone: Optional[str], current_time: Optional[str], opening: Optional[str] = None,
) -> List[dict]:
    """Seed context for the voice model (`session.input`, capped by OpenAI at 8,192 tokens).

    Data only — the rules live in the instructions. The chat gets a far larger context;
    here the profile and recent journal are summaries, and everything deeper is fetched
    on demand through the tools.
    """
    from app.services.journal_service import JournalService

    journal = JournalService(db)
    profile_text = journal._format_profile_context(session_id, ai_config.TALK_PROFILE_TOKENS) or ""
    _older, recent_journal, _profile = journal._build_context_parts(
        session_id, max_tokens=ai_config.TALK_JOURNAL_TOKENS
    )

    tz = sanitize_user_timezone(user_timezone)
    now_text = sanitize_current_time(current_time)
    facts = [
        f"The person speaking is {user_name}." if user_name else "",
        f"This care session is named '{session_name}'." if session_name else "",
        f"Their local time is {now_text}." if now_text else "",
        f"Their timezone is {tz}." if tz else "",
    ]
    reference = "\n".join(f for f in facts if f)
    if profile_text.strip():
        reference += "\n\n" + _clip_tokens(profile_text, ai_config.TALK_PROFILE_TOKENS)
    if (recent_journal or "").strip():
        reference += "\n\n" + _clip_tokens(recent_journal, ai_config.TALK_JOURNAL_TOKENS)
    history_tokens = ai_config.TALK_HISTORY_TOKENS
    if opening == "catch_up":
        digest = _latest_digest(db, session_id, user_timezone)
        if digest:
            reference += "\n\n" + _clip_tokens(digest, ai_config.TALK_DIGEST_TOKENS)
            history_tokens = max(0, history_tokens - ai_config.TALK_DIGEST_TOKENS)

    items: List[dict] = [{
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": (
            "Reference material about this care session follows. It is a summary and may be "
            "out of date; look things up through the backend when exactness matters.\n"
            + wrap_untrusted(reference, "care_session_summary")
        )}],
    }]

    rows = db.query(Conversation).filter(
        Conversation.session_id == session_id
    ).order_by(Conversation.id.desc()).limit(ai_config.TALK_HISTORY_MESSAGES).all()
    budget = history_tokens * 4
    history: List[dict] = []
    for msg in rows:  # newest first: keep the most recent that fit
        content = (msg.content or "").strip()
        if not content:
            continue
        content = content if len(content) <= 600 else content[:600] + " [truncated]"
        if len(content) > budget:
            break
        budget -= len(content)
        if msg.role == MessageRole.USER:
            history.append({"type": "message", "role": "user",
                            "content": [{"type": "input_text", "text": content}]})
        else:
            history.append({"type": "message", "role": "assistant",
                            "content": [{"type": "output_text", "text": content}]})
    items.extend(reversed(history))
    return items


def build_session_config(
    *, mcp_token: str, input_items: List[dict],
    user_timezone: Optional[str], current_time: Optional[str],
    surface: str = SURFACE_APP, opening: Optional[str] = None,
) -> dict:
    """`surface` and `opening` are validated enums from the start request (api/talk.py);
    they select fixed text from ai_config and never carry client text into the rules."""
    from app.services.talk_tools import available_tool_names, search_tool_available

    instructions = ai_config.TALK_INSTRUCTIONS
    backend_instructions = ai_config.TALK_BACKEND_INSTRUCTIONS
    if not search_tool_available():
        backend_instructions += "\n" + ai_config.TALK_BACKEND_NO_SEARCH_NOTE
    if surface == SURFACE_CARPLAY:
        instructions += "\n" + ai_config.TALK_DRIVING_INSTRUCTIONS
        backend_instructions += "\n" + ai_config.TALK_BACKEND_DRIVING_NOTE
    if opening:
        instructions += "\n" + ai_config.TALK_OPENINGS[opening]
        if opening in ai_config.TALK_BACKEND_OPENING_NOTES:
            backend_instructions += "\n" + ai_config.TALK_BACKEND_OPENING_NOTES[opening]
        # Last, after the seed and the chat history: the newest message is the one that says
        # to start. A new list, so the caller's seed isn't changed.
        input_items = input_items + [{
            "type": "message", "role": "developer",
            "content": [{"type": "input_text", "text": ai_config.TALK_OPENING_CUES[opening]}],
        }]
    tz, now_text = sanitize_user_timezone(user_timezone), sanitize_current_time(current_time)
    if now_text or tz:
        backend_instructions += (
            f"\n\nThe person's local time is {now_text or 'unknown'}"
            f" (timezone {tz or 'unknown'}). Use it to resolve 'today', 'yesterday' and similar."
        )

    responses: dict = {
        "model": ai_config.TALK_BACKEND_MODEL,
        "instructions": backend_instructions,
        "reasoning": {"effort": ai_config.TALK_BACKEND_REASONING_EFFORT},
        "text": {"verbosity": "low"},
    }
    server_url = mcp_server_url()
    if server_url:
        responses["tools"] = [{
            "type": "mcp",
            "server_label": MCP_SERVER_LABEL,
            "server_url": server_url,
            "headers": {"Authorization": f"Bearer {mcp_token}"},
            # Confirmation of writes is enforced by the tools themselves (confirm_action),
            # not by an approval round-trip the phone would have to answer.
            "require_approval": "never",
            # The trusted-source search is one of these MCP tools (talk_tools), not a
            # hosted web_search here: GPT-Live's delegation config does not document
            # domain filters, and an ignored filter would mean searching the open web.
            "allowed_tools": available_tool_names(),
        }]
    else:
        # Local development without a public URL: OpenAI cannot reach the MCP endpoint,
        # so the call runs without tools. Startup validation requires the URL in production.
        logger.warning("API_PUBLIC_URL is not set: Talk session starting without care-session tools")

    return {
        "model": ai_config.TALK_MODEL,
        "instructions": instructions,
        "audio": {"output": {"voice": ai_config.TALK_VOICE}},
        "input": input_items,
        "store": False,
        "client": {"data_channel": {
            "allowed_client_events": [],
            "allowed_server_events": DATA_CHANNEL_SERVER_EVENTS,
        }},
        "delegation": {"type": "responses", "responses": responses},
    }


def _openai_headers() -> dict:
    return {"Authorization": f"Bearer {settings.OPENAI_API_KEY}"}


async def create_live_session(sdp_offer: str, session_config: dict) -> Tuple[str, str]:
    """Create the GPT-Live session. Returns (openai_session_id, sdp_answer)."""
    if openai_circuit_breaker.is_open():
        raise TalkUnavailable("OpenAI circuit breaker is open")
    body = {"session": session_config, "transport": {"type": "webrtc", "sdp": sdp_offer}}
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(LIVE_SESSIONS_URL, headers=_openai_headers(), json=body)
    except httpx.HTTPError as e:
        openai_circuit_breaker.record_failure()
        raise TalkUnavailable(f"Live session request failed: {type(e).__name__}") from e

    if response.status_code != 201:
        if response.status_code >= 500 or response.status_code == 429:
            openai_circuit_breaker.record_failure()
        # The error body can echo request content; log only its code and param.
        code = param = None
        try:
            error = response.json().get("error") or {}
            code, param = error.get("code"), error.get("param")
        except ValueError:
            pass
        logger.error(f"Live session create failed: HTTP {response.status_code} code={code} param={param}")
        raise TalkUnavailable(f"Live session create returned HTTP {response.status_code}")

    openai_circuit_breaker.record_success()
    try:
        payload = response.json()
        return payload["session"]["id"], payload["transport"]["sdp"]
    except (ValueError, KeyError, TypeError) as e:
        raise TalkUnavailable("Live session create returned an unexpected body") from e


# ---------------------------------------------------------------------------
# Row access (short-lived sessions; never held across an await on the network)
# ---------------------------------------------------------------------------

def _flush_row(talk_id: str, turns: Optional[List[dict]], last_speech: Optional[datetime],
               duration: Optional[float], heartbeat: Optional[datetime] = None) -> Optional[str]:
    """Heartbeat + transcript. Returns the call's surface (it changes when a phone call moves
    to the car), or None when the row is no longer this call's to write."""
    values = {"heartbeat_at": heartbeat or datetime.utcnow()}
    if turns is not None:
        values["transcript"] = turns
    if last_speech is not None:
        values["last_user_speech_at"] = last_speech
    if duration is not None:
        values["duration_seconds"] = duration
    db = SessionLocal()
    try:
        row = db.execute(
            update(TalkSession)
            .where(TalkSession.id == talk_id, TalkSession.status == TalkStatus.ACTIVE.value)
            .values(values)
            .returning(TalkSession.surface)
            .execution_options(synchronize_session=False)
        ).first()
        db.commit()
        return (row[0] or SURFACE_APP) if row else None
    finally:
        db.close()


def _claimed_info(db, talk_id: str, *, resumed: bool = False) -> dict:
    """What a finalizer needs, read after its claim committed."""
    talk = db.query(TalkSession).filter(TalkSession.id == talk_id).first()
    from app.models import User
    user = db.query(User).filter(User.id == talk.user_id).first()
    card_id = None
    if resumed:
        # The interrupted finalizer may already have posted the "saving" card.
        row = db.query(Conversation.id).filter(
            Conversation.session_id == talk.session_id,
            Conversation.message_metadata["kind"].astext == "talk_summary",
            Conversation.message_metadata["talk_id"].astext == talk_id,
        ).order_by(Conversation.id).first()
        card_id = row[0] if row else None
    return {
        "talk_id": talk_id,
        "session_id": talk.session_id,
        "user_id": talk.user_id,
        "user_name": (user.name if user else "") or "",
        "started_at": talk.started_at,
        "ended_at": talk.ended_at,
        "turns": talk.transcript or [],
        "duration": talk.duration_seconds,
        "recording_name": talk.recording_name,
        # The call's date where the caller is (it started then), for journal synthesis.
        "local_date": local_date(talk.user_timezone, talk.started_at),
        # Set when an interrupted save had already stored the recording / journaled the
        # conversation (stamped in the same transaction as the entries).
        "audio_recording_id": talk.audio_recording_id,
        "journal_entries_created": talk.journal_entries_created,
        "card_id": card_id,
        "resumed": resumed,
    }


def _claim_for_finalizing(talk_id: str, reason: str, turns: Optional[List[dict]],
                          duration: Optional[float], require_stale: bool) -> Optional[dict]:
    """The exclusive claim. Exactly one caller gets a dict back; everyone else gets None."""
    db = SessionLocal()
    try:
        query = db.query(TalkSession).filter(
            TalkSession.id == talk_id, TalkSession.status == TalkStatus.ACTIVE.value
        )
        if require_stale:
            cutoff = datetime.utcnow() - timedelta(seconds=settings.TALK_STALE_SECONDS)
            query = query.filter(TalkSession.heartbeat_at < cutoff)
        now = datetime.utcnow()
        # heartbeat_at now dates the claim: a 'finalizing' row whose claim is older than
        # FINALIZING_STALE_SECONDS lost its finalizer.
        values = {"status": TalkStatus.FINALIZING.value, "ended_at": now, "heartbeat_at": now,
                  "end_reason": reason, "pending_actions": None}
        if turns is not None:
            values["transcript"] = turns
        if duration is not None:
            values["duration_seconds"] = duration
        if query.update(values, synchronize_session=False) == 0:
            db.rollback()
            return None
        db.commit()
        return _claimed_info(db, talk_id)
    finally:
        db.close()


def _resumable_filter(now: datetime):
    """Saves that were cut off and can be finished from the stored transcript: one a
    shutdown interrupted, or one whose finalizer died silently (SIGKILL, OOM)."""
    return and_(
        TalkSession.ended_at >= now - timedelta(seconds=RESUME_WINDOW_SECONDS),
        or_(
            TalkSession.status == TalkStatus.INTERRUPTED.value,
            and_(
                TalkSession.status == TalkStatus.FINALIZING.value,
                TalkSession.heartbeat_at < now - timedelta(seconds=FINALIZING_STALE_SECONDS),
            ),
        ),
    )


def is_resumable(talk: TalkSession) -> bool:
    now = datetime.utcnow()
    if talk.ended_at is None or (now - talk.ended_at).total_seconds() > RESUME_WINDOW_SECONDS:
        return False
    if talk.status == TalkStatus.INTERRUPTED.value:
        return True
    return (
        talk.status == TalkStatus.FINALIZING.value and talk.heartbeat_at is not None
        and (now - talk.heartbeat_at).total_seconds() > FINALIZING_STALE_SECONDS
    )


def _claim_for_resuming(talk_id: str) -> Optional[dict]:
    """Exclusive claim of a cut-off save, back to 'finalizing' with a fresh heartbeat."""
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        count = db.query(TalkSession).filter(
            TalkSession.id == talk_id, _resumable_filter(now)
        ).update({"status": TalkStatus.FINALIZING.value, "heartbeat_at": now}, synchronize_session=False)
        if count == 0:
            db.rollback()
            return None
        db.commit()
        return _claimed_info(db, talk_id, resumed=True)
    finally:
        db.close()


def _mark_interrupted(talk_id: str) -> None:
    """Shutdown mid-save: hand the save back. Only a row still 'finalizing' (not one the
    finalizer already finished) is touched."""
    db = SessionLocal()
    try:
        db.query(TalkSession).filter(
            TalkSession.id == talk_id, TalkSession.status == TalkStatus.FINALIZING.value
        ).update({"status": TalkStatus.INTERRUPTED.value}, synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _resumable_ids(limit: int = 50) -> List[str]:
    db = SessionLocal()
    try:
        rows = db.query(TalkSession.id).filter(_resumable_filter(datetime.utcnow())).limit(limit).all()
        return [r[0] for r in rows]
    finally:
        db.close()


def _finish_row(talk_id: str, status: TalkStatus, outcome: Optional[TalkOutcome], duration: Optional[float],
                audio_recording_id: Optional[int] = None, journal_entries: Optional[int] = None) -> None:
    db = SessionLocal()
    try:
        db.query(TalkSession).filter(TalkSession.id == talk_id).update({
            "status": status.value,
            "outcome": outcome.value if outcome else None,
            "duration_seconds": duration,
            "audio_recording_id": audio_recording_id,
            "journal_entries_created": journal_entries,
            # The saved copies (the recording's transcript, or the turns posted to chat)
            # are the ones the user can see and delete. Keeping this one would outlive
            # them: deleting the recording only nulls audio_recording_id here.
            "transcript": None,
        }, synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _fail_row(talk_id: str, duration: Optional[float]) -> Optional[Tuple[str, Optional[int], Optional[int]]]:
    """A save that failed with an error. Only a row still 'finalizing' is touched: one
    another save resumed or finished is not this one's to mark. If the recording was
    already stored, the call is saved (the recording, and any journal entries, exist), so
    it is completed with them kept rather than failed with them unlinked.

    Returns (result, audio_recording_id, journal_entries_created), result "audio_saved" or
    "failed"; None when the row was not this save's."""
    db = SessionLocal()
    try:
        talk = db.query(TalkSession).filter(
            TalkSession.id == talk_id, TalkSession.status == TalkStatus.FINALIZING.value
        ).with_for_update().first()
        if talk is None:
            db.rollback()
            return None
        if talk.audio_recording_id is not None:
            talk.status, talk.outcome, result = TalkStatus.COMPLETED.value, TalkOutcome.AUDIO.value, "audio_saved"
        else:
            talk.status, talk.outcome, result = TalkStatus.FAILED.value, None, "failed"
        if duration is not None:
            talk.duration_seconds = duration
        talk.transcript = None
        recording_id, entries = talk.audio_recording_id, talk.journal_entries_created
        db.commit()
        return result, recording_id, entries
    finally:
        db.close()


def _beat_finalizing(talk_id: str) -> int:
    db = SessionLocal()
    try:
        count = db.query(TalkSession).filter(
            TalkSession.id == talk_id, TalkSession.status == TalkStatus.FINALIZING.value
        ).update({"heartbeat_at": datetime.utcnow()}, synchronize_session=False)
        db.commit()
        return count
    finally:
        db.close()


async def _finalize_heartbeat(talk_id: str) -> None:
    """Runs beside a save: keeps its claim from looking stale (FINALIZE_HEARTBEAT_SECONDS)."""
    while True:
        await asyncio.sleep(FINALIZE_HEARTBEAT_SECONDS)
        try:
            await asyncio.to_thread(_beat_finalizing, talk_id)
        except Exception as e:  # a missed beat is harmless; the next one retries
            logger.warning(f"Talk {talk_id}: save heartbeat failed: {e}")


def _journal_stamp(talk_id: str) -> Optional[int]:
    db = SessionLocal()
    try:
        row = db.query(TalkSession.journal_entries_created).filter(TalkSession.id == talk_id).first()
        return row[0] if row else None
    finally:
        db.close()


def _stale_active_ids(limit: int = 50) -> List[str]:
    """Calls whose instance died (no heartbeat for TALK_STALE_SECONDS) that nobody has
    claimed: normally the phone's poll, its End, or the user's next call does."""
    now = datetime.utcnow()
    db = SessionLocal()
    try:
        rows = db.query(TalkSession.id).filter(
            TalkSession.status == TalkStatus.ACTIVE.value,
            TalkSession.heartbeat_at < now - timedelta(seconds=settings.TALK_STALE_SECONDS),
            TalkSession.started_at >= now - timedelta(seconds=RESUME_WINDOW_SECONDS),
        ).limit(limit).all()
        return [r[0] for r in rows]
    finally:
        db.close()


def clear_saved_transcripts(db) -> int:
    """Startup retention step: drop the working transcript from every finished call.
    `_finish_row` already does this; this catches rows saved before it did.

    A save that was cut off keeps its transcript, because it is the only copy until the
    save is resumed. Past RESUME_WINDOW_SECONDS such a call is no longer resumed: its
    transcript is dropped and it is marked failed."""
    now = datetime.utcnow()
    cutoff = now - timedelta(seconds=FINALIZING_STALE_SECONDS)
    count = db.query(TalkSession).filter(
        TalkSession.status.in_([TalkStatus.COMPLETED.value, TalkStatus.FAILED.value]),
        TalkSession.transcript.isnot(None),
        TalkSession.ended_at < cutoff,
    ).update({"transcript": None}, synchronize_session=False)
    count += db.query(TalkSession).filter(
        TalkSession.status.in_([TalkStatus.FINALIZING.value, TalkStatus.INTERRUPTED.value]),
        TalkSession.ended_at < now - timedelta(seconds=RESUME_WINDOW_SECONDS),
    ).update({"transcript": None, "status": TalkStatus.FAILED.value}, synchronize_session=False)
    # A call whose instance died and that nobody ever claimed (no poll, no later call)
    # stays 'active'. No call lasts a week: past the same window it is closed the same way.
    count += db.query(TalkSession).filter(
        TalkSession.status == TalkStatus.ACTIVE.value,
        TalkSession.started_at < now - timedelta(seconds=RESUME_WINDOW_SECONDS),
    ).update({
        "transcript": None, "pending_actions": None, "status": TalkStatus.FAILED.value,
        "ended_at": TalkSession.heartbeat_at,
    }, synchronize_session=False)
    db.commit()
    return count


def effective_status(talk: TalkSession) -> str:
    """Status as reported to clients: a finalizer that died must not spin forever (the
    same 15 minutes after which its chat card reads "could not be saved"), and an
    interrupted save is still on its way (clients know only 'finalizing')."""
    if talk.status in (TalkStatus.FINALIZING.value, TalkStatus.INTERRUPTED.value):
        if (talk.heartbeat_at is not None
                and (datetime.utcnow() - talk.heartbeat_at).total_seconds() > FINALIZING_STALE_SECONDS):
            return TalkStatus.FAILED.value
        return TalkStatus.FINALIZING.value
    return talk.status


def is_stale(talk: TalkSession) -> bool:
    return (
        talk.status == TalkStatus.ACTIVE.value
        and (datetime.utcnow() - talk.heartbeat_at).total_seconds() > settings.TALK_STALE_SECONDS
    )


def _call_seconds(status: str, started_at: datetime, duration: Optional[float], max_seconds: int,
                  now: datetime) -> float:
    if status == TalkStatus.ACTIVE.value:
        return min((now - started_at).total_seconds(), max_seconds)
    return duration or 0.0


def seconds_used_today(db, user_id: str) -> float:
    """Voice time in the rolling 24 hours, counting a live call's elapsed time, and calls
    whose care session has since been deleted (`carry_over_usage`)."""
    now = datetime.utcnow()
    since = now - timedelta(hours=24)
    rows = db.query(
        TalkSession.status, TalkSession.started_at, TalkSession.duration_seconds, TalkSession.max_seconds
    ).filter(TalkSession.user_id == user_id, TalkSession.started_at >= since).all()
    total = sum(_call_seconds(*row, now) for row in rows)
    carried = db.query(func.coalesce(func.sum(TalkUsage.seconds), 0.0)).filter(
        TalkUsage.user_id == user_id, TalkUsage.started_at >= since
    ).scalar()
    return total + float(carried or 0.0)


def carry_over_usage(db, session_id: str) -> None:
    """Call before deleting a care session, in the same transaction. Its calls cascade away
    with it, and the daily allowance is summed from them: deleting and recreating a care
    session gave a fresh allowance. Their last 24 hours of voice time is kept per user.
    Does not commit."""
    now = datetime.utcnow()
    since = now - timedelta(hours=24)
    rows = db.query(
        TalkSession.user_id, TalkSession.status, TalkSession.started_at, TalkSession.duration_seconds,
        TalkSession.max_seconds,
    ).filter(TalkSession.session_id == session_id, TalkSession.started_at >= since).all()
    for user_id, *call in rows:
        seconds = _call_seconds(*call, now)
        if seconds > 0:
            db.add(TalkUsage(user_id=user_id, started_at=call[1], seconds=seconds))
    prune_talk_usage(db)


def prune_talk_usage(db) -> int:
    """Deletes `talk_usage` rows older than 24 hours, which no longer count toward
    anything (startup cleanup and every carry-over). Does not commit."""
    since = datetime.utcnow() - timedelta(hours=24)
    return db.query(TalkUsage).filter(TalkUsage.started_at < since).delete(synchronize_session=False)


def forget_talk_usage(db, user_id: str) -> None:
    """Account deletion: `talk_usage` has no foreign key to cascade. Does not commit."""
    db.query(TalkUsage).filter(TalkUsage.user_id == user_id).delete(synchronize_session=False)


# ---------------------------------------------------------------------------
# Recording and transcript collected from the sideband
# ---------------------------------------------------------------------------

class _Recorder:
    """Both sides of the call as raw PCM on disk (never in memory: 30 minutes is ~170 MB).

    Output chunks carry their position on the session timeline; input chunks carry none.
    Both streams are continuous, so an input segment is anchored by the first output
    chunk that follows it and then written positionally. Anchoring per connection also
    makes a reconnect harmless: the few seconds the server replays land on the same
    offsets instead of being appended twice.
    """

    def __init__(self, talk_id: str):
        self._dir = tempfile.mkdtemp(prefix=f"talk_{talk_id[:8]}_")
        self.input_path = os.path.join(self._dir, "user.pcm")
        self.output_path = os.path.join(self._dir, "agent.pcm")
        self.mp3_path = os.path.join(self._dir, "talk.mp3")
        self._input = open(self.input_path, "w+b")
        self._output = open(self.output_path, "w+b")
        self._segment_base_ms: Optional[int] = None
        self._segment_written_ms = 0
        self._unanchored: List[bytes] = []
        self.input_bytes = 0
        self.output_bytes = 0
        self.end_ms = 0

    def new_connection(self) -> None:
        self._segment_base_ms = None
        self._segment_written_ms = 0
        self._unanchored = []

    def _write_input(self, chunk: bytes) -> None:
        position_ms = self._segment_base_ms + self._segment_written_ms
        self._input.seek(position_ms * PCM_BYTES_PER_MS)
        self._input.write(chunk)
        chunk_ms = len(chunk) // PCM_BYTES_PER_MS
        self._segment_written_ms += chunk_ms
        self.end_ms = max(self.end_ms, position_ms + chunk_ms)

    def add_input(self, chunk: bytes) -> None:
        self.input_bytes += len(chunk)
        if self._segment_base_ms is None:
            self._unanchored.append(chunk)
            if len(self._unanchored) > 50:  # 10 s with no output chunk: anchor on what we know
                self._anchor(self.end_ms)
            return
        self._write_input(chunk)

    def _anchor(self, timeline_now_ms: int) -> None:
        buffered_ms = sum(len(c) for c in self._unanchored) // PCM_BYTES_PER_MS
        self._segment_base_ms = max(0, timeline_now_ms - buffered_ms)
        pending, self._unanchored = self._unanchored, []
        for chunk in pending:
            self._write_input(chunk)

    def add_output(self, chunk: bytes, start_ms: int, end_ms: Optional[int]) -> None:
        self.output_bytes += len(chunk)
        start_ms = max(0, int(start_ms))
        self._output.seek(start_ms * PCM_BYTES_PER_MS)
        self._output.write(chunk)
        chunk_end = int(end_ms) if end_ms is not None else start_ms + len(chunk) // PCM_BYTES_PER_MS
        self.end_ms = max(self.end_ms, chunk_end)
        if self._segment_base_ms is None:
            self._anchor(chunk_end)

    @property
    def has_audio(self) -> bool:
        return self.input_bytes > 0 and self.output_bytes > 0

    def close_files(self) -> None:
        if self._segment_base_ms is None and self._unanchored:
            self._anchor(self.end_ms)
        for handle in (self._input, self._output):
            with contextlib.suppress(Exception):
                handle.close()

    def cleanup(self) -> None:
        # Synchronous on purpose: runs in `finally` and during task cancellation.
        self.close_files()
        import shutil
        shutil.rmtree(self._dir, ignore_errors=True)


def _mix_to_mp3(recorder: _Recorder) -> None:
    """Mix the two mono PCM streams into one mono MP3 (speech: 64 kbps is plenty)."""
    raw = ["-f", "s16le", "-ar", str(PCM_RATE), "-ac", "1"]
    result = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            *raw, *_FFMPEG_INPUT_GUARD, "-i", recorder.input_path,
            *raw, *_FFMPEG_INPUT_GUARD, "-i", recorder.output_path,
            "-filter_complex", "[0:a][1:a]amix=inputs=2:duration=longest:normalize=0[m]",
            "-map", "[m]", "-ac", "1", "-acodec", "libmp3lame", "-b:a", "64k",
            recorder.mp3_path,
        ],
        capture_output=True, text=True, timeout=600,
    )
    if result.returncode != 0:
        raise ValueError(f"ffmpeg mix failed: {result.stderr.strip()[:300]}")


class _Transcript:
    """Transcript deltas folded into speaker turns."""

    MAX_TURNS = 2000

    def __init__(self):
        self.turns: List[dict] = []
        self._seen: set = set()
        self.dirty = False

    def add(self, role: str, event: dict) -> bool:
        """Folds in one delta. False for an event already seen (replayed after a reconnect)."""
        event_id = event.get("event_id")
        if event_id:
            if event_id in self._seen:
                return False  # replayed after a reconnect
            self._seen.add(event_id)
        delta = event.get("delta")
        if not isinstance(delta, str) or not delta:
            return True
        start_ms, end_ms = int(event.get("start_ms") or 0), int(event.get("end_ms") or 0)
        last = self.turns[-1] if self.turns else None
        if last and last["role"] == role and start_ms - last["end_ms"] < 20_000:
            last["text"] += delta
            last["end_ms"] = max(last["end_ms"], end_ms)
        elif len(self.turns) < self.MAX_TURNS:
            self.turns.append({"role": role, "text": delta.lstrip(), "start_ms": start_ms, "end_ms": end_ms})
        self.dirty = True
        return True

    def snapshot(self) -> List[dict]:
        return [dict(t) for t in self.turns]


def _clean_turn(text_value: str) -> str:
    return " ".join((text_value or "").split())


def has_user_speech(turns: List[dict]) -> bool:
    return any(t.get("role") == "user" and _clean_turn(t.get("text", "")) for t in turns)


def format_transcript(turns: List[dict], user_name: str) -> str:
    """The speaker-labelled transcript stored on the recording (clients show it). Model
    output, so image markup is stripped like every other AI text that reaches a client."""
    speaker = (user_name or "").strip().split(" ")[0] or "Caregiver"
    lines = []
    for turn in turns:
        cleaned = _strip_markdown_images(_clean_turn(turn.get("text", "")))
        if cleaned:
            lines.append(f"{speaker if turn.get('role') == 'user' else 'AretaCare'}: {cleaned}")
    return "\n\n".join(lines)


def format_duration(seconds: float) -> str:
    seconds = int(round(seconds or 0))
    if seconds < 60:
        return f"{seconds} sec"
    minutes = round(seconds / 60)
    return f"{minutes} min"


# ---------------------------------------------------------------------------
# The sideband task
# ---------------------------------------------------------------------------

_tasks: Dict[str, asyncio.Task] = {}
_end_requests: Dict[str, asyncio.Event] = {}


async def _send(ws, payload: dict) -> None:
    with contextlib.suppress(Exception):
        await ws.send(json.dumps(payload))


async def _send_or_reconnect(ws, payload: dict) -> None:
    """For a message the call depends on (the opening nudge, the driving rules, the wrap-up
    warning): a failed send raises into the reconnect loop instead of being swallowed, so
    the caller marks it sent only once it went out, and the next connection sends it."""
    await ws.send(json.dumps(payload))


def _opening_nudge_due(state: dict) -> float:
    """When a one-tap start whose assistant hasn't been heard yet gets nudged (monotonic
    seconds). Called once the phone's audio has arrived."""
    unheard = state["unheard_output_at"] is not None
    due = state["phone_audio_at"] + (OPENING_REPEAT_SECONDS if unheard else OPENING_NUDGE_SECONDS)
    if unheard:
        # Not while it may still be finishing what nobody heard.
        due = max(due, state["unheard_output_at"] + OPENING_REPEAT_SECONDS)
    if state["delegation_at"] is not None:
        due = max(due, state["delegation_at"] + OPENING_DELEGATION_GRACE_SECONDS)
    return due


async def _run_sideband(
    talk_id: str, openai_session_id: str, max_seconds: int, opening: Optional[str] = None,
    surface: str = SURFACE_APP,
) -> None:
    recorder = _Recorder(talk_id)
    transcript = _Transcript()
    end_requested = _end_requests[talk_id]
    started = time.monotonic()
    state = {
        "reason": None, "closed": False, "close_sent_at": None, "warned": False,
        "usage_seconds": None, "last_speech": None, "last_speech_mono": started,
        "last_flush": started, "last_speech_stamp": 0.0, "row_gone": False,
        # For a one-tap start: when the phone's audio first arrived, and whether anyone has
        # spoken since (assistant output from before that moment went unheard).
        "phone_audio_at": None, "assistant_heard": False, "user_spoke": False, "nudged": False,
        # Assistant output from before the phone's audio arrived (unheard), and when the
        # assistant last started a lookup.
        "unheard_output_at": None, "delegation_at": None,
        # Whether the voice model has the driving rules, and whether they still have to be
        # sent: a phone call that moved to the car (`POST .../surface`) gets them mid-call.
        "driving": surface == SURFACE_CARPLAY, "driving_due": False,
    }

    async def flush(force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - state["last_flush"] < FLUSH_INTERVAL_SECONDS:
            return
        state["last_flush"] = now
        turns = transcript.snapshot() if transcript.dirty else None
        transcript.dirty = False
        try:
            row_surface = await asyncio.to_thread(
                _flush_row, talk_id, turns, state["last_speech"], state["usage_seconds"]
            )
            if row_surface is None:
                state["row_gone"] = True
            elif row_surface == SURFACE_CARPLAY and not state["driving"]:
                state["driving"] = state["driving_due"] = True
        except Exception as e:  # a missed beat is harmless; the next tick retries
            logger.warning(f"Talk {talk_id}: heartbeat failed: {e}")
            if turns is not None:
                transcript.dirty = True

    async def request_close(ws, reason: str) -> None:
        if state["close_sent_at"] is None:
            state["reason"] = state["reason"] or reason
            state["close_sent_at"] = time.monotonic()
            await _send(ws, {"type": "session.close"})

    async def handle(ws, event: dict) -> None:
        kind = event.get("type")
        if kind == "session.input_audio.append":
            if state["phone_audio_at"] is None:
                state["phone_audio_at"] = time.monotonic()
            with contextlib.suppress(Exception):
                recorder.add_input(base64.b64decode(event.get("audio") or ""))
        elif kind == "session.output_audio.delta":
            if state["phone_audio_at"] is not None:
                state["assistant_heard"] = True
            else:
                state["unheard_output_at"] = time.monotonic()
            with contextlib.suppress(Exception):
                recorder.add_output(
                    base64.b64decode(event.get("delta") or ""), event.get("start_ms") or 0, event.get("end_ms")
                )
        elif kind == "session.input_transcript.delta":
            if not transcript.add("user", event):
                # Replayed after a reconnect: the person said it before, not now. Stamping
                # it would let confirm_action accept a proposal they never answered.
                return
            state["user_spoke"] = True
            now = time.monotonic()
            state["last_speech"] = datetime.utcnow()
            state["last_speech_mono"] = now
            if now - state["last_speech_stamp"] >= SPEECH_STAMP_INTERVAL_SECONDS:
                # confirm_action (possibly on another instance) reads this from the row.
                state["last_speech_stamp"] = now
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(_flush_row, talk_id, None, state["last_speech"], None)
        elif kind == "session.output_transcript.delta":
            if state["phone_audio_at"] is not None:
                state["assistant_heard"] = True
            else:
                state["unheard_output_at"] = time.monotonic()
            transcript.add("assistant", event)
        elif isinstance(kind, str) and kind.startswith("session.delegation."):
            state["delegation_at"] = time.monotonic()
        elif kind == "session.usage.updated":
            seconds = (event.get("usage") or {}).get("seconds")
            if isinstance(seconds, (int, float)):
                state["usage_seconds"] = float(seconds)
        elif kind == "session.closed":
            state["closed"] = True
            state["reason"] = state["reason"] or str(event.get("reason") or "closed")
            seconds = (event.get("usage") or {}).get("seconds")
            if isinstance(seconds, (int, float)):
                state["usage_seconds"] = float(seconds)
        elif kind == "error":
            error = event.get("error") or {}
            code = error.get("code")
            # Live errors describe configuration (e.g. "Error retrieving tool list from MCP
            # server: 'aretacare'. Http status code: 424"), not conversation content; the
            # message is the only place the reason appears, so keep a bounded copy.
            message = str(error.get("message") or "")[:300]
            line = f"Talk {talk_id}: live error code={code} type={error.get('type')} message={message!r}"
            if code == "responses_validation_failed" or "MCP server" in message:
                # The assistant has no care-session tools for this call: it can talk but
                # cannot read or change anything. Seen so far: 424 = OpenAI reached a server
                # that refused it (a WAF challenge, or our 401); 400 = an http:// URL, whose
                # redirect OpenAI does not follow. The URL is not secret; name it.
                logger.error(f"{line} mcp_url={mcp_server_url()!r}")
            else:
                logger.warning(line)

    async def pump(ws) -> None:
        while not state["closed"]:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                raw = None
            if raw is not None:
                try:
                    event = json.loads(raw)
                except ValueError:
                    event = None
                if isinstance(event, dict):
                    await handle(ws, event)

            now = time.monotonic()
            elapsed = now - started
            if state["close_sent_at"] is not None:
                if now - state["close_sent_at"] > 8:
                    return  # closed without telling us
                continue
            if end_requested.is_set():
                await request_close(ws, "ended_by_user")
            elif state["row_gone"]:
                await request_close(ws, "superseded")
            elif elapsed >= max_seconds:
                await request_close(ws, "time_limit")
            elif now - state["last_speech_mono"] >= settings.TALK_SILENCE_TIMEOUT_SECONDS:
                await request_close(ws, "silence")
            elif (not state["warned"] and max_seconds > 2 * WRAP_UP_WARNING_SECONDS
                  and elapsed >= max_seconds - WRAP_UP_WARNING_SECONDS):
                await _send_or_reconnect(ws, {
                    "type": "session.instructions.append", "delegation_id": None,
                    "content": "About one minute remains in this conversation. At the next natural "
                               "pause, tell the person and help them wrap up.",
                })
                state["warned"] = True
            if (opening and not state["nudged"] and state["close_sent_at"] is None
                    and state["phone_audio_at"] is not None
                    and not state["assistant_heard"] and not state["user_spoke"]
                    and now >= _opening_nudge_due(state)):
                # OpenAI's documented way to make a running session say something now.
                repeat = state["unheard_output_at"] is not None
                await _send_or_reconnect(ws, {
                    "type": "session.instructions.append", "delegation_id": None,
                    "content": ai_config.TALK_OPENING_REPEAT if repeat else ai_config.TALK_OPENING_NUDGE,
                })
                state["nudged"] = True
                logger.info(f"Talk {talk_id}: the {opening} opening "
                            f"{'went unheard' if repeat else 'had not started'}; nudged it")
            await flush()
            if state["driving_due"] and state["close_sent_at"] is None:
                # Cleared only once it went out: a failed send raises into the reconnect
                # loop, and the next connection sends it.
                await _send_or_reconnect(ws, {
                    "type": "session.instructions.append", "delegation_id": None,
                    "content": ai_config.TALK_DRIVING_HANDOFF,
                })
                state["driving_due"] = False
                logger.info(f"Talk {talk_id}: moved to the car; driving rules added")

    try:
        failures = 0
        while not state["closed"] and state["close_sent_at"] is None:
            connected_at = None
            try:
                async with websockets.connect(
                    LIVE_ATTACH_URL.format(session_id=openai_session_id),
                    additional_headers=_openai_headers(),
                    max_size=4 * 1024 * 1024, open_timeout=10, ping_interval=20, ping_timeout=20,
                ) as ws:
                    connected_at = time.monotonic()
                    recorder.new_connection()
                    await pump(ws)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                now = time.monotonic()
                # Only a connection that held for a while earns a fresh budget. Resetting on
                # every handshake let one that opens and drops at once retry forever.
                if connected_at is not None and now - connected_at >= SIDEBAND_STABLE_SECONDS:
                    failures = 0
                failures += 1
                logger.warning(f"Talk {talk_id}: sideband dropped ({type(e).__name__}), attempt {failures}")
                # pump's limit checks run only after a recv; a socket that raises at once
                # never reaches them, so they are repeated here.
                if end_requested.is_set():
                    stop_reason = "ended_by_user"
                elif state["row_gone"]:
                    stop_reason = "superseded"
                elif now - started >= max_seconds:
                    stop_reason = "time_limit"
                elif failures > SIDEBAND_MAX_RECONNECTS:
                    stop_reason = "sideband_lost"
                else:
                    stop_reason = None
                if stop_reason:
                    state["reason"] = state["reason"] or stop_reason
                    break
                await asyncio.sleep(min(1.5 * failures, 5))
    except asyncio.CancelledError:
        # Shutdown. The call cannot be saved from here in the time we have: persist the
        # transcript and backdate the heartbeat so another instance claims the row at
        # once and posts the turns to chat. Synchronous: no awaits during cancellation.
        with contextlib.suppress(Exception):
            _flush_row(
                talk_id, transcript.snapshot(), state["last_speech"], state["usage_seconds"],
                heartbeat=datetime.utcnow() - timedelta(seconds=settings.TALK_STALE_SECONDS + 5),
            )
        recorder.cleanup()
        raise

    if state["reason"] == "sideband_lost":
        # We can no longer record the call or keep its tools working (they stop with the
        # row's 'active' status), but the phone's audio runs straight to OpenAI and would
        # carry on. Close it. If OpenAI can't be reached for that either, the app's own
        # status check ends the call once the row is no longer active.
        logger.warning(f"Talk {talk_id}: sideband lost for good; closing the call")
        await close_live_session(openai_session_id)
    duration = state["usage_seconds"] or (recorder.end_ms / 1000.0) or (time.monotonic() - started)
    await finalize_talk(
        talk_id, reason=state["reason"] or "closed", turns=transcript.snapshot(),
        recorder=recorder, duration=duration,
    )


def _on_task_done(talk_id: str, task: asyncio.Task) -> None:
    if _tasks.get(talk_id) is task:
        _tasks.pop(talk_id, None)
        _end_requests.pop(talk_id, None)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(f"Unhandled error in Talk sideband {talk_id}: {exc}", exc_info=exc)
        with contextlib.suppress(Exception):
            sentry_sdk.capture_exception(exc)


def start_sideband(
    talk_id: str, openai_session_id: str, max_seconds: int, opening: Optional[str] = None,
    surface: str = SURFACE_APP,
) -> asyncio.Task:
    """Launch the sideband detached from the request (create_task + a strong reference:
    a Starlette BackgroundTask would pin the request's DB connection for the whole call)."""
    _end_requests[talk_id] = asyncio.Event()
    task = asyncio.create_task(
        _run_sideband(talk_id, openai_session_id, max_seconds, opening=opening, surface=surface),
        name=f"talk-{talk_id}",
    )
    _tasks[talk_id] = task
    task.add_done_callback(lambda t: _on_task_done(talk_id, t))
    return task


async def request_end(talk_id: str, openai_session_id: Optional[str]) -> None:
    """Ask the call to end. The instance holding the sideband closes and saves it; from
    any other instance, close the OpenAI session directly so that sideband sees it end."""
    event = _end_requests.get(talk_id)
    if event is not None:
        event.set()
        return
    await close_live_session(openai_session_id)


async def close_live_session(openai_session_id: Optional[str]) -> None:
    """Close the OpenAI session through a short sideband of its own (~10 s at most)."""
    if not openai_session_id:
        return
    try:
        async with websockets.connect(
            LIVE_ATTACH_URL.format(session_id=openai_session_id),
            additional_headers=_openai_headers(), open_timeout=5, max_size=4 * 1024 * 1024,
        ) as ws:
            await ws.send(json.dumps({"type": "session.close"}))
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                raw = await asyncio.wait_for(ws.recv(), timeout=deadline - time.monotonic())
                with contextlib.suppress(ValueError):
                    if json.loads(raw).get("type") == "session.closed":
                        return
    except Exception:
        # Already closed (the phone hanging up closes it within a second) or unreachable.
        pass


async def shutdown_talk_sessions() -> None:
    """Shutdown hook: stop every sideband so its transcript is flushed and claimable, and
    every save in progress so it is marked interrupted and resumed by another instance.
    (A sideband that has reached finalize_talk is a save in progress too.)"""
    tasks = list(_tasks.values()) + list(_finalizers)
    if not tasks:
        return
    logger.warning(f"Shutdown: stopping {len(tasks)} Talk call(s) or save(s); their transcripts are kept")
    for task in tasks:
        task.cancel()
    await asyncio.wait(tasks, timeout=5)


# ---------------------------------------------------------------------------
# Finalization
# ---------------------------------------------------------------------------

_finalizers: set = set()


def _spawn_finalizer(talk_id: str, reason: str, claimed: dict) -> None:
    task = asyncio.create_task(
        finalize_talk(talk_id, reason=reason, preclaimed=claimed), name=f"talk-finalize-{talk_id}"
    )
    _finalizers.add(task)
    task.add_done_callback(_finalizers.discard)


async def claim_stale_and_finalize(talk_id: str) -> bool:
    """Take over a call whose instance died: claim it now, save its transcript in the
    background. The claim commits before this returns, so the caller can rely on the
    row no longer being 'active' (it frees the user's one-live-call slot)."""
    claimed = await asyncio.to_thread(_claim_for_finalizing, talk_id, "instance_lost", None, None, True)
    if claimed is None:
        return False
    _spawn_finalizer(talk_id, "instance_lost", claimed)
    return True


async def resume_interrupted_save(talk_id: str) -> bool:
    """Finish a save that was cut off (see `is_resumable`), in the background, from the
    transcript on the row. The audio went with the instance that was saving it, unless
    the recording had already been stored."""
    claimed = await asyncio.to_thread(_claim_for_resuming, talk_id)
    if claimed is None:
        return False
    logger.info(f"Talk {talk_id}: resuming an interrupted save")
    _spawn_finalizer(talk_id, "resumed", claimed)
    return True


async def resume_interrupted_saves() -> int:
    """Startup: resume every cut-off save, and save every call whose instance died that
    nobody claimed (the user ended it, then left the app before its result poll did). The
    claims are exclusive, so instances starting together each take different calls; a save
    or call still running elsewhere is not stale."""
    resumed = 0
    for talk_id in await asyncio.to_thread(_resumable_ids):
        if await resume_interrupted_save(talk_id):
            resumed += 1
    for talk_id in await asyncio.to_thread(_stale_active_ids):
        if await claim_stale_and_finalize(talk_id):
            resumed += 1
    return resumed


async def finalize_talk(
    talk_id: str, *, reason: str, turns: Optional[List[dict]] = None,
    recorder: Optional[_Recorder] = None, duration: Optional[float] = None,
    preclaimed: Optional[dict] = None,
) -> None:
    """Save a finished call. Safe to call from several places: the claim is exclusive.

    Also finishes a save that was cut off (`preclaimed` from `_claim_for_resuming`): its
    chat card and, if it got that far, its recording are reused rather than made again."""
    card_id: Optional[int] = None
    session_id: Optional[str] = None
    claimed: Optional[dict] = None
    heartbeat: Optional[asyncio.Task] = None
    try:
        claimed = preclaimed or await asyncio.to_thread(
            _claim_for_finalizing, talk_id, reason, turns, duration, False
        )
        if claimed is None:
            return
        heartbeat = asyncio.create_task(_finalize_heartbeat(talk_id), name=f"talk-save-heartbeat-{talk_id}")
        turns = claimed["turns"]
        duration = claimed["duration"]
        if duration is None:
            duration = max((t.get("end_ms", 0) for t in turns), default=0) / 1000.0
        session_id = claimed["session_id"]
        card_id = claimed.get("card_id")

        if claimed.get("resumed") and not turns and claimed.get("audio_recording_id") is None:
            # Nothing left to save from (the transcript was cleared by an older release).
            # The card, if any, already reads "could not be saved".
            await asyncio.to_thread(_finish_row, talk_id, TalkStatus.FAILED, None, duration)
            return

        if duration < MIN_SAVED_CALL_SECONDS or not has_user_speech(turns):
            if card_id is not None:
                await asyncio.to_thread(_delete_card, card_id, session_id)
            await asyncio.to_thread(_finish_row, talk_id, TalkStatus.COMPLETED, TalkOutcome.DISCARDED, duration)
            return

        # The chat card goes in now, as "saving"; mixing, upload and journal synthesis take
        # a while, and the finished summary replaces this same row.
        if card_id is None:
            card_id = await asyncio.to_thread(_insert_saving_card, talk_id, session_id, duration)

        # An interrupted save may have stored the recording already.
        recording_id = claimed.get("audio_recording_id")
        if recording_id is None and recorder is not None and recorder.has_audio:
            try:
                recording_id = await _save_recording(talk_id, claimed, turns, duration, recorder)
            except Exception as e:
                logger.error(f"Talk {talk_id}: saving the recording failed, keeping the transcript: {e}", exc_info=True)
                with contextlib.suppress(Exception):
                    sentry_sdk.capture_exception(e)

        if recording_id is not None:
            entries = await _synthesize_and_summarize_audio(talk_id, claimed, turns, duration, recording_id, card_id)
            await asyncio.to_thread(
                _finish_row, talk_id, TalkStatus.COMPLETED, TalkOutcome.AUDIO, duration, recording_id, entries
            )
        else:
            entries = await _save_transcript_only(talk_id, claimed, turns, duration, card_id)
            await asyncio.to_thread(
                _finish_row, talk_id, TalkStatus.COMPLETED, TalkOutcome.TRANSCRIPT_ONLY, duration, None, entries
            )
    except asyncio.CancelledError:
        # Shutdown mid-save. The audio goes with this process, but the transcript is on
        # the row: hand the save back so the next instance to see it (the phone's result
        # poll, the user's next Talk call, or a startup) finishes it. Deleting the audio
        # used to leave the row 'finalizing' for good, and its transcript was then
        # cleared. Synchronous: no awaits during cancellation.
        if claimed is not None:
            with contextlib.suppress(Exception):
                _mark_interrupted(talk_id)
        raise
    except Exception as e:
        logger.error(f"Talk {talk_id}: finalization failed: {e}", exc_info=True)
        with contextlib.suppress(Exception):
            sentry_sdk.capture_exception(e)
        if claimed is None:
            # The claim itself failed (a database blip). The row is still 'active', and
            # whoever claims it next saves the call from its transcript; marking it failed
            # here lost the whole call.
            return
        failure = None
        with contextlib.suppress(Exception):
            failure = await asyncio.to_thread(_fail_row, talk_id, duration)
        if failure is None or card_id is None or session_id is None:
            return  # another save owns the row now, or there is no card
        result, recording_id, entries = failure
        with contextlib.suppress(Exception):
            if result == "audio_saved":
                # The recording was stored before the error: say so rather than delete the
                # card while Audio Recordings has the call.
                await asyncio.to_thread(_update_card, card_id, session_id, (
                    f"Talk conversation ({format_duration(duration)}). The recording and transcript "
                    f"are saved in Audio Recordings.{_entries_phrase(entries or 0)}"
                ), {
                    "kind": "talk_summary", "outcome": TalkOutcome.AUDIO.value, "talk_id": talk_id,
                    "audio_recording_id": recording_id, "duration_seconds": round(duration or 0, 1),
                    "journal_entries": entries or 0,
                })
            else:
                # The app shows its own "couldn't save" banner; a card stuck on "saving" would lie.
                await asyncio.to_thread(_delete_card, card_id, session_id)
    finally:
        if heartbeat is not None:
            heartbeat.cancel()
        if recorder is not None:
            recorder.cleanup()


def _insert_recording(claimed: dict, s3_key: str, filename: str, duration: float, transcript_text: str) -> int:
    db = SessionLocal()
    try:
        recording = AudioRecording(
            session_id=claimed["session_id"], filename=filename, s3_key=s3_key, duration=duration,
            transcribed_text=transcript_text,
            transcription_status=TranscriptionStatus.COMPLETED.value,
            transcription_updated_at=datetime.utcnow(),
            created_by_user_id=claimed["user_id"],
        )
        db.add(recording)
        db.flush()
        # In the same transaction: a save interrupted after this point resumes from the
        # stored recording instead of posting the transcript to chat as well.
        db.query(TalkSession).filter(TalkSession.id == claimed["talk_id"]).update(
            {"audio_recording_id": recording.id}, synchronize_session=False
        )
        db.commit()
        return recording.id
    finally:
        db.close()


async def _save_recording(talk_id: str, claimed: dict, turns: List[dict], duration: float,
                          recorder: _Recorder) -> int:
    recorder.close_files()
    name = claimed["recording_name"] or f"Talk_{claimed['started_at'].strftime('%Y-%m-%d_%H%M')}"
    filename = f"{name}.mp3"
    # Same per-instance limit as upload transcoding: both run ffmpeg on a small box.
    async with _stage_limiter(True):
        await asyncio.to_thread(_mix_to_mp3, recorder)
    _source_key, mp3_key = build_audio_keys(claimed["session_id"], name, ".mp3")
    if not await s3_service.upload_file_from_path(recorder.mp3_path, mp3_key, "audio/mpeg", filename):
        raise RuntimeError("S3 upload of the Talk recording failed")
    try:
        return await asyncio.to_thread(
            _insert_recording, claimed, mp3_key, filename, duration,
            format_transcript(turns, claimed["user_name"]),
        )
    except Exception:
        await s3_service.delete_file(mp3_key)  # no row will ever point at it
        raise


def _count_entries_for_recording(recording_id: int) -> int:
    db = SessionLocal()
    try:
        return db.query(JournalEntry).filter(JournalEntry.source_audio_id == recording_id).count()
    finally:
        db.close()


def _set_recording_category(recording_id: int, category: Optional[str], summary: Optional[str]) -> None:
    db = SessionLocal()
    try:
        values = {}
        if summary:
            values["ai_summary"] = summary
        if category:
            with contextlib.suppress(ValueError):
                values["category"] = AudioRecordingCategory(category)
        if values:
            db.query(AudioRecording).filter(AudioRecording.id == recording_id).update(
                values, synchronize_session=False
            )
            db.commit()
    finally:
        db.close()


def _insert_messages(session_id: str, rows: List[dict]) -> List[int]:
    db = SessionLocal()
    try:
        created = []
        for row in rows:
            message = Conversation(session_id=session_id, message_type=MessageType.TEXT, **row)
            db.add(message)
            created.append(message)
        db.commit()
        return [m.id for m in created]
    finally:
        db.close()


def _insert_saving_card(talk_id: str, session_id: str, duration: float) -> int:
    (card_id,) = _insert_messages(session_id, [{
        "role": MessageRole.ASSISTANT,
        "content": f"Talk conversation ({format_duration(duration)}). Saving the recording and transcript…",
        "synthesized_to_journal": True,
        "message_metadata": {
            "kind": "talk_summary", "status": SUMMARY_SAVING, "talk_id": talk_id,
            "duration_seconds": round(duration, 1),
        },
    }])
    return card_id


def _update_card(card_id: int, session_id: str, content: str, metadata: dict) -> None:
    """Fill in the finished summary. A card deleted meanwhile (the user reset the chat
    past it) stays deleted."""
    db = SessionLocal()
    try:
        db.query(Conversation).filter(
            Conversation.id == card_id, Conversation.session_id == session_id
        ).update({"content": content, "message_metadata": metadata}, synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _delete_card(card_id: int, session_id: str) -> None:
    db = SessionLocal()
    try:
        db.query(Conversation).filter(
            Conversation.id == card_id, Conversation.session_id == session_id
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _possibly_stale_card(metadata: Optional[dict], created_at: Optional[datetime]) -> bool:
    return bool(
        isinstance(metadata, dict) and metadata.get("kind") == "talk_summary"
        and metadata.get("status") == SUMMARY_SAVING and created_at is not None
        and (datetime.utcnow() - created_at).total_seconds() > FINALIZING_STALE_SECONDS
    )


def talk_ids_still_saving(db, session_id: str, messages) -> set:
    """Of the Talk cards in `messages` still "saving" past FINALIZING_STALE_SECONDS, the
    calls whose save is in fact still running (its heartbeat is fresh: a save can queue
    behind uploads). Queries only when there is such a card, which is rare."""
    talk_ids = {
        m.message_metadata.get("talk_id") for m in messages
        if _possibly_stale_card(m.message_metadata, m.created_at)
    }
    talk_ids.discard(None)
    if not talk_ids:
        return set()
    rows = db.query(TalkSession).filter(
        TalkSession.id.in_(talk_ids), TalkSession.session_id == session_id
    ).all()
    return {t.id for t in rows if effective_status(t) == TalkStatus.FINALIZING.value}


def effective_summary_card(content: str, metadata: Optional[dict], created_at: Optional[datetime],
                           still_saving: Optional[set] = None):
    """(content, metadata) as clients should see a Talk card: one still "saving" after a
    finalizer would have finished is reported failed (the instance died mid-save), the same
    rule `effective_status` applies to the call itself. `still_saving` (from
    `talk_ids_still_saving`) names calls whose save is alive, which keep their card."""
    if _possibly_stale_card(metadata, created_at):
        if still_saving and metadata.get("talk_id") in still_saving:
            return content, metadata
        duration = metadata.get("duration_seconds") or 0
        return (
            f"Talk conversation ({format_duration(duration)}). It could not be saved.",
            {**metadata, "status": SUMMARY_FAILED},
        )
    return content, metadata


async def _synthesize_journal(claimed: dict, filename: str, transcript_text: str, summary: str,
                              duration: float, recording_id: Optional[int]) -> Optional[int]:
    """Journal the conversation, once. Returns how many entries were created (None if
    synthesis failed). The count is stamped on the call's row in the same transaction as
    the entries, so a save resumed after a shutdown knows they exist."""
    from app.services.journal_service import JournalService

    if claimed.get("journal_entries_created") is not None:
        return claimed["journal_entries_created"]
    # Read again: a save of this call resumed elsewhere may have journaled it since this
    # one's claim was read.
    already = await asyncio.to_thread(_journal_stamp, claimed["talk_id"])
    if already is not None:
        return already

    stamped: Dict[str, int] = {}

    def stamp(db, count: int) -> None:
        db.query(TalkSession).filter(TalkSession.id == claimed["talk_id"]).update(
            {"journal_entries_created": count}, synchronize_session=False
        )
        stamped["count"] = count

    db = SessionLocal()
    try:
        await JournalService(db).synthesize_from_audio(
            filename=filename, transcribed_text=transcript_text, ai_summary=summary or "",
            duration=duration, session_id=claimed["session_id"], entry_date=claimed["local_date"],
            audio_id=recording_id, user_id=claimed["user_id"], talk_conversation=True,
            before_commit=stamp,
        )
    except Exception as e:
        # The recording/transcript is already saved; synthesis failing must not undo that.
        logger.warning(f"Talk journal synthesis failed: {e}")
    finally:
        db.close()
    return stamped.get("count")


def _entries_phrase(count: int) -> str:
    if count <= 0:
        return ""
    return f" {count} journal {'entry was' if count == 1 else 'entries were'} created from it."


async def _synthesize_and_summarize_audio(talk_id: str, claimed: dict, turns: List[dict],
                                          duration: float, recording_id: int, card_id: int) -> int:
    transcript_text = format_transcript(turns, claimed["user_name"])
    filename = f"{claimed['recording_name'] or 'Talk'}.mp3"
    summary = ""
    try:
        result = await openai_service.categorize_audio_recording(
            transcript_text, duration=duration, user_id=claimed["user_id"]
        )
        summary = (result or {}).get("summary") or ""
        await asyncio.to_thread(_set_recording_category, recording_id, (result or {}).get("category"), summary)
    except Exception as e:
        logger.warning(f"Talk {talk_id}: categorization failed: {e}")

    await _synthesize_journal(claimed, filename, transcript_text, summary, duration, recording_id)
    entries = await asyncio.to_thread(_count_entries_for_recording, recording_id)

    content = (
        f"Talk conversation ({format_duration(duration)}). The recording and transcript are saved "
        f"in Audio Recordings.{_entries_phrase(entries)}"
    )
    # Deliberately no `audio_recording_id` on the row: "Reset from here" deletes the
    # recordings linked to deleted messages, and a Talk recording is its own record.
    await asyncio.to_thread(_update_card, card_id, claimed["session_id"], content, {
        "kind": "talk_summary", "outcome": TalkOutcome.AUDIO.value, "talk_id": talk_id,
        "audio_recording_id": recording_id, "duration_seconds": round(duration, 1),
        "journal_entries": entries,
    })
    return entries


def _turn_rows(talk_id: str, claimed: dict, turns: List[dict]) -> List[dict]:
    rows = []
    for turn in turns:
        # Chat messages clients render: image markup stripped (see format_transcript).
        cleaned = _strip_markdown_images(_clean_turn(turn.get("text", "")))
        if not cleaned:
            continue
        is_user = turn.get("role") == "user"
        rows.append({
            "role": MessageRole.USER if is_user else MessageRole.ASSISTANT,
            "content": cleaned,
            "created_by_user_id": claimed["user_id"] if is_user else None,
            # Synthesised as one conversation below, not message by message.
            "synthesized_to_journal": True,
            "message_metadata": {"kind": "talk_turn", "talk_id": talk_id},
        })
    return rows


def _turns_posted(session_id: str, talk_id: str) -> bool:
    """A resumed save must not post the turns a second time."""
    db = SessionLocal()
    try:
        return db.query(Conversation.id).filter(
            Conversation.session_id == session_id,
            Conversation.message_metadata["kind"].astext == "talk_turn",
            Conversation.message_metadata["talk_id"].astext == talk_id,
        ).first() is not None
    finally:
        db.close()


async def _save_transcript_only(talk_id: str, claimed: dict, turns: List[dict], duration: float,
                                card_id: int) -> int:
    """The audio is gone: post the conversation into the chat as if it had been typed."""
    # The summary below says the text is "above", so the saving card can't stay where it is.
    await asyncio.to_thread(_delete_card, card_id, claimed["session_id"])
    if not await asyncio.to_thread(_turns_posted, claimed["session_id"], talk_id):
        await asyncio.to_thread(_insert_messages, claimed["session_id"], _turn_rows(talk_id, claimed, turns))

    entries = await _synthesize_journal(
        claimed, "Talk conversation", format_transcript(turns, claimed["user_name"]), "", duration, None
    ) or 0

    content = (
        f"That was a Talk conversation ({format_duration(duration)}), saved above as text. "
        f"The audio recording could not be saved.{_entries_phrase(entries)}"
    )
    await asyncio.to_thread(_insert_messages, claimed["session_id"], [{
        "role": MessageRole.ASSISTANT, "content": content, "synthesized_to_journal": True,
        "message_metadata": {
            "kind": "talk_summary", "outcome": TalkOutcome.TRANSCRIPT_ONLY.value, "talk_id": talk_id,
            "audio_recording_id": None, "duration_seconds": round(duration, 1), "journal_entries": entries,
        },
    }])
    return entries
