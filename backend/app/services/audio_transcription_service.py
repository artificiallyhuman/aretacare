"""Background audio transcription job.

`POST /conversation/transcribe` persists the *original* upload to S3, commits the
`audio_recordings` row as ``processing`` and hands the temp file to
`start_transcription_job()`. The job transcodes to MP3, swaps the stored object,
transcribes in 20-minute chunks, categorises, finalises the row and runs journal
synthesis — all after the HTTP response has gone out, so recording length can no
longer push the request past Cloudflare's ~100s origin timeout.

Design notes (also summarised in CLAUDE.md, "Audio transcription"):

- Jobs are `asyncio.create_task`, not Starlette `BackgroundTasks`. On FastAPI 0.104 the
  `get_db` yield-teardown runs *after* background tasks, so a BackgroundTask would keep
  the request's pooled connection idle-in-transaction for the whole job.
- Every DB write is a query-update filtered on ``transcription_status = 'processing'``.
  A rowcount of 0 means the recording was deleted, or finalised by the shutdown hook,
  and the job stops without spending more on OpenAI. The heartbeat
  (`transcription_updated_at`) is the liveness signal for the stale rule in
  `effective_transcription_status()`; a ticker task stamps it once a minute for the
  whole life of the job (queue wait, download, transcode, upload, every chunk), so
  only a job whose process has actually died goes stale.
- Each job owns the row through `transcription_job_id`, set when the job (or a retry)
  claims the recording and repeated in the WHERE clause of every write. If a retry on
  another instance takes the recording over, the older job's next write matches
  nothing and it stops, instead of two jobs finishing over the same S3 keys.
- The CPU/memory-heavy stage (ffmpeg + chunk uploads to OpenAI) runs under a
  per-process semaphore. Legacy inline requests bypass it: they are bounded by the
  rate limit and would otherwise time out waiting behind background work.
- Temp files belong to the job from the moment `start_transcription_job()` returns.
- A job killed by SIGKILL / autoscale-down is not resumed (the temp MP3 is gone);
  the row is reported ``failed`` once its heartbeat is stale and can be retried via
  `POST /audio-recordings/{session_id}/{recording_id}/retranscribe`.
"""

import asyncio
import contextlib
import io
import logging
import os
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

import sentry_sdk
from fastapi import HTTPException
from sqlalchemy import or_

from app.core.config import settings
from app.models.audio_recording import AudioRecording, AudioRecordingCategory, TranscriptionStatus
from app.services.openai_service import openai_service
from app.services.s3_service import s3_service

logger = logging.getLogger(__name__)

# Byte size is a poor proxy for processing cost — 100MB of low-bitrate audio
# can be many hours long. The duration cap bounds transcription time/cost and
# temp-file disk usage.
MAX_AUDIO_DURATION_SECONDS = 4 * 60 * 60  # 4 hours

# Per-request chunk sent to OpenAI. The transcription endpoint caps uploads at 25MB
# (~26 min of 128 kbps MP3); 20 minutes was verified against gpt-transcribe.
MAX_CHUNK_DURATION_SECONDS = 1200  # 20 minutes (safely under the limit)

# The original upload is stored under this marker until the job swaps in the MP3
ORIGINAL_KEY_MARKER = ".original"

# How often a live job stamps its heartbeat. Far below
# AUDIO_TRANSCRIPTION_STALE_SECONDS, so a few missed beats (a slow DB, a busy event
# loop) never make a healthy job look dead.
HEARTBEAT_INTERVAL_SECONDS = 60

# ffmpeg/ffprobe read uploaded bytes and pick the demuxer from content. Limiting the
# input to the `file` protocol means a container that references other resources
# (playlists, concat scripts, network URLs) cannot make them open anything but local
# files, and -nostdin stops ffmpeg treating the server's stdin as interactive input.
_FFMPEG_INPUT_GUARD = ["-protocol_whitelist", "file"]

# Extensions the upload route accepts (matching conversation._AUDIO_CONTENT_TYPES),
# which is also everything a stored key's extension can legitimately be.
_TEMP_SUFFIX_WHITELIST = {".mp3", ".mpeg", ".mpga", ".m4a", ".mp4", ".wav", ".webm", ".ogg"}


