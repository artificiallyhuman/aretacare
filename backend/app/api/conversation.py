from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Request, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, cast, Integer
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from app.core.background_tasks import start_background_task
from app.core.config import settings
from app.core.database import SessionLocal, get_db
from app.core.rate_limit import limiter, RateLimits
from app.core.upload import read_upload_with_limit
from app.models import User, Session as SessionModel, Conversation, Document, AudioRecording
from app.models.audio_recording import TranscriptionStatus
from app.models.conversation import MessageRole, MessageType
from app.models.journal import JournalEntry
from app.schemas.conversation import (
    MessageRequest,
    MessageResponse,
    ConversationHistory,
    UpdateMessageRequest,
    UpdateMessageResponse,
    MAX_MESSAGE_CONTENT_CHARS,
)
from app.services.openai_service import openai_service, ImageProcessingError
from app.services.chat_tools import ChatToolRunner
from app.services.journal_service import JournalService
from app.services.s3_service import s3_service
from app.services.talk_session_service import effective_summary_card, talk_ids_still_saving
from app.services.audio_transcription_service import (
    MAX_AUDIO_DURATION_SECONDS,
    TRANSCRIPTION_EMPTY_DETAIL,
    TranscriptionJobError,
    audio_too_long_error,
    build_audio_keys,
    probe_audio_duration,
    safe_temp_suffix,
    start_transcription_job,
)
from app.services.security_service import SecurityService
from app.api.auth import get_current_user, require_ai_data_sharing_consent
from app.api.permissions import check_session_access
from app.api.source_tags import session_has_collaborators, build_source_tag_info, get_user_map
from typing import Optional
from datetime import datetime, date as date_type, timedelta
import logging
import io
import tempfile
import os
import asyncio
import contextlib
import time

logger = logging.getLogger(__name__)


def _calculate_usage_patterns(db: Session, session_id: str) -> dict:
    """Calculate usage patterns for the current session"""
    now = datetime.utcnow()

    # Calculate time ranges
    one_day_ago = now - timedelta(days=1)
    seven_days_ago = now - timedelta(days=7)
    thirty_days_ago = now - timedelta(days=30)

    # Count conversations in each time period
    conversations_1d = db.query(func.count(Conversation.id)).filter(
        Conversation.session_id == session_id,
        Conversation.created_at >= one_day_ago
    ).scalar() or 0

    conversations_7d = db.query(func.count(Conversation.id)).filter(
        Conversation.session_id == session_id,
        Conversation.created_at >= seven_days_ago
    ).scalar() or 0

    conversations_30d = db.query(func.count(Conversation.id)).filter(
        Conversation.session_id == session_id,
        Conversation.created_at >= thirty_days_ago
    ).scalar() or 0

    # Count journal entries in each time period
    journal_1d = db.query(func.count(JournalEntry.id)).filter(
        JournalEntry.session_id == session_id,
        JournalEntry.created_at >= one_day_ago
    ).scalar() or 0

    journal_7d = db.query(func.count(JournalEntry.id)).filter(
        JournalEntry.session_id == session_id,
        JournalEntry.created_at >= seven_days_ago
    ).scalar() or 0

    journal_30d = db.query(func.count(JournalEntry.id)).filter(
        JournalEntry.session_id == session_id,
        JournalEntry.created_at >= thirty_days_ago
    ).scalar() or 0

    return {
        "conversations_1d": conversations_1d,
        "conversations_7d": conversations_7d,
        "conversations_30d": conversations_30d,
        "journal_entries_1d": journal_1d,
        "journal_entries_7d": journal_7d,
        "journal_entries_30d": journal_30d
    }


# Earlier messages sent to the model with a new one.
CHAT_HISTORY_MESSAGES = 29


def _messages_before(db: Session, session_id: str, message_id: int) -> list:
    """The conversation leading up to a message just saved, oldest first, for the model.

    By ID, not "all but the last row": in a shared care session another person's message
    can be saved in between, and it, not ours, is then the last one.
    """
    rows = db.query(Conversation).filter(
        Conversation.session_id == session_id,
        Conversation.id < message_id,
    ).order_by(Conversation.created_at.desc(), Conversation.id.desc()).limit(CHAT_HISTORY_MESSAGES).all()
    return [{"role": row.role.value, "content": row.content} for row in reversed(rows)]


router = APIRouter(prefix="/conversation", tags=["conversation"])

# How long a chat turn may run, from its start, before it answers without waiting for its
# journal synthesis. The reply has its own deadline (ai_config.CHAT_REPLY_DEADLINE_SECONDS),
# but synthesis and the embeddings after it had none, so a slow turn could pass
# Cloudflare's ~100 s origin timeout: a 524 for a reply that was already saved, and a
# resend posted the message (and its journal entries) twice. Synthesis that is still
# running then finishes in the background. Neither client reads the synthesis fields of
# the response.
TURN_RESPONSE_BUDGET_SECONDS = 90


def _synthesis_unavailable(warning: str):
    from app.schemas.journal import JournalSynthesisResult
    return JournalSynthesisResult(
        should_create=False,
        reasoning="Synthesis temporarily unavailable",
        suggested_entries=[],
        warning=warning,
    )


_CONVERSATION_SYNTHESIS_WARNING = (
    "Your message and the reply were saved, but the journal could not be updated from this "
    "exchange. You can add a journal entry manually if needed."
)


