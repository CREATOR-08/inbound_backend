
import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Header, HTTPException
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError
from sqlalchemy.orm import Session

from app.agent.nodes import scheduler_node
from app.api.dependencies import _get_bearer_token, _resolve_user_account
from app.api.routes.common import (
    _build_action_state,
    _get_email_action_state,
)
from app.api.schemas.schemas import (
    CalendarApprovalRequest,
    CalendarSingleEventRequest,
    EmailActionRequest,
)
from app.db.database import SessionLocal, get_db
from app.db.models import CalendarDraft, Email
from app.services.calendar import (
    CalendarDraftAlreadyApprovedError,
    _schedule_proposal_times as _validate_schedule_proposal_times,
    clear_pending_calendar_draft,
    create_google_calendar_event,
    normalize_calendar_event_times,
    save_calendar_draft,
    has_calendar_conflict,
    get_primary_calendar_timezone,
)
from app.services.gmail import (
    clean_text_for_llm,
    get_gmail_service_from_token,
    html_to_text,
)

logger = logging.getLogger(__name__)
action_router = APIRouter()


def _event_timezone(
    access_token: str,
    extracted_timezone: str | None,
    fallback_timezone: str | None = None,
):
    if not extracted_timezone:
        calendar_timezone = (
            fallback_timezone or get_primary_calendar_timezone(access_token)
        )
        return ZoneInfo(calendar_timezone), calendar_timezone
    try:
        event_timezone = ZoneInfo(extracted_timezone)
    except ZoneInfoNotFoundError:
        calendar_timezone = (
            fallback_timezone or get_primary_calendar_timezone(access_token)
        )
        match = re.fullmatch(
            r"(?:UTC)?([+-])(\d{2}):(\d{2})",
            extracted_timezone,
            re.IGNORECASE,
        )
        if not match:
            raise ValueError("The extracted event timezone is invalid.")
        sign, hours, minutes = match.groups()
        offset_minutes = int(hours) * 60 + int(minutes)
        if offset_minutes > 14 * 60 or int(minutes) >= 60:
            raise ValueError("The extracted event timezone offset is invalid.")
        if sign == "-":
            offset_minutes *= -1
        event_timezone = timezone(timedelta(minutes=offset_minutes))
        return event_timezone, calendar_timezone
    return event_timezone, extracted_timezone


@action_router.post("/calendar/event")
def schedule_single_calendar_event(
    req: CalendarSingleEventRequest,
    authorization: str = Header(...),
    db: Session = Depends(get_db),
):
    """Create one selected extracted event in Google Calendar."""
    user, token = _resolve_user_account(
        _get_bearer_token(authorization),
        db,
    )
    db.close()
    try:
        zone, calendar_timezone = _event_timezone(token, req.timezone)
        date_value = req.date.strip()
        time_value = req.time.strip()
        if isinstance(req.start_time, str) and req.start_time.strip():
            start_time = req.start_time.strip()
        else:
            if "T" in time_value:
                start_time = time_value
            else:
                start_time = datetime.fromisoformat(
                    f"{date_value}T{time_value}:00"
                ).replace(tzinfo=zone).isoformat()
        if isinstance(req.end_time, str) and req.end_time.strip():
            end_time = req.end_time.strip()
        else:
            end_time = (
                datetime.fromisoformat(start_time)
                + timedelta(minutes=60)
            ).isoformat()
        start_time, end_time = normalize_calendar_event_times(
            start_time,
            end_time,
            calendar_timezone,
        )
        created = create_google_calendar_event(
            access_token=token,
            title=req.topic.strip() or "Meeting",
            start_time=start_time,
            end_time=end_time,
            timezone_name=calendar_timezone,
        )
        return {
            "status": "success",
            "google_event_id": created.get("id"),
        }
    except HttpError as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        if status in (401, 403):
            raise HTTPException(
                status_code=403,
                detail=CALENDAR_PERMISSION_MESSAGE,
            ) from exc
        raise HTTPException(
            status_code=502,
            detail="Unable to create the calendar event. Please try again.",
        ) from exc
    except (GoogleAuthError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail="A valid date, time, and topic are required.",
        ) from exc
    except Exception as exc:
        logger.exception("Unable to schedule extracted calendar event")
        raise HTTPException(
            status_code=500,
            detail="Unable to create the calendar event. Please try again.",
        ) from exc

def _schedule_proposal_times(
    event: dict,
    timezone_name: str = "Asia/Kolkata",
) -> tuple[str, str, float, str | None]:
    return _validate_schedule_proposal_times(event, timezone_name)


CALENDAR_PERMISSION_MESSAGE = (
    "Google Calendar permission is missing. "
    "Reconnect your Google account and grant Calendar access."
)