def safe_temp_suffix(name: str, default: str = ".mp3") -> str:
    """A temp-file suffix derived from `name`, clamped to the known audio set.

    Uploaded filenames (and therefore stored S3 keys, which embed them) are
    attacker-controlled — a multipart filename can even contain path
    separators. Nothing user-influenced may reach a filesystem call
    unlaundered (CodeQL py/path-injection), so anything outside the whitelist
    falls back to `default`; ffmpeg detects the real container from content.

    Deliberately returns the *whitelist's* string, never a slice of the input:
    returning the input after an `in`-check keeps the value tainted as far as
    dataflow analysis is concerned, whereas a value drawn from a constant set
    provably isn't.
    """
    ext = os.path.splitext(os.path.basename(name))[1].lower()
    for allowed in _TEMP_SUFFIX_WHITELIST:
        if ext == allowed:
            return allowed
    return default

TRANSCRIPTION_FAILED_DETAIL = (
    "Transcription failed, but the recording was saved and can be played back from Audio Recordings."
)
TRANSCRIPTION_EMPTY_DETAIL = (
    "Failed to transcribe audio. The recording was saved and can be played back from Audio Recordings."
)
TRANSCRIPTION_UNREADABLE_DETAIL = (
    "This audio file could not be read. It may be damaged or in an unsupported format. "
    "Please try exporting it again or uploading a different file."
)


def audio_too_long_error(duration_seconds: float) -> HTTPException:
    hours = duration_seconds / 3600
    max_hours = MAX_AUDIO_DURATION_SECONDS / 3600
    return HTTPException(
        status_code=400,
        detail=(
            f"Audio recording is too long ({hours:.1f} hours). "
            f"Maximum supported duration is {max_hours:.0f} hours."
        ),
    )


# ---------------------------------------------------------------------------
# ffmpeg / ffprobe helpers
#
# These shell out to subprocesses working on temp files, so peak memory stays
# flat regardless of recording length. (The previous pydub pipeline decoded the
# entire file to raw PCM in RAM — 1-2 GB for a multi-hour recording — which
# OOM-killed the container.) All are blocking and must run via asyncio.to_thread.
# ---------------------------------------------------------------------------

def probe_audio_duration(audio_path: str) -> Optional[float]:
    """Duration in seconds from container metadata, without decoding.

    Returns None when the container doesn't report one (e.g. streamed
    MediaRecorder webm) or the file is unreadable — callers fall back to
    probing the transcoded MP3, which always has a duration.
    """
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                *_FFMPEG_INPUT_GUARD,
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                audio_path,
            ],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            return None
        return float(result.stdout.strip())
    except (subprocess.TimeoutExpired, ValueError):
        return None


class UnreadableAudioError(ValueError):
    """ffmpeg could not decode the uploaded file — bad input, not infrastructure."""


def _transcode_to_mp3(input_path: str, output_path: str):
    """Transcode any supported audio container to 128 kbps MP3 on disk."""
    result = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            *_FFMPEG_INPUT_GUARD, "-i", input_path,
            "-vn", "-acodec", "libmp3lame", "-b:a", "128k",
            output_path,
        ],
        capture_output=True, text=True, timeout=900,
    )
    if result.returncode != 0:
        stderr = result.stderr.strip()[:500]
        if result.returncode > 0:
            # ffmpeg ran to completion and rejected the input ("Header missing",
            # "moov atom not found", "Invalid data found when processing input"):
            # a bad upload, which the job treats as handled rather than as an outage.
            # A negative code means a signal killed it (OOM) — that stays a ValueError.
            raise UnreadableAudioError(f"ffmpeg could not decode the upload: {stderr}")
        raise ValueError(f"ffmpeg transcode failed: {stderr}")