async def _synthesize_turn(
    done: asyncio.Future,
    *,
    session_id: str,
    user_id: str,
    document_id: Optional[int],
    document_url: Optional[str],
    extracted_text: Optional[str],
    complete_message: str,
    ai_response_text: str,
    user_message_id: int,
    assistant_message_id: int,
    audio_recording_id: Optional[int],
    user_date: Optional[date_type],
    restated_records: bool,
) -> None:
    """Journal synthesis for one chat turn, on its own database session so it can outlive
    the request (see TURN_RESPONSE_BUDGET_SECONDS). Sets `done` to the synthesis result
    once the entries are committed, then embeds them. Never raises: the reply is already
    saved, and a synthesis failure becomes a warning result."""
    db = SessionLocal()
    try:
        journal_service = JournalService(db)
        # --- Begin atomic zone: journal entries + synthesis flag ---
        # Writes made during synthesis are flushed (not committed) until the end, so
        # the entries and the "synthesized" flag either all persist or all roll back.

        # Use comprehensive document synthesis if a document was uploaded
        # Otherwise use conversational synthesis (auto_commit=False defers commit)
        if document_id:
            # Get document details for comprehensive synthesis
            doc = db.query(Document).filter(
                Document.id == document_id,
                Document.session_id == session_id,
            ).first()
            try:
                synthesis_result = await journal_service.synthesize_from_document(
                    filename=doc.filename if doc else "Unknown document",
                    ai_description=doc.ai_description if (doc and doc.ai_description) else "",
                    session_id=session_id,
                    document_url=document_url,  # Use presigned URL for native file support
                    content_type=doc.content_type if doc else None,
                    extracted_text=extracted_text or "",  # Fallback only if URL unavailable
                    entry_date=user_date,
                    document_id=document_id,
                    user_id=user_id,
                    auto_commit=False
                )
            except Exception as synth_err:
                logger.error(f"Document synthesis failed, continuing without journal entries: {synth_err}", exc_info=True)
                # Discard any entries flushed before the failure.
                db.rollback()
                try:
                    from app.services.error_logger import log_database_error
                    log_database_error(
                        db=db,
                        source="api.conversation.send_message.document_synthesis",
                        error=synth_err,
                        user_id=user_id,
                        session_id=session_id,
                        details={"document_id": document_id}
                    )
                except Exception as log_error:
                    logger.error(f"Failed to log error to database: {log_error}")
                synthesis_result = _synthesis_unavailable(
                    "The document could not be fully analyzed for journal entries. Your AI response has been saved. You can re-upload the document to retry."
                )
        else:
            # Regular conversational synthesis. A failure here must not cost the user
            # the reply that is already saved: drop the partial journal writes, keep
            # the reply, and say so in `processing_warning`.
            try:
                synthesis_result = await journal_service.assess_and_synthesize(
                    user_message=complete_message,
                    ai_response=ai_response_text,
                    session_id=session_id,
                    conversation_id=user_message_id,
                    entry_date=user_date,
                    audio_recording_id=audio_recording_id,
                    user_id=user_id,
                    auto_commit=False,
                    restated_records=restated_records,
                )
            except Exception as synth_err:
                logger.error(f"Conversation synthesis failed, continuing without journal entries: {synth_err}", exc_info=True)
                db.rollback()
                try:
                    from app.services.error_logger import log_database_error
                    log_database_error(
                        db=db,
                        source="api.conversation.send_message.conversation_synthesis",
                        error=synth_err,
                        user_id=user_id,
                        session_id=session_id,
                        details={"conversation_id": user_message_id}
                    )
                except Exception as log_error:
                    logger.error(f"Failed to log error to database: {log_error}")
                synthesis_result = _synthesis_unavailable(_CONVERSATION_SYNTHESIS_WARNING)

        try:
            # Mark messages as synthesized if entries were created
            if synthesis_result.should_create and len(synthesis_result.suggested_entries) > 0:
                # Use raw SQL to update without triggering onupdate on updated_at
                # Explicitly preserve updated_at as NULL for new messages
                from sqlalchemy import text
                db.execute(
                    text("""
                        UPDATE conversations
                        SET synthesized_to_journal = true, updated_at = NULL
                        WHERE id IN (:user_id, :assistant_id)
                    """),
                    {"user_id": user_message_id, "assistant_id": assistant_message_id}
                )

            # Commit journal entries + synthesis flag together
            db.commit()
        except Exception as commit_err:
            # The reply is already saved; losing the journal writes is the lesser failure.
            logger.error(f"Committing journal synthesis failed, continuing without journal entries: {commit_err}", exc_info=True)
            db.rollback()
            synthesis_result = _synthesis_unavailable(_CONVERSATION_SYNTHESIS_WARNING)
        # --- End atomic zone ---

        if not done.done():
            done.set_result(synthesis_result)

        # Deferred embeddings for journal entries created during synthesis.
        # Runs after commit so entries are persisted regardless of embedding success.
        if synthesis_result.created_entries:
            from app.services.embedding_service import EmbeddingService
            embedding_service = EmbeddingService(db)
            for created_entry in synthesis_result.created_entries:
                try:
                    await embedding_service.embed_journal_entry(created_entry)
                except Exception as embed_err:
                    logger.warning(f"Deferred embedding failed for entry {created_entry.id}: {embed_err}")
    except Exception as e:
        logger.error(f"Journal synthesis for a chat turn failed: {e}", exc_info=True)
        with contextlib.suppress(Exception):
            db.rollback()
        if not done.done():
            done.set_result(_synthesis_unavailable(_CONVERSATION_SYNTHESIS_WARNING))
    finally:
        if not done.done():
            # Cancelled (shutdown) before the result was ready.
            done.cancel()
        db.close()


