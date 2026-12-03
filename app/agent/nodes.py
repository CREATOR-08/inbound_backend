import logging
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Iterator, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from langchain_core.prompts import ChatPromptTemplate
from app.agent.state import (
    EmailAgentState,
    TriageOutput,
    CalendarEventDraft,
    CalendarEventListDraft,
    ReplyDraftOutput,
)
from app.agent.Assistant.config import get_model
from app.services.gmail import clean_text_for_llm
from app.services.calendar_extraction import (
    calendar_reference_date,
    resolve_calendar_event_draft,
)
from app.agent.prompt import SYSTEM_PROMPT
from langsmith import traceable
logger = logging.getLogger(__name__)


VALID_TRIAGE_CATEGORIES = {
    "MEETING_REQUEST",
    "ACTION_REQUIRED",
    "INFORMATIONAL",
    "SPAM",
}
VALID_TRIAGE_PRIORITIES = {"HIGH", "MEDIUM", "LOW"}


def normalize_triage(
    sender: str,
    subject: str,
    body: str,
    category: Optional[str],
    priority: Optional[str],
) -> tuple[str, str]:
    """Apply deterministic guards after model classification.

    This prevents prompt-only bias from downgrading a model's clearly actionable
    or consequential email, and supplies a usable classification on model failure.
    """
    text = " ".join(
        part for part in (sender or "", subject or "", body or "") if part
    ).lower()

    normalized_category = str(category or "").upper()
    if re.search(
        r"\b(unsubscribe|lottery|prize|claim now|act now|viagra|"
        r"crypto investment|limited time offer)\b",
        text,
    ):
        normalized_category = "SPAM"
    if normalized_category not in VALID_TRIAGE_CATEGORIES:
        if re.search(
            r"\b(meeting|interview|appointment|calendar|reschedule|"
            r"scheduling|availability|time slot)\b",
            text,
        ):
            normalized_category = "MEETING_REQUEST"
        elif re.search(
            r"\b(unsubscribe|lottery|prize|claim now|act now|viagra|"
            r"crypto investment|limited time offer)\b",
            text,
        ):
            normalized_category = "SPAM"
        elif re.search(
            r"\b(reply|respond|decision|approve|approval|payment|invoice|"
            r"deadline|submit|complete|confirm|verify|sign|required|"
            r"action required|your account|password|security alert)\b",
            text,
        ):
            normalized_category = "ACTION_REQUIRED"
        else:
            normalized_category = "INFORMATIONAL"

    if re.search(
        r"\b(unauthorized|compromised|breach|security alert|password reset|"
        r"payment failed|invoice overdue|chargeback|legal action|court|"
        r"suspended|account locked|data breach|outage|incident|critical)\b",
        text,
    ):
        normalized_priority = "HIGH"
    elif re.search(
        r"\b(deadline|due (today|tomorrow)|expires?|last chance|by (today|tomorrow)|"
        r"job offer|contract|approval needed|decision needed|"
        r"pay by|submit by|action required|payment|invoice|tax)\b",
        text,
    ):
        normalized_priority = "HIGH"
    elif normalized_category == "SPAM":
        normalized_priority = "LOW"
    elif normalized_category in {"MEETING_REQUEST", "ACTION_REQUIRED"}:
        normalized_priority = "MEDIUM"
    else:
        normalized_priority = str(priority or "").upper()
        if normalized_priority not in VALID_TRIAGE_PRIORITIES:
            normalized_priority = "LOW"

    if normalized_category in {"MEETING_REQUEST", "ACTION_REQUIRED"}:
        # A meeting or requested action merits at least normal attention.
        if normalized_priority == "LOW":
            normalized_priority = "MEDIUM"

    model_priority = str(priority or "").upper()
    if normalized_category == "SPAM":
        normalized_priority = "LOW"
    if model_priority in VALID_TRIAGE_PRIORITIES:
        if normalized_category not in {
            "MEETING_REQUEST",
            "ACTION_REQUIRED",
            "SPAM",
        }:
            normalized_priority = (
                normalized_priority
                if normalized_priority == "HIGH"
                else model_priority
            )

    return normalized_category, normalized_priority