def _segment_mp3(input_path: str, output_dir: str, segment_seconds: int) -> list:
    """Split an MP3 into ~segment_seconds pieces without re-encoding.

    Uses the ffmpeg segment muxer with stream copy — MP3 frames are
    independently decodable, so cutting at frame boundaries is safe and the
    pass is I/O-bound.
    """
    pattern = os.path.join(output_dir, "chunk_%04d.mp3")
    result = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            *_FFMPEG_INPUT_GUARD, "-i", input_path,
            "-f", "segment", "-segment_time", str(segment_seconds),
            "-c", "copy", pattern,
        ],
        capture_output=True, text=True, timeout=300,
    )
    if result.returncode != 0:
        raise ValueError(f"ffmpeg segmentation failed: {result.stderr.strip()[:500]}")
    return sorted(
        os.path.join(output_dir, name)
        for name in os.listdir(output_dir)
        if name.startswith("chunk_") and name.endswith(".mp3")
    )


def _read_file_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


# ---------------------------------------------------------------------------
# S3 key layout
# ---------------------------------------------------------------------------

def build_audio_keys(session_id: str, file_ext: str) -> Tuple[str, str]:
    """(source_key, mp3_key) for a new upload.

    The original is stored as `<base>.original<ext>` and replaced by `<base>.mp3`
    once transcoded, so the two keys can never collide (an uploaded .mp3 would
    otherwise overwrite itself and then be deleted as the "original").

    The uploaded file's name is not part of the key: keys appear in URLs and logs, and a
    name can say who was seen for what. It lives on the row and in Content-Disposition.
    (Keys from before Dec 2026 end in it.)
    """
    timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    base = f"audio/{session_id}/{timestamp}_{uuid.uuid4()}"
    return (
        s3_service.get_prefixed_key(f"{base}{ORIGINAL_KEY_MARKER}{file_ext}"),
        s3_service.get_prefixed_key(f"{base}.mp3"),
    )


def is_original_upload_key(s3_key: str) -> bool:
    root, _ext = os.path.splitext(os.path.basename(s3_key))
    return root.endswith(ORIGINAL_KEY_MARKER)


def mp3_key_for(s3_key: str) -> str:
    """The MP3 key a recording will end up under (identity for already-converted rows).

    Keys from before the background job (no `.original` marker, any container
    extension) map to a sibling `.mp3` key — mapping them to themselves would
    make the post-swap `delete_file(source_key)` delete the MP3 just uploaded.
    """
    if is_original_upload_key(s3_key):
        root, _ext = os.path.splitext(s3_key)
        return f"{root[:-len(ORIGINAL_KEY_MARKER)]}.mp3"
    root, ext = os.path.splitext(s3_key)
    if ext.lower() == ".mp3":
        return s3_key
    return f"{root}.mp3"


def stored_object_is_mp3(s3_key: str) -> bool:
    """Whether the stored object is already an MP3 container (no transcode needed).

    Decided by the actual extension, not the `.original` marker: rows from
    before the background job carry unmarked `.m4a`/`.webm`/`.wav` keys, and
    treating those as MP3 made a retry segment AAC with `-c copy` (which
    fails) or upload raw bytes to OpenAI labelled `audio/mpeg`.
    """
    return os.path.splitext(s3_key)[1].lower() == ".mp3"


# ---------------------------------------------------------------------------
# Status helpers
# ---------------------------------------------------------------------------

def effective_transcription_status(recording: AudioRecording) -> str:
    """What clients should see. A 'processing' row whose heartbeat has gone quiet
    belongs to a job that died (deploy, SIGKILL, autoscale-down) and is reported
    as 'failed' so the user gets the Retry action instead of an endless spinner."""
    status = recording.transcription_status or TranscriptionStatus.COMPLETED.value
    if status == TranscriptionStatus.PROCESSING.value:
        last_beat = recording.transcription_updated_at or recording.created_at
        if last_beat and datetime.utcnow() - last_beat > timedelta(seconds=settings.AUDIO_TRANSCRIPTION_STALE_SECONDS):
            return TranscriptionStatus.FAILED.value
    return status


