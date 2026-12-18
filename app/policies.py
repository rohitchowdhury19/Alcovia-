"""Domain policies for sessions, roadmaps, progress logs, and FAQ search."""

from __future__ import annotations

import copy
import re
from datetime import date, datetime, timedelta
from typing import Any

from app.auth import require_student_access
from app.errors import ToolError
from app.store import IST, DataStore, parse_iso_datetime

RESCHEDULE_MIN_NOTICE = timedelta(hours=12)
MAX_RESCHEDULES_PER_MONTH = 3

STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "at",
        "be",
        "can",
        "do",
        "does",
        "for",
        "from",
        "get",
        "have",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "our",
        "the",
        "there",
        "they",
        "to",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "you",
        "your",
    }
)

SPELLING_NORMALIZATION = {
    "programme": "program",
    "programmes": "program",
    "programs": "program",
    "instalment": "installment",
    "instalments": "installment",
    "installments": "installment",
    "cancelled": "cancel",
    "canceled": "cancel",
    "practised": "practise",
    "practiced": "practise",
    "summarised": "summarize",
    "summarized": "summarize",
    "enrol": "enroll",
    "enrolment": "enrollment",
}

RAW_SYNONYMS: dict[str, tuple[str, ...]] = {
    "move": ("reschedule", "shift", "postpone"),
    "postpone": ("reschedule",),
    "shift": ("reschedule",),
    "reschedule": ("move", "change", "postpone"),
    "college": ("university",),
    "university": ("college",),
    "holiday": ("break", "winter"),
    "vacation": ("break", "winter"),
    "christmas": ("winter", "break", "december"),
    "dec": ("december",),
    "jan": ("january",),
    "absent": ("miss",),
    "skip": ("miss",),
    "brother": ("sibling",),
    "sister": ("sibling",),
    "duration": ("long", "minute"),
    "freeze": ("pause",),
    "hold": ("pause",),
    "switch": ("change",),
    "money": ("refund", "payment"),
    "fee": ("payment", "refund", "discount"),
    "fees": ("payment", "refund", "discount"),
    "cost": ("payment", "fee", "discount"),
    "private": ("privacy", "protect"),
    "confidential": ("privacy", "protect"),
    "response": ("reply", "sla", "hour"),
    "pay": ("payment", "upi", "card"),
    "app": ("download", "whatsapp"),
}

NEGATION_CUES = (
    "pending",
    "not submitted",
    "not done",
    "incomplete",
    "unfinished",
    "not completed",
    "overdue",
    "still working",
)


def _stem_token(token: str) -> str:
    token = SPELLING_NORMALIZATION.get(token, token)
    for suffix in ("ing", "ies", "ied", "ed", "es", "s"):
        if len(token) > len(suffix) + 2 and token.endswith(suffix):
            if suffix in ("ies", "ied"):
                token = token[:-3] + "y"
            else:
                token = token[: -len(suffix)]
            break
    if len(token) > 3 and token.endswith("e") and not token.endswith(("ee", "ie", "ye")):
        token = token[:-1]
    return token


SYNONYMS: dict[str, tuple[str, ...]] = {
    _stem_token(k): tuple(_stem_token(v) for v in vs)
    for k, vs in RAW_SYNONYMS.items()
}


def _tokenize(text: str) -> list[str]:
    raw_tokens = re.findall(r"[a-z0-9]+", text.lower())
    return [_stem_token(t) for t in raw_tokens if t not in STOPWORDS]


def is_winter_break(day: date) -> bool:
    """FAQ F016: There are no sessions from 30 December to 3 January."""
    return (day.month == 12 and day.day >= 30) or (day.month == 1 and day.day <= 3)


def overlaps_workshop(start_dt: datetime, duration_min: int) -> bool:
    """FAQ F009: Workshops run on the 2nd and 4th Saturday of each month, 11 AM - 1 PM IST."""
    end_dt = start_dt + timedelta(minutes=duration_min)
    checked_dates = {start_dt.date(), end_dt.date()}
    for d in checked_dates:
        if d.weekday() == 5 and (8 <= d.day <= 14 or 22 <= d.day <= 28):
            ws_start = datetime(d.year, d.month, d.day, 11, 0, tzinfo=IST)
            ws_end = datetime(d.year, d.month, d.day, 13, 0, tzinfo=IST)
            if start_dt < ws_end and end_dt > ws_start:
                return True
    return False


