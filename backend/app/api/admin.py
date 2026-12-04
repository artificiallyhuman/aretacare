"""
Admin API endpoints for platform management.

All endpoints require admin authentication via the ADMIN_EMAILS environment variable.
"""
from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks, Request
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DBSession
from datetime import datetime, date, timedelta
from typing import Optional
import asyncio
import secrets
import logging

from app.core.database import get_db
from app.core.config import settings
from app.core.email_address import find_user_by_email
from app.core.rate_limit import limiter, RateLimits
from app.api.auth import get_current_user, verify_mfa_for_sensitive_action
from app.api.permissions import check_is_admin, require_admin
from app.models import (
    User, Session as SessionModel, SessionCollaborator,
    Document, AudioRecording, AdminAuditLog, SecurityLog, ErrorLog, ApiLog,
    RefreshToken, WaitlistEntry, EmailCampaign, EmailCampaignRecipient, AppNotice
)
from app.schemas.notice import AppNoticeCreate, AdminAppNoticeResponse, AdminAppNoticeListResponse
from app.schemas.admin import (
    PlatformMetrics, MetricsTrendResponse, MetricsTrend,
    InactiveAccount, UnusualAccount,
    AdminUserSummary, AdminUserDetail, AdminUserSession,
    PasswordResetByAdmin, SessionTransfer, SessionTransferResponse,
    OrphanedS3Summary, OrphanedS3File, S3DeleteRequest, S3DeleteResponse,
    AuditLogEntry, AuditLogResponse, AuditLogCleanupResponse,
    SystemHealth, ServiceStatus,
    AdminCheckResponse,
    SecurityLogEntry, SecurityLogResponse,
    EmailInactiveUsersRequest, EmailInactiveUsersResponse,
    ErrorLogEntry, ErrorLogResponse, ErrorLogCleanupResponse,
    ApiLogEntry, ApiLogSummary, ApiLogResponse,
    RefreshTokenInfo, UserTokensResponse, RevokeTokenResponse,
    EmailRecipientsResponse, CreateEmailCampaignRequest,
    EmailCampaignCreateResponse, EmailCampaignStatus,
    EmailCampaignRecipientStatus, EmailCampaignListResponse
)
from app.schemas.admin_report import (
    AdminReportResponse, AdminReportListResponse, AdminReportGenerateResponse
)
from app.schemas.waitlist import (
    WaitlistEntryResponse, WaitlistAddRequest, WaitlistUpdateRequest
)
from app.services.admin_service import admin_service
from app.services.admin_report_service import admin_report_service
from app.models.admin_report import AdminReport
from app.services.s3_service import s3_service
from app.services.email_service import email_service
from app.services.mfa_service import MFAService
from app.services import email_campaign_service

logger = logging.getLogger(__name__)

def get_admin_user(current_user: User = Depends(get_current_user)) -> User:
    """FastAPI dependency that requires admin access."""
    admin_user = require_admin(current_user)
    if settings.ADMIN_REQUIRE_MFA and not admin_user.mfa_enabled:
        raise HTTPException(
            status_code=403,
            detail="Admin access requires multi-factor authentication. Enable MFA in Settings, then sign in again.",
        )
    return admin_user


def require_admin_step_up(
    request: Request,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db),
) -> None:
    """Fresh MFA verification for admin actions that change or destroy another user's
    account, sessions or data, or send email in bulk.

    An admin session alone can reset anyone's MFA or hand a care session to another
    account, so those actions get the same step-up as a user's own sensitive changes
    (X-MFA-Action-Token; 403 MFA_REQUIRED without it). Applies when the admin has MFA
    enabled; settings.ADMIN_REQUIRE_MFA makes that mandatory.
    """
    verify_mfa_for_sensitive_action(request, admin_user, db)


# Attach to a route with `dependencies=STEP_UP`.
STEP_UP = [Depends(require_admin_step_up)]


# Admin access is enforced at the router level so it is impossible to add an admin
# endpoint that forgets the check — a missing check here would expose user management,
# password/MFA resets, and S3 cleanup. Routes that must be reachable by any authenticated
# user live on `public_router` below, which is the only place that exemption is granted.
router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(get_admin_user)],
)

# Non-admin-gated admin-namespace routes. Deliberately kept to the single endpoint that
# tells a signed-in user whether they are an admin; do not add to this without cause.
public_router = APIRouter(prefix="/admin", tags=["admin"])


# ==========================================
# Admin Check
# ==========================================

@public_router.get("/check", response_model=AdminCheckResponse)
async def check_admin_status(
    background_tasks: BackgroundTasks,
    user_date: str = None,
    current_user: User = Depends(get_current_user),
    db: DBSession = Depends(get_db)
):
    """Check if the current user is an admin.

    If admin, also triggers daily report generation if one doesn't exist for the user's date.
    """
    is_admin = check_is_admin(current_user)

    # If admin, ensure today's report exists (generate if needed)
    if is_admin:
        # Parse user's local date or fall back to UTC
        if user_date:
            try:
                report_date = datetime.strptime(user_date, "%Y-%m-%d").date()
            except ValueError:
                report_date = date.today()
        else:
            report_date = date.today()

        existing_report = db.query(AdminReport).filter(
            AdminReport.date == report_date
        ).first()

        if not existing_report:
            # Generate report in background so it doesn't slow down the check
            async def generate_daily_report():
                from app.core.database import SessionLocal
                report_db = SessionLocal()
                try:
                    await admin_report_service.generate_report(report_db, report_date)
                    logger.info(f"Daily admin report generated for {report_date}")
                except Exception as e:
                    logger.error(f"Failed to generate daily admin report: {e}")
                finally:
                    report_db.close()

            background_tasks.add_task(generate_daily_report)

    return AdminCheckResponse(is_admin=is_admin)


# ==========================================
# Platform Metrics
# ==========================================