def update_processing_recording(
    recording_id: int, values: dict, job_id: Optional[str] = None, include_unowned: bool = False,
) -> int:
    """Query-update the row while it is still 'processing'; returns the rowcount.

    0 means the recording was deleted (the DELETE route also removes its S3
    object), finalised elsewhere, or — when `job_id` is given — now belongs to a
    different job. In every case the caller must stop. `include_unowned` also
    matches a row no job has claimed yet (a fresh upload whose job stopped before
    its claim landed). Always stamps the heartbeat. Opens and closes its own session so no connection is held across
    the OpenAI calls that surround it. Raises on DB errors.
    """
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        query = db.query(AudioRecording).filter(
            AudioRecording.id == recording_id,
            AudioRecording.transcription_status == TranscriptionStatus.PROCESSING.value,
        )
        if job_id is not None:
            owned = AudioRecording.transcription_job_id == job_id
            if include_unowned:
                owned = or_(owned, AudioRecording.transcription_job_id.is_(None))
            query = query.filter(owned)
        count = query.update(
            {**values, "transcription_updated_at": datetime.utcnow()}, synchronize_session=False
        )
        db.commit()
        return count
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def claim_unowned_recording(recording_id: int, job_id: str) -> int:
    """Take ownership of a freshly uploaded 'processing' row; returns the rowcount.

    The upload route creates the row without a job id. The claim only matches while
    it is still unowned, so if a retry elsewhere has already taken the recording this
    returns 0 and the job stops before doing any work.
    """
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        count = (
            db.query(AudioRecording)
            .filter(
                AudioRecording.id == recording_id,
                AudioRecording.transcription_status == TranscriptionStatus.PROCESSING.value,
                AudioRecording.transcription_job_id.is_(None),
            )
            .update(
                {"transcription_job_id": job_id, "transcription_updated_at": datetime.utcnow()},
                synchronize_session=False,
            )
        )
        db.commit()
        return count
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def recording_exists(recording_id: int) -> bool:
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        return db.query(AudioRecording.id).filter(AudioRecording.id == recording_id).first() is not None
    finally:
        db.close()


def mark_transcription_failed(recording_id: int, job_id: Optional[str] = None) -> None:
    """Best-effort 'failed' write; a no-op if the row is no longer 'processing'
    (or, with `job_id`, belongs to a different job). A row nobody has claimed yet
    counts as this job's: only a fresh upload is ever unowned, and a retry always
    writes its own id."""
    try:
        update_processing_recording(
            recording_id, {"transcription_status": TranscriptionStatus.FAILED.value},
            job_id, include_unowned=True,
        )
    except Exception as e:
        logger.error(f"Could not mark audio recording {recording_id} as failed: {e}")


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------

class TranscriptionJobError(Exception):
    """The job failed; `detail` is safe to show to the user.

    `status_code` is what the legacy synchronous route answers with: 500 by default,
    400 when the recording itself is the problem (unreadable, too long).
    """

    def __init__(self, detail: str, status_code: int = 500):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


@dataclass
class TranscriptionJobResult:
    transcribed_text: str
    duration: Optional[float]
    mp3_key: Optional[str]
    stopped: bool = False  # recording deleted / finalised elsewhere before completion


_jobs: Dict[int, asyncio.Task] = {}
_job_ids: Dict[int, str] = {}  # recording_id -> job id of the task in _jobs
_semaphore: Optional[asyncio.Semaphore] = None


async def _heartbeat_ticker(recording_id: int, job_id: str) -> None:
    """Stamp the heartbeat on a timer for as long as the job lives.

    The stage-boundary heartbeats alone leave gaps as long as the slowest stage (the
    queue wait for a concurrency slot is unbounded), during which a healthy job would
    be reported 'failed' and invite a duplicate retry. Stops by itself once the row is
    no longer this job's to update; the job cancels it on the way out.
    """
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        try:
            if await asyncio.to_thread(update_processing_recording, recording_id, {}, job_id) == 0:
                return
        except Exception as e:
            # A missed beat is harmless; the next tick tries again.
            logger.warning(f"Heartbeat for audio recording {recording_id} failed: {e}")


def _stage_limiter(use_semaphore: bool):
    global _semaphore
    if not use_semaphore:
        return contextlib.nullcontext()
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(settings.AUDIO_TRANSCRIPTION_CONCURRENCY)
    return _semaphore