@traceable(name='triage_node',run_type='chain')
# Node 1: Triage & Classify
def triage_node(state: EmailAgentState) -> dict:
    from langchain_core.prompts import ChatPromptTemplate

    email_body = clean_text_for_llm(state["body"] or "")

    prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            SYSTEM_PROMPT,  # Store the complete prompt above here
        ),
        (
            "human",
            """Classify the following email.

    <email>
    Subject: {subject}
    Sender: {sender}

    Body:
    {body}
    </email>

    Return the classification in the required JSON format."""
        ),
    ])

    structured_llm = get_model("fast").with_structured_output(TriageOutput)
    chain = prompt | structured_llm

    try:
        result: TriageOutput = chain.invoke({
            "subject": state["subject"],
            "sender": state["sender"],
            "body": email_body or state["body"] or "",
        })
        category = result.category
        priority = result.priority
    except Exception:
        logger.exception("Triage model failed; using deterministic triage fallback")
        category = None
        priority = None

    category, priority = normalize_triage(
        state["sender"],
        state["subject"],
        email_body,
        category,
        priority,
    )

    # Direct spam emails to be archived immediately
    is_archived = category == "SPAM"

    return {
        "category": category,
        "priority": priority,
        "is_archived": is_archived,
    }

# # Node 2: Reply Drafter
# def drafter_node(state: EmailAgentState) -> dict:
#     prompt = ChatPromptTemplate.from_messages([
#         (
#             "system",he 10 variables from your screenshot are present and non-
#             "You are a email assistant. "
#             "Draft a email response for the email received in a positive manner ",
#         ),
#         ("human", "Sender: {sender}\nSubject: {subject}\nEmail Body:\n{body_html}"),
#     ])

#     structured_llm = llm.with_structured_output(ReplyDraftOutput)
#     chain = prompt | structured_llm

#     result: ReplyDraftOutput = chain.invoke({
#         "sender": state["sender"],
#         "subject": state["subject"],
#         "body": state["body"],
#     })

#     return {
#         "reply_outline": result.reply_outline,
#         "suggested_reply": result.suggested_reply,
#     }

@traceable(name='draft_reply',run_type='chain')
def stream_draft_reply(state: EmailAgentState) -> Iterator[str]:
    prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            "Write a concise, professional email reply. Output only the reply text.",
        ),
        ("human", "Sender: {sender}\nSubject: {subject}\nEmail Body:\n{body}"),
    ])
    chain = prompt | get_model("reasoning")

    for chunk in chain.stream({
        "sender": state["sender"],
        "subject": state["subject"],
        "body": state["body"],
    }):
        content = chunk.content
        if isinstance(content, str):
            if content:
                yield content
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    yield block["text"]


