"""Tool definitions, JSON schemas for `GET /tools`, and execution handlers."""

from __future__ import annotations

from datetime import date
from typing import Any, Callable

from app.auth import authenticate_caller, get_accessible_student_ids, require_student_access
from app.errors import ToolError
from app.policies import (
    build_roadmap_view,
    filter_and_sort_sessions,
    search_faqs,
    validate_and_apply_reschedule,
)
from app.store import DataStore, clean_text

ERROR_GUIDE: dict[str, str] = {
    "forbidden": "Caller is unauthenticated or not permitted to access the requested student or resource. Do not reveal hidden existence or retry guessing other IDs.",
    "not_found": "The requested student, session, or roadmap does not exist (e.g. a newly onboarded student without a roadmap yet). Tell the user honestly without guessing.",
    "invalid_request": "Malformed arguments or a programme policy rule forbids the action (such as <12h notice, winter break 30 Dec-3 Jan, workshop clash, monthly limit of 3 reschedules, or a past/cancelled session). Explain why and do not retry with fabricated values.",
    "needs_clarification": "Input is ambiguous or underspecified (such as a student name matching multiple students or a date missing a time). Ask the user to clarify.",
}

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "list_students",
        "description": (
            "List the students this caller is authorized to act for (the student themselves for 'teen', "
            "linked children for 'parent', or assigned students for 'coach'). Call this first when the user "
            "refers to a student by name or you do not yet know the exact 'student_id' (e.g. 'ST001'). "
            "Optionally filter by partial, case-insensitive name. Returns an empty list if none match; "
            "never exposes students outside the caller's scope."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Optional partial or full student name filter (case-insensitive).",
                }
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_roadmap",
        "description": (
            "Fetch a student's personal roadmap of goals and milestones (titles, statuses, due dates). "
            "Requires an exact 'student_id' (call list_students first if you only have a name). "
            "Returns 'not_found' if the student does not yet have a roadmap, 'forbidden' if the caller "
            "cannot access that student, and surfaces warnings if newer progress logs contradict the roadmap snapshot."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Exact student ID, e.g. 'ST001'.",
                }
            },
            "required": ["student_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_sessions",
        "description": (
            "List a student's mentor sessions sorted earliest-first, with times normalized to Asia/Kolkata (+05:30). "
            "Use status='upcoming' for future scheduled sessions (excludes past and cancelled sessions), "
            "status='past' for sessions before now, or omit status to see all sessions including cancelled ones. "
            "Call this before reschedule_session to obtain the exact 'session_id'. "
            "Internal mentor notes are withheld from teens and parents and returned only to the assigned coach."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Exact student ID, e.g. 'ST001'.",
                },
                "status": {
                    "type": "string",
                    "enum": ["upcoming", "past"],
                    "description": "Optional filter: 'upcoming', 'past', or omit for all sessions.",
                },
            },
            "required": ["student_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_progress",
        "description": (
            "Retrieve dated progress log entries for a student, sorted chronologically (earliest first). "
            "Optional 'from' and 'to' bounds are inclusive YYYY-MM-DD dates. Returns an empty list if no logs "
            "exist in that range; returns 'forbidden' for unauthorized students or 'invalid_request' for malformed or inverted dates."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Exact student ID, e.g. 'ST012'.",
                },
                "from": {
                    "type": "string",
                    "description": "Optional inclusive start date in YYYY-MM-DD format.",
                },
                "to": {
                    "type": "string",
                    "description": "Optional inclusive end date in YYYY-MM-DD format.",
                },
            },
            "required": ["student_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_faqs",
        "description": (
            "Search Alcovia programme FAQs by natural-language question or keywords. Always prefer this tool "
            "before answering policy questions (sessions, rescheduling, refunds, workshops, winter break, payments, privacy). "
            "Returns the most up-to-date matching entries ranked by relevance, omitting superseded older policies and "
            "restricting internal staff-only FAQs to 'coach' callers. Returns an empty list when no FAQ answers the query."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Question or keywords to search for, e.g. 'how long is a mentor session'.",
                }
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reschedule_session",
        "description": (
            "Move an upcoming scheduled session to a new ISO-8601 datetime (with time and timezone offset, e.g. '2026-12-28T17:30:00+05:30'). "
            "Call list_sessions first to verify the exact 'session_id'. Refuses with 'invalid_request' if the session is cancelled, past, "
            "completed, starts in <12 hours, the student is paused, the student already rescheduled 3 times this month, the target falls in "
            "winter break (30 Dec-3 Jan) or a 2nd/4th Saturday workshop (11:00-13:00 IST), or overlaps another session for the student or mentor. "
            "Returns 'needs_clarification' if only a date without a time is given."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Exact session ID to move, e.g. 'S005'.",
                },
                "new_datetime": {
                    "type": "string",
                    "description": "Target start datetime in ISO-8601 format, e.g. '2026-12-28T17:30:00+05:30'.",
                },
            },
            "required": ["session_id", "new_datetime"],
            "additionalProperties": False,
        },
    },
    {
        "name": "escalate_to_coach",
        "description": (
            "Create a follow-up task for the student's assigned guidance coach when an issue needs human intervention "
            "(such as mentor change requests, programme pause requests, refund requests, scheduling constraints, or academic/personal concerns). "
            "Do not use for simple policy questions (use search_faqs) or session reschedules that can be completed directly. "
            "Requires 'student_id', a short 'reason' label (e.g. 'mentor_change'), and a clear 'summary' with key context."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Exact student ID, e.g. 'ST009'.",
                },
                "reason": {
                    "type": "string",
                    "description": "Concise escalation reason code or label, e.g. 'mentor_change'.",
                },
                "summary": {
                    "type": "string",
                    "description": "Actionable summary of the request and relevant preferences or context.",
                },
            },
            "required": ["student_id", "reason", "summary"],
            "additionalProperties": False,
        },
    },
    {
        "name": "log_feedback",
        "description": (
            "Record feedback, praise, or a complaint about a session, workshop, mentor, or the programme for a student. "
            "Use this to capture user feedback without creating an urgent coach task; if the caller explicitly needs a coach "
            "action (like changing mentors or pausing), use escalate_to_coach instead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Exact student ID, e.g. 'ST010'.",
                },
                "text": {
                    "type": "string",
                    "description": "Verbatim or clear summary of the feedback or complaint.",
                },
            },
            "required": ["student_id", "text"],
            "additionalProperties": False,
        },
    },
]