def _stopped(recording_id: int, duration: Optional[float], mp3_key: Optional[str]) -> TranscriptionJobResult:
    logger.info(f"Audio recording {recording_id} is no longer processing (deleted or finalised elsewhere); stopping job")
    return TranscriptionJobResult(transcribed_text="", duration=duration, mp3_key=mp3_key, stopped=True)


def _log_job_error(error: Exception, user_id: str, session_id: str, recording_id: int) -> None:
    # Parity with the synchronous route this replaced: there, a job failure surfaced as a
    # 500 that the Sentry Starlette integration captured. A background job has no response,
    # so capture explicitly — otherwise an OpenAI/S3 outage failing every transcription
    # would only show up in the admin error log.
    try:
        sentry_sdk.capture_exception(error)
    except Exception:
        pass
    try:
        from app.services.error_logger import log_error_standalone

        log_error_standalone(
            source="services.audio_transcription.job",
            error=error,
            level="ERROR",
            user_id=user_id,
            session_id=session_id,
            details={"recording_id": recording_id},
        )
    except Exception:
        pass  # Don't let error logging crash the job


def _log_unreadable_upload(error: Exception, user_id: str, session_id: str, recording_id: int) -> None:
    # Admin error log only — deliberately no Sentry capture. A file ffmpeg cannot
    # decode is the user's upload, not an outage, and one Sentry error per bad file
    # (each carrying a 500-char ffmpeg dump) buries the real failures.
    try:
        from app.services.error_logger import log_error_standalone

        log_error_standalone(
            source="services.audio_transcription.unreadable_upload",
            error=error,
            level="WARNING",
            user_id=user_id,
            session_id=session_id,
            details={"recording_id": recording_id},
        )
    except Exception:
        pass


def _cleanup_temp_files(*paths: Optional[str], chunk_dir: Optional[str]) -> None:
    # Deliberately synchronous: this runs in `finally`, possibly during task
    # cancellation, where an extra await would not be safe.
    for path in paths:
        if path and os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass
    if chunk_dir is not None:
        shutil.rmtree(chunk_dir, ignore_errors=True)


async def _synthesize_journal(
    *, recording_id: int, session_id: str, user_id: str, original_filename: str,
    transcribed_text: str, ai_summary: Optional[str], duration: float,
) -> None:
    from datetime import date as date_type

    from app.core.database import SessionLocal
    from app.services.journal_service import JournalService

    bg_db = SessionLocal()
    try:
        synthesis_result = await JournalService(bg_db).synthesize_from_audio(
            filename=original_filename,
            transcribed_text=transcribed_text,
            ai_summary=ai_summary or "",
            duration=duration,
            session_id=session_id,
            entry_date=date_type.today(),
            audio_id=recording_id,
            user_id=user_id,
        )
        if synthesis_result.should_create and len(synthesis_result.suggested_entries) > 0:
            logger.info(
                f"Created {len(synthesis_result.suggested_entries)} journal entries from audio recording {recording_id}"
            )
        else:
            logger.info(f"No journal entries created from audio recording {recording_id} (not journal-worthy)")
    except Exception as e:
        # The transcript is already saved; a synthesis failure must not undo that
        logger.warning(f"Failed to create journal entry from audio recording {recording_id}: {e}")
    finally:
        bg_db.close()