@router.post("/message", response_model=dict)
@limiter.limit(RateLimits.AI_CHAT)
async def send_message(
    request: Request,
    message_request: MessageRequest,
    current_user: User = Depends(require_ai_data_sharing_consent),
    db: Session = Depends(get_db)
):
    """Send a message in the conversation (with optional rich media)"""
    turn_started = time.monotonic()
    # Extract parameters from request model
    content = message_request.content
    session_id = message_request.session_id
    message_type = message_request.message_type
    document_id = message_request.document_id
    audio_recording_id = message_request.audio_recording_id
    entry_date = message_request.entry_date
    user_timezone = message_request.user_timezone
    current_time = message_request.current_time

    if len(content) > MAX_MESSAGE_CONTENT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"This message is too long. Please keep it under {MAX_MESSAGE_CONTENT_CHARS:,} "
                   "characters, or upload it as a document instead.",
        )

    # Verify user has access to session (owner or collaborator)
    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Care session not found")
    check_session_access(session, current_user.id, db)

    # Attached resource IDs come from the request body, so they must be scoped to the care
    # session authorized above. Looking them up by ID alone would let any authenticated user
    # attach — and thereby read — another session's document or recording by guessing its
    # (sequential) ID. Validated before the try block so the 404 isn't swallowed by the
    # broad `except Exception` that turns failures into a generic 500.
    attached_doc = None
    if document_id:
        attached_doc = db.query(Document).filter(
            Document.id == document_id,
            Document.session_id == session_id,
        ).first()
        if not attached_doc:
            raise HTTPException(status_code=404, detail="Document not found")

    if audio_recording_id:
        attached_recording = db.query(AudioRecording).filter(
            AudioRecording.id == audio_recording_id,
            AudioRecording.session_id == session_id,
        ).first()
        if not attached_recording:
            raise HTTPException(status_code=404, detail="Audio recording not found")

    try:
        # Get extracted text, media URL, and content type if document/image message
        extracted_text = None
        generated_media_url = None
        doc_content_type = None

        if attached_doc:
            extracted_text = attached_doc.extracted_text
            doc_content_type = attached_doc.content_type
            # Generate presigned URL for documents and images (for the chat model's native file support)
            generated_media_url = s3_service.generate_presigned_url(attached_doc.s3_key)  # 15 minutes (default)

        # Create user message
        user_message = Conversation(
            session_id=session_id,
            role=MessageRole.USER,
            content=content,
            message_type=MessageType(message_type),
            document_id=document_id,
            audio_recording_id=audio_recording_id,
            # Only ever a URL this server generated for the attached document. A URL
            # supplied by the client is not accepted: other participants' apps load it.
            media_url=generated_media_url,
            extracted_text=extracted_text,
            created_by_user_id=current_user.id  # Track creator for collaborative sessions
        )
        db.add(user_message)
        db.commit()
        db.refresh(user_message)

        history_messages = _messages_before(db, session_id, user_message.id)

        # Get journal context (older, recent, and semantically relevant)
        journal_service = JournalService(db)
        older_journal, recent_journal, relevant_journal = await journal_service.format_journal_context_with_semantic(
            session_id, user_message=content
        )

        # Build complete message with extracted text for journal synthesis
        complete_message = content
        if extracted_text:
            complete_message = f"{content}\n\n[Document content]:\n{extracted_text}"

        # Calculate usage patterns for user context
        usage_patterns = _calculate_usage_patterns(db, session_id)

        # Everything the rest of the request needs from ORM objects is copied into plain
        # values here, because ending the transaction below expires those objects and
        # touching one afterwards would quietly check a connection back out.
        user_id = current_user.id
        user_message_id = user_message.id
        user_message_audio_id = user_message.audio_recording_id
        session_owner_id = session.owner_id
        session_name = session.name

        # Read-only lookups the model may make while answering. The care session and
        # user are the ones authorized above, never anything the model supplies.
        lookup_runner = (
            ChatToolRunner(db, session_id=session_id, user_id=user_id)
            if settings.CHAT_TOOLS_ENABLED else None
        )

        # End the read transaction before the model call. The session holds its pooled
        # connection for as long as a transaction is open, and the call below can take
        # a minute or more: left open, every in-flight chat turn would pin one
        # connection doing nothing. Nothing is pending (the user message is committed),
        # so this only returns the connection to the pool.
        db.rollback()

        # Get AI response with journal context, usage metadata, and native file/image support
        ai_response_text = await openai_service.chat_with_journal(
            message=content,  # Don't include extracted text - use native file support for PDFs
            conversation_history=history_messages,
            older_journal_context=older_journal,
            recent_journal_context=recent_journal,
            relevant_journal_context=relevant_journal,
            document_url=generated_media_url if document_id else None,
            document_type=message_type if document_id else None,
            content_type=doc_content_type,
            extracted_text=extracted_text,
            user_timezone=user_timezone,
            current_time=current_time,
            usage_patterns=usage_patterns,
            user_id=user_id,
            tool_runner=lookup_runner,
        )

        # The reply is committed on its own, before journal synthesis. Synthesis is a
        # second model call that can fail independently; if the reply shared its
        # transaction, that failure would discard an answer the user is waiting for
        # while their own message stayed saved, and a retry would post it twice.
        assistant_message = Conversation(
            session_id=session_id,
            role=MessageRole.ASSISTANT,
            content=ai_response_text,
            message_type=MessageType.TEXT
        )
        db.add(assistant_message)
        db.commit()
        db.refresh(assistant_message)
        assistant_message_id = assistant_message.id
        assistant_payload = {
            "id": assistant_message_id,
            "role": assistant_message.role.value,
            "content": assistant_message.content,
            "created_at": assistant_message.created_at.isoformat(),
        }
        # Release the connection again before synthesis starts.
        db.rollback()

        # Parse user's local date if provided, otherwise use server date
        user_date = None
        if entry_date:
            try:
                user_date = date_type.fromisoformat(entry_date)
            except ValueError:
                logger.warning(f"Invalid entry_date format: {entry_date}, using server date")

        # Journal synthesis runs on its own session, and the reply waits for it only while
        # the turn is inside TURN_RESPONSE_BUDGET_SECONDS; past that it finishes in the
        # background.
        synthesis_done = asyncio.get_running_loop().create_future()
        start_background_task(_synthesize_turn(
            synthesis_done,
            session_id=session_id,
            user_id=user_id,
            document_id=document_id,
            document_url=generated_media_url,
            extracted_text=extracted_text,
            complete_message=complete_message,
            ai_response_text=ai_response_text,
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
            audio_recording_id=user_message_audio_id,
            user_date=user_date,
            restated_records=bool(lookup_runner and lookup_runner.calls),
        ), name=f"chat-synthesis-{assistant_message_id}")
        wait_seconds = max(TURN_RESPONSE_BUDGET_SECONDS - (time.monotonic() - turn_started), 1.0)
        try:
            synthesis_result = await asyncio.wait_for(asyncio.shield(synthesis_done), timeout=wait_seconds)
        except asyncio.TimeoutError:
            synthesis_result = None
            logger.warning("Chat turn answered before its journal synthesis finished; it continues in the background")
        except asyncio.CancelledError:
            if not synthesis_done.cancelled():
                raise  # this request itself was cancelled
            synthesis_result = None  # the synthesis was (shutdown); the reply is saved

        # Push notification for shared sessions (non-blocking, fire-and-forget)
        try:
            from app.models import SessionCollaborator
            collaborators = db.query(SessionCollaborator.user_id).filter(
                SessionCollaborator.session_id == session_id
            ).all()
            if collaborators:
                all_participant_ids = [c.user_id for c in collaborators] + [session_owner_id]
                from app.services.push_notification_service import PushNotificationService
                PushNotificationService.notify_new_message(
                    session_id=session_id,
                    session_name=session_name,
                    sender_user_id=user_id,
                    collaborator_user_ids=all_participant_ids,
                )
        except Exception as push_err:
            logger.warning(f"Push notification failed (non-fatal): {push_err}")

        if synthesis_result is None:
            return {"message": assistant_payload, "journal_suggestion": None, "processing_warning": None}

        return {
            "message": assistant_payload,
            "journal_suggestion": {
                "should_create": synthesis_result.should_create,
                "reasoning": synthesis_result.reasoning,
                "entries": [
                    {
                        "title": entry.title,
                        "content": entry.content,
                        "entry_type": entry.entry_type.value,
                        "confidence": entry.confidence
                    }
                    for entry in synthesis_result.suggested_entries
                ],
                "warning": synthesis_result.warning
            } if synthesis_result.should_create else None,
            "processing_warning": synthesis_result.warning if synthesis_result and synthesis_result.warning else None
        }

    except ImageProcessingError as e:
        db.rollback()
        # Return a user-friendly error for image processing issues
        raise HTTPException(status_code=400, detail=str(e))

    except Exception as e:
        db.rollback()

        # Log error to database for admin visibility
        try:
            from app.services.error_logger import log_database_error
            log_database_error(
                db=db,
                source="api.conversation.send_message",
                error=e,
                user_id=current_user.id,
                session_id=session_id,
                details={
                    "message_length": len(content) if content else 0,
                    "has_document": document_id is not None
                }
            )
        except Exception as log_error:
            logger.error(f"Failed to log error to database: {log_error}")

        raise HTTPException(status_code=500, detail="Error processing message. Please try again.")


