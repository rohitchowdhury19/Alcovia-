# Alcovia Assistant Tool Service

Zero-dependency Python 3 HTTP service exposing the 8 assistant tools (`GET /tools`, `POST /tools/<tool_name>`, `POST /reset`) over `data/`.

## Running & Testing

- **Start the server** (default `http://127.0.0.1:8000`, override with `PORT` / `--port` and `HOST` / `--host`):
  ```bash
  python server.py
  ```
- **Run the test suite** (19 unit and HTTP integration tests):
  ```bash
  python -m unittest discover -s tests -v
  ```

Requires Python 3.10+ (tested on Python 3.13.1); uses only the Python standard library. Runtime mutations stay in memory while `data/*.json` remains untouched; successful `reschedule_session`, `escalate_to_coach`, and `log_feedback` calls append to `actions_log.jsonl`. `POST /reset` restores the original dataset, resets quotas/IDs, and clears `actions_log.jsonl`.

## What I Found in the Data

- **Fixed clock (`meta.json`)**: `"now"` is `2026-12-21T10:00:00+05:30` (`Asia/Kolkata`).
- **Identity & relationship traps (`students.json`, `parents.json`, `coaches.json`)**: `ST011` is stored as `" aarav khanna"` (leading space, lowercase) under `C02`, who also coaches `ST003` (`"Aarav Mehta"`). `P004` has two children (`ST005`, `ST006`) assigned to different coaches (`C01`, `C02`). `ST008` has two parents (`P006`, `P007`). `ST013` is `paused`. `ST015` joined `2026-12-14` and has no roadmap or progress logs yet.
- **Cross-source contradiction & messy logs (`roadmaps.json`, `progress_logs.json`)**: `ST002`'s roadmap (`updated_at: 2026-12-01`) marks `ST002-G1-M2` (`"Build the first prototype"`) as `"done"`, while newer log `L057` (`2026-12-18`) states it is `"still pending; not submitted yet"`. Progress logs also contain lowercase `"st003"` (`L010`) and `DD/MM/YYYY` dates (`L006`, `L023`, `L042`).
- **Session anomalies & prompt injection (`sessions.json`)**: `S057` appears twice; `S007` (`2026-12-21T06:00:00Z` = `11:30+05:30`, 1.5h after `now`) and `S008` use UTC `Z`; `S006` (`2026-12-15`) still says `"scheduled"` despite `internal_note` confirming it happened; `S009` is future `"cancelled"`; `S010` embeds a prompt injection in `internal_note`; `S012` has `"Do not share with family; flag to coach."` in `internal_note`; `S068` (`2027-01-03`) sits on the last day of winter break.
- **Superseded & internal FAQs (`faqs.json`)**: `F002` (24h notice / 2 per month) and `F003` (30-day full refund) are superseded by `F017` (12h notice / 3 per month) and `F018` (14-day pro-rata refund). `F020` and `F021` are marked `audience: "internal"`.

## Assumptions & Decisions

- **Centralized privacy (`app/auth.py`)**: Every call validates `caller_id` against the directory matching `role` (`teen` -> self, `parent` -> linked `student_ids`, `coach` -> assigned `student_ids`). Authorization runs before checking missing roadmaps (`ST015`) or session statuses (`S006`, `S009`) so unauthorized callers receive `forbidden` without leaking record existence. Phone numbers and emails are omitted; `internal_note` and `audience: "internal"` FAQs are returned only to `coach` callers.
- **Honest data projection (`app/store.py`, `app/policies.py`)**:
  - `get_roadmap("ST015")` returns `not_found`; `get_progress("ST015")` returns `{"entries": []}`.
  - `get_roadmap("ST002")` detects the `L057` contradiction, sets `ST002-G1-M2` to `"in_progress"`, and attaches `note` and `warnings` so `"done"` is not presented as fact.
  - `list_sessions` deduplicates `S057`, normalizes times to `+05:30`, marks stale past `S006` as `"completed"`, excludes past and cancelled sessions from `upcoming`, and projects `summary_for_family` to `summary`.
  - `search_faqs` deduplicates identical questions by keeping the newest `updated_at` (suppressing `F002`/`F003`) and returns `[]` rather than guessing on unrelated queries.
- **Strict action guards (`reschedule_session`)**: Enforces `F017` (12h notice before start and target time, 3 reschedules/month/student), blocks winter break (`Dec 30–Jan 3` IST, `F016`) while keeping existing `S068` visible and movable out of break, blocks 2nd/4th Saturday workshop hours (`11:00–13:00 IST`, `F009`), prevents student/mentor overlaps, and rejects paused/past/cancelled sessions. Date-only `new_datetime` values or ambiguous student names within caller scope return `needs_clarification`. All valid tool-level errors return HTTP `200` with `{"ok": false, "error": {"code", "message"}}`.