def _schedule_reference_timestamp(
    request_received_at: datetime | None,
    email_received_at: datetime | None,
) -> str | None:
    received_at = request_received_at or email_received_at
    if received_at is None:
        return None
    if received_at.tzinfo is None or received_at.utcoffset() is None:
        received_at = received_at.replace(tzinfo=timezone.utc)
    return received_at.astimezone(timezone.utc).isoformat()


def _email_sender_date_header(
    access_token: str,
    email_id: str,
    refresh_token: str | None = None,
    token_expiry: datetime | None = None,
) -> str | None:
    try:
        service, _ = get_gmail_service_from_token(
            access_token,
            refresh_token,
            token_expiry,
        )
        message = (
            service.users()
            .messages()
            .get(
                userId="me",
                id=email_id,
                format="metadata",
                metadataHeaders=["Date"],
            )
            .execute()
        )
    except Exception:
        logger.warning(
            "Could not retrieve sender Date header for email %s; using stored timestamp",
            email_id,
            exc_info=True,
        )
        return None
    headers = message.get("payload", {}).get("headers", [])
    for header in headers:
        if (
            isinstance(header, dict)
            and str(header.get("name", "")).casefold() == "date"
            and isinstance(header.get("value"), str)
        ):
            return header["value"]
    return None


@action_router.post("/schedule")
def generate_schedule(
    req: EmailActionRequest,
    authorization: str = Header(...),
    db: Session = Depends(get_db),
):
    """
    Extract a calendar proposal and save a draft.
    This endpoint does not create a Google Calendar event.
    """
    user, token = _resolve_user_account(
        _get_bearer_token(authorization),
        db,
    )

    email, _ = _get_email_action_state(req.email_id, user.id, db)
    action_state = _build_action_state(email)
    email_body = (
        email.body.strip()
        if isinstance(email.body, str) and email.body.strip()
        else html_to_text(email.body_html or "")
    )
    if not clean_text_for_llm(email_body):
        raise HTTPException(
            status_code=422,
            detail="This email has no readable body. Meeting details cannot be extracted.",
        )
    action_state["body"] = email_body

    email_id = email.id
    email_subject = email.subject
    email_received_at = _schedule_reference_timestamp(
        req.received_at,
        email.created_at,
    )
    email_date_header = _email_sender_date_header(
        token,
        email_id,
        getattr(user, "refresh_token", None),
        getattr(user, "token_expiry", None),
    )
    try:
        calendar_timezone = get_primary_calendar_timezone(token)
    except ValueError as exc:
        db.close()
        logger.exception("Could not determine calendar timezone for email %s", email_id)
        raise HTTPException(
            status_code=502,
            detail="Unable to determine your Google Calendar timezone.",
        ) from exc

    # Avoid keeping the request's DB session open while the AI runs.
    db.close()

    # Generate the proposal exactly once.
    try:
        result = scheduler_node(
            action_state,
            email_received_at,
            email_date_header,
            calendar_timezone,
        )
        calendar_events = result.get("calendar_events") if isinstance(result, dict) else None
        event = result.get("calendar_event") if isinstance(result, dict) else None

        if isinstance(calendar_events, list) and len(calendar_events) >= 2:
            items = []
            for item in calendar_events:
                if not isinstance(item, dict):
                    continue
                date = item.get("date")
                time_value = item.get("time")
                topic = item.get("topic") or "Meeting"
                extracted_timezone = item.get("timezone")
                if not isinstance(extracted_timezone, str):
                    extracted_timezone = None
                if (
                    not isinstance(date, str)
                    or not date
                    or not isinstance(time_value, str)
                    or not time_value
                ):
                    continue
                has_conflict = False
                try:
                    zone, event_calendar_timezone = _event_timezone(
                        token,
                        extracted_timezone,
                        calendar_timezone,
                    )
                    start_time_value = item.get("start_time")
                    end_time_value = item.get("end_time")
                    if not isinstance(start_time_value, str) or not start_time_value:
                        start_time_value = datetime.fromisoformat(
                            f"{date}T{time_value}:00"
                        ).replace(tzinfo=zone).isoformat()
                    if not isinstance(end_time_value, str) or not end_time_value:
                        end_time_value = (
                            datetime.fromisoformat(start_time_value)
                            + timedelta(minutes=60)
                        ).isoformat()
                    datetime.fromisoformat(start_time_value)
                    datetime.fromisoformat(end_time_value)
                except (TypeError, ValueError, ZoneInfoNotFoundError):
                    logger.warning(
                        "Skipping invalid extracted calendar event",
                        exc_info=True,
                    )
                    continue
                try:
                    has_conflict = has_calendar_conflict(
                        token,
                        start_time_value,
                        end_time_value,
                        event_calendar_timezone,
                    )
                except Exception:
                    logger.warning(
                        "Could not check calendar conflict for extracted event",
                        exc_info=True,
                    )
                items.append({
                    "date": date,
                    "time": time_value,
                    "timezone": item.get("timezone"),
                    "topic": topic,
                    "start_time": start_time_value,
                    "end_time": end_time_value,
                    "has_conflict": has_conflict,
                })
            if len(items) >= 2:
                clear_pending_calendar_draft(email_id, user.id)
                return {
                    "confirmation_required": True,
                    "calendar_events": items,
                }

        if not isinstance(event, dict):
            raise HTTPException(
                status_code=502,
                detail=(
                    "Schedule extraction failed to produce a valid "
                    "calendar proposal."
                ),
            )

    except HTTPException:
        raise

    except Exception as exc:
        logger.exception(
            "Schedule generation failed for email %s",
            req.email_id,
        )
        raise HTTPException(
            status_code=502,
            detail="Unable to generate the meeting schedule. Please try again.",
        ) from exc

    try:
        return save_calendar_draft(
            email_id,
            user.id,
            email_subject,
            event,
            timezone_name=calendar_timezone,
        )
    except CalendarDraftAlreadyApprovedError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.exception(
            "Failed to save calendar draft for email %s",
            req.email_id,
        )
        raise HTTPException(
            status_code=500,
            detail="Unable to save the calendar proposal. Please try again.",
        ) from exc