def _parse_email_date_header(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        logger.warning("Could not parse email Date header for calendar extraction")
        return None
    if parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@traceable(name='scheduler',run_type='chain')
def scheduler_node(
    state: EmailAgentState,
    email_received_at: Optional[str] = None,
    email_date_header: Optional[str] = None,
    calendar_timezone: str = "Asia/Kolkata",
) -> dict:
    email_body = clean_text_for_llm(state["body"])
    if not email_body:
        raise ValueError("The email has no readable body to extract a meeting from.")

    sent_at = _parse_email_date_header(email_date_header)
    preserve_sender_timezone = sent_at is not None
    reference_timestamp = (
        sent_at.isoformat()
        if sent_at is not None
        else email_received_at
    )
    if reference_timestamp and not preserve_sender_timezone:
        try:
            received_at = datetime.fromisoformat(
                reference_timestamp[:-1] + "+00:00"
                if reference_timestamp.endswith("Z")
                else reference_timestamp
            )
            if received_at.utcoffset() is None:
                received_at = received_at.replace(tzinfo=timezone.utc)
            email_sent_at = received_at.astimezone(
                ZoneInfo(calendar_timezone)
            ).isoformat()
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            email_sent_at = "unavailable"
    else:
        email_sent_at = reference_timestamp or "unavailable"
    reference_date = calendar_reference_date(
        reference_timestamp,
        timezone_name=calendar_timezone,
        preserve_received_timezone=preserve_sender_timezone,
    )
    prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            "Extract every actionable scheduled event, meeting, deadline, and "
            "cutoff that has a date from the email. Return each distinct item in "
            "the events array, including multiple dates in one sentence and "
            "items that are not called meetings. Do not omit an item because "
            "its year or clock time is omitted. Return date as YYYY-MM-DD, "
            "resolved using the supplied email-sent reference date. Put only "
            "the source date phrase (including a weekday when present) in "
            "date_expression. Put the exact source start and end clock phrases "
            "in start_time and end_time so they can be verified. For a date "
            "without an explicit clock time, leave start_time empty; the "
            "application will use 09:00. If only a start time is stated, leave "
            "end_time and duration empty; the application uses a one-hour "
            "default for multi-item extraction. Resolve today, tomorrow, this "
            "weekday, and next weekday from the email-sent reference date. "
            "Normalize an explicitly stated timezone to an IANA timezone or "
            "UTC offset (for example IST to Asia/Kolkata, EST to "
            "America/New_York); return null when no timezone is stated. "
            "Never invent a date or time phrase. Set confidence based on "
            "whether each item is explicitly supported by the email.",
        ),
        (
            "human",
            "Email sent at (sender timezone when available): {email_sent_at}\n"
            "Reference Date and Timezone: {reference_date}\n"
            "Sender: {sender}\nSubject: {subject}\nBody:\n{body}",
        ),
    ])

    structured_llm = get_model("fast").with_structured_output(CalendarEventListDraft)
    chain = prompt | structured_llm

    result = chain.invoke({
        "sender": state["sender"],
        "subject": state["subject"],
        "body": email_body,
        "email_sent_at": email_sent_at,
        "email_received_at": email_sent_at,
        "reference_date": reference_date,
    })

    source_text = f"{state['subject']}\n{email_body}"
    if isinstance(result, CalendarEventListDraft):
        extracted_events = result.events
    elif isinstance(result, CalendarEventDraft):
        extracted_events = [result]
    elif isinstance(result, dict) and isinstance(result.get("events"), list):
        extracted_events = [
            CalendarEventDraft.model_validate(item)
            for item in result["events"]
            if isinstance(item, dict)
        ]
    else:
        extracted_events = []
    multi_event_mode = len(extracted_events) >= 2
    resolved_events = [
        resolve_calendar_event_draft(
            event.model_dump(),
            source_text=source_text,
            received_at=reference_timestamp,
            default_timezone=calendar_timezone,
            preserve_reference_timezone=preserve_sender_timezone,
            default_missing_time=multi_event_mode,
        )
        for event in extracted_events
    ]
    valid_events = [
        event
        for event in resolved_events
        if event.get("date")
        and event.get("extraction_status") == "complete"
        and event.get("start_time")
        and event.get("end_time")
    ]
    if len(valid_events) >= 2:
        return {
            "calendar_events": [
                {
                    "date": event["date"],
                    "time": datetime.fromisoformat(
                        event["start_time"]
                    ).strftime("%H:%M"),
                    "timezone": event.get("timezone"),
                    "topic": event.get("title") or "Meeting",
                    "start_time": event["start_time"],
                    "end_time": event["end_time"],
                    "has_conflict": False,
                }
                for event in valid_events
            ]
        }
    return {
        "calendar_event": (
            resolved_events[0]
            if resolved_events
            else {
                "title": "Meeting",
                "date": None,
                "start_time": "",
                "end_time": "",
                "attendees": [],
                "confidence": 0.0,
                "extraction_status": "missing",
                "ambiguity": "What date should I schedule the meeting?",
            }
        )
    }