def build_roadmap_view(
    roadmap: dict[str, Any], progress_logs: list[dict[str, Any]]
) -> dict[str, Any]:
    """Return a copy of the roadmap with cross-source contradictions against newer logs surfaced."""
    view = copy.deepcopy(roadmap)
    updated_at = view["updated_at"]
    newer_logs = [entry for entry in progress_logs if entry["date"] > updated_at]
    if not newer_logs:
        return view

    warnings: list[str] = []
    for goal in view.get("goals", []):
        for milestone in goal.get("milestones", []):
            if milestone.get("status") != "done":
                continue
            title_lower = milestone["title"].lower()
            mid_lower = milestone["milestone_id"].lower()
            for entry in newer_logs:
                text_lower = entry["text"].lower()
                mentions_milestone = title_lower in text_lower or mid_lower in text_lower
                has_pending_cue = any(cue in text_lower for cue in NEGATION_CUES)
                if mentions_milestone and has_pending_cue:
                    milestone["status"] = "in_progress"
                    note = (
                        f"Roadmap snapshot ({updated_at}) marked this milestone 'done', "
                        f"but progress log {entry['log_id']} ({entry['date']}) states: "
                        f"{entry['text']}"
                    )
                    milestone["note"] = note
                    warnings.append(
                        f"Milestone {milestone['milestone_id']} ('{milestone['title']}'): {note}"
                    )
                    break

    if warnings:
        view["warnings"] = warnings
    return view


def project_session(session: dict[str, Any], role: str) -> dict[str, Any]:
    """Project internal session record to the caller-safe API shape."""
    summary = session.get("summary_for_family") or None
    projected: dict[str, Any] = {
        "session_id": session["session_id"],
        "student_id": session["student_id"],
        "type": session["type"],
        "mentor_name": session["mentor_name"],
        "start": session["start"],
        "duration_min": session["duration_min"],
        "status": session["status"],
        "summary": summary,
    }
    if role == "coach":
        projected["internal_note"] = session.get("internal_note") or None
    return projected


def filter_and_sort_sessions(
    sessions: list[dict[str, Any]],
    now: datetime,
    status_filter: str | None,
    role: str,
) -> list[dict[str, Any]]:
    """Filter student sessions by `upcoming` / `past` / omitted and sort earliest first."""
    if status_filter is not None and status_filter not in ("upcoming", "past"):
        raise ToolError(
            "invalid_request",
            "Argument 'status' must be 'upcoming', 'past', or omitted.",
        )

    matched: list[tuple[datetime, dict[str, Any]]] = []
    for session in sessions:
        start_dt = parse_iso_datetime(session["start"])
        status = session["status"]
        if status_filter == "upcoming":
            if status != "scheduled" or start_dt < now:
                continue
        elif status_filter == "past":
            if start_dt >= now:
                continue
        matched.append((start_dt, session))

    matched.sort(key=lambda item: (item[0], item[1]["session_id"]))
    return [project_session(sess, role) for _, sess in matched]


def search_faqs(faqs: list[dict[str, Any]], role: str, query: str) -> list[dict[str, Any]]:
    """Search FAQs respecting audience visibility (`internal` restricted to coaches)."""
    query_clean = " ".join(query.strip().lower().split())
    query_tokens = _tokenize(query_clean)
    if not query_tokens:
        raw_words = re.findall(r"[a-z0-9]+", query_clean)
        query_tokens = [_stem_token(w) for w in raw_words]
    if not query_tokens:
        return []

    unique_query_tokens = list(dict.fromkeys(query_tokens))
    scored: list[tuple[float, str, str, dict[str, Any]]] = []

    for faq in faqs:
        if faq.get("audience", "all") != "all" and role != "coach":
            continue

        q_text = faq["question"].lower()
        a_text = faq["answer"].lower()
        c_text = faq.get("category", "").lower()

        q_tokens = set(_tokenize(q_text))
        a_tokens = set(_tokenize(a_text))
        c_tokens = set(_tokenize(c_text))

        score = 0.0
        direct_hits = 0
        any_hits = 0

        for tok in unique_query_tokens:
            matched_direct = False
            if tok in q_tokens:
                score += 3.0
                matched_direct = True
            if tok in a_tokens:
                score += 1.5
                matched_direct = True
            if tok in c_tokens:
                score += 1.0
                matched_direct = True

            if matched_direct:
                direct_hits += 1
                any_hits += 1
                continue

            # Synonym fallback gets lower weight than direct token matches.
            syn_targets = {_stem_token(s) for s in SYNONYMS.get(tok, ())}
            syn_score = 0.0
            if syn_targets & q_tokens:
                syn_score += 1.4
            if syn_targets & a_tokens:
                syn_score += 0.8
            if syn_targets & c_tokens:
                syn_score += 0.5
            if syn_score > 0:
                score += syn_score
                any_hits += 1

        if any_hits == 0:
            continue

        # Bonus for high query coverage and contiguous phrase match in the question.
        coverage = any_hits / len(unique_query_tokens)
        score += coverage * 2.5
        if len(query_clean) >= 4 and query_clean in q_text:
            score += 4.0

        # Suppress weak accidental hits (e.g. a single noisy word in a long unrelated query).
        if direct_hits == 0 and score < 2.2:
            continue
        if len(unique_query_tokens) >= 3 and any_hits == 1 and score < 4.5:
            continue
        if score < 1.5:
            continue

        scored.append((score, faq["updated_at"], faq["faq_id"], faq))

    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [
        {
            "faq_id": item[3]["faq_id"],
            "question": item[3]["question"],
            "answer": item[3]["answer"],
            "updated_at": item[3]["updated_at"],
        }
        for item in scored[:5]
    ]


