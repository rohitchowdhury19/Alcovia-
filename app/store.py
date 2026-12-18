"""Thread-safe in-memory data store backed by `data/` JSON files and `actions_log.jsonl`."""

from __future__ import annotations

import copy
import json
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))


def normalize_id(value: str) -> str:
    return value.strip().upper()


def clean_text(value: str) -> str:
    return " ".join(value.strip().split())


def parse_iso_datetime(raw: str, default_tz: timezone = IST) -> datetime:
    """Parse an ISO-8601 datetime string and normalize it to `IST` (+05:30)."""
    dt = datetime.fromisoformat(raw.strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(IST)


def parse_flexible_date(raw: str) -> date:
    """Parse dates stored as `YYYY-MM-DD` or `DD/MM/YYYY`."""
    cleaned = raw.strip()
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        pass
    for fmt in ("%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date format: {raw!r}")


class DataStore:
    """Holds mutable runtime dataset state and serializes action logs cleanly."""

    def __init__(self, data_dir: Path, log_path: Path) -> None:
        self.data_dir = Path(data_dir)
        self.log_path = Path(log_path)
        self._lock = threading.RLock()

        self.now: datetime = datetime.now(IST)
        self.students: dict[str, dict[str, Any]] = {}
        self.parents: dict[str, dict[str, Any]] = {}
        self.coaches: dict[str, dict[str, Any]] = {}
        self.roadmaps: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.progress_logs: dict[str, list[dict[str, Any]]] = {}
        self.faqs: list[dict[str, Any]] = []
        self.reschedule_counts: dict[tuple[str, str], int] = {}
        self._task_seq = 0
        self._feedback_seq = 0

        self.reset()

    def _read_json(self, filename: str) -> Any:
        return json.loads((self.data_dir / filename).read_text(encoding="utf-8"))

    def reset(self) -> None:
        """Restore original dataset from `data/*.json` and clear `actions_log.jsonl`."""
        with self._lock:
            meta = self._read_json("meta.json")
            self.now = parse_iso_datetime(meta["now"])

            self.students = {}
            for row in self._read_json("students.json"):
                sid = normalize_id(row["student_id"])
                cleaned = copy.deepcopy(row)
                cleaned["student_id"] = sid
                cleaned["name"] = clean_text(row["name"])
                cleaned["coach_id"] = normalize_id(row["coach_id"])
                cleaned["parent_ids"] = [normalize_id(p) for p in row.get("parent_ids", [])]
                self.students[sid] = cleaned

            self.parents = {}
            for row in self._read_json("parents.json"):
                pid = normalize_id(row["parent_id"])
                cleaned = copy.deepcopy(row)
                cleaned["parent_id"] = pid
                cleaned["name"] = clean_text(row["name"])
                cleaned["student_ids"] = [normalize_id(s) for s in row.get("student_ids", [])]
                self.parents[pid] = cleaned

            self.coaches = {}
            for row in self._read_json("coaches.json"):
                cid = normalize_id(row["coach_id"])
                cleaned = copy.deepcopy(row)
                cleaned["coach_id"] = cid
                cleaned["name"] = clean_text(row["name"])
                cleaned["student_ids"] = [normalize_id(s) for s in row.get("student_ids", [])]
                self.coaches[cid] = cleaned

            self.roadmaps = {}
            for row in self._read_json("roadmaps.json"):
                sid = normalize_id(row["student_id"])
                cleaned = copy.deepcopy(row)
                cleaned["student_id"] = sid
                self.roadmaps[sid] = cleaned

            # Deduplicate sessions by session_id and normalize timestamps and stale past statuses.
            self.sessions = {}
            for row in self._read_json("sessions.json"):
                sess_id = normalize_id(row["session_id"])
                if sess_id in self.sessions:
                    continue
                cleaned = copy.deepcopy(row)
                cleaned["session_id"] = sess_id
                cleaned["student_id"] = normalize_id(row["student_id"])
                cleaned["mentor_id"] = normalize_id(row["mentor_id"])
                start_dt = parse_iso_datetime(row["start"])
                cleaned["start"] = start_dt.isoformat()
                if cleaned.get("status") == "scheduled" and start_dt < self.now:
                    # Sheet had un-updated status for an already past session.
                    cleaned["status"] = "completed"
                self.sessions[sess_id] = cleaned

            # Normalize student IDs and mixed DD/MM/YYYY vs YYYY-MM-DD dates in progress logs.
            self.progress_logs = {}
            for row in self._read_json("progress_logs.json"):
                sid = normalize_id(row["student_id"])
                parsed_date = parse_flexible_date(row["date"])
                entry = {
                    "log_id": normalize_id(row["log_id"]),
                    "student_id": sid,
                    "date": parsed_date.isoformat(),
                    "text": row["text"],
                    "logged_by": normalize_id(row["logged_by"]) if row.get("logged_by") else None,
                }
                self.progress_logs.setdefault(sid, []).append(entry)
            for entries in self.progress_logs.values():
                entries.sort(key=lambda item: (item["date"], item["log_id"]))

            # Deduplicate FAQs with identical questions by keeping the most recently updated entry.
            latest_by_question: dict[str, dict[str, Any]] = {}
            for row in self._read_json("faqs.json"):
                q_key = clean_text(row["question"]).lower()
                existing = latest_by_question.get(q_key)
                if existing is None or row["updated_at"] > existing["updated_at"]:
                    latest_by_question[q_key] = copy.deepcopy(row)
            self.faqs = sorted(latest_by_question.values(), key=lambda f: f["faq_id"])

            self.reschedule_counts = {}
            self._task_seq = 0
            self._feedback_seq = 0
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.log_path.write_text("", encoding="utf-8")

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def next_task_id(self) -> str:
        with self._lock:
            self._task_seq += 1
            return f"T-{self._task_seq:04d}"

    def next_feedback_id(self) -> str:
        with self._lock:
            self._feedback_seq += 1
            return f"FB-{self._feedback_seq:04d}"

    def record_action(self, entry: dict[str, Any]) -> None:
        """Append one successful action record to `actions_log.jsonl`."""
        with self._lock:
            record = {"timestamp": self.now.isoformat(), **entry}
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
