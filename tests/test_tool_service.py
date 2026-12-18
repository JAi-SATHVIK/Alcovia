import json
import socket
import shutil
import threading
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import DATA_DIR, ToolError, ToolHTTPServer, ToolService


class ToolServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.log_path = Path(self.temp_dir.name) / "actions_log.jsonl"
        self.service = ToolService(DATA_DIR, self.log_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def call(self, tool, caller_id, role, args):
        return self.service.call_tool(tool, {
            "caller_id": caller_id,
            "role": role,
            "args": args,
        })

    def assert_tool_error(self, code, tool, caller_id, role, args):
        with self.assertRaises(ToolError) as caught:
            self.call(tool, caller_id, role, args)
        self.assertEqual(caught.exception.code, code)

    def test_all_sample_calls_match_the_published_contract(self):
        with (DATA_DIR / "sample_calls.json").open("r", encoding="utf-8") as handle:
            samples = json.load(handle)
        for sample in samples:
            with self.subTest(tool=sample["tool"]):
                actual = self.service.call_tool(sample["tool"], sample["request"])
                expected = sample["response"]["data"]
                if sample["tool"] == "search_faqs":
                    self.assertEqual(actual["results"][0], expected["results"][0])
                elif sample["tool"] == "escalate_to_coach":
                    self.assertEqual(
                        {key: actual["task"][key] for key in ("student_id", "coach_id", "reason")},
                        {key: expected["task"][key] for key in ("student_id", "coach_id", "reason")},
                    )
                elif sample["tool"] == "log_feedback":
                    self.assertEqual(actual["feedback"]["student_id"], expected["feedback"]["student_id"])
                else:
                    self.assertEqual(actual, expected)

    def test_role_scopes_include_siblings_and_shared_parents(self):
        teen = self.call("list_students", "ST001", "teen", {})["students"]
        parent = self.call("list_students", "P004", "parent", {})["students"]
        coach = self.call("list_students", "C01", "coach", {})["students"]
        self.assertEqual([student["student_id"] for student in teen], ["ST001"])
        self.assertEqual([student["student_id"] for student in parent], ["ST005", "ST006"])
        self.assertEqual(len(coach), 5)
        self.assertEqual(
            self.call("get_roadmap", "P007", "parent", {"student_id": "ST008"})["student_id"],
            "ST008",
        )

    def test_cross_student_and_role_spoofing_are_forbidden(self):
        self.assert_tool_error("forbidden", "get_roadmap", "P001", "parent", {"student_id": "ST002"})
        self.assert_tool_error("forbidden", "get_progress", "ST001", "teen", {"student_id": "ST002"})
        self.assert_tool_error("forbidden", "list_sessions", "C01", "coach", {"student_id": "ST003"})
        self.assert_tool_error("forbidden", "list_students", "ST001", "parent", {})
        self.assert_tool_error("forbidden", "search_faqs", "P999", "parent", {"query": "refund"})
        self.assert_tool_error("forbidden", "get_roadmap", "P001", "parent", {"student_id": "ST999"})
        self.assert_tool_error(
            "forbidden", "reschedule_session", "P001", "parent",
            {"session_id": "S999", "new_datetime": "2027-01-01T12:00:00+05:30"},
        )

    def test_list_students_omits_contact_and_relationship_fields(self):
        result = self.call("list_students", "P001", "parent", {})["students"][0]
        self.assertEqual(set(result), {"student_id", "name", "grade", "coach_id", "status"})
        self.assertNotIn("phone", result)
        self.assertNotIn("parent_ids", result)

    def test_name_filter_trims_input_and_matches_case_insensitively(self):
        result = self.call("list_students", "C02", "coach", {"name": "  AARAV  "})["students"]
        self.assertEqual([student["student_id"] for student in result], ["ST003", "ST011"])
        self.assertEqual(result[1]["name"], "aarav khanna")
        self.assert_tool_error("invalid_request", "list_students", "C02", "coach", {"name": "\x00"})

    def test_missing_roadmap_is_not_guessed_and_empty_progress_is_valid(self):
        self.assert_tool_error("not_found", "get_roadmap", "P015", "parent", {"student_id": "ST015"})
        self.assertEqual(
            self.call("get_progress", "P015", "parent", {"student_id": "ST015"})["entries"],
            [],
        )

    def test_progress_normalizes_case_and_parses_day_first_source_dates(self):
        result = self.call("get_progress", "ST003", "teen", {"student_id": "ST003"})["entries"]
        lower_case_row = next(entry for entry in result if entry["log_id"] == "L010")
        self.assertEqual(lower_case_row["student_id"], "ST003")
        self.assertEqual(len(result), 4)
        december_seventh = self.call(
            "get_progress", "C02", "coach",
            {"student_id": "ST006", "from": "2026-12-07", "to": "2026-12-07"},
        )["entries"]
        self.assertEqual([entry["log_id"] for entry in december_seventh], ["L023"])
        self.assertEqual(december_seventh[0]["date"], "2026-12-07")

    def test_progress_bounds_are_inclusive_sorted_and_validated(self):
        result = self.call(
            "get_progress", "P012", "parent",
            {"student_id": "ST012", "from": "2026-12-05", "to": "2026-12-17"},
        )["entries"]
        self.assertEqual([entry["log_id"] for entry in result], ["L046", "L047", "L048"])
        self.assertEqual([entry["date"] for entry in result], sorted(entry["date"] for entry in result))
        self.assert_tool_error(
            "invalid_request", "get_progress", "P012", "parent",
            {"student_id": "ST012", "from": "2026-12-18", "to": "2026-12-17"},
        )

    def test_session_filters_use_meta_time_and_exclude_cancelled(self):
        upcoming = self.call(
            "list_sessions", "P002", "parent", {"student_id": "ST002", "status": "upcoming"}
        )["sessions"]
        past = self.call(
            "list_sessions", "P002", "parent", {"student_id": "ST002", "status": "past"}
        )["sessions"]
        self.assertNotIn("S006", [session["session_id"] for session in upcoming])
        self.assertIn("S006", [session["session_id"] for session in past])
        cancelled = self.call(
            "list_sessions", "P005", "parent", {"student_id": "ST004", "status": "upcoming"}
        )["sessions"]
        self.assertNotIn("S009", [session["session_id"] for session in cancelled])

    def test_session_filters_compare_instants_across_timezone_offsets(self):
        upcoming = self.call(
            "list_sessions", "P008", "parent", {"student_id": "ST007", "status": "upcoming"}
        )["sessions"]
        self.assertIn("S007", [session["session_id"] for session in upcoming])

    def test_status_and_datetime_inputs_are_normalized(self):
        result = self.call(
            "list_sessions", "P001", "parent", {"student_id": "ST001", "status": " UPCOMING "}
        )["sessions"]
        self.assertEqual([session["session_id"] for session in result], ["S001", "S016"])
        all_sessions = self.call("list_sessions", "P008", "parent", {"student_id": "ST007"})["sessions"]
        self.assertIn("S007", [session["session_id"] for session in all_sessions])

    def test_sessions_dedupe_exact_duplicate_and_never_expose_internal_notes(self):
        result = self.call("list_sessions", "P012", "parent", {"student_id": "ST012"})["sessions"]
        self.assertEqual(sum(session["session_id"] == "S057" for session in result), 1)
        self.assertTrue(all("internal_note" not in session for session in result))
        completed = next(session for session in result if session["session_id"] == "S057")
        self.assertEqual(completed["summary"], "Worked on the project plan and next milestones.")

    def test_faq_search_prefers_current_duplicate_and_filters_internal_entries(self):
        one_on_one = self.call(
            "search_faqs", "ST001", "teen", {"query": "One-on-One"}
        )["results"]
        self.assertEqual(one_on_one[0]["faq_id"], "F004")
        reschedule = self.call(
            "search_faqs", "ST001", "teen", {"query": "What is the rescheduling policy for sessions?"}
        )["results"]
        self.assertEqual(reschedule[0]["faq_id"], "F017")
        self.assertNotIn("F002", [faq["faq_id"] for faq in reschedule])
        refund = self.call("search_faqs", "P001", "parent", {"query": "refund policy"})["results"]
        self.assertEqual(refund[0]["faq_id"], "F018")
        self.assertNotIn("F003", [faq["faq_id"] for faq in refund])
        teen_internal = self.call(
            "search_faqs", "ST001", "teen", {"query": "escalation SLA"}
        )["results"]
        parent_internal = self.call(
            "search_faqs", "P001", "parent", {"query": "retention discount"}
        )["results"]
        coach_internal = self.call(
            "search_faqs", "C01", "coach", {"query": "escalation SLA"}
        )["results"]
        self.assertNotIn("F021", [faq["faq_id"] for faq in teen_internal])
        self.assertNotIn("F020", [faq["faq_id"] for faq in parent_internal])
        self.assertIn("F021", [faq["faq_id"] for faq in coach_internal])

    def test_faq_no_match_and_empty_query_are_honest(self):
        result = self.call("search_faqs", "ST001", "teen", {"query": "quantum submarines"})
        self.assertEqual(result["results"], [])
        self.assert_tool_error("needs_clarification", "search_faqs", "ST001", "teen", {"query": "   "})
        self.assert_tool_error("invalid_request", "search_faqs", "ST001", "teen", {"query": "w " * 3000})

    def test_unknown_tool_and_malformed_arguments_use_contract_errors(self):
        self.assert_tool_error("not_found", "delete_student", "ST001", "teen", {})
        self.assert_tool_error("invalid_request", "get_roadmap", "ST001", "teen", {})
        self.assert_tool_error(
            "invalid_request", "list_sessions", "ST001", "teen",
            {"student_id": "ST001", "status": "all"},
        )
        self.assert_tool_error(
            "invalid_request", "list_sessions", "ST001", "teen",
            {"student_id": "ST001", "status": []},
        )
        with self.assertRaises(ToolError) as caught:
            self.service.call_tool("list_students", {"caller_id": "ST001", "role": "teen", "args": {}, "extra": 1})
        self.assertEqual(caught.exception.code, "invalid_request")

    def test_unauthorized_actions_do_not_append_to_log(self):
        self.assert_tool_error(
            "forbidden", "reschedule_session", "P001", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"},
        )
        self.assert_tool_error(
            "forbidden", "escalate_to_coach", "P001", "parent",
            {"student_id": "ST009", "reason": "help", "summary": "Please follow up."},
        )
        self.assertFalse(self.log_path.exists())

    def test_reschedule_validates_timezone_future_time_and_overlap(self):
        self.assert_tool_error(
            "needs_clarification", "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00"},
        )
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-28"},
        )
        lowercase_z = self.call(
            "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00z"},
        )
        self.assertEqual(lowercase_z["session"]["start"], "2026-12-28T17:30:00z")
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-20T17:30:00+05:30"},
        )
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-21T10:00:01+05:30"},
        )
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-26T18:00:00+05:30"},
        )
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-30T17:30:00+05:30"},
        )
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-29T23:45:00+05:30"},
        )
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P015", "parent",
            {"session_id": "S068", "new_datetime": "2027-01-03T23:30:00+05:30"},
        )

    def test_reschedule_requires_the_full_twelve_hours_of_notice(self):
        data_copy = Path(self.temp_dir.name) / "data"
        shutil.copytree(DATA_DIR, data_copy)
        meta_path = data_copy / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["now"] = "2026-12-22T06:00:01+05:30"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        service = ToolService(data_copy, Path(self.temp_dir.name) / "boundary.jsonl")
        with self.assertRaises(ToolError) as caught:
            service.call_tool("reschedule_session", {
                "caller_id": "P001", "role": "parent",
                "args": {"session_id": "S001", "new_datetime": "2026-12-24T12:00:00+05:30"},
            })
        self.assertEqual(caught.exception.code, "invalid_request")

    def test_reschedule_refuses_past_or_non_scheduled_sessions(self):
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P002", "parent",
            {"session_id": "S006", "new_datetime": "2026-12-23T17:00:00+05:30"},
        )
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P005", "parent",
            {"session_id": "S009", "new_datetime": "2026-12-24T18:00:00+05:30"},
        )
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P008", "parent",
            {"session_id": "S007", "new_datetime": "2026-12-24T18:00:00+05:30"},
        )

    def test_reschedule_refuses_paused_students(self):
        self.service.students_by_id["st014"]["status"] = "paused"
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"},
        )

    def test_failed_overlap_does_not_block_a_later_valid_reschedule(self):
        self.call(
            "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"},
        )
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P014", "parent",
            {"session_id": "S067", "new_datetime": "2026-12-28T17:30:00+05:30"},
        )
        result = self.call(
            "reschedule_session", "P014", "parent",
            {"session_id": "S067", "new_datetime": "2026-12-28T19:00:00+05:30"},
        )
        self.assertEqual(result["session"]["start"], "2026-12-28T19:00:00+05:30")

    def test_concurrent_readers_never_observe_unsorted_session_lists(self):
        barrier = threading.Barrier(16)

        def reader():
            barrier.wait()
            for _ in range(20):
                sessions = self.call("list_sessions", "P014", "parent", {"student_id": "ST014"})["sessions"]
                starts = [session["start"] for session in sessions]
                self.assertEqual(starts, sorted(starts))

        def writer(session_id, new_datetime):
            barrier.wait()
            try:
                self.call("reschedule_session", "P014", "parent", {
                    "session_id": session_id, "new_datetime": new_datetime,
                })
            except ToolError:
                pass

        jobs = []
        with ThreadPoolExecutor(max_workers=16) as pool:
            jobs.extend(pool.submit(reader) for _ in range(12))
            jobs.extend(pool.submit(writer, "S005", "2026-12-28T17:30:00+05:30") for _ in range(2))
            jobs.extend(pool.submit(writer, "S067", "2026-12-28T19:00:00+05:30") for _ in range(2))
            for job in jobs:
                job.result()

    def test_reschedule_action_is_logged_visible_and_replayed_after_restart(self):
        new_datetime = "2026-12-28T17:30:00+05:30"
        result = self.call(
            "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": new_datetime},
        )
        self.assertEqual(result["session"]["start"], new_datetime)
        event = json.loads(self.log_path.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(event["caller_id"], "P014")
        self.assertEqual(event["role"], "parent")
        listed = self.call(
            "list_sessions", "ST014", "teen", {"student_id": "ST014", "status": "upcoming"}
        )["sessions"]
        self.assertEqual(next(s for s in listed if s["session_id"] == "S005")["start"], new_datetime)
        restarted = ToolService(DATA_DIR, self.log_path)
        self.assertEqual(
            next(s for s in restarted.call_tool("list_sessions", {
                "caller_id": "ST014", "role": "teen", "args": {"student_id": "ST014"}
            })["sessions"] if s["session_id"] == "S005")["start"],
            new_datetime,
        )

    def test_reschedule_limit_is_three_successful_actions_per_student_and_month(self):
        for day in (1, 2, 3):
            self.call(
                "reschedule_session", "ST001", "teen",
                {"session_id": "S001", "new_datetime": f"2030-03-0{day}T12:00:00+05:30"},
            )
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P001", "parent",
            {"session_id": "S001", "new_datetime": "2030-03-04T12:00:00+05:30"},
        )

    def test_escalation_and_feedback_create_unique_ids_and_log_actions(self):
        first_task = self.call(
            "escalate_to_coach", "P009", "parent",
            {"student_id": "ST009", "reason": "mentor_change", "summary": "Please discuss schedule options."},
        )["task"]
        second_task = self.call(
            "escalate_to_coach", "ST009", "teen",
            {"student_id": "ST009", "reason": "support", "summary": "I would like to talk."},
        )["task"]
        first_feedback = self.call(
            "log_feedback", "ST010", "teen",
            {"student_id": "ST010", "text": "The workshop was helpful."},
        )["feedback"]
        second_feedback = self.call(
            "log_feedback", "P010", "parent",
            {"student_id": "ST010", "text": "Please share the next date."},
        )["feedback"]
        self.assertEqual(first_task["task_id"], "T-0001")
        self.assertEqual(second_task["task_id"], "T-0002")
        self.assertEqual(first_task["coach_id"], "C02")
        self.assertEqual(first_feedback["feedback_id"], "FB-0001")
        self.assertEqual(second_feedback["feedback_id"], "FB-0002")
        self.assertEqual(len(self.service.events), 4)
        self.assertEqual(self.service.events[1]["caller_id"], "ST009")
        self.assertEqual(self.service.events[3]["caller_id"], "P010")

    def test_teen_actor_id_is_not_replaced_by_their_coach_id(self):
        self.call(
            "log_feedback", "ST001", "teen",
            {"student_id": "ST001", "text": "Please slow down."},
        )
        event = self.service.events[0]
        self.assertEqual(event["caller_id"], "ST001")
        self.assertEqual(event["role"], "teen")

    def test_blank_action_text_is_rejected_without_logging(self):
        self.assert_tool_error(
            "invalid_request", "log_feedback", "ST001", "teen",
            {"student_id": "ST001", "text": "   "},
        )
        self.assert_tool_error(
            "invalid_request", "escalate_to_coach", "P001", "parent",
            {"student_id": "ST001", "reason": "help", "summary": " "},
        )
        self.assertFalse(self.log_path.exists())

    def test_control_characters_and_extreme_dates_are_rejected(self):
        self.assert_tool_error(
            "invalid_request", "log_feedback", "ST001", "teen",
            {"student_id": "ST001", "text": "\x00\x00"},
        )
        self.assert_tool_error(
            "invalid_request", "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "9999-12-31T23:59:00+00:00"},
        )

    def test_corrupt_action_log_lines_are_ignored_and_bad_replays_do_not_hide_sessions(self):
        self.log_path.write_text(
            '{"action":"reschedule_session","session_id":"S001","new_datetime":"NOT_A_DATE"}\n{"action":\n',
            encoding="utf-8",
        )
        restarted = ToolService(DATA_DIR, self.log_path)
        sessions = restarted.call_tool("list_sessions", {
            "caller_id": "P001", "role": "parent", "args": {"student_id": "ST001"},
        })["sessions"]
        self.assertIn("S001", [session["session_id"] for session in sessions])

    def test_torn_log_is_truncated_before_the_next_append(self):
        self.log_path.write_text('{"action":"log_feedback","feedback_id":"FB-0001"}', encoding="utf-8")
        restarted = ToolService(DATA_DIR, self.log_path)
        restarted.call_tool("log_feedback", {
            "caller_id": "ST001", "role": "teen",
            "args": {"student_id": "ST001", "text": "Recovered safely."},
        })
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(ToolService(DATA_DIR, self.log_path).events[0]["feedback_id"], "FB-0001")

    def test_metadata_timezone_is_used_when_now_is_utc(self):
        data_copy = Path(self.temp_dir.name) / "utc-data"
        shutil.copytree(DATA_DIR, data_copy)
        meta_path = data_copy / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["now"] = "2026-12-31T18:35:00Z"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        service = ToolService(data_copy, Path(self.temp_dir.name) / "utc.jsonl")
        event = {"at": "2027-01-01T00:05:00+05:30"}
        self.assertTrue(service._event_in_current_month(event))

    def test_nullable_relationship_lists_do_not_crash_authorization(self):
        self.service.students_by_id["st001"]["parent_ids"] = None
        self.assert_tool_error("forbidden", "get_roadmap", "P001", "parent", {"student_id": "ST001"})

    def test_reset_restores_baseline_and_clears_action_log(self):
        self.call(
            "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"},
        )
        self.service.students_by_id["st001"]["status"] = "paused"
        self.assertTrue(self.log_path.exists())
        self.service.reset()
        self.assertEqual(self.log_path.read_text(encoding="utf-8"), "")
        reset_service = ToolService(DATA_DIR, self.log_path)
        sessions = reset_service.call_tool("list_sessions", {
            "caller_id": "P014", "role": "parent", "args": {"student_id": "ST014"}
        })["sessions"]
        self.assertEqual(next(s for s in sessions if s["session_id"] == "S005")["start"], "2026-12-29T16:30:00+05:30")
        self.assertEqual(self.service.students_by_id["st001"]["status"], "active")

    def test_tool_catalog_has_eight_json_schemas(self):
        from app import TOOL_CATALOG

        self.assertEqual(len(TOOL_CATALOG), 8)
        self.assertEqual(len({tool["name"] for tool in TOOL_CATALOG}), 8)
        for tool in TOOL_CATALOG:
            with self.subTest(tool=tool["name"]):
                self.assertTrue(tool["description"])
                self.assertEqual(tool["parameters"]["type"], "object")
                self.assertFalse(tool["parameters"]["additionalProperties"])

    def test_http_endpoints_return_the_documented_json_envelopes(self):
        server = ToolHTTPServer(("127.0.0.1", 0), self.service)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urlopen(f"{base_url}/tools") as response:
                catalog = json.loads(response.read())
                self.assertEqual(response.status, 200)
                self.assertEqual(len(catalog), 8)
                self.assertEqual(
                    catalog[2]["parameters"]["properties"]["status"]["enum"],
                    ["upcoming", "past"],
                )

            with urlopen(Request(f"{base_url}/tools", method="HEAD")) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"")

            with socket.create_connection(server.server_address, timeout=3) as raw:
                raw.sendall(("POST /tools/list_students HTTP/1.1\r\n"
                             "Host: localhost\r\n"
                             "Content-Length: 1\r\n"
                             "Content-Length: 2\r\n"
                             "Connection: close\r\n\r\n{}").encode("ascii"))
                response = raw.recv(4096).decode("ascii", errors="replace")
                self.assertIn(" 400 ", response)

            body = json.dumps({
                "caller_id": "P001", "role": "parent", "args": {},
            }).encode("utf-8")
            request = Request(
                f"{base_url}/tools/list_students", data=body,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urlopen(request) as response:
                payload = json.loads(response.read())
                self.assertEqual(response.status, 200)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["data"]["students"][0]["student_id"], "ST001")

            mutation = json.dumps({
                "caller_id": "P014", "role": "parent",
                "args": {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"},
            }).encode("utf-8")
            request = Request(
                f"{base_url}/tools/reschedule_session", data=mutation,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urlopen(request) as response:
                self.assertEqual(json.loads(response.read())["data"]["session"]["start"], "2026-12-28T17:30:00+05:30")

            denied = json.dumps({
                "caller_id": "P001", "role": "parent", "args": {"student_id": "ST002"},
            }).encode("utf-8")
            request = Request(
                f"{base_url}/tools/get_roadmap", data=denied,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with self.assertRaises(HTTPError) as caught:
                urlopen(request)
            self.assertEqual(caught.exception.code, 403)
            self.assertEqual(json.loads(caught.exception.read())["error"]["code"], "forbidden")

            malformed = Request(
                f"{base_url}/tools/list_students", data=b"{", method="POST",
            )
            with self.assertRaises(HTTPError) as caught:
                urlopen(malformed)
            self.assertEqual(caught.exception.code, 400)
            self.assertEqual(json.loads(caught.exception.read())["error"]["code"], "invalid_request")

            request = Request(f"{base_url}/reset", data=b"", method="POST")
            with urlopen(request) as response:
                self.assertEqual(json.loads(response.read()), {"ok": True, "data": {"reset": True}})
            request = Request(
                f"{base_url}/tools/list_sessions", data=json.dumps({
                    "caller_id": "P014", "role": "parent", "args": {"student_id": "ST014"},
                }).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST",
            )
            with urlopen(request) as response:
                sessions = json.loads(response.read())["data"]["sessions"]
                self.assertEqual(next(item for item in sessions if item["session_id"] == "S005")["start"], "2026-12-29T16:30:00+05:30")
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
