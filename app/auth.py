"""Centralized caller authentication and authorization rules."""

from __future__ import annotations

from typing import Any

from app.errors import ToolError
from app.store import DataStore, clean_text, normalize_id

VALID_ROLES = frozenset({"teen", "parent", "coach"})


def authenticate_caller(store: DataStore, caller_id: Any, role: Any) -> tuple[str, str]:
    """Verify `caller_id` and `role` represent an active caller in that role."""
    if not isinstance(role, str) or role not in VALID_ROLES:
        raise ToolError(
            "invalid_request",
            "Field 'role' must be one of: 'teen', 'parent', 'coach'.",
        )
    if not isinstance(caller_id, str) or not caller_id.strip():
        raise ToolError(
            "invalid_request",
            "Field 'caller_id' must be a non-empty string.",
        )

    cid = normalize_id(caller_id)
    directory = {
        "teen": store.students,
        "parent": store.parents,
        "coach": store.coaches,
    }[role]

    if cid not in directory:
        raise ToolError(
            "forbidden",
            f"Caller '{caller_id}' is not authorized for role '{role}'.",
        )
    return cid, role


def get_accessible_student_ids(store: DataStore, caller_id: str, role: str) -> list[str]:
    """Return sorted student IDs the authenticated caller is allowed to access."""
    if role == "teen":
        return [caller_id] if caller_id in store.students else []
    if role == "parent":
        parent = store.parents.get(caller_id, {})
        return sorted(sid for sid in parent.get("student_ids", []) if sid in store.students)
    if role == "coach":
        coach = store.coaches.get(caller_id, {})
        return sorted(sid for sid in coach.get("student_ids", []) if sid in store.students)
    return []


def require_student_access(
    store: DataStore, caller_id: str, role: str, raw_student_id: Any
) -> dict[str, Any]:
    """Resolve `raw_student_id` and enforce that the caller is allowed to access them."""
    if not isinstance(raw_student_id, str) or not raw_student_id.strip():
        raise ToolError(
            "invalid_request",
            "Argument 'student_id' must be a non-empty string.",
        )

    sid = normalize_id(raw_student_id)
    allowed_ids = set(get_accessible_student_ids(store, caller_id, role))

    if sid in store.students:
        if sid not in allowed_ids:
            raise ToolError(
                "forbidden",
                f"Caller {caller_id} ({role}) is not allowed to access student {sid}.",
            )
        return store.students[sid]

    # If the model passed a student name instead of an ID, clarify only among accessible students.
    query_name = clean_text(raw_student_id).lower()
    name_matches = [
        store.students[allowed_sid]
        for allowed_sid in sorted(allowed_ids)
        if query_name and query_name in store.students[allowed_sid]["name"].lower()
    ]
    if name_matches:
        choices = ", ".join(f"{s['student_id']} ({s['name']})" for s in name_matches)
        raise ToolError(
            "needs_clarification",
            f"Expected a student_id rather than a name. Matching accessible students: {choices}. Please pass the exact student_id.",
        )

    raise ToolError("not_found", f"Student '{raw_student_id.strip()}' was not found.")