@action_router.post("/calendar/confirm")
def confirm_calendar_event(
    req: CalendarApprovalRequest,
    authorization: str = Header(...),
    db: Session = Depends(get_db),
):
    """Create a Google Calendar event only after explicit user approval."""
    user, token = _resolve_user_account(
        _get_bearer_token(authorization),
        db,
    )

    draft = (
        db.query(CalendarDraft)
        .join(Email, Email.id == CalendarDraft.email_id)
        .filter(
            CalendarDraft.id == req.draft_id,
            Email.user_id == user.id,
        )
        .first()
    )

    if not draft:
        raise HTTPException(
            status_code=404,
            detail="Draft not found.",
        )

    if draft.status == "APPROVED":
        return {
            "status": "already_approved",
            "google_event_id": draft.google_event_id,
        }

    title = req.title or draft.title
    start_time = req.start_time or draft.start_time
    end_time = req.end_time or draft.end_time

    if not title or not title.strip():
        raise HTTPException(
            status_code=422,
            detail="A title and ISO 8601 start_time/end_time are required.",
        )

    draft_id = draft.id
    attendees = (
        req.attendees
        if req.attendees is not None
        else draft.attendees
    )

    try:
        normalize_calendar_event_times(start_time, end_time)
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    # Close the original session before making the external API request.
    db.close()

    try:
        calendar_timezone = get_primary_calendar_timezone(token)
        start_time, end_time = normalize_calendar_event_times(
            start_time,
            end_time,
            calendar_timezone,
        )
        created = create_google_calendar_event(
            access_token=token,
            title=title,
            start_time=start_time,
            end_time=end_time,
            attendees=attendees,
            timezone_name=calendar_timezone,
        )

        # Reopen a session to persist the result.
        update_db = SessionLocal()

        try:
            persisted_draft = (
                update_db.query(CalendarDraft)
                .join(Email, Email.id == CalendarDraft.email_id)
                .filter(
                    CalendarDraft.id == draft_id,
                    Email.user_id == user.id,
                )
                .first()
            )

            if persisted_draft is None:
                raise RuntimeError(
                    "Calendar draft disappeared after event creation."
                )

            persisted_draft.title = title
            persisted_draft.start_time = start_time
            persisted_draft.end_time = end_time
            persisted_draft.attendees = attendees
            persisted_draft.status = "APPROVED"
            persisted_draft.google_event_id = created.get("id")

            update_db.commit()
            google_event_id = persisted_draft.google_event_id

        except Exception:
            update_db.rollback()
            raise

        finally:
            update_db.close()

        return {
            "status": "success",
            "google_event_id": google_event_id,
        }

    except HTTPException:
        raise

    except ValueError as exc:
        logger.exception("Unable to determine or apply the Calendar timezone")
        raise HTTPException(
            status_code=502,
            detail="Unable to determine your Google Calendar timezone.",
        ) from exc

    except HttpError as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)

        if status in (401, 403):
            logger.warning(
                "Google Calendar event creation denied with HTTP %s",
                status,
            )
            raise HTTPException(
                status_code=403,
                detail=CALENDAR_PERMISSION_MESSAGE,
            ) from exc

        logger.exception("Google Calendar API request failed")
        raise HTTPException(
            status_code=502,
            detail="Unable to create the calendar event. Please try again.",
        ) from exc

    except GoogleAuthError as exc:
        logger.warning("Google credentials failed during Calendar event creation")
        raise HTTPException(
            status_code=401,
            detail=(
                "Your Google access token is invalid or expired. "
                "Reconnect your Google account and try again."
            ),
        ) from exc

    except Exception as exc:
        logger.exception("Unable to confirm calendar event")
        raise HTTPException(
            status_code=500,
            detail="Unable to confirm the calendar event. Please try again.",
        ) from exc