@router.get("/metrics", response_model=PlatformMetrics)
async def get_platform_metrics(
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Get current platform-wide metrics."""
    metrics = admin_service.get_platform_metrics(db)
    return PlatformMetrics(**metrics)


@router.get("/metrics/trends", response_model=MetricsTrendResponse)
async def get_metrics_trend(
    metric: str = Query(..., description="Metric to query: users, sessions, collaborators, documents, audio, conversations, journals"),
    days: int = Query(30, ge=1, le=365, description="Number of days to look back"),
    user_date: str = Query(None, description="User's local date in YYYY-MM-DD format (optional)"),
    timezone_offset_hours: int = Query(0, ge=-12, le=14, description="User's timezone offset from UTC in hours (optional)"),
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Get daily counts for a metric over time."""
    valid_metrics = ["users", "sessions", "collaborators", "documents", "audio", "conversations", "journals", "error_logs", "security_logs"]
    if metric not in valid_metrics:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid metric. Must be one of: {', '.join(valid_metrics)}"
        )

    # Parse user_date if provided
    parsed_user_date = None
    if user_date:
        try:
            from datetime import datetime
            parsed_user_date = datetime.strptime(user_date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Invalid user_date format. Use YYYY-MM-DD."
            )

    trend_data = admin_service.get_metrics_trend(db, metric, days, parsed_user_date, timezone_offset_hours)
    return MetricsTrendResponse(
        metric=metric,
        days=days,
        data=[MetricsTrend(**d) for d in trend_data]
    )


# ==========================================
# Account Analysis
# ==========================================

