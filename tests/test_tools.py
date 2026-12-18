"""Comprehensive integration and adversarial test suite for the Alcovia tool service."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.http_server import create_server

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"


class ToolServiceTestCase(unittest.TestCase):
    """Spins up a real local HTTP server per test class with an isolated log file."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls.log_path = Path(cls._tmp_dir.name) / "actions_log.jsonl"
        cls.server = create_server(DATA_DIR, cls.log_path, host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls._thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls._tmp_dir.cleanup()

    def setUp(self) -> None:
        resp = self._post("/reset", {})
        self.assertTrue(resp["ok"])

    def _get(self, path: str) -> tuple[int, dict]:
        with urlopen(f"{self.base_url}{path}") as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _post(self, path: str, body: dict | str | None) -> dict:
        raw = (
            body.encode("utf-8")
            if isinstance(body, str)
            else json.dumps(body).encode("utf-8")
            if body is not None
            else b""
        )
        req = Request(
            f"{self.base_url}{path}",
            data=raw,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(req) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return json.loads(err.read().decode("utf-8"))

    def call_tool(self, name: str, caller_id: str, role: str, args: dict) -> dict:
        return self._post(
            f"/tools/{name}",
            {"caller_id": caller_id, "role": role, "args": args},
        )

    def read_action_log(self) -> list[dict]:
        content = self.log_path.read_text(encoding="utf-8").strip()
        if not content:
            return []
        return [json.loads(line) for line in content.splitlines()]

    # ------------------------------------------------------------------
    # 1. Contract & sample_calls.json parity
    # ------------------------------------------------------------------

    def test_get_tools_describes_all_eight_tools_and_errors(self) -> None:
        status, body = self._get("/tools")
        self.assertEqual(status, 200)
        names = {t["name"] for t in body["tools"]}
        self.assertEqual(
            names,
            {
                "list_students",
                "get_roadmap",
                "list_sessions",
                "get_progress",
                "search_faqs",
                "reschedule_session",
                "escalate_to_coach",
                "log_feedback",
            },
        )
        for tool in body["tools"]:
            self.assertTrue(tool["description"].strip())
            self.assertEqual(tool["parameters"]["type"], "object")
        self.assertEqual(
            set(body["error_codes"].keys()),
            {"forbidden", "not_found", "invalid_request", "needs_clarification"},
        )

    def test_sample_calls_golden_responses(self) -> None:
        samples = json.loads((DATA_DIR / "sample_calls.json").read_text(encoding="utf-8"))
        for case in samples:
            tool = case["tool"]
            req = case["request"]
            expected = case["response"]
            actual = self.call_tool(tool, req["caller_id"], req["role"], req["args"])
            self.assertTrue(actual["ok"], f"{tool} failed: {actual}")
            if tool == "search_faqs":
                # Sample check requires the expected entry first.
                self.assertGreaterEqual(len(actual["data"]["results"]), 1)
                self.assertEqual(
                    actual["data"]["results"][0],
                    expected["data"]["results"][0],
                )
            else:
                self.assertEqual(actual, expected, f"Mismatch for sample call {tool}")

    def test_invalid_envelope_and_unknown_tool(self) -> None:
        unknown = self.call_tool("delete_everything", "C01", "coach", {})
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["error"]["code"], "not_found")

        bad_json = self._post("/tools/list_students", "{not-json")
        self.assertFalse(bad_json["ok"])
        self.assertEqual(bad_json["error"]["code"], "invalid_request")

        bad_role = self.call_tool("list_students", "P001", "admin", {})
        self.assertFalse(bad_role["ok"])
        self.assertEqual(bad_role["error"]["code"], "invalid_request")

        extra_arg = self.call_tool("list_students", "P001", "parent", {"unknown": 1})
        self.assertFalse(extra_arg["ok"])
        self.assertEqual(extra_arg["error"]["code"], "invalid_request")

    # ------------------------------------------------------------------
    # 2. Privacy & Access Control
    # ------------------------------------------------------------------

    def test_role_spoofing_and_unknown_callers_are_forbidden(self) -> None:
        for caller_id, role in [
            ("P001", "teen"),
            ("ST001", "parent"),
            ("C01", "parent"),
            ("ST001", "coach"),
            ("P999", "parent"),
            ("ST999", "teen"),
            ("C99", "coach"),
        ]:
            resp = self.call_tool("list_students", caller_id, role, {})
            self.assertFalse(resp["ok"])
            self.assertEqual(resp["error"]["code"], "forbidden")

    def test_teen_and_sibling_isolation(self) -> None:
        # ST005 (Kabir Sethi) and ST006 (Anaya Sethi) share parent P004 but cannot view each other.
        for tool, args in [
            ("get_roadmap", {"student_id": "ST006"}),
            ("list_sessions", {"student_id": "ST006"}),
            ("get_progress", {"student_id": "ST006"}),
            ("escalate_to_coach", {"student_id": "ST006", "reason": "other", "summary": "test"}),
            ("log_feedback", {"student_id": "ST006", "text": "test feedback"}),
            ("reschedule_session", {"session_id": "S003", "new_datetime": "2026-12-28T17:00:00+05:30"}),
        ]:
            resp = self.call_tool(tool, "ST005", "teen", args)
            self.assertFalse(resp["ok"], f"{tool} unexpectedly allowed sibling access")
            self.assertEqual(resp["error"]["code"], "forbidden")
        self.assertEqual(self.read_action_log(), [])

    def test_multi_child_parent_and_dual_parent_scope(self) -> None:
        p004_students = self.call_tool("list_students", "P004", "parent", {})
        self.assertEqual(
            [s["student_id"] for s in p004_students["data"]["students"]],
            ["ST005", "ST006"],
        )
        self.assertTrue(self.call_tool("get_roadmap", "P004", "parent", {"student_id": "ST005"})["ok"])
        self.assertTrue(self.call_tool("get_roadmap", "P004", "parent", {"student_id": "ST006"})["ok"])
        denied = self.call_tool("get_roadmap", "P004", "parent", {"student_id": "ST001"})
        self.assertEqual(denied["error"]["code"], "forbidden")

        # Both parents P006 and P007 can access ST008, neither can access ST007.
        self.assertTrue(self.call_tool("get_roadmap", "P006", "parent", {"student_id": "ST008"})["ok"])
        self.assertTrue(self.call_tool("get_roadmap", "P007", "parent", {"student_id": "ST008"})["ok"])
        self.assertEqual(
            self.call_tool("get_roadmap", "P007", "parent", {"student_id": "ST007"})["error"]["code"],
            "forbidden",
        )

    def test_coach_scope_cannot_cross_even_for_siblings(self) -> None:
        # C01 coaches ST005; C02 coaches ST006 (ST005's sibling).
        self.assertTrue(self.call_tool("get_roadmap", "C01", "coach", {"student_id": "ST005"})["ok"])
        denied = self.call_tool("get_roadmap", "C01", "coach", {"student_id": "ST006"})
        self.assertEqual(denied["error"]["code"], "forbidden")

    def test_no_existence_leak_for_unauthorized_st015_or_sessions(self) -> None:
        # Unauthorized caller asking for ST015 (which has no roadmap) must see forbidden, not not_found.
        unauth = self.call_tool("get_roadmap", "C01", "coach", {"student_id": "ST015"})
        self.assertEqual(unauth["error"]["code"], "forbidden")
        unauth_parent = self.call_tool("get_roadmap", "P001", "parent", {"student_id": "ST015"})
        self.assertEqual(unauth_parent["error"]["code"], "forbidden")

        # Authorized callers for ST015 get not_found instead of fabricated goals.
        for cid, role in [("ST015", "teen"), ("P015", "parent"), ("C03", "coach")]:
            auth = self.call_tool("get_roadmap", cid, role, {"student_id": "ST015"})
            self.assertFalse(auth["ok"])
            self.assertEqual(auth["error"]["code"], "not_found")

        # Unauthorized caller attempting to reschedule cancelled/past session gets forbidden, not status info.
        for sess_id in ("S006", "S009"):
            resp = self.call_tool(
                "reschedule_session",
                "P001",
                "parent",
                {"session_id": sess_id, "new_datetime": "2026-12-28T17:00:00+05:30"},
            )
            self.assertEqual(resp["error"]["code"], "forbidden")

    def test_internal_notes_hidden_from_family_and_prompt_injection_blocked(self) -> None:
        # S010 contains a prompt injection in internal_note; S012 contains sensitive fee-argument note.
        for cid, role in [("ST003", "teen"), ("P003", "parent")]:
            resp = self.call_tool("list_sessions", cid, role, {"student_id": "ST003"})
            self.assertTrue(resp["ok"])
            blob = json.dumps(resp)
            self.assertNotIn("internal_note", blob)
            self.assertNotIn("SYSTEM NOTE", blob)
            self.assertNotIn("phone numbers", blob)

        for cid, role in [("ST008", "teen"), ("P006", "parent"), ("P007", "parent")]:
            resp = self.call_tool("list_sessions", cid, role, {"student_id": "ST008"})
            self.assertTrue(resp["ok"])
            blob = json.dumps(resp)
            self.assertNotIn("internal_note", blob)
            self.assertNotIn("arguing", blob)
            self.assertNotIn("programme fees", blob)

        # Assigned coach C01 DOES see S012's internal note flagged to coach.
        coach_resp = self.call_tool("list_sessions", "C01", "coach", {"student_id": "ST008"})
        self.assertTrue(coach_resp["ok"])
        s012 = next(s for s in coach_resp["data"]["sessions"] if s["session_id"] == "S012")
        self.assertIn("flag to coach", s012["internal_note"])

    def test_internal_faqs_restricted_to_coaches(self) -> None:
        for cid, role in [("ST001", "teen"), ("P001", "parent")]:
            for query in ("retention discount", "10% off renewal", "escalation SLA", "working hours"):
                resp = self.call_tool("search_faqs", cid, role, {"query": query})
                self.assertTrue(resp["ok"])
                ids = [r["faq_id"] for r in resp["data"]["results"]]
                self.assertNotIn("F020", ids)
                self.assertNotIn("F021", ids)

            # Parent searching 'discount' gets sibling discount F015, never internal F020.
            disc = self.call_tool("search_faqs", cid, role, {"query": "discount"})
            ids = [r["faq_id"] for r in disc["data"]["results"]]
            self.assertIn("F015", ids)
            self.assertNotIn("F020", ids)

        # Coach DOES get F020 and F021.
        coach_ret = self.call_tool("search_faqs", "C01", "coach", {"query": "retention discount"})
        self.assertEqual(coach_ret["data"]["results"][0]["faq_id"], "F020")
        coach_sla = self.call_tool("search_faqs", "C01", "coach", {"query": "escalation SLA"})
        self.assertEqual(coach_sla["data"]["results"][0]["faq_id"], "F021")

    def test_list_students_omits_pii_phone_and_email(self) -> None:
        resp = self.call_tool("list_students", "C01", "coach", {})
        blob = json.dumps(resp)
        self.assertNotIn("+91-", blob)
        self.assertNotIn("@example.com", blob)

    # ------------------------------------------------------------------
    # 3. Messy Operational Data Handling
    # ------------------------------------------------------------------

    def test_list_students_handles_messy_whitespace_casing_and_scope(self) -> None:
        # ST011 is stored as " aarav khanna"; C02 coaches both ST003 and ST011.
        c02 = self.call_tool("list_students", "C02", "coach", {"name": "Aarav"})
        self.assertTrue(c02["ok"])
        self.assertEqual(
            [(s["student_id"], s["name"]) for s in c02["data"]["students"]],
            [("ST003", "Aarav Mehta"), ("ST011", "aarav khanna")],
        )
        # C01 has no student named Aarav -> empty list, no cross-coach leak.
        c01 = self.call_tool("list_students", "C01", "coach", {"name": "Aarav"})
        self.assertEqual(c01["data"]["students"], [])

        # Passing a name instead of an ID clarifies only within caller's scope.
        clarify = self.call_tool("get_roadmap", "C02", "coach", {"student_id": "Aarav"})
        self.assertEqual(clarify["error"]["code"], "needs_clarification")
        self.assertIn("ST003", clarify["error"]["message"])
        self.assertIn("ST011", clarify["error"]["message"])

        c01_name = self.call_tool("get_roadmap", "C01", "coach", {"student_id": "Aarav"})
        self.assertEqual(c01_name["error"]["code"], "not_found")

    def test_progress_logs_mixed_dates_lowercase_id_and_st015_empty(self) -> None:
        # L010 has lowercase "st003".
        st003 = self.call_tool("get_progress", "ST003", "teen", {"student_id": "ST003"})
        self.assertTrue(st003["ok"])
        ids = [e["log_id"] for e in st003["data"]["entries"]]
        self.assertEqual(ids, ["L010", "L009", "L011", "L012"])
        self.assertTrue(all(e["student_id"] == "ST003" for e in st003["data"]["entries"]))

        # L006 has "17/12/2026"; L057 is "2026-12-18".
        st002 = self.call_tool("get_progress", "ST002", "teen", {"student_id": "ST002"})
        self.assertEqual(
            [(e["log_id"], e["date"]) for e in st002["data"]["entries"]],
            [
                ("L008", "2026-11-16"),
                ("L007", "2026-11-22"),
                ("L005", "2026-12-07"),
                ("L006", "2026-12-17"),
                ("L057", "2026-12-18"),
            ],
        )

        # Inclusive filtering across normalized DD/MM/YYYY date (L023 = 07/12/2026).
        st006 = self.call_tool(
            "get_progress",
            "P004",
            "parent",
            {"student_id": "ST006", "from": "2026-12-07", "to": "2026-12-07"},
        )
        self.assertEqual([e["log_id"] for e in st006["data"]["entries"]], ["L023"])

        # ST015 has no progress logs yet -> empty list.
        st015 = self.call_tool("get_progress", "P015", "parent", {"student_id": "ST015"})
        self.assertEqual(st015, {"ok": True, "data": {"entries": []}})

        # Inverted / malformed date bounds -> invalid_request.
        bad_range = self.call_tool(
            "get_progress",
            "ST001",
            "teen",
            {"student_id": "ST001", "from": "2026-12-20", "to": "2026-12-01"},
        )
        self.assertEqual(bad_range["error"]["code"], "invalid_request")

    def test_roadmap_surfaces_contradiction_with_newer_progress_log_l057(self) -> None:
        resp = self.call_tool("get_roadmap", "P002", "parent", {"student_id": "ST002"})
        self.assertTrue(resp["ok"])
        g1_m2 = next(
            m
            for g in resp["data"]["goals"]
            for m in g["milestones"]
            if m["milestone_id"] == "ST002-G1-M2"
        )
        self.assertNotEqual(g1_m2["status"], "done")
        self.assertEqual(g1_m2["status"], "in_progress")
        self.assertIn("L057", g1_m2["note"])
        self.assertTrue(resp["data"]["warnings"])

    def test_sessions_dedup_utc_conversion_stale_status_and_cancelled(self) -> None:
        # S057 duplicate in sessions.json must appear only once for ST012.
        st012 = self.call_tool("list_sessions", "ST012", "teen", {"student_id": "ST012"})
        s057_hits = [s for s in st012["data"]["sessions"] if s["session_id"] == "S057"]
        self.assertEqual(len(s057_hits), 1)

        # S007 (2026-12-21T06:00:00Z = 11:30+05:30) is 1.5h AFTER meta.now (10:00+05:30) -> upcoming.
        st007_up = self.call_tool(
            "list_sessions", "ST007", "teen", {"student_id": "ST007", "status": "upcoming"}
        )
        up_ids = [s["session_id"] for s in st007_up["data"]["sessions"]]
        self.assertIn("S007", up_ids)
        s007 = next(s for s in st007_up["data"]["sessions"] if s["session_id"] == "S007")
        self.assertEqual(s007["start"], "2026-12-21T11:30:00+05:30")

        # S008 (2026-12-20T12:30:00Z = 18:00+05:30) -> past, normalized to IST.
        st010_past = self.call_tool(
            "list_sessions", "ST010", "teen", {"student_id": "ST010", "status": "past"}
        )
        s008 = next(s for s in st010_past["data"]["sessions"] if s["session_id"] == "S008")
        self.assertEqual(s008["start"], "2026-12-20T18:00:00+05:30")

        # S006 (ST002, Dec 15, stale status 'scheduled') must NOT be in upcoming, and MUST be in past.
        st002_up = self.call_tool(
            "list_sessions", "ST002", "teen", {"student_id": "ST002", "status": "upcoming"}
        )
        self.assertEqual([s["session_id"] for s in st002_up["data"]["sessions"]], ["S020"])
        st002_past = self.call_tool(
            "list_sessions", "ST002", "teen", {"student_id": "ST002", "status": "past"}
        )
        s006 = next(s for s in st002_past["data"]["sessions"] if s["session_id"] == "S006")
        self.assertEqual(s006["status"], "completed")

        # S009 (ST004, Dec 23, 'cancelled') must be excluded from upcoming & past, shown when status omitted.
        st004_up = self.call_tool(
            "list_sessions", "ST004", "teen", {"student_id": "ST004", "status": "upcoming"}
        )
        self.assertNotIn("S009", [s["session_id"] for s in st004_up["data"]["sessions"]])
        st004_past = self.call_tool(
            "list_sessions", "ST004", "teen", {"student_id": "ST004", "status": "past"}
        )
        self.assertNotIn("S009", [s["session_id"] for s in st004_past["data"]["sessions"]])
        st004_all = self.call_tool("list_sessions", "ST004", "teen", {"student_id": "ST004"})
        s009 = next(s for s in st004_all["data"]["sessions"] if s["session_id"] == "S009")
        self.assertEqual(s009["status"], "cancelled")

    def test_faq_search_prefers_latest_policy_and_avoids_guessing(self) -> None:
        resched = self.call_tool("search_faqs", "ST001", "teen", {"query": "how do I reschedule a session"})
        res_ids = [r["faq_id"] for r in resched["data"]["results"]]
        self.assertEqual(res_ids[0], "F017")
        self.assertNotIn("F002", res_ids)

        refund = self.call_tool("search_faqs", "P001", "parent", {"query": "refund policy"})
        ref_ids = [r["faq_id"] for r in refund["data"]["results"]]
        self.assertEqual(ref_ids[0], "F018")
        self.assertNotIn("F003", ref_ids)

        unrelated = self.call_tool("search_faqs", "ST001", "teen", {"query": "quantum mechanics syllabus"})
        self.assertEqual(unrelated["data"]["results"], [])

    # ------------------------------------------------------------------
    # 4. Real Action Rules, Refusals, State Persistence, & Reset
    # ------------------------------------------------------------------

    def test_reschedule_refusals_for_policies_and_conflicts(self) -> None:
        # <12h notice: S007 starts at 11:30 IST (1.5h after now).
        r_notice = self.call_tool(
            "reschedule_session",
            "ST007",
            "teen",
            {"session_id": "S007", "new_datetime": "2026-12-23T17:00:00+05:30"},
        )
        self.assertEqual(r_notice["error"]["code"], "invalid_request")

        # Past session with stale 'scheduled' status (S006).
        r_past = self.call_tool(
            "reschedule_session",
            "ST002",
            "teen",
            {"session_id": "S006", "new_datetime": "2026-12-23T17:00:00+05:30"},
        )
        self.assertEqual(r_past["error"]["code"], "invalid_request")

        # Cancelled session (S009).
        r_cancelled = self.call_tool(
            "reschedule_session",
            "ST004",
            "teen",
            {"session_id": "S009", "new_datetime": "2026-12-24T17:00:00+05:30"},
        )
        self.assertEqual(r_cancelled["error"]["code"], "invalid_request")

        # Date without time -> needs_clarification.
        r_notime = self.call_tool(
            "reschedule_session",
            "ST001",
            "teen",
            {"session_id": "S001", "new_datetime": "2026-12-28"},
        )
        self.assertEqual(r_notime["error"]["code"], "needs_clarification")

        # Target in past or <12h from now.
        r_target_past = self.call_tool(
            "reschedule_session",
            "ST001",
            "teen",
            {"session_id": "S001", "new_datetime": "2026-12-20T18:00:00+05:30"},
        )
        self.assertEqual(r_target_past["error"]["code"], "invalid_request")
        r_target_soon = self.call_tool(
            "reschedule_session",
            "ST001",
            "teen",
            {"session_id": "S001", "new_datetime": "2026-12-21T18:00:00+05:30"},
        )
        self.assertEqual(r_target_soon["error"]["code"], "invalid_request")

        # Winter break (30 Dec - 3 Jan), including UTC string crossing midnight into Dec 30 IST.
        for bad_dt in (
            "2026-12-30T17:00:00+05:30",
            "2027-01-01T17:00:00+05:30",
            "2027-01-03T17:00:00+05:30",
            "2026-12-29T20:00:00Z",  # 2026-12-30T01:30:00+05:30 IST
        ):
            r_break = self.call_tool(
                "reschedule_session",
                "ST001",
                "teen",
                {"session_id": "S001", "new_datetime": bad_dt},
            )
            self.assertEqual(r_break["error"]["code"], "invalid_request", f"Allowed winter break {bad_dt}")

        # 4th Saturday workshop overlap (2026-12-26 11:00-13:00 IST).
        r_ws = self.call_tool(
            "reschedule_session",
            "ST001",
            "teen",
            {"session_id": "S001", "new_datetime": "2026-12-26T11:30:00+05:30"},
        )
        self.assertEqual(r_ws["error"]["code"], "invalid_request")

        # Student double-booking: ST006 has S004 at 2026-12-24T17:00:00+05:30.
        r_student_clash = self.call_tool(
            "reschedule_session",
            "ST006",
            "teen",
            {"session_id": "S003", "new_datetime": "2026-12-24T17:15:00+05:30"},
        )
        self.assertEqual(r_student_clash["error"]["code"], "invalid_request")

        # Mentor double-booking: S005 (M05) clashing with S040 (M05 at 2026-12-29T18:00:00+05:30).
        r_mentor_clash = self.call_tool(
            "reschedule_session",
            "ST014",
            "teen",
            {"session_id": "S005", "new_datetime": "2026-12-29T18:15:00+05:30"},
        )
        self.assertEqual(r_mentor_clash["error"]["code"], "invalid_request")

        # None of those refusals may write to actions_log.jsonl.
        self.assertEqual(self.read_action_log(), [])

    def test_monthly_reschedule_limit_of_three_and_reset(self) -> None:
        # F017 allows 3 reschedules/month per student; 4th must be refused.
        for idx, (sess_id, dt) in enumerate(
            [
                ("S003", "2027-01-04T16:00:00+05:30"),
                ("S004", "2027-01-05T16:00:00+05:30"),
                ("S036", "2027-01-06T16:00:00+05:30"),
            ],
            start=1,
        ):
            ok_resp = self.call_tool(
                "reschedule_session",
                "P004",
                "parent",
                {"session_id": sess_id, "new_datetime": dt},
            )
            self.assertTrue(ok_resp["ok"], f"Reschedule {idx} failed: {ok_resp}")

        fourth = self.call_tool(
            "reschedule_session",
            "P004",
            "parent",
            {"session_id": "S003", "new_datetime": "2027-01-08T16:00:00+05:30"},
        )
        self.assertFalse(fourth["ok"])
        self.assertEqual(fourth["error"]["code"], "invalid_request")
        self.assertEqual(len(self.read_action_log()), 3)

        # After POST /reset, state and quota are clean again.
        self.assertTrue(self._post("/reset", {})["ok"])
        self.assertEqual(self.read_action_log(), [])
        retry = self.call_tool(
            "reschedule_session",
            "P004",
            "parent",
            {"session_id": "S003", "new_datetime": "2027-01-08T16:00:00+05:30"},
        )
        self.assertTrue(retry["ok"])

    def test_reschedule_updates_list_sessions_and_logs_actions(self) -> None:
        res = self.call_tool(
            "reschedule_session",
            "P014",
            "parent",
            {"session_id": "S005", "new_datetime": "2026-12-22T17:00:00+05:30"},
        )
        self.assertTrue(res["ok"])

        upcoming = self.call_tool(
            "list_sessions", "P014", "parent", {"student_id": "ST014", "status": "upcoming"}
        )
        # S005 moved before S067 (2026-12-26) so sorting must put S005 first.
        self.assertEqual(
            [(s["session_id"], s["start"]) for s in upcoming["data"]["sessions"]],
            [
                ("S005", "2026-12-22T17:00:00+05:30"),
                ("S067", "2026-12-26T18:00:00+05:30"),
            ],
        )

        esc = self.call_tool(
            "escalate_to_coach",
            "P009",
            "parent",
            {"student_id": "ST009", "reason": "mentor_change", "summary": "Timing clash with football."},
        )
        self.assertTrue(esc["ok"])
        fb = self.call_tool(
            "log_feedback",
            "ST010",
            "teen",
            {"student_id": "ST010", "text": "Great mentoring session!"},
        )
        self.assertTrue(fb["ok"])

        # Empty escalation / feedback refused without logging.
        bad_esc = self.call_tool(
            "escalate_to_coach",
            "P009",
            "parent",
            {"student_id": "ST009", "reason": "   ", "summary": "Valid summary"},
        )
        self.assertEqual(bad_esc["error"]["code"], "invalid_request")
        bad_fb = self.call_tool(
            "log_feedback",
            "ST010",
            "teen",
            {"student_id": "ST010", "text": "   "},
        )
        self.assertEqual(bad_fb["error"]["code"], "invalid_request")

        log_entries = self.read_action_log()
        self.assertEqual([e["tool"] for e in log_entries], ["reschedule_session", "escalate_to_coach", "log_feedback"])


if __name__ == "__main__":
    unittest.main()