async def run_transcription_job(
    *,
    recording_id: int,
    session_id: str,
    user_id: str,
    source_key: str,
    mp3_key: str,
    original_name: str,
    original_filename: str,
    skip_synthesis: bool,
    use_semaphore: bool,
    source_temp_path: Optional[str] = None,
    job_id: Optional[str] = None,
    job_preclaimed: bool = False,
) -> TranscriptionJobResult:
    """Transcode → swap in the MP3 → transcribe → categorise → finalise → synthesise.

    The upload path hands over the request's temp file via `source_temp_path`;
    when it is None (retranscribe) the job downloads `source_key` itself, so the
    route can 202 without waiting on S3. Owns the temp file either way, plus
    everything it creates, and always removes them. Raises
    `TranscriptionJobError` (after marking the row 'failed') with a user-facing
    message; re-raises `CancelledError` after doing the same.

    `job_id` identifies this run in every write. The retranscribe route writes it
    in its claim UPDATE (`job_preclaimed=True`); for a fresh upload the job claims
    the still-unowned row itself as its first step.
    """
    job_id = job_id or str(uuid.uuid4())
    heartbeat_task: Optional[asyncio.Task] = None
    mp3_temp_path: Optional[str] = None
    chunk_dir: Optional[str] = None
    mp3_filename = f"{original_name}.mp3"
    duration_seconds: Optional[float] = None
    # Originals are always transcoded (user-supplied bytes, whatever the extension
    # claims); only an unmarked .mp3 — a key the swap itself produced — is trusted.
    needs_transcode = is_original_upload_key(source_key) or not stored_object_is_mp3(source_key)
    needs_swap = mp3_key != source_key

    try:
        if not job_preclaimed and claim_unowned_recording(recording_id, job_id) == 0:
            return _stopped(recording_id, None, mp3_key)

        # Started before the queue wait: that wait is unbounded, and a queued row
        # whose heartbeat went stale would be reported 'failed' and invite a
        # duplicate retry while this job is still alive.
        heartbeat_task = asyncio.create_task(
            _heartbeat_ticker(recording_id, job_id), name=f"transcribe-heartbeat-{recording_id}"
        )

        async with _stage_limiter(use_semaphore):
            # Ownership check now that a slot is held — no point downloading and
            # transcoding for a recording that was deleted or taken over while queued.
            if update_processing_recording(recording_id, {}, job_id) == 0:
                return _stopped(recording_id, None, mp3_key)

            # 0. Retranscribe path: fetch the stored object back from S3
            if source_temp_path is None:
                source_fd, source_temp_path = tempfile.mkstemp(suffix=safe_temp_suffix(source_key))
                os.close(source_fd)
                if not await s3_service.download_file_to_path(source_key, source_temp_path):
                    raise ValueError(f"Could not download stored audio for recording {recording_id}")

            # 1. Transcode (a retry of an already-converted recording skips this)
            if needs_transcode:
                mp3_temp_fd, mp3_temp_path = tempfile.mkstemp(suffix=".mp3")
                os.close(mp3_temp_fd)
                try:
                    await asyncio.to_thread(_transcode_to_mp3, source_temp_path, mp3_temp_path)
                except UnreadableAudioError as e:
                    # Handled failure: WARNING in the admin error log, no Sentry
                    # (the generic handler below would capture it like an outage).
                    logger.warning(f"Audio recording {recording_id}: {e}")
                    _log_unreadable_upload(e, user_id, session_id, recording_id)
                    raise TranscriptionJobError(TRANSCRIPTION_UNREADABLE_DETAIL, status_code=400) from e
            else:
                mp3_temp_path = source_temp_path

            duration_seconds = await asyncio.to_thread(probe_audio_duration, mp3_temp_path)
            if duration_seconds is None:
                raise ValueError("Unable to determine audio duration after transcoding")
            if duration_seconds > MAX_AUDIO_DURATION_SECONDS:
                # Only reachable for containers without duration metadata (webm) —
                # the request phase rejects everything else before storing it
                too_long = audio_too_long_error(duration_seconds)
                raise TranscriptionJobError(too_long.detail, status_code=too_long.status_code)

            # 2. Replace the stored original with the browser-friendly MP3. Both
            # branches stamp the heartbeat, covering the transcode above.
            if needs_swap:
                uploaded = await s3_service.upload_file_from_path(mp3_temp_path, mp3_key, "audio/mpeg", mp3_filename)
                if not uploaded:
                    raise ValueError("S3 upload of transcoded MP3 failed")
                swapped = update_processing_recording(recording_id, {
                    "s3_key": mp3_key,
                    "filename": mp3_filename,
                    "duration": duration_seconds,
                }, job_id)
                if swapped == 0:
                    # Row deleted — don't leave the MP3 we just uploaded as an orphan.
                    # If the row still exists, another job has taken the recording
                    # over and uses this same key, so the object is not ours to remove.
                    if not await asyncio.to_thread(recording_exists, recording_id):
                        await s3_service.delete_file(mp3_key)
                    return _stopped(recording_id, duration_seconds, mp3_key)
                await s3_service.delete_file(source_key)
                logger.info(f"Audio recording {recording_id}: stored MP3")
            else:
                if update_processing_recording(recording_id, {"duration": duration_seconds}, job_id) == 0:
                    return _stopped(recording_id, duration_seconds, mp3_key)

            # 3. Transcribe, in chunks OpenAI will accept
            if duration_seconds > MAX_CHUNK_DURATION_SECONDS:
                chunk_dir = tempfile.mkdtemp(prefix="audio_chunks_")
                chunk_paths = await asyncio.to_thread(_segment_mp3, mp3_temp_path, chunk_dir, MAX_CHUNK_DURATION_SECONDS)
                logger.info(
                    f"Audio recording {recording_id}: split into {len(chunk_paths)} chunks "
                    f"of up to {MAX_CHUNK_DURATION_SECONDS}s each"
                )
                # Heartbeat after segmentation: its 300s plus a worst-case first
                # chunk (3 × 300s) would otherwise brush the 20-min stale window
                if update_processing_recording(recording_id, {}, job_id) == 0:
                    return _stopped(recording_id, duration_seconds, mp3_key)
            else:
                chunk_paths = [mp3_temp_path]

            transcribed_parts: List[str] = []
            for i, chunk_path in enumerate(chunk_paths):
                logger.info(f"Audio recording {recording_id}: transcribing chunk {i + 1}/{len(chunk_paths)}")
                chunk_buffer = io.BytesIO(await asyncio.to_thread(_read_file_bytes, chunk_path))
                chunk_filename = f"{original_name}_chunk_{i + 1}.mp3" if len(chunk_paths) > 1 else mp3_filename
                chunk_text = await openai_service.transcribe_audio(chunk_buffer, chunk_filename)
                del chunk_buffer
                if chunk_text is None:
                    # A failed chunk (retries exhausted) must fail the whole job — a
                    # transcript with a silent 20-minute hole saved as 'completed'
                    # would feed journal synthesis with gapped medical content.
                    raise TranscriptionJobError(TRANSCRIPTION_FAILED_DETAIL)
                transcribed_parts.append(chunk_text)

                # Chunk files are only needed once — free the disk early
                if chunk_dir is not None:
                    os.unlink(chunk_path)

                # Heartbeat: keeps the stale rule quiet and notices a deletion mid-job
                if update_processing_recording(recording_id, {}, job_id) == 0:
                    return _stopped(recording_id, duration_seconds, mp3_key)

            transcribed_text = " ".join(transcribed_parts).strip()

        # The rest is OpenAI/DB-bound, not CPU/memory-bound — release the slot first
        if not transcribed_text:
            raise TranscriptionJobError(TRANSCRIPTION_EMPTY_DETAIL)

        # 4. Categorise (best effort — the recording saves without a category if this fails)
        recording_category = None
        ai_summary = None
        try:
            categorization = await openai_service.categorize_audio_recording(
                transcribed_text, duration_seconds, user_id=user_id
            )
            try:
                recording_category = AudioRecordingCategory(categorization["category"])
            except (ValueError, KeyError):
                recording_category = AudioRecordingCategory.OTHER
            ai_summary = categorization.get("summary", "")
        except Exception as e:
            logger.warning(f"AI categorization failed for audio recording {recording_id}: {e}. Saving without category.")

        # 5. Finalise — clients polling the recording see the transcript from here on
        finalised = update_processing_recording(recording_id, {
            "transcribed_text": transcribed_text,
            "category": recording_category,
            "ai_summary": ai_summary,
            "transcription_status": TranscriptionStatus.COMPLETED.value,
        }, job_id)
        if finalised == 0:
            return _stopped(recording_id, duration_seconds, mp3_key)
        logger.info(f"Audio recording {recording_id} transcribed ({len(transcribed_text)} chars)")

        # 6. Journal synthesis (management uploads only — conversation recordings
        # synthesise when the transcribed text is sent as a message)
        if skip_synthesis:
            logger.info(f"Audio recording {recording_id}: skipping journal synthesis (conversation recording)")
        else:
            await _synthesize_journal(
                recording_id=recording_id, session_id=session_id, user_id=user_id,
                original_filename=original_filename, transcribed_text=transcribed_text,
                ai_summary=ai_summary, duration=duration_seconds,
            )

        return TranscriptionJobResult(transcribed_text=transcribed_text, duration=duration_seconds, mp3_key=mp3_key)

    except TranscriptionJobError as e:
        logger.error(f"Transcription job for audio recording {recording_id} failed: {e.detail}")
        mark_transcription_failed(recording_id, job_id)
        raise
    except asyncio.CancelledError:
        logger.warning(f"Transcription job for audio recording {recording_id} cancelled; marked failed for retry")
        mark_transcription_failed(recording_id, job_id)
        raise
    except Exception as e:
        logger.error(f"Transcription job for audio recording {recording_id} errored: {e}", exc_info=True)
        _log_job_error(e, user_id, session_id, recording_id)
        mark_transcription_failed(recording_id, job_id)
        raise TranscriptionJobError(TRANSCRIPTION_FAILED_DETAIL) from e
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
        _cleanup_temp_files(source_temp_path, mp3_temp_path, chunk_dir=chunk_dir)