def parse_reschedule_datetime(raw_value: Any) -> datetime:
    """Parse target session datetime, requiring an explicit time component."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ToolError(
            "invalid_request",
            "Argument 'new_datetime' must be a non-empty ISO-8601 datetime string.",
        )

    cleaned = raw_value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        raise ToolError(
            "needs_clarification",
            "Date provided without a time. Please specify both date and time, e.g. '2026-12-28T17:30:00+05:30'.",
        )
    if "T" not in cleaned and " " not in cleaned:
        raise ToolError(
            "invalid_request",
            "Argument 'new_datetime' must be an ISO-8601 datetime with date and time, e.g. '2026-12-28T17:30:00+05:30'.",
        )

    try:
        return parse_iso_datetime(cleaned)
    except ValueError as exc:
        raise ToolError(
            "invalid_request",
            f"Invalid 'new_datetime' format ({raw_value!r}). Expected ISO-8601 datetime like '2026-12-28T17:30:00+05:30'.",
        ) from exc


def validate_and_apply_reschedule(
    store: DataStore,
    caller_id: str,
    role: str,
    raw_session_id: Any,
    raw_new_datetime: Any,
) -> dict[str, Any]:
    """Enforce all reschedule policies and mutate session state + actions log."""
    if not isinstance(raw_session_id, str) or not raw_session_id.strip():
        raise ToolError("invalid_request", "Argument 'session_id' must be a non-empty string.")

    new_dt = parse_reschedule_datetime(raw_new_datetime)
    sess_id = raw_session_id.strip().upper()

    with store.lock:
        session = store.sessions.get(sess_id)
        if session is None:
            raise ToolError("not_found", f"Session '{raw_session_id.strip()}' was not found.")

        student = require_student_access(store, caller_id, role, session["student_id"])

        if student.get("status") == "paused":
            raise ToolError(
                "invalid_request",
                f"Cannot reschedule session {sess_id} while student {student['student_id']} is paused.",
            )

        if session["status"] == "cancelled":
            raise ToolError(
                "invalid_request",
                f"Session {sess_id} is cancelled and cannot be rescheduled.",
            )

        current_dt = parse_iso_datetime(session["start"])
        if session["status"] != "scheduled" or current_dt < store.now:
            raise ToolError(
                "invalid_request",
                f"Session {sess_id} has already passed or completed and cannot be rescheduled.",
            )

        if current_dt - store.now < RESCHEDULE_MIN_NOTICE:
            raise ToolError(
                "invalid_request",
                f"Session {sess_id} starts in less than 12 hours ({session['start']}); at least 12 hours' notice is required to reschedule.",
            )

        if new_dt == current_dt:
            raise ToolError(
                "invalid_request",
                "Argument 'new_datetime' is identical to the current session time.",
            )

        if new_dt <= store.now:
            raise ToolError(
                "invalid_request",
                "Argument 'new_datetime' must be in the future.",
            )

        if new_dt - store.now < RESCHEDULE_MIN_NOTICE:
            raise ToolError(
                "invalid_request",
                "New session time must be at least 12 hours from now.",
            )

        if is_winter_break(new_dt.date()):
            raise ToolError(
                "invalid_request",
                "Sessions cannot be scheduled during the winter break (30 December to 3 January).",
            )

        duration_min = int(session["duration_min"])
        if overlaps_workshop(new_dt, duration_min):
            raise ToolError(
                "invalid_request",
                "Requested time overlaps with a scheduled bi-weekly Saturday workshop (11:00 AM to 1:00 PM IST on the 2nd and 4th Saturday).",
            )

        month_key = (student["student_id"], store.now.strftime("%Y-%m"))
        if store.reschedule_counts.get(month_key, 0) >= MAX_RESCHEDULES_PER_MONTH:
            raise ToolError(
                "invalid_request",
                f"Student {student['student_id']} has reached the limit of {MAX_RESCHEDULES_PER_MONTH} reschedules this month.",
            )

        new_end = new_dt + timedelta(minutes=duration_min)
        for other in store.sessions.values():
            if other["session_id"] == sess_id or other["status"] != "scheduled":
                continue
            other_start = parse_iso_datetime(other["start"])
            other_end = other_start + timedelta(minutes=int(other["duration_min"]))
            if new_dt < other_end and new_end > other_start:
                if other["student_id"] == session["student_id"]:
                    raise ToolError(
                        "invalid_request",
                        f"Requested time conflicts with student's existing session {other['session_id']} ({other['start']}).",
                    )
                if other["mentor_id"] == session["mentor_id"]:
                    raise ToolError(
                        "invalid_request",
                        f"Requested time conflicts with mentor {session['mentor_name']}'s existing session {other['session_id']} ({other['start']}).",
                    )

        old_start = session["start"]
        session["start"] = new_dt.isoformat()
        store.reschedule_counts[month_key] = store.reschedule_counts.get(month_key, 0) + 1
        store.record_action(
            {
                "tool": "reschedule_session",
                "caller_id": caller_id,
                "role": role,
                "student_id": session["student_id"],
                "session_id": sess_id,
                "old_start": old_start,
                "new_start": session["start"],
            }
        )
        return project_session(session, role)
