import logging
import re
from datetime import datetime
from typing import Iterator, Optional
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
    email_received_at_in_ist,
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


@traceable(name='scheduler',run_type='chain')
def scheduler_node(
    state: EmailAgentState, email_received_at: Optional[str] = None
) -> dict:
    email_body = clean_text_for_llm(state["body"])
    if not email_body:
        raise ValueError("The email has no readable body to extract a meeting from.")

    received_at_ist = email_received_at_in_ist(email_received_at)
    reference_date = calendar_reference_date(email_received_at)
    prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            "Extract only meeting details explicitly supported by the email. "
            "Return all meeting or event items in the events array. "
            "When there is one event, still return it as a one-item events array. "
            "Return date as YYYY-MM-DD, resolved relative to the supplied "
            "reference date. Put the source phrase in date_expression and "
            "source clock-time phrases in start_time and end_time. Resolve "
            "today and tomorrow from the reference date. For a weekday without "
            "a qualifier or with 'this', choose its nearest occurrence today "
            "or later; for 'next <weekday>', choose the next occurrence strictly "
            "after the reference date. Do not infer a clock time, AM/PM, "
            "duration, or timezone that is not supported by the email. Leave "
            "missing or unclear fields empty.",
        ),
        (
            "human",
            "Reference Date: {reference_date}\n"
            "Email received at (Asia/Kolkata): {email_received_at}\n"
            "Sender: {sender}\nSubject: {subject}\nBody:\n{body}",
        ),
    ])

    structured_llm = get_model("fast").with_structured_output(CalendarEventListDraft)
    chain = prompt | structured_llm

    result = chain.invoke({
        "sender": state["sender"],
        "subject": state["subject"],
        "body": email_body,
        "email_received_at": received_at_ist or "unavailable",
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
    resolved_events = [
        resolve_calendar_event_draft(
            event.model_dump(),
            source_text=source_text,
            received_at=email_received_at,
        )
        for event in extracted_events
    ]
    resolved_events = [event for event in resolved_events if event.get("date")]
    if len(resolved_events) >= 2:
        complete_events = [
            event
            for event in resolved_events
            if event.get("extraction_status") == "complete"
            and isinstance(event.get("start_time"), str)
            and event.get("start_time")
        ]
        unique_events = []
        seen_events = set()
        for event in complete_events:
            start_time = event["start_time"]
            if "T" in start_time:
                display_time = datetime.fromisoformat(start_time).strftime("%H:%M")
            else:
                display_time = str(start_time)
            key = (event.get("date"), display_time, event.get("title") or "Meeting")
            if key not in seen_events:
                seen_events.add(key)
                unique_events.append({
                    "date": event.get("date"),
                    "time": display_time,
                    "topic": event.get("title") or "Meeting",
                    "start_time": start_time,
                    "end_time": event.get("end_time") or "",
                    "has_conflict": False,
                })
        if len(unique_events) >= 2:
            return {"calendar_events": unique_events}
    return {
        "calendar_event": (
            resolve_calendar_event_draft(
                extracted_events[0].model_dump(),
                source_text=source_text,
                received_at=email_received_at,
            )
            if extracted_events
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