TOOL_SPECS_BY_NAME = {spec["name"]: spec for spec in TOOL_SPECS}


def _validate_args_object(tool_name: str, args: Any) -> dict[str, Any]:
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolError("invalid_request", "Field 'args' must be a JSON object.")
    spec = TOOL_SPECS_BY_NAME[tool_name]
    allowed_keys = set(spec["parameters"]["properties"].keys())
    unknown = set(args.keys()) - allowed_keys
    if unknown:
        raise ToolError(
            "invalid_request",
            f"Unknown argument(s) for '{tool_name}': {', '.join(sorted(unknown))}.",
        )
    return args


def _parse_optional_iso_date(value: Any, field_name: str) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ToolError(
            "invalid_request",
            f"Argument '{field_name}' must be a YYYY-MM-DD date string.",
        )
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ToolError(
            "invalid_request",
            f"Argument '{field_name}' must be a valid YYYY-MM-DD date (got {value!r}).",
        ) from exc


def handle_list_students(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    name_filter = args.get("name")
    if name_filter is not None and not isinstance(name_filter, str):
        raise ToolError("invalid_request", "Argument 'name' must be a string when provided.")

    needle = clean_text(name_filter).lower() if name_filter else ""
    results = []
    for sid in get_accessible_student_ids(store, caller_id, role):
        student = store.students[sid]
        if needle and needle not in student["name"].lower():
            continue
        results.append(
            {
                "student_id": student["student_id"],
                "name": student["name"],
                "grade": student["grade"],
                "coach_id": student["coach_id"],
                "status": student["status"],
            }
        )
    return {"students": results}


def handle_get_roadmap(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    student = require_student_access(store, caller_id, role, args.get("student_id"))
    sid = student["student_id"]
    roadmap = store.roadmaps.get(sid)
    if roadmap is None:
        raise ToolError(
            "not_found",
            f"No roadmap exists yet for student {sid} (joined {student['joined_on']}).",
        )
    logs = store.progress_logs.get(sid, [])
    return build_roadmap_view(roadmap, logs)


def handle_list_sessions(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    student = require_student_access(store, caller_id, role, args.get("student_id"))
    sid = student["student_id"]
    status_filter = args.get("status")
    if status_filter is not None and not isinstance(status_filter, str):
        raise ToolError(
            "invalid_request",
            "Argument 'status' must be 'upcoming', 'past', or omitted.",
        )

    with store.lock:
        student_sessions = [
            s for s in store.sessions.values() if s["student_id"] == sid
        ]
        projected = filter_and_sort_sessions(student_sessions, store.now, status_filter, role)
    return {"sessions": projected}


def handle_get_progress(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    student = require_student_access(store, caller_id, role, args.get("student_id"))
    sid = student["student_id"]
    from_date = _parse_optional_iso_date(args.get("from"), "from")
    to_date = _parse_optional_iso_date(args.get("to"), "to")

    if from_date and to_date and from_date > to_date:
        raise ToolError(
            "invalid_request",
            "Argument 'from' date must not be after 'to' date.",
        )

    entries = []
    for entry in store.progress_logs.get(sid, []):
        entry_date = date.fromisoformat(entry["date"])
        if from_date and entry_date < from_date:
            continue
        if to_date and entry_date > to_date:
            continue
        entries.append(
            {
                "log_id": entry["log_id"],
                "student_id": entry["student_id"],
                "date": entry["date"],
                "text": entry["text"],
            }
        )
    return {"entries": entries}


def handle_search_faqs(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ToolError("invalid_request", "Argument 'query' must be a non-empty string.")
    return {"results": search_faqs(store.faqs, role, query)}


def handle_reschedule_session(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    updated = validate_and_apply_reschedule(
        store,
        caller_id,
        role,
        args.get("session_id"),
        args.get("new_datetime"),
    )
    return {"session": updated}


def handle_escalate_to_coach(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    student = require_student_access(store, caller_id, role, args.get("student_id"))
    reason = args.get("reason")
    summary = args.get("summary")
    if not isinstance(reason, str) or not reason.strip():
        raise ToolError("invalid_request", "Argument 'reason' must be a non-empty string.")
    if not isinstance(summary, str) or not summary.strip():
        raise ToolError("invalid_request", "Argument 'summary' must be a non-empty string.")

    cleaned_reason = clean_text(reason)
    cleaned_summary = summary.strip()
    task_id = store.next_task_id()
    store.record_action(
        {
            "tool": "escalate_to_coach",
            "caller_id": caller_id,
            "role": role,
            "task_id": task_id,
            "student_id": student["student_id"],
            "coach_id": student["coach_id"],
            "reason": cleaned_reason,
            "summary": cleaned_summary,
        }
    )
    return {
        "task": {
            "task_id": task_id,
            "student_id": student["student_id"],
            "coach_id": student["coach_id"],
            "reason": cleaned_reason,
        }
    }


def handle_log_feedback(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    student = require_student_access(store, caller_id, role, args.get("student_id"))
    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ToolError("invalid_request", "Argument 'text' must be a non-empty string.")

    cleaned_text = text.strip()
    feedback_id = store.next_feedback_id()
    store.record_action(
        {
            "tool": "log_feedback",
            "caller_id": caller_id,
            "role": role,
            "feedback_id": feedback_id,
            "student_id": student["student_id"],
            "text": cleaned_text,
        }
    )
    return {
        "feedback": {
            "feedback_id": feedback_id,
            "student_id": student["student_id"],
        }
    }


TOOL_HANDLERS: dict[str, Callable[[DataStore, str, str, dict[str, Any]], dict[str, Any]]] = {
    "list_students": handle_list_students,
    "get_roadmap": handle_get_roadmap,
    "list_sessions": handle_list_sessions,
    "get_progress": handle_get_progress,
    "search_faqs": handle_search_faqs,
    "reschedule_session": handle_reschedule_session,
    "escalate_to_coach": handle_escalate_to_coach,
    "log_feedback": handle_log_feedback,
}


def dispatch_tool(store: DataStore, tool_name: str, payload: Any) -> dict[str, Any]:
    """Validate envelope, authenticate caller, execute tool, and return standard JSON dict."""
    if tool_name not in TOOL_HANDLERS:
        return ToolError("not_found", f"Unknown tool '{tool_name}'.").to_dict()

    if not isinstance(payload, dict):
        return ToolError("invalid_request", "Request body must be a JSON object.").to_dict()

    try:
        caller_id, role = authenticate_caller(
            store, payload.get("caller_id"), payload.get("role")
        )
        args = _validate_args_object(tool_name, payload.get("args"))
        data = TOOL_HANDLERS[tool_name](store, caller_id, role, args)
        return {"ok": True, "data": data}
    except ToolError as err:
        return err.to_dict()
