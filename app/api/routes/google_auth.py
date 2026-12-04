import hmac
import logging
import os
from time import perf_counter

from fastapi import APIRouter, Depends, Header, HTTPException
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError
from sqlalchemy import and_, case, func, or_
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.google_profile_cache import invalidate_google_profile_verification
from app.api.schemas.schemas import GoogleTokenSyncRequest
from app.db.database import get_db
from app.db.models import UserAccount
from app.services.gmail import (
    GmailReauthorizationRequired,
    get_gmail_service_from_token,
    get_gmail_service_with_token_state,
)

router = APIRouter(prefix="/auth", tags=["auth"])
demo_router = APIRouter(prefix="/auth", tags=["auth"])
logger = logging.getLogger(__name__)


@demo_router.post("/demo")
def login_demo_user(db: Session = Depends(get_db)) -> dict[str, str]:
    demo_email = os.getenv("DEMO_USER_EMAIL")
    demo_mode = os.getenv("ENABLE_DEMO_MODE")
    logger.info(
        "DEMO_SYNC event=login_requested email_configured=%s mode_configured=%s",
        bool(demo_email and demo_email.strip()),
        demo_mode is not None,
    )
    if (
        (demo_mode is not None and demo_mode.strip().lower() != "true")
        or (demo_mode is None and not (demo_email and demo_email.strip()))
    ):
        logger.warning("DEMO_SYNC event=login_rejected reason=demo_mode_disabled")
        raise HTTPException(status_code=403, detail="Demo mode is disabled.")

    if not demo_email or not demo_email.strip():
        logger.error("DEMO_SYNC event=login_rejected reason=demo_account_unconfigured")
        raise HTTPException(
            status_code=503,
            detail="Demo account is not configured.",
        )

    normalized_email = demo_email.strip().lower()
    logger.info(
        "DEMO_SYNC event=account_lookup_started email=%s",
        normalized_email,
    )
    try:
        user = (
            db.query(UserAccount)
            .filter(func.lower(UserAccount.email) == normalized_email)
            .first()
        )
    except Exception:
        logger.exception(
            "DEMO_SYNC event=account_lookup_failed email=%s",
            normalized_email,
        )
        raise
    if user is None:
        logger.warning(
            "DEMO_SYNC event=login_rejected reason=demo_account_not_found email=%s",
            normalized_email,
        )
        raise HTTPException(status_code=404, detail="Demo account not found.")
    if not user.access_token:
        logger.error(
            "DEMO_SYNC event=login_rejected "
            "reason=demo_access_token_missing email=%s user_id=%s",
            normalized_email,
            user.id,
        )
        raise HTTPException(
            status_code=503,
            detail="Demo account authentication is unavailable.",
        )

    logger.info(
        "DEMO_SYNC event=login_succeeded email=%s user_id=%s",
        normalized_email,
        user.id,
    )
    return {
        "access_token": user.access_token,
        "token_type": "bearer",
        "email": user.email,
    }


def _log_database_failure(stage: str, error: SQLAlchemyError) -> None:
    original_error = getattr(error, "orig", None)
    diagnostic = getattr(original_error, "diag", None)
    sqlstate = getattr(original_error, "sqlstate", None) or getattr(
        original_error, "pgcode", None
    )
    constraint_name = getattr(diagnostic, "constraint_name", None)
    exception_type = (
        type(original_error).__name__
        if original_error is not None
        else type(error).__name__
    )
    logger.error(
        "Google token sync database persistence failure stage=%s exception_type=%s "
        "sqlalchemy_exception_type=%s sqlstate=%s constraint=%s",
        stage,
        exception_type,
        type(error).__name__,
        sqlstate,
        constraint_name,
    )