@router.get("/accounts/inactive", response_model=list[InactiveAccount])
async def get_inactive_accounts(
    days: int = Query(30, ge=1, le=365, description="Days of inactivity"),
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Get accounts with no activity in the specified number of days."""
    accounts = admin_service.get_inactive_accounts(db, days)
    return [InactiveAccount(**a) for a in accounts]


@router.get("/accounts/unusual", response_model=list[UnusualAccount])
async def get_unusual_accounts(
    z_threshold: float = Query(2.0, ge=1.0, le=5.0, description="Z-score threshold"),
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Get accounts with unusual activity patterns (statistical outliers)."""
    accounts = admin_service.get_unusual_accounts(db, z_threshold)
    return [UnusualAccount(**a) for a in accounts]


@router.post("/accounts/inactive/email", response_model=EmailInactiveUsersResponse, dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_EMAIL)
async def email_inactive_accounts(
    request: Request,
    email_request: EmailInactiveUsersRequest,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Send inactivity notification emails to selected users."""
    emails_sent = 0
    emails_failed = 0
    details = []

    for user_id in email_request.user_ids:
        # Get user
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            details.append({
                "user_id": user_id,
                "email": None,
                "status": "failed",
                "reason": "User not found"
            })
            emails_failed += 1
            continue

        # Calculate days inactive
        last_activity = admin_service.get_user_last_activity(db, user_id)
        if last_activity:
            days_inactive = (datetime.utcnow() - last_activity).days
        else:
            days_inactive = (datetime.utcnow() - user.created_at).days

        # Send email
        success = await asyncio.to_thread(
            email_service.send_inactive_account_notification,
            user.email,
            user.name,
            days_inactive
        )

        if success:
            emails_sent += 1
            # Admin-initiated email: surfaces as "Last emailed" in the email panel.
            user.last_emailed_at = datetime.utcnow()
            details.append({
                "user_id": user_id,
                "email": user.email,
                "status": "sent",
                "days_inactive": days_inactive
            })

            # Log to audit log
            audit_log = AdminAuditLog(
                admin_user_id=admin_user.id,
                admin_email=admin_user.email,
                action="inactive_account_email",
                target_type="user",
                target_id=user_id,
                details={
                    "recipient_email": user.email,
                    "days_inactive": days_inactive
                }
            )
            db.add(audit_log)
        else:
            emails_failed += 1
            details.append({
                "user_id": user_id,
                "email": user.email,
                "status": "failed",
                "reason": "Email send failed"
            })

    db.commit()

    return EmailInactiveUsersResponse(
        emails_sent=emails_sent,
        emails_failed=emails_failed,
        details=details
    )


# ==========================================
# User Administration
# ==========================================

@router.get("/users/search", response_model=list[AdminUserSummary])
async def search_users(
    email: str = Query(..., min_length=1, description="Email to search for (partial match)"),
    limit: int = Query(50, ge=1, le=100, description="Maximum results to return"),
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Search users by email (partial match)."""
    users = admin_service.search_users(db, email, limit)
    return [AdminUserSummary(**u) for u in users]


@router.get("/users/{user_id}", response_model=AdminUserDetail)
async def get_user_detail(
    user_id: str,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Get detailed user information including all sessions."""
    user_detail = admin_service.get_user_detail(db, user_id)
    if not user_detail:
        raise HTTPException(status_code=404, detail="User not found")

    return AdminUserDetail(
        **{k: v for k, v in user_detail.items() if k != 'sessions'},
        sessions=[AdminUserSession(**s) for s in user_detail['sessions']]
    )


@router.post("/users/{user_id}/reset-password", response_model=PasswordResetByAdmin, dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_SENSITIVE)
async def admin_reset_password(
    request: Request,
    user_id: str,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Trigger a password reset for a user.

    Generates a reset token and sends an email to the user.
    Does NOT reveal the token - the user must use the email link.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Generate reset token (same as regular password reset flow)
    reset_token = secrets.token_urlsafe(32)
    user.reset_token = reset_token
    user.reset_token_expires = datetime.utcnow() + timedelta(hours=1)
    db.commit()

    # Send password reset email
    email_sent = await asyncio.to_thread(email_service.send_password_reset_email, user.email, reset_token)

    # Log the action
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="password_reset",
        target_type="user",
        target_id=str(user.id),
        details={"user_email": user.email, "email_sent": email_sent}
    )

    return PasswordResetByAdmin(
        message=f"Password reset email sent to {user.email}",
        email_sent=email_sent
    )


@router.post("/users/{user_id}/reset-mfa", dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_SENSITIVE)
async def admin_reset_mfa(
    request: Request,
    user_id: str,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Reset MFA for a user (admin action).

    This will:
    - Disable MFA for the user
    - Remove all passkeys, TOTP secrets, backup codes, and trusted devices
    - Send an email notification to the user

    Use this when a user is locked out of their account due to MFA issues.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Check if MFA is even enabled
    if not user.mfa_enabled:
        raise HTTPException(status_code=400, detail="MFA is not enabled for this user")

    # Disable MFA using the service
    MFAService.disable_mfa(db, user)

    # Send notification email to user
    email_sent = await asyncio.to_thread(
        email_service.send_mfa_reset_by_admin_email,
        to_email=user.email,
        user_name=user.name
    )

    # Log the action
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="mfa_reset",
        target_type="user",
        target_id=str(user.id),
        details={"user_email": user.email, "email_sent": email_sent}
    )

    return {
        "message": f"MFA has been reset for {user.email}",
        "email_sent": email_sent
    }


@router.delete("/users/{user_id}", dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_DESTRUCTIVE)
async def admin_delete_user(
    request: Request,
    user_id: str,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Delete a user and all their owned sessions.

    This will:
    - Delete all S3 files (documents, thumbnails, audio) for owned sessions
    - Delete all database records (sessions, documents, conversations, etc.)
    - Remove the user from any collaborations
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Don't allow deleting self
    if str(user.id) == str(admin_user.id):
        raise HTTPException(status_code=400, detail="Cannot delete your own admin account")

    user_email = user.email
    user_name = user.name

    # Get all sessions owned by user
    user_sessions = db.query(SessionModel).filter(SessionModel.user_id == user.id).all()

    # Delete all S3 files for all sessions in one batched call (delete_files
    # logs failures instead of raising; orphans go to the admin S3 cleanup)
    s3_keys_to_delete = []
    for session in user_sessions:
        documents = db.query(Document).filter(Document.session_id == session.id).all()
        for doc in documents:
            s3_keys_to_delete.append(doc.s3_key)
            if doc.thumbnail_s3_key:
                s3_keys_to_delete.append(doc.thumbnail_s3_key)
        audio_recordings = db.query(AudioRecording).filter(AudioRecording.session_id == session.id).all()
        s3_keys_to_delete.extend(audio.s3_key for audio in audio_recordings)
    await s3_service.delete_files(s3_keys_to_delete)

    # Log the action before deletion
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="user_delete",
        target_type="user",
        target_id=str(user.id),
        details={
            "user_email": user_email,
            "user_name": user_name,
            "session_count": len(user_sessions)
        }
    )

    # Talk voice-time rows carried over from deleted care sessions have no foreign key.
    from app.services.talk_session_service import forget_talk_usage
    forget_talk_usage(db, user.id)

    # Delete user (cascades to sessions, documents, etc.)
    db.delete(user)
    db.commit()

    return {"message": f"User {user_email} deleted successfully"}


# ==========================================
# Token Management
# ==========================================

@router.get("/users/{user_id}/tokens", response_model=UserTokensResponse)
async def get_user_tokens(
    user_id: str,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Get all refresh tokens for a user (both active and revoked).

    Returns tokens with device information and usage statistics.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Get all tokens for this user
    all_tokens = db.query(RefreshToken).filter(
        RefreshToken.user_id == user_id
    ).order_by(RefreshToken.created_at.desc()).all()

    active_tokens = []
    revoked_tokens = []
    now = datetime.utcnow()

    for token in all_tokens:
        is_expired = now > token.expires_at
        token_info = RefreshTokenInfo(
            id=token.id,
            created_at=token.created_at,
            expires_at=token.expires_at,
            last_used_at=token.last_used_at,
            is_revoked=token.is_revoked,
            revoked_at=token.revoked_at,
            device_info=token.device_info,
            ip_address=token.ip_address,
            is_expired=is_expired
        )

        if token.is_revoked or is_expired:
            revoked_tokens.append(token_info)
        else:
            active_tokens.append(token_info)

    # Log the action
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="view_user_tokens",
        target_type="user",
        target_id=str(user.id),
        details={
            "user_email": user.email,
            "active_tokens": len(active_tokens),
            "revoked_tokens": len(revoked_tokens)
        }
    )

    return UserTokensResponse(
        user_id=str(user.id),
        user_email=user.email,
        active_tokens=active_tokens,
        revoked_tokens=revoked_tokens,
        total_active=len(active_tokens),
        total_revoked=len(revoked_tokens)
    )


@router.post("/users/{user_id}/tokens/revoke-all", dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_SENSITIVE)
async def revoke_all_user_tokens_admin(
    request: Request,
    user_id: str,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Revoke all active refresh tokens for a user (admin version of logout everywhere).

    This will force the user to re-authenticate on all devices.
    Useful for security incidents or account compromise.
    """
    from app.core.auth import revoke_all_user_tokens

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Revoke all tokens
    count = revoke_all_user_tokens(db, user_id)

    # Log the action
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="revoke_all_tokens",
        target_type="user",
        target_id=str(user.id),
        details={
            "user_email": user.email,
            "tokens_revoked": count
        }
    )

    return {
        "message": f"Revoked {count} token(s) for user {user.email}",
        "tokens_revoked": count,
        "user_email": user.email
    }


@router.delete("/tokens/{token_id}", response_model=RevokeTokenResponse, dependencies=STEP_UP)
async def revoke_single_token(
    token_id: int,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Revoke a specific refresh token by ID.

    Use this to log out a user from a specific device.
    """
    from app.core.auth import revoke_refresh_token

    token = db.query(RefreshToken).filter(RefreshToken.id == token_id).first()
    if not token:
        raise HTTPException(status_code=404, detail="Token not found")

    # Get user info for logging
    user = db.query(User).filter(User.id == token.user_id).first()

    # Revoke the token
    success = revoke_refresh_token(db, token_id)
    if not success:
        raise HTTPException(status_code=400, detail="Failed to revoke token")

    # Log the action
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="revoke_token",
        target_type="refresh_token",
        target_id=str(token_id),
        details={
            "user_id": str(token.user_id),
            "user_email": user.email if user else None,
            "device_info": token.device_info,
            "ip_address": token.ip_address
        }
    )

    return RevokeTokenResponse(
        message=f"Token {token_id} revoked successfully",
        revoked_token_id=token_id
    )


# ==========================================
# Session Administration
# ==========================================

@router.post("/sessions/{session_id}/transfer", response_model=SessionTransferResponse, dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_SENSITIVE)
async def transfer_session_ownership(
    request: Request,
    session_id: str,
    transfer_data: SessionTransfer,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Transfer session ownership to another user.

    The new owner must be an existing user.
    The old owner will be removed as owner but NOT added as collaborator.
    """
    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Care session not found")

    # Find new owner by email
    new_owner = find_user_by_email(db, transfer_data.new_owner_email)
    if not new_owner:
        raise HTTPException(status_code=404, detail="New owner not found")

    old_owner_id = session.owner_id

    # Update ownership
    session.owner_id = new_owner.id
    session.user_id = new_owner.id  # Also update user_id for consistency

    # If new owner was a collaborator, remove that record
    existing_collab = db.query(SessionCollaborator).filter(
        SessionCollaborator.session_id == session_id,
        SessionCollaborator.user_id == new_owner.id
    ).first()
    if existing_collab:
        db.delete(existing_collab)

    db.commit()

    # Log the action
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="session_transfer",
        target_type="session",
        target_id=session_id,
        details={
            "old_owner_id": str(old_owner_id),
            "new_owner_id": str(new_owner.id),
            "new_owner_email": new_owner.email,
            "session_name": session.name
        }
    )

    return SessionTransferResponse(
        message=f"Care session transferred to {new_owner.email}",
        session_id=session_id,
        new_owner_id=str(new_owner.id),
        new_owner_email=new_owner.email
    )


@router.delete("/sessions/{session_id}", dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_DESTRUCTIVE)
async def admin_delete_session(
    request: Request,
    session_id: str,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Delete a session and all associated data.

    This will:
    - Delete all S3 files (documents, thumbnails, audio)
    - Delete all database records
    """
    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Care session not found")

    session_name = session.name
    owner_id = session.owner_id

    # Delete S3 files in one batched call (delete_files logs failures instead
    # of raising; orphans go to the admin S3 cleanup)
    documents = db.query(Document).filter(Document.session_id == session_id).all()
    audio_recordings = db.query(AudioRecording).filter(AudioRecording.session_id == session_id).all()
    s3_keys_to_delete = []
    for doc in documents:
        s3_keys_to_delete.append(doc.s3_key)
        if doc.thumbnail_s3_key:
            s3_keys_to_delete.append(doc.thumbnail_s3_key)
    s3_keys_to_delete.extend(audio.s3_key for audio in audio_recordings)
    await s3_service.delete_files(s3_keys_to_delete)

    # Log the action before deletion
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="session_delete",
        target_type="session",
        target_id=session_id,
        details={
            "session_name": session_name,
            "owner_id": str(owner_id),
            "document_count": len(documents),
            "audio_count": len(audio_recordings)
        }
    )

    # Delete session (cascades to all related data)
    db.delete(session)
    db.commit()

    return {"message": f"Session '{session_name}' deleted successfully"}


# ==========================================
# S3 Orphan Management
# ==========================================

@router.get("/s3/orphans", response_model=OrphanedS3Summary)
async def get_orphaned_s3_files(
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Find S3 files not referenced in the database.

    Scans documents/, thumbnails/, and audio/ prefixes.
    """
    orphans = admin_service.get_orphaned_s3_files(db)
    return OrphanedS3Summary(
        total_count=orphans["total_count"],
        total_size=orphans["total_size"],
        by_type=orphans["by_type"],
        files=[OrphanedS3File(**f) for f in orphans["files"]]
    )


@router.delete("/s3/orphans", response_model=S3DeleteResponse, dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_DESTRUCTIVE)
async def delete_orphaned_s3_files(
    request: Request,
    delete_request: S3DeleteRequest,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Delete specified orphaned S3 files.

    Only deletes files that are explicitly listed in the request.
    """
    if not delete_request.keys:
        raise HTTPException(status_code=400, detail="No keys provided")

    # Pass db session for security verification that keys are truly orphaned
    deleted, failed, failed_keys = await admin_service.delete_s3_files(delete_request.keys, db)

    # Log the action
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="s3_orphan_delete",
        target_type="s3_files",
        target_id=None,
        details={
            "requested_count": len(delete_request.keys),
            "deleted_count": deleted,
            "failed_count": failed,
            "failed_keys": failed_keys
        }
    )

    return S3DeleteResponse(
        deleted_count=deleted,
        failed_count=failed,
        failed_keys=failed_keys
    )


# ==========================================
# Audit Log
# ==========================================

@router.get("/audit-log", response_model=AuditLogResponse)
async def get_audit_log(
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(50, ge=1, le=100, description="Items per page"),
    action: str = Query(None, description="Filter by action type"),
    admin_email: str = Query(None, description="Filter by admin email"),
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Get paginated audit log entries."""
    query = db.query(AdminAuditLog).order_by(AdminAuditLog.created_at.desc())

    if action:
        query = query.filter(AdminAuditLog.action == action)
    if admin_email:
        query = query.filter(AdminAuditLog.admin_email.ilike(f"%{admin_email}%"))

    total = query.count()
    entries = query.offset((page - 1) * limit).limit(limit).all()

    return AuditLogResponse(
        total=total,
        page=page,
        limit=limit,
        entries=[AuditLogEntry.model_validate(e) for e in entries]
    )


@router.post("/audit-log/cleanup", response_model=AuditLogCleanupResponse)
async def cleanup_audit_log(
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Manually trigger audit log cleanup for data retention.

    Deletes entries older than AUDIT_LOG_RETENTION_DAYS (default: 90 days).
    This runs automatically on server startup, but can be triggered manually.
    """
    deleted_count = admin_service.cleanup_old_audit_logs(db)
    retention_days = settings.AUDIT_LOG_RETENTION_DAYS

    # Log the cleanup action itself
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="audit_log_cleanup",
        target_type="audit_log",
        target_id=None,
        details={"deleted_count": deleted_count, "retention_days": retention_days}
    )

    return AuditLogCleanupResponse(
        deleted_count=deleted_count,
        retention_days=retention_days,
        message=f"Deleted {deleted_count} audit log entries older than {retention_days} days"
    )


# ==========================================
# System Health
# ==========================================

@router.get("/health", response_model=SystemHealth)
async def get_system_health(
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Check the health of all system components."""
    health = await admin_service.check_system_health(db)
    return SystemHealth(
        status=health["status"],
        services=[ServiceStatus(**s) for s in health["services"]],
        checked_at=health["checked_at"]
    )


# ==========================================
# Security Logs
# ==========================================

@router.get("/security-logs", response_model=SecurityLogResponse)
async def get_security_logs(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=200, description="Results per page"),
    event_type: Optional[str] = Query(None, description="Filter by event type (any type the server logs; see event_type_counts)"),
    email: Optional[str] = Query(None, description="Filter by email"),
    exclude_invalid_tokens: bool = Query(True, description="Exclude invalid_token events (they're common and expected)"),
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Get paginated security logs with optional filters."""
    # Build query
    query = db.query(SecurityLog)

    # Apply filters
    if event_type:
        query = query.filter(SecurityLog.event_type == event_type)
    elif exclude_invalid_tokens:
        # Only exclude if not filtering by a specific event type
        query = query.filter(SecurityLog.event_type != "invalid_token")
    if email:
        query = query.filter(SecurityLog.email.ilike(f"%{email}%"))

    # Get total count
    total = query.count()

    # Get paginated results
    offset = (page - 1) * page_size
    logs = query.order_by(SecurityLog.created_at.desc()).offset(offset).limit(page_size).all()

    # Every event type in the log with its row count, so the console can filter on any
    # of them (a fixed list in the page fell behind: it offered 5 of the 21 types logged).
    event_type_counts = dict(
        db.query(SecurityLog.event_type, func.count(SecurityLog.id))
        .group_by(SecurityLog.event_type)
        .all()
    )

    return SecurityLogResponse(
        logs=[SecurityLogEntry.model_validate(log) for log in logs],
        total=total,
        page=page,
        page_size=page_size,
        event_type_counts=event_type_counts,
    )


# ==========================================
# Error Logs
# ==========================================

@router.get("/error-logs", response_model=ErrorLogResponse)
async def get_error_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    level: Optional[str] = Query(None, description="Filter by error level (ERROR, WARNING, CRITICAL)"),
    source: Optional[str] = Query(None, description="Filter by source module"),
    db: DBSession = Depends(get_db),
    admin: User = Depends(get_admin_user)
):
    """
    Get paginated error logs with optional filtering.

    Requires admin authentication.
    """
    query = db.query(ErrorLog)

    # Apply filters
    if level:
        query = query.filter(ErrorLog.level == level.upper())
    if source:
        query = query.filter(ErrorLog.source.ilike(f"%{source}%"))

    # Get total count
    total = query.count()

    # Get paginated results
    offset = (page - 1) * page_size
    logs = query.order_by(ErrorLog.timestamp.desc()).offset(offset).limit(page_size).all()

    return ErrorLogResponse(
        logs=[ErrorLogEntry.model_validate(log) for log in logs],
        total=total,
        page=page,
        page_size=page_size
    )


@router.delete("/error-logs/cleanup", response_model=ErrorLogCleanupResponse)
async def cleanup_error_logs(
    days: int = Query(90, ge=1, description="Delete error logs older than this many days"),
    db: DBSession = Depends(get_db),
    admin: User = Depends(get_admin_user)
):
    """
    Delete error logs older than specified days.

    Requires admin authentication.
    """
    cutoff_date = datetime.utcnow() - timedelta(days=days)

    deleted_count = db.query(ErrorLog).filter(
        ErrorLog.timestamp < cutoff_date
    ).delete()

    db.commit()

    # Log the cleanup action
    admin_service.log_action(
        db=db,
        admin_user=admin,
        action="error_logs_cleanup",
        details={"days": days, "deleted_count": deleted_count}
    )

    logger.info(f"Admin {admin.email} deleted {deleted_count} error logs older than {days} days")

    return ErrorLogCleanupResponse(deleted_count=deleted_count)


# ==========================================
# API Logs (OpenAI Request Monitoring)
# ==========================================

@router.get("/api-logs", response_model=ApiLogResponse)
async def get_api_logs(
    feature: Optional[str] = Query(None, description="Filter by feature (e.g., conversation, daily_plan)"),
    success: Optional[bool] = Query(None, description="Filter by success status"),
    days: int = Query(1, ge=1, le=30, description="Number of days to look back (1-30)"),
    db: DBSession = Depends(get_db),
    admin: User = Depends(get_admin_user)
):
    """
    Get OpenAI API request logs from the specified time range.

    Returns summary metrics and individual log entries in reverse chronological order.
    No sensitive user data is disclosed - only user IDs for reference.

    Requires admin authentication.
    """
    from sqlalchemy import func

    # Get logs from specified days
    cutoff_time = datetime.utcnow() - timedelta(days=days)

    # Build base query
    query = db.query(ApiLog).filter(ApiLog.created_at >= cutoff_time)

    if feature:
        query = query.filter(ApiLog.feature == feature)
    if success is not None:
        query = query.filter(ApiLog.success == success)

    # Get logs sorted by created_at descending (most recent first)
    logs = query.order_by(ApiLog.created_at.desc()).all()

    # Calculate summary metrics from the filtered logs
    total_requests = len(logs)
    successful_requests = sum(1 for log in logs if log.success)
    failed_requests = total_requests - successful_requests
    success_rate = (successful_requests / total_requests * 100) if total_requests > 0 else 0.0

    total_input_tokens = sum(log.input_tokens or 0 for log in logs)
    total_output_tokens = sum(log.output_tokens or 0 for log in logs)

    # Calculate average response time (only for logs that have it)
    response_times = [log.response_time_ms for log in logs if log.response_time_ms is not None]
    avg_response_time_ms = sum(response_times) / len(response_times) if response_times else None

    summary = ApiLogSummary(
        total_requests=total_requests,
        successful_requests=successful_requests,
        failed_requests=failed_requests,
        success_rate=round(success_rate, 2),
        total_input_tokens=total_input_tokens,
        total_output_tokens=total_output_tokens,
        avg_response_time_ms=round(avg_response_time_ms, 0) if avg_response_time_ms else None
    )

    return ApiLogResponse(
        summary=summary,
        logs=[ApiLogEntry.model_validate(log) for log in logs]
    )


# ==========================================
# Admin Reports
# ==========================================

@router.get("/reports", response_model=AdminReportListResponse)
async def get_admin_reports(
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Get all admin reports (within retention period)."""
    reports = admin_report_service.get_all_reports(db)
    return AdminReportListResponse(
        reports=[AdminReportResponse.model_validate(r) for r in reports],
        total=len(reports)
    )


@router.get("/reports/latest", response_model=Optional[AdminReportResponse])
async def get_latest_admin_report(
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Get the most recent admin report."""
    report = admin_report_service.get_latest_report(db)
    if not report:
        return None
    return AdminReportResponse.model_validate(report)


@router.post("/reports/generate", response_model=AdminReportGenerateResponse)
async def generate_admin_report(
    user_date: str = None,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Generate a new admin report for the user's local date.

    If a report already exists for that date, it will be replaced.
    """
    # Parse user's local date or fall back to UTC
    if user_date:
        try:
            report_date = datetime.strptime(user_date, "%Y-%m-%d").date()
        except ValueError:
            report_date = date.today()
    else:
        report_date = date.today()

    # Log the action
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="admin_report_generate",
        target_type="admin_report",
        target_id=None,
        details={"triggered_by": "manual", "date": str(report_date)}
    )

    try:
        report = await admin_report_service.generate_report(db, report_date)
        return AdminReportGenerateResponse(
            report=AdminReportResponse.model_validate(report),
            message="Report generated successfully"
        )
    except Exception as e:
        logger.error(f"Failed to generate admin report: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to generate report: {str(e)}")


# ==========================================
# Waitlist Management
# ==========================================

@router.get("/waitlist", response_model=list[WaitlistEntryResponse])
async def get_waitlist(
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Get all waitlist entries."""
    entries = db.query(WaitlistEntry).order_by(WaitlistEntry.created_at.desc()).all()

    return [
        WaitlistEntryResponse(
            id=e.id,
            email=e.email,
            created_at=e.created_at,
            invited_at=e.invited_at,
            has_invitation=e.invitation_token is not None,
            notes=e.notes,
            user_message=e.user_message,
            added_by_email=e.added_by_email,
            referrers=e.referrers
        ) for e in entries
    ]


@router.post("/waitlist", response_model=WaitlistEntryResponse)
async def add_to_waitlist(
    data: WaitlistAddRequest,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Manually add an email to the waitlist."""
    email = data.email.lower().strip()

    # Check if already registered
    if find_user_by_email(db, email):
        raise HTTPException(status_code=400, detail="Email already registered as a user")

    # Check if already on waitlist
    existing = db.query(WaitlistEntry).filter(WaitlistEntry.email == email).first()
    if existing:
        raise HTTPException(status_code=400, detail="Email already on waitlist")

    entry = WaitlistEntry(
        email=email,
        added_by_email=admin_user.email
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)

    # Log admin action
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="waitlist_add",
        target_type="waitlist",
        target_id=entry.id,
        details={"email": email}
    )

    return WaitlistEntryResponse(
        id=entry.id,
        email=entry.email,
        created_at=entry.created_at,
        invited_at=entry.invited_at,
        has_invitation=False,
        notes=entry.notes,
        added_by_email=entry.added_by_email,
        referrers=entry.referrers
    )


@router.post("/waitlist/{entry_id}/invite")
@limiter.limit(RateLimits.ADMIN_EMAIL)
async def send_waitlist_invitation(
    request: Request,
    entry_id: str,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Send invitation to a waitlist entry."""
    entry = db.query(WaitlistEntry).filter(WaitlistEntry.id == entry_id).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Waitlist entry not found")

    # Check if user already registered
    existing_user = find_user_by_email(db, entry.email)
    if existing_user:
        # Remove from waitlist since they already registered
        db.delete(entry)
        db.commit()
        raise HTTPException(
            status_code=400,
            detail="This email is already registered as a user."
        )

    # Generate invitation token
    entry.invitation_token = secrets.token_urlsafe(32)
    entry.invitation_expires = datetime.utcnow() + timedelta(days=7)
    entry.invited_at = datetime.utcnow()
    db.commit()

    # Send invitation email
    await asyncio.to_thread(
        email_service.send_waitlist_invitation,
        to_email=entry.email,
        invitation_token=entry.invitation_token
    )

    # Log admin action
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="waitlist_invite",
        target_type="waitlist",
        target_id=entry_id,
        details={"email": entry.email}
    )

    return {"message": f"Invitation sent to {entry.email}"}


@router.patch("/waitlist/{entry_id}")
async def update_waitlist_entry(
    entry_id: str,
    data: WaitlistUpdateRequest,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Update a waitlist entry (e.g., add notes)."""
    entry = db.query(WaitlistEntry).filter(WaitlistEntry.id == entry_id).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Waitlist entry not found")

    if data.notes is not None:
        entry.notes = data.notes

    db.commit()

    return {"message": "Entry updated"}


@router.delete("/waitlist/{entry_id}")
async def delete_waitlist_entry(
    entry_id: str,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """Remove an entry from the waitlist."""
    entry = db.query(WaitlistEntry).filter(WaitlistEntry.id == entry_id).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Waitlist entry not found")

    email = entry.email
    db.delete(entry)
    db.commit()

    # Log admin action
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="waitlist_delete",
        target_type="waitlist",
        target_id=entry_id,
        details={"email": email}
    )

    return {"message": "Entry removed from waitlist"}


# ==========================================
# EMBEDDING BACKFILL
# ==========================================

@router.post("/embeddings/backfill")
async def backfill_embeddings(
    batch_size: int = Query(50, ge=1, le=200),
    session_id: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: DBSession = Depends(get_db)
):
    """Backfill embeddings for existing journal entries.

    - If session_id provided: backfill that session only
    - If no session_id: backfill all sessions in batches
    Call repeatedly until remaining reaches 0.
    """
    require_admin(current_user)

    from app.services.embedding_service import EmbeddingService
    embedding_service = EmbeddingService(db)

    if session_id:
        stats = await embedding_service.backfill_session(session_id)
    else:
        stats = await embedding_service.backfill_all(batch_size=batch_size)

    return {
        "status": "completed",
        "stats": stats,
        "message": (
            f"Backfill complete. Embedded: {stats.get('embedded', 0)}, "
            f"Skipped: {stats.get('skipped', 0)}, "
            f"Failed: {stats.get('failed', 0)}"
            + (f", Remaining: {stats['remaining']}" if 'remaining' in stats else "")
        )
    }


# ==========================================
# Admin Email Campaigns
# ==========================================

def _campaign_to_status(campaign: EmailCampaign, recipients=None) -> EmailCampaignStatus:
    """Build the response model with the effective (stale-aware) status."""
    return EmailCampaignStatus(
        id=campaign.id,
        subject=campaign.subject,
        admin_email=campaign.admin_email,
        status=email_campaign_service.effective_campaign_status(campaign),
        total_recipients=campaign.total_recipients,
        sent_count=campaign.sent_count,
        failed_count=campaign.failed_count,
        skipped_count=campaign.skipped_count,
        created_at=campaign.created_at,
        started_at=campaign.started_at,
        completed_at=campaign.completed_at,
        paused_until=campaign.paused_until,
        recipients=(
            [
                EmailCampaignRecipientStatus.model_validate(r).model_copy(
                    update={"retryable": email_campaign_service.is_retryable(r.status, r.error)}
                )
                for r in recipients
            ]
            if recipients is not None else None
        ),
    )


@router.get("/email/users", response_model=EmailRecipientsResponse)
async def get_email_recipient_users(db: DBSession = Depends(get_db)):
    """
    All users with the engagement metrics the email panel filters and sorts on.
    The frontend filters/sorts/selects client-side (waitlist-scale user base),
    which makes "check all after a filter" exact.
    """
    data = admin_service.get_email_recipients(db)
    return EmailRecipientsResponse(
        generated_at=data["generated_at"],
        smtp_configured=bool(settings.SMTP_PASSWORD),
        available_features=data["available_features"],
        users=data["users"],
    )


@router.post("/email/campaigns", response_model=EmailCampaignCreateResponse, status_code=202, dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_EMAIL)
async def create_email_campaign(
    request: Request,
    payload: CreateEmailCampaignRequest,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Create a product-update email campaign and start sending it in the
    background. Returns 202 immediately; poll GET /admin/email/campaigns/{id}.

    Selected users must all be eligible (active, verified, not unsubscribed) —
    an ineligible id means the client's list is stale, so this 400s with the
    offending emails rather than silently skipping them.
    """
    body_html = email_campaign_service.sanitize_campaign_html(payload.body_html)
    body_text = email_campaign_service.html_to_plain_text(body_html)
    if not body_text.strip():
        raise HTTPException(status_code=400, detail="Email body is empty after sanitization")

    subject = payload.subject.strip()
    if not subject:
        raise HTTPException(status_code=400, detail="Subject is required")

    user_ids = list(dict.fromkeys(payload.user_ids))  # dedupe, preserve order
    users = db.query(User).filter(User.id.in_(user_ids)).all()
    users_by_id = {u.id: u for u in users}

    problems = []
    for uid in user_ids:
        user = users_by_id.get(uid)
        if user is None:
            problems.append("a deleted user")
        elif user.email_unsubscribed_at is not None:
            problems.append(f"{user.email} (unsubscribed)")
        elif not user.is_active:
            problems.append(f"{user.email} (deactivated)")
        elif not user.is_email_verified:
            problems.append(f"{user.email} (email not verified)")
    if problems:
        shown = ", ".join(problems[:20])
        more = f" and {len(problems) - 20} more" if len(problems) > 20 else ""
        raise HTTPException(
            status_code=400,
            detail=f"Some selected users are no longer eligible: {shown}{more}. "
                   "Refresh the recipient list and try again."
        )

    # One campaign at a time. A stalled campaign (stale heartbeat — its
    # instance died) does not block.
    if email_campaign_service.active_campaign_exists(db):
        raise HTTPException(
            status_code=409,
            detail="Another email campaign is currently sending. Wait for it to finish."
        )

    # Lazily mint unsubscribe tokens so every recipient has a working link.
    for user in users:
        if not user.unsubscribe_token:
            user.unsubscribe_token = secrets.token_urlsafe(32)

    campaign = EmailCampaign(
        admin_user_id=admin_user.id,
        admin_email=admin_user.email,
        subject=subject,
        body_html=body_html,
        body_text=body_text,
        status="pending",
        total_recipients=len(user_ids),
    )
    db.add(campaign)
    db.flush()
    for uid in user_ids:
        user = users_by_id[uid]
        db.add(EmailCampaignRecipient(
            campaign_id=campaign.id,
            user_id=user.id,
            email=user.email,
            name=user.name,
        ))
    db.commit()
    campaign_id = campaign.id

    # After the commit — log_action commits internally.
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="email_campaign_sent",
        target_type="email_campaign",
        target_id=campaign_id,
        details={"subject": subject, "recipient_count": len(user_ids)},
    )

    email_campaign_service.start_campaign_send(campaign_id)

    return EmailCampaignCreateResponse(
        campaign_id=campaign_id,
        status="pending",
        total_recipients=len(user_ids),
        smtp_configured=bool(settings.SMTP_PASSWORD),
    )


@router.get("/email/campaigns", response_model=EmailCampaignListResponse)
async def list_email_campaigns(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: DBSession = Depends(get_db)
):
    """Campaign history, newest first."""
    total = db.query(EmailCampaign).count()
    campaigns = db.query(EmailCampaign).order_by(
        EmailCampaign.created_at.desc()
    ).offset((page - 1) * limit).limit(limit).all()
    return EmailCampaignListResponse(
        total=total,
        page=page,
        limit=limit,
        campaigns=[_campaign_to_status(c) for c in campaigns],
    )


@router.get("/email/campaigns/{campaign_id}", response_model=EmailCampaignStatus)
async def get_email_campaign(
    campaign_id: str,
    include_recipients: bool = Query(False),
    db: DBSession = Depends(get_db)
):
    """Campaign status for progress polling; recipients on request (the
    frontend asks for them once, on a terminal state)."""
    campaign = db.query(EmailCampaign).filter(EmailCampaign.id == campaign_id).first()
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    recipients = None
    if include_recipients:
        recipients = db.query(EmailCampaignRecipient).filter(
            EmailCampaignRecipient.campaign_id == campaign_id
        ).order_by(EmailCampaignRecipient.id).all()
    return _campaign_to_status(campaign, recipients)


@router.post("/email/campaigns/{campaign_id}/resume", response_model=EmailCampaignCreateResponse, status_code=202, dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_EMAIL)
async def resume_email_campaign(
    request: Request,
    campaign_id: str,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Resume a stalled campaign (its instance died mid-send). Only 'pending'
    recipients are processed — already-sent recipients are never re-sent, and
    the job's claim UPDATE keeps this exclusive across instances.
    """
    campaign = db.query(EmailCampaign).filter(EmailCampaign.id == campaign_id).first()
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")

    effective = email_campaign_service.effective_campaign_status(campaign)
    if effective != "stalled":
        raise HTTPException(
            status_code=409,
            detail=f"Campaign is {effective} and cannot be resumed"
        )

    if not email_campaign_service.start_campaign_send(campaign_id):
        raise HTTPException(status_code=409, detail="Campaign send is already running")

    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="email_campaign_resumed",
        target_type="email_campaign",
        target_id=campaign_id,
    )

    return EmailCampaignCreateResponse(
        campaign_id=campaign_id,
        status="sending",
        total_recipients=campaign.total_recipients,
        smtp_configured=bool(settings.SMTP_PASSWORD),
    )


@router.post("/email/campaigns/{campaign_id}/retry", response_model=EmailCampaignCreateResponse, status_code=202, dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_EMAIL)
async def retry_email_campaign(
    request: Request,
    campaign_id: str,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db)
):
    """
    Send a finished campaign again to the recipients it failed to reach
    (rate limits, mail-server refusals). Recipients already sent to are never
    re-sent; refused addresses, interrupted sends, failures recorded before
    Retry existed and skipped users are left alone (see
    email_campaign_service.RETRYABLE_RECIPIENT_ERRORS). Eligibility
    (unsubscribed, deactivated) is re-checked as each email goes out.
    """
    campaign = db.query(EmailCampaign).filter(EmailCampaign.id == campaign_id).first()
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")

    effective = email_campaign_service.effective_campaign_status(campaign)
    if effective not in email_campaign_service.RETRYABLE_CAMPAIGN_STATUSES:
        hint = " Resume it instead." if effective == "stalled" else ""
        raise HTTPException(
            status_code=409,
            detail=f"Campaign is {effective}; only a finished campaign's failures can be retried.{hint}"
        )

    if email_campaign_service.active_campaign_exists(db):
        raise HTTPException(
            status_code=409,
            detail="Another email campaign is currently sending. Wait for it to finish."
        )

    queued = email_campaign_service.reopen_for_retry(db, campaign_id)
    if queued is None:
        raise HTTPException(status_code=409, detail="Campaign is already being retried")
    if queued == 0:
        raise HTTPException(status_code=400, detail="No failed recipients can be retried")

    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="email_campaign_retried",
        target_type="email_campaign",
        target_id=campaign_id,
        details={"retried_count": queued},
    )

    email_campaign_service.start_campaign_send(campaign_id)

    return EmailCampaignCreateResponse(
        campaign_id=campaign_id,
        status="pending",
        total_recipients=campaign.total_recipients,
        smtp_configured=bool(settings.SMTP_PASSWORD),
    )


# ==========================================
# In-App Notice
# ==========================================
# The second electronic channel for breach notifications (docs/BREACH_RESPONSE.md):
# one notice at a time, shown to every signed-in user on web and iOS. Publishing reaches
# every account, so both actions take step-up and are audit-logged; rows are never deleted.

@router.get("/notices", response_model=AdminAppNoticeListResponse)
async def list_app_notices(db: DBSession = Depends(get_db)):
    """Every notice ever published, newest first."""
    notices = db.query(AppNotice).order_by(AppNotice.id.desc()).limit(100).all()
    return AdminAppNoticeListResponse(notices=notices)


@router.post("/notices", response_model=AdminAppNoticeResponse, status_code=201, dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_SENSITIVE)
async def publish_app_notice(
    request: Request,
    payload: AppNoticeCreate,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db),
):
    """Publish a notice to every signed-in user, replacing the current one."""
    now = datetime.utcnow()
    db.query(AppNotice).filter(AppNotice.is_active.is_(True)).update(
        {"is_active": False, "ended_at": now, "ended_by_email": admin_user.email},
        synchronize_session=False,
    )
    notice = AppNotice(
        title=payload.title,
        body=payload.body,
        link_url=payload.link_url,
        link_label=payload.link_label,
        is_active=True,
        created_at=now,
        created_by_user_id=admin_user.id,
        created_by_email=admin_user.email,
    )
    db.add(notice)
    try:
        db.commit()
    except IntegrityError as e:
        db.rollback()
        if "uq_app_notices_one_active" not in str(e.orig):
            raise
        # Another admin published at the same moment: both ended the old notice, and the
        # one-active-notice index refused the second insert (this was a 500).
        raise HTTPException(
            status_code=409,
            detail="Another notice was published at the same moment. Reload to see it before publishing again.",
        )
    db.refresh(notice)

    # After the commit — log_action commits internally.
    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="app_notice_published",
        target_type="app_notice",
        target_id=str(notice.id),
        details={"title": notice.title, "link_url": notice.link_url},
    )
    return notice


@router.post("/notices/{notice_id}/end", response_model=AdminAppNoticeResponse, dependencies=STEP_UP)
@limiter.limit(RateLimits.ADMIN_SENSITIVE)
async def end_app_notice(
    request: Request,
    notice_id: int,
    admin_user: User = Depends(get_admin_user),
    db: DBSession = Depends(get_db),
):
    """Stop showing a notice. The row stays as the record of what was shown."""
    notice = db.query(AppNotice).filter(AppNotice.id == notice_id).first()
    if notice is None:
        raise HTTPException(status_code=404, detail="Notice not found")
    if not notice.is_active:
        raise HTTPException(status_code=409, detail="That notice has already ended")
    notice.is_active = False
    notice.ended_at = datetime.utcnow()
    notice.ended_by_email = admin_user.email
    db.commit()
    db.refresh(notice)

    admin_service.log_action(
        db=db,
        admin_user=admin_user,
        action="app_notice_ended",
        target_type="app_notice",
        target_id=str(notice.id),
        details={"title": notice.title},
    )
    return notice