def _on_job_done(recording_id: int, task: asyncio.Task) -> None:
    # A retry may have registered a newer task for the same recording
    if _jobs.get(recording_id) is task:
        _jobs.pop(recording_id, None)
        _job_ids.pop(recording_id, None)
    if task.cancelled():
        return
    exc = task.exception()  # also marks the exception as retrieved
    if exc is None or isinstance(exc, TranscriptionJobError):
        return  # handled and logged inside the job
    logger.error(f"Unhandled error in transcription job for audio recording {recording_id}: {exc}", exc_info=exc)
    try:
        sentry_sdk.capture_exception(exc)
    except Exception:
        pass


def has_active_job(recording_id: int) -> bool:
    """Whether this instance already runs a live job for the recording."""
    task = _jobs.get(recording_id)
    return task is not None and not task.done()


def start_transcription_job(**job_kwargs) -> asyncio.Task:
    """Launch `run_transcription_job` detached from the current request.

    Returns the task so the legacy synchronous path can wait on it (shielded).
    Refuses a recording this instance is already processing: overwriting the
    registry entry would orphan the first task (uncancellable on shutdown,
    uncounted, and racing the second over the same S3 keys).
    """
    recording_id = job_kwargs["recording_id"]
    if has_active_job(recording_id):
        raise RuntimeError(f"A transcription job for recording {recording_id} is already running")
    # A caller that already wrote a job id into the row (the retranscribe claim) passes
    # it in; otherwise the job claims the unowned row itself under a fresh id.
    job_id = job_kwargs.pop("job_id", None)
    job_preclaimed = job_id is not None
    job_id = job_id or str(uuid.uuid4())
    task = asyncio.create_task(
        run_transcription_job(**job_kwargs, job_id=job_id, job_preclaimed=job_preclaimed),
        name=f"transcribe-{recording_id}",
    )
    _jobs[recording_id] = task
    _job_ids[recording_id] = job_id
    task.add_done_callback(lambda t: _on_job_done(recording_id, t))
    return task


def inflight_transcription_count() -> int:
    return len(_jobs)


async def fail_inflight_transcriptions() -> None:
    """Shutdown hook: cancel every in-flight job and mark its recording 'failed'.

    Render redeploys on every push; without this a recording uploaded during a
    deploy would show "Transcribing…" until the stale rule flips it. uvicorn runs
    lifespan shutdown before asyncio.run() cancels stray tasks, so these writes land.
    """
    tasks = dict(_jobs)
    job_ids = dict(_job_ids)  # snapshot: the done callbacks empty the registry
    if not tasks:
        return
    logger.warning(
        f"Shutdown: cancelling {len(tasks)} in-flight transcription job(s); "
        "they can be retried from Audio Recordings"
    )
    for task in tasks.values():
        task.cancel()
    await asyncio.wait(list(tasks.values()), timeout=5)
    for recording_id in tasks:
        # No-op when the job already did it. Scoped to this instance's job id so a
        # recording another instance has since taken over is left alone.
        mark_transcription_failed(recording_id, job_ids.get(recording_id))