@router.put("/google-tokens")
def sync_google_tokens(
    request: GoogleTokenSyncRequest,
    sync_secret: str | None = Header(
        default=None,
        alias="X-Google-Token-Sync-Secret",
    ),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    configured_secret = os.getenv("GOOGLE_TOKEN_SYNC_SECRET")
    if not configured_secret:
        logger.error(
            "Google token sync unavailable: server shared secret is not configured"
        )
        raise HTTPException(
            status_code=503,
            detail="Google account token sync is not configured.",
        )
    if not sync_secret or not hmac.compare_digest(sync_secret, configured_secret):
        logger.warning("Google token sync rejected: invalid server credentials")
        raise HTTPException(status_code=401, detail="Invalid token sync credentials.")

    credential_setup_ms = 0.0
    profile_ms = 0.0
    try:
        credential_setup_started = perf_counter()
        try:
            service, _ = get_gmail_service_from_token(request.access_token)
        finally:
            credential_setup_ms = (
                perf_counter() - credential_setup_started
            ) * 1000

        profile_started = perf_counter()
        try:
            profile = service.users().getProfile(userId="me").execute()
        finally:
            profile_ms = (perf_counter() - profile_started) * 1000
    except HttpError as error:
        status = getattr(getattr(error, "resp", None), "status", None)
        if status in (401, 403):
            invalidate_google_profile_verification(request.access_token)
        logger.warning(
            "Google token sync failed during Google account verification "
            "(HTTP status=%s)",
            status,
        )
        raise HTTPException(
            status_code=401 if status == 401 else 403 if status == 403 else 502,
            detail=(
                "Google Gmail access must be reauthorized."
                if status in (401, 403)
                else "Unable to verify the Google account."
            ),
        ) from error
    except GoogleAuthError as error:
        invalidate_google_profile_verification(request.access_token)
        logger.warning(
            "Google token sync failed during Google account verification "
            "(error_type=%s)",
            type(error).__name__,
        )
        raise HTTPException(
            status_code=401,
            detail="Google account access must be reauthorized.",
        ) from error

    verified_email = profile.get("emailAddress")
    if (
        not isinstance(verified_email, str)
        or verified_email.casefold() != request.email.strip().casefold()
    ):
        logger.warning(
            "Google token sync rejected: verified account did not match request"
        )
        raise HTTPException(
            status_code=403,
            detail="Google account does not match the token sync request.",
        )

    refresh_token = request.refresh_token
    if isinstance(refresh_token, str):
        refresh_token = refresh_token if refresh_token.strip() else None

    if refresh_token:
        try:
            refresh_service, _, _ = get_gmail_service_with_token_state(
                request.access_token,
                refresh_token,
                force_refresh=True,
            )
            refresh_profile = (
                refresh_service.users().getProfile(userId="me").execute()
            )
        except (GmailReauthorizationRequired, GoogleAuthError) as error:
            logger.warning(
                "Google token sync failed stage=refresh_token_identity_validation "
                "email=%s exception_type=%s",
                verified_email,
                type(error).__name__,
            )
            raise HTTPException(
                status_code=401,
                detail="Google account access must be reauthorized.",
            ) from error
        except HttpError as error:
            status = getattr(getattr(error, "resp", None), "status", None)
            logger.warning(
                "Google token sync failed stage=refresh_token_identity_validation "
                "email=%s http_status=%s",
                verified_email,
                status,
            )
            raise HTTPException(
                status_code=401 if status in (401, 403) else 502,
                detail=(
                    "Google Gmail access must be reauthorized."
                    if status in (401, 403)
                    else "Unable to verify the Google account."
                ),
            ) from error

        refresh_email = refresh_profile.get("emailAddress")
        if (
            not isinstance(refresh_email, str)
            or refresh_email.strip().casefold()
            != verified_email.strip().casefold()
        ):
            logger.warning(
                "Google token sync rejected stage=refresh_token_identity_validation "
                "access_email=%s refresh_email=%s",
                verified_email,
                refresh_email if isinstance(refresh_email, str) else "<missing>",
            )
            raise HTTPException(
                status_code=403,
                detail="Google account credentials do not match.",
            )

    persistence_started = perf_counter()
    database_stage = "existing_account_select"
    try:
        existing_account = (
            db.query(UserAccount)
            .filter(func.lower(UserAccount.email) == verified_email.lower())
            .first()
        )
        previous_access_token = (
            existing_account.access_token if existing_account is not None else None
        )
        statement = postgresql_insert(UserAccount).values(
            id=verified_email.lower(),
            email=verified_email,
            access_token=request.access_token,
            refresh_token=refresh_token,
            token_expiry=request.access_token_expires_at,
            initial_sync_status="not_started",
            initial_sync_eligible=True,
        )
        incoming_token_is_current = or_(
            UserAccount.token_expiry.is_(None),
            and_(
                statement.excluded.token_expiry.is_not(None),
                statement.excluded.token_expiry >= UserAccount.token_expiry,
            ),
        )
        statement = statement.on_conflict_do_update(
            index_elements=[UserAccount.email],
            set_={
                UserAccount.access_token: case(
                    (incoming_token_is_current, statement.excluded.access_token),
                    else_=UserAccount.access_token,
                ),
                UserAccount.token_expiry: case(
                    (
                        incoming_token_is_current,
                        func.coalesce(
                            statement.excluded.token_expiry,
                            UserAccount.token_expiry,
                        ),
                    ),
                    else_=UserAccount.token_expiry,
                ),
                UserAccount.refresh_token: case(
                    (
                        incoming_token_is_current,
                        func.coalesce(
                            func.nullif(statement.excluded.refresh_token, ""),
                            UserAccount.refresh_token,
                        ),
                    ),
                    else_=UserAccount.refresh_token,
                ),
                UserAccount.updated_at: func.now(),
            },
            where=incoming_token_is_current,
        )
        database_stage = "token_upsert_execute"
        db.execute(statement)
        database_stage = "commit"
        db.commit()
    except SQLAlchemyError as error:
        _log_database_failure(database_stage, error)
        try:
            db.rollback()
        except SQLAlchemyError as rollback_error:
            _log_database_failure("rollback", rollback_error)
        raise HTTPException(
            status_code=500,
            detail="Unable to persist Google account tokens.",
        ) from None
    invalidate_google_profile_verification(previous_access_token)
    invalidate_google_profile_verification(request.access_token)
    logger.info(
        "google_token_sync_timing credential_setup_ms=%.1f "
        "google_profile_ms=%.1f "
        "database_persist_ms=%.1f",
        credential_setup_ms,
        profile_ms,
        (perf_counter() - persistence_started) * 1000,
    )
    return {"status": "synced"}