@router.get("/{session_id}/history", response_model=ConversationHistory)
async def get_conversation_history(
    session_id: str,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=10000),
    before_id: int = Query(None, description="Cursor: return messages with id < this value (preferred over offset for deep pagination)"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get conversation history with rich media and pagination"""
    # Verify user has access to session (owner or collaborator)
    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Care session not found")
    check_session_access(session, current_user.id, db)

    # Get total message count for pagination
    total_count = db.query(Conversation).filter(
        Conversation.session_id == session_id
    ).count()

    # Build query — use cursor (before_id) when provided for O(1) pagination,
    # fall back to OFFSET for backward compatibility
    query = db.query(Conversation).filter(Conversation.session_id == session_id)
    if before_id is not None:
        query = query.filter(Conversation.id < before_id)
    query = query.order_by(Conversation.id.desc()).limit(limit)
    if before_id is None:
        query = query.offset(offset)
    messages = query.all()
    # Reverse to get chronological order for display
    messages = list(reversed(messages))

    # Batch load all documents for image and document messages in ONE query (fixes N+1)
    doc_ids = [
        msg.document_id for msg in messages
        if msg.document_id and msg.message_type in [MessageType.IMAGE, MessageType.DOCUMENT]
    ]
    docs_by_id = {}
    if doc_ids:
        docs = db.query(Document).filter(Document.id.in_(doc_ids)).all()
        docs_by_id = {doc.id: doc for doc in docs}

    # Check if session has collaborators (for source tag attribution)
    has_collaborators = session_has_collaborators(session_id, db)

    # Batch load user info for source tags if session has collaborators
    user_map = {}
    if has_collaborators:
        user_ids = []
        for msg in messages:
            if msg.created_by_user_id:
                user_ids.append(msg.created_by_user_id)
            if msg.last_edited_by_user_id:
                user_ids.append(msg.last_edited_by_user_id)
        user_map = get_user_map(user_ids, db)

    # Talk cards still "saving" long after the call: whose save is in fact still running.
    still_saving = talk_ids_still_saving(db, session_id, messages)

    # Convert to response format (including rich media fields)
    message_responses = []
    for msg in messages:
        # Regenerate presigned URLs for images (30 min) and thumbnails (6 hours)
        # A stored URL is only returned for messages still tied to a document (those
        # URLs were generated server-side); anything else is not passed through.
        media_url = msg.media_url if msg.document_id else None
        thumbnail_url = None
        document_filename = None

        if msg.document_id:
            doc = docs_by_id.get(msg.document_id)
            if doc:
                document_filename = doc.filename
                if msg.message_type == MessageType.IMAGE:
                    # For images, regenerate the image URL (30 min)
                    media_url = s3_service.generate_presigned_url(doc.s3_key)
                elif msg.message_type == MessageType.DOCUMENT and doc.thumbnail_s3_key:
                    # For document thumbnails (PDFs), generate thumbnail URL (6 hours)
                    thumbnail_url = s3_service.generate_presigned_url(doc.thumbnail_s3_key, expiration=21600)

        # A Talk card left "saving" by a finalizer that died reads as failed.
        content, message_metadata = effective_summary_card(
            msg.content, msg.message_metadata, msg.created_at, still_saving
        )
        msg_dict = {
            "id": msg.id,
            "session_id": msg.session_id,
            "role": msg.role,
            "content": content,
            "created_at": msg.created_at,
            "updated_at": msg.updated_at,
            "message_type": msg.message_type,
            "document_id": msg.document_id,
            "media_url": media_url,
            "thumbnail_url": thumbnail_url,
            "document_filename": document_filename,
            "extracted_text": msg.extracted_text,
            "message_metadata": message_metadata,
            # Source tags only when session has collaborators
            "created_by": build_source_tag_info(user_map.get(msg.created_by_user_id)) if has_collaborators and msg.created_by_user_id else None,
            "last_edited_by": build_source_tag_info(user_map.get(msg.last_edited_by_user_id)) if has_collaborators and msg.last_edited_by_user_id else None
        }
        message_responses.append(MessageResponse(**msg_dict))

    # Calculate if there are more (older) messages to load
    if before_id is not None:
        # Cursor mode: check if there are messages with IDs lower than our oldest result
        if messages:
            oldest_returned_id = messages[0].id
            has_more = db.query(Conversation).filter(
                Conversation.session_id == session_id,
                Conversation.id < oldest_returned_id
            ).limit(1).count() > 0
        else:
            has_more = False
    else:
        has_more = (offset + limit) < total_count

    return {"messages": message_responses, "total_count": total_count, "has_more": has_more}


@router.patch("/{message_id}", response_model=UpdateMessageResponse)
async def update_message(
    message_id: int,
    update_data: UpdateMessageRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update a user message in the conversation"""
    if len(update_data.content) > MAX_MESSAGE_CONTENT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"This message is too long. Please keep it under {MAX_MESSAGE_CONTENT_CHARS:,} characters.",
        )

    # Get the message
    message = db.query(Conversation).filter(Conversation.id == message_id).first()
    if not message:
        raise HTTPException(status_code=404, detail="Message not found")

    # Verify message is from a user (not assistant)
    if message.role != MessageRole.USER:
        raise HTTPException(status_code=400, detail="Only user messages can be edited")

    # Verify user has access to session (owner or collaborator)
    session = db.query(SessionModel).filter(SessionModel.id == message.session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Care session not found")
    check_session_access(session, current_user.id, db)

    # Update message content
    message.content = update_data.content
    message.updated_at = datetime.utcnow()
    message.last_edited_by_user_id = current_user.id  # Track editor for collaborative sessions

    db.commit()
    db.refresh(message)

    # Build source tag for editor if session has collaborators
    has_collaborators = session_has_collaborators(message.session_id, db)
    last_edited_by = build_source_tag_info(current_user) if has_collaborators else None

    return UpdateMessageResponse(
        id=message.id,
        content=message.content,
        updated_at=message.updated_at,
        last_edited_by=last_edited_by
    )


@router.post("/{message_id}/reset", response_model=dict)
async def reset_to_message(
    message_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Reset conversation to a specific message, deleting everything after it.

    Deletes all messages after the specified message, along with any documents,
    audio recordings, and journal entries associated with deleted messages.
    """
    # Get the anchor message
    message = db.query(Conversation).filter(Conversation.id == message_id).first()
    if not message:
        raise HTTPException(status_code=404, detail="Message not found")

    # Verify user has access to session
    session = db.query(SessionModel).filter(SessionModel.id == message.session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Care session not found")
    check_session_access(session, current_user.id, db)

    session_id = message.session_id

    try:
        # Find all messages after the anchor message
        messages_to_delete = db.query(Conversation).filter(
            Conversation.session_id == session_id,
            Conversation.id > message_id
        ).all()

        if not messages_to_delete:
            return {
                "deleted_messages": 0,
                "deleted_documents": 0,
                "deleted_audio": 0,
                "deleted_journal_entries": 0
            }

        deleted_message_ids = [m.id for m in messages_to_delete]

        # Collect linked document and audio IDs.
        #
        # These IDs are re-verified against this care session before use. A message row can
        # only carry a foreign ID if one was ever persisted from a client-supplied body, so
        # re-scoping here keeps the destructive cascade below from reaching another session's
        # documents, recordings, S3 objects, or journal entries.
        candidate_document_ids = set(
            m.document_id for m in messages_to_delete if m.document_id is not None
        )
        candidate_audio_ids = set(
            m.audio_recording_id for m in messages_to_delete if m.audio_recording_id is not None
        )

        document_ids = [
            row.id for row in db.query(Document.id).filter(
                Document.id.in_(candidate_document_ids),
                Document.session_id == session_id,
            ).all()
        ] if candidate_document_ids else []

        audio_ids = [
            row.id for row in db.query(AudioRecording.id).filter(
                AudioRecording.id.in_(candidate_audio_ids),
                AudioRecording.session_id == session_id,
            ).all()
        ] if candidate_audio_ids else []

        # Delete journal entries synthesized from deleted messages.
        # An entry can match multiple criteria (e.g. source_message_ids AND
        # source_document_id), so track deleted IDs to avoid double-delete.
        deleted_journal_ids: set = set()

        # Journal entries linked via source_message_ids (array overlap)
        if deleted_message_ids:
            journal_from_messages = db.query(JournalEntry).filter(
                JournalEntry.session_id == session_id,
                cast(JournalEntry.source_message_ids, PG_ARRAY(Integer)).overlap(deleted_message_ids)
            ).all()
            for entry in journal_from_messages:
                deleted_journal_ids.add(entry.id)
                db.delete(entry)

        # Journal entries linked via source_document_id
        if document_ids:
            journal_from_docs = db.query(JournalEntry).filter(
                JournalEntry.session_id == session_id,
                JournalEntry.source_document_id.in_(document_ids),
                ~JournalEntry.id.in_(deleted_journal_ids) if deleted_journal_ids else True
            ).all()
            for entry in journal_from_docs:
                deleted_journal_ids.add(entry.id)
                db.delete(entry)

        # Journal entries linked via source_audio_id
        if audio_ids:
            journal_from_audio = db.query(JournalEntry).filter(
                JournalEntry.session_id == session_id,
                JournalEntry.source_audio_id.in_(audio_ids),
                ~JournalEntry.id.in_(deleted_journal_ids) if deleted_journal_ids else True
            ).all()
            for entry in journal_from_audio:
                deleted_journal_ids.add(entry.id)
                db.delete(entry)

        journal_count = len(deleted_journal_ids)

        # Flush journal deletes before removing documents/audio, because
        # documents and audio have ondelete=CASCADE on the journal FK.
        # Without this flush, the cascade removes the row first, and then
        # SQLAlchemy's pending db.delete() finds 0 rows, triggering a
        # SAWarning about mismatched row counts.
        if deleted_journal_ids:
            db.flush()

        # Delete S3 files for documents (non-fatal). Every query below repeats the
        # session predicate so a destructive statement can never widen past this session,
        # even if the id list above is ever changed.
        s3_keys_to_delete = []
        if document_ids:
            documents = db.query(Document).filter(
                Document.id.in_(document_ids),
                Document.session_id == session_id,
            ).all()
            for doc in documents:
                s3_keys_to_delete.append(doc.s3_key)
                if doc.thumbnail_s3_key:
                    s3_keys_to_delete.append(doc.thumbnail_s3_key)

            # Delete documents from DB
            db.query(Document).filter(
                Document.id.in_(document_ids),
                Document.session_id == session_id,
            ).delete(synchronize_session=False)

        # Delete S3 files for audio recordings (non-fatal)
        if audio_ids:
            recordings = db.query(AudioRecording).filter(
                AudioRecording.id.in_(audio_ids),
                AudioRecording.session_id == session_id,
            ).all()
            s3_keys_to_delete.extend(rec.s3_key for rec in recordings)

            # Delete audio recordings from DB
            db.query(AudioRecording).filter(
                AudioRecording.id.in_(audio_ids),
                AudioRecording.session_id == session_id,
            ).delete(synchronize_session=False)

        # One batched call instead of a round trip per object (delete_files logs
        # failures instead of raising; orphans go to the admin S3 cleanup)
        await s3_service.delete_files(s3_keys_to_delete)

        # Delete the conversation messages
        db.query(Conversation).filter(
            Conversation.id.in_(deleted_message_ids),
            Conversation.session_id == session_id,
        ).delete(synchronize_session=False)

        db.commit()

        logger.info(
            f"Conversation reset for session {session_id}: "
            f"{len(deleted_message_ids)} messages, {len(document_ids)} docs, "
            f"{len(audio_ids)} audio, {journal_count} journal entries deleted"
        )

        return {
            "deleted_messages": len(deleted_message_ids),
            "deleted_documents": len(document_ids),
            "deleted_audio": len(audio_ids),
            "deleted_journal_entries": journal_count
        }

    except Exception as e:
        db.rollback()
        logger.error(f"Error resetting conversation: {e}", exc_info=True)

        try:
            from app.services.error_logger import log_database_error
            log_database_error(
                db=db,
                source="api.conversation.reset_to_message",
                error=e,
                user_id=current_user.id,
                session_id=session_id,
                details={"message_id": message_id}
            )
        except Exception:
            pass

        raise HTTPException(status_code=500, detail="Error resetting conversation. Please try again.")


MAX_AUDIO_FILE_SIZE = 100 * 1024 * 1024  # 100MB for audio transcription

# Blocked audio file types for security
BLOCKED_AUDIO_EXTENSIONS = [
    # Executable files disguised as audio
    '.exe', '.bat', '.cmd', '.sh', '.bash', '.ps1',
    # Scripts
    '.js', '.py', '.php', '.pl', '.rb',
    # Archives
    '.zip', '.tar', '.gz', '.rar',
]

# Content type stored on the original upload in S3. The background job replaces
# the object with an MP3 once transcoded; until then (or if that step fails)
# playback serves the original with its own type.
_AUDIO_CONTENT_TYPES = {
    '.mp3': 'audio/mpeg', '.mpeg': 'audio/mpeg', '.mpga': 'audio/mpeg',
    '.m4a': 'audio/mp4', '.mp4': 'audio/mp4',
    '.wav': 'audio/wav', '.webm': 'audio/webm', '.ogg': 'audio/ogg',
}

_LEGACY_STILL_TRANSCRIBING_DETAIL = (
    "This recording is long and is still being transcribed. It has been saved to "
    "Audio Recordings, where the transcript will appear when it's ready."
)


@router.post("/transcribe")
@limiter.limit(RateLimits.AUDIO_UPLOAD)
async def transcribe_audio(
    request: Request,
    audio: UploadFile = File(...),
    session_id: str = Form(...),
    skip_journal_synthesis: str = Form("false"),  # "true" for conversation recordings, "false" for management uploads
    background: str = Form("false"),  # "true": respond 202 and poll; default keeps the legacy synchronous contract
    current_user: User = Depends(require_ai_data_sharing_consent),
    db: Session = Depends(get_db)
):
    """Upload an audio recording and transcribe it.

    The request phase stores the ORIGINAL upload in S3 and commits the
    audio_recordings row as 'processing', then hands off to a background job
    (transcode → transcribe → categorize → journal synthesis; see
    services/audio_transcription_service.py). The response therefore goes out in
    seconds regardless of recording length — Cloudflare drops any request without
    an origin response after ~100s, and transcoding an hour-long file alone can
    take that long.

    background="true"  → 202 immediately. Clients poll
                         GET /audio-recordings/{session_id}/{recording_id} until
                         transcription_status is 'completed' or 'failed'.
    background omitted → legacy synchronous contract (iOS <= 1.0.9, which cannot
                         be updated ahead of App Store review): wait inline for
                         the same job up to AUDIO_TRANSCRIBE_LEGACY_INLINE_SECONDS
                         and return the original response shape. If the recording
                         needs longer, 400 with an explanatory message while the
                         job carries on — those builds render a 400 detail
                         verbatim, would silently drop a voice message on a 2xx
                         with no transcript, and Sentry-capture every 5xx.
                         Delete this branch once those builds are gone from
                         Sentry's release breakdown.
    """
    route_started = time.monotonic()
    security_service = SecurityService()

    # Verify user has access to session (owner or collaborator)
    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Care session not found")
    check_session_access(session, current_user.id, db)

    try:
        # Check for blocked file extensions
        file_ext = ('.' + audio.filename.split('.')[-1].lower()) if '.' in audio.filename else ''
        if file_ext in BLOCKED_AUDIO_EXTENSIONS:
            # Log security event for blocked file type attempt
            security_service.log_event(
                db=db,
                event_type="blocked_file_upload",
                email=current_user.email,
                user_id=current_user.id,
                ip_address=security_service.get_client_ip(request),
                user_agent=security_service.get_user_agent(request),
                endpoint="/api/conversation/transcribe",
                details=f"Blocked audio extension: {file_ext}"
            )
            raise HTTPException(
                status_code=400,
                detail=f"File type '{file_ext}' is not allowed for security reasons. Allowed audio types: MP3, M4A, WAV, WebM, OGG"
            )

        # Validate audio file type
        allowed_types = ['audio/mpeg', 'audio/mp4', 'audio/mpeg', 'audio/mpga', 'audio/m4a', 'audio/wav', 'audio/webm', 'audio/ogg']
        allowed_extensions = ['.mp3', '.mp4', '.mpeg', '.mpga', '.m4a', '.wav', '.webm', '.ogg']

        if file_ext not in allowed_extensions and audio.content_type not in allowed_types:
            # Log upload failure
            security_service.log_event(
                db=db,
                event_type="upload_failure",
                email=current_user.email,
                user_id=current_user.id,
                ip_address=security_service.get_client_ip(request),
                user_agent=security_service.get_user_agent(request),
                endpoint="/api/conversation/transcribe",
                details=f"Invalid audio format, content_type: {audio.content_type}"
            )
            raise HTTPException(
                status_code=400,
                detail=f"Invalid audio format. Supported formats: MP3, M4A, WAV, WebM, OGG"
            )

        # Stream-read with size enforcement BEFORE buffering. Aborts with HTTP 400
        # (read_upload_with_limit's deliberate choice) once running byte count
        # exceeds the limit — prevents a multi-GB POST from OOMing the worker
        # before the application-level size check fires.
        try:
            audio_content = await read_upload_with_limit(audio, MAX_AUDIO_FILE_SIZE)
        except HTTPException as e:
            if e.status_code == 400:
                security_service.log_event(
                    db=db,
                    event_type="upload_failure",
                    email=current_user.email,
                    user_id=current_user.id,
                    ip_address=security_service.get_client_ip(request),
                    user_agent=security_service.get_user_agent(request),
                    endpoint="/api/conversation/transcribe",
                    details=f"Audio file size exceeds limit (>{MAX_AUDIO_FILE_SIZE} bytes)"
                )
            raise

        wants_background = background.lower() == "true"
        skip_synthesis = skip_journal_synthesis.lower() == "true"
        user_id = current_user.id
        original_filename = audio.filename

        # Request phase: get the bytes onto disk and into S3, commit the row, hand
        # off. Nothing here scales with recording length except the S3 put.
        audio_temp_path = None
        source_key = None
        s3_object_pending_row = None
        job_task = None
        try:
            try:
                # Extension for the temp-file suffix, the stored S3 key and the
                # content-type lookup — clamped to the known audio set, because
                # the raw multipart filename is attacker-controlled (it can even
                # contain path separators) and must not reach filesystem calls
                # unlaundered. Unknown/missing → .webm (MediaRecorder default).
                file_ext = safe_temp_suffix(audio.filename or "", default=".webm")

                # Write audio content to temporary file with correct extension
                with tempfile.NamedTemporaryFile(delete=False, suffix=file_ext, mode='wb') as audio_temp:
                    audio_temp.write(audio_content)
                    audio_temp.flush()  # Ensure data is written to disk
                    os.fsync(audio_temp.fileno())  # Force write to disk
                    audio_temp_path = audio_temp.name

                # The bytes now live on disk; drop the in-memory copy
                del audio_content

                # Duration cap for containers that report one. Streamed uploads
                # (e.g. MediaRecorder webm) may not; the job re-checks those
                # against the transcoded MP3.
                probed_duration = await asyncio.to_thread(probe_audio_duration, audio_temp_path)
                if probed_duration is not None and probed_duration > MAX_AUDIO_DURATION_SECONDS:
                    raise audio_too_long_error(probed_duration)

                original_name = audio.filename.rsplit('.', 1)[0] if '.' in audio.filename else audio.filename
                source_key, mp3_key = build_audio_keys(session_id, file_ext)
                source_content_type = _AUDIO_CONTENT_TYPES.get(file_ext) or audio.content_type or 'application/octet-stream'

                # Persist the ORIGINAL before anything slow: from here on a worker
                # death leaves a playable, retryable recording instead of a lost upload
                uploaded = await s3_service.upload_file_from_path(
                    audio_temp_path, source_key, source_content_type, original_filename
                )
                if not uploaded:
                    raise ValueError("S3 upload failed")
                s3_object_pending_row = source_key
                logger.info(f"Uploaded original audio to S3: {source_key}")

                audio_recording = AudioRecording(
                    session_id=session_id,
                    filename=original_filename,  # replaced by <name>.mp3 once transcoded
                    s3_key=source_key,
                    duration=probed_duration,  # filled in by the job for containers without metadata
                    transcribed_text=None,  # filled in after transcription completes
                    category=None,
                    ai_summary=None,
                    transcription_status=TranscriptionStatus.PROCESSING.value,
                    transcription_updated_at=datetime.utcnow(),
                    created_by_user_id=user_id  # Track creator for collaborative sessions
                )
                db.add(audio_recording)
                db.commit()
                recording_id = audio_recording.id
                s3_object_pending_row = None
                # Release the request's connection now. Reading .id after commit()
                # reopened a transaction, which the legacy branch below would
                # otherwise hold idle for as long as it waits.
                db.rollback()
                logger.info(f"Saved audio recording metadata to database: ID {recording_id}")

                job_task = start_transcription_job(
                    recording_id=recording_id,
                    session_id=session_id,
                    user_id=user_id,
                    source_temp_path=audio_temp_path,
                    source_key=source_key,
                    mp3_key=mp3_key,
                    original_name=original_name,
                    original_filename=original_filename,
                    skip_synthesis=skip_synthesis,
                    use_semaphore=wants_background,
                )
            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"Error storing audio upload: {str(e)}", exc_info=True)

                # Don't leave an orphaned S3 object if the DB row was never created
                if s3_object_pending_row:
                    await s3_service.delete_file(s3_object_pending_row)

                # Log to database for admin visibility
                try:
                    from app.services.error_logger import log_database_error
                    log_database_error(
                        db=db,
                        source="api.conversation.transcribe_audio.store",
                        error=e,
                        user_id=user_id,
                        session_id=session_id,
                    )
                except Exception:
                    pass  # Don't let error logging crash the app

                raise HTTPException(status_code=500, detail="Error processing audio file. Please try again.")
        finally:
            # The job owns the temp file once started; before that it is ours to remove
            if job_task is None and audio_temp_path and os.path.exists(audio_temp_path):
                os.unlink(audio_temp_path)

        if wants_background:
            return JSONResponse(status_code=202, content={
                "recording_id": recording_id,
                "filename": original_filename,
                "duration": probed_duration,
                "audio_s3_key": source_key,
                "transcription_status": TranscriptionStatus.PROCESSING.value,
                "transcribed_text": None,
            })

        # Legacy synchronous contract — see the docstring. Shielded so a timeout
        # (or the client going away) never cancels the job itself.
        remaining = settings.AUDIO_TRANSCRIBE_LEGACY_INLINE_SECONDS - (time.monotonic() - route_started)
        try:
            result = await asyncio.wait_for(asyncio.shield(job_task), timeout=max(0.0, remaining))
        except asyncio.TimeoutError:
            logger.info(
                f"transcribe: legacy inline budget exceeded for recording {recording_id} "
                f"(app version: {request.headers.get('X-App-Version') or 'pre-1.0.9'}); "
                "job continues in background"
            )
            raise HTTPException(status_code=400, detail=_LEGACY_STILL_TRANSCRIBING_DETAIL)
        except TranscriptionJobError as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail)

        if result.stopped or not result.transcribed_text:
            raise HTTPException(status_code=500, detail=TRANSCRIPTION_EMPTY_DETAIL)

        logger.info(f"Successfully transcribed audio for session {session_id}")

        return {
            "transcribed_text": result.transcribed_text,
            "audio_s3_key": result.mp3_key,
            "filename": original_filename,
            "recording_id": recording_id,
            "duration": result.duration,
            "transcription_status": TranscriptionStatus.COMPLETED.value,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error transcribing audio: {str(e)}")

        # Log to database for admin visibility
        try:
            from app.services.error_logger import log_database_error
            log_database_error(
                db=db,
                source="api.conversation.transcribe_audio",
                error=e,
                user_id=current_user.id,
                session_id=session_id,
            )
        except Exception as log_error:
            logger.error(f"Failed to log error to database: {log_error}")

        raise HTTPException(status_code=500, detail="Error transcribing audio. Please try again.")
