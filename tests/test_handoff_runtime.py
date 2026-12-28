from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from handoff_runtime import (  # noqa: E402
    CODEX_SESSION_ENV, SESSION_ENV, _pid_alive, current_session, goal_job_ids, job_state,
    parse_goal, receipt_session)

TASKS = ("| id | task | jobId |\n| --- | --- | --- |\n"
         "| T1 | build | job-a |\n| T2 | review | job-b (af87197, merged efa24ae) |")


class ParseGoalTests(unittest.TestCase):
    def headings(self, goal):
        return [section["heading"] for section in goal["sections"]]

    def test_sections_are_an_ordered_list_and_the_title_is_dropped(self):
        goal = parse_goal("# Handoff Goal\nintro\n\n## Goal\nDo it.\n\n## Notes\n- a\n- b\n")
        self.assertEqual([{"heading": "Goal", "text": "Do it."},
                          {"heading": "Notes", "text": "- a\n- b"}], goal["sections"])
        self.assertIsNone(goal["tasks"])

    def test_a_heading_line_inside_a_fence_is_body_text(self):
        for fence in ("```", "~~~", "````"):
            with self.subTest(fence=fence):
                text = f"## Goal\nbefore\n{fence}md\n## Not a heading\n{fence}\nafter\n## Notes\nn"
                goal = parse_goal(text)
                self.assertEqual(["Goal", "Notes"], self.headings(goal))
                self.assertEqual(f"before\n{fence}md\n## Not a heading\n{fence}\nafter",
                                 goal["sections"][0]["text"])

    def test_a_shorter_or_different_fence_does_not_close_one(self):
        text = "## Goal\n````\n```\n## Still inside\n~~~\n````\n## Notes\nn"
        goal = parse_goal(text)
        self.assertEqual(["Goal", "Notes"], self.headings(goal))
        self.assertIn("## Still inside", goal["sections"][0]["text"])

    def test_an_unclosed_fence_swallows_the_rest_of_the_file(self):
        goal = parse_goal("## Goal\n```\n## Notes\nn")
        self.assertEqual(["Goal"], self.headings(goal))

    def test_a_repeated_heading_is_kept_as_its_own_entry(self):
        goal = parse_goal("## Notes\nfirst\n## Goal\ng\n## Notes\nsecond")
        self.assertEqual([("Notes", "first"), ("Goal", "g"), ("Notes", "second")],
                         [(s["heading"], s["text"]) for s in goal["sections"]])

    def test_the_tasks_text_keeps_the_legend_and_loses_the_table(self):
        goal = parse_goal(f"## Tasks\n{TASKS}\n\nstatus: pending | done\n\n## Notes\nn")
        self.assertEqual(["id", "task", "jobId"], goal["tasks"]["headers"])
        self.assertEqual([["T1", "build", "job-a"], ["T2", "review", "job-b (af87197, merged efa24ae)"]],
                         goal["tasks"]["rows"])
        self.assertEqual("status: pending | done", goal["sections"][0]["text"])

    def test_a_table_that_does_not_parse_leaves_the_text_untouched(self):
        broken = {
            "no jobId column": "| id | task |\n| --- | --- |\n| T1 | x |",
            "ragged row": "| id | jobId |\n| --- | --- |\n| T1 | a | extra |",
            "no delimiter row": "| id | jobId |\n| T1 | a |",
            "duplicate header": "| jobId | jobId |\n| --- | --- |\n| a | b |",
            "one line": "| id | jobId |",
        }
        for name, table in broken.items():
            with self.subTest(name=name):
                goal = parse_goal(f"## Tasks\n{table}\nlegend")
                self.assertIsNone(goal["tasks"])
                self.assertEqual(f"{table}\nlegend", goal["sections"][0]["text"])

    def test_pipe_lines_in_a_fence_are_not_the_table(self):
        goal = parse_goal("## Tasks\n```\n| id | jobId |\n| --- | --- |\n| T1 | a |\n```")
        self.assertIsNone(goal["tasks"])

    def test_the_first_tasks_section_owns_the_table(self):
        goal = parse_goal(f"## Tasks\n{TASKS}\n## Tasks\nlater")
        self.assertIsNotNone(goal["tasks"])
        self.assertEqual(["", "later"], [s["text"] for s in goal["sections"]])

    def test_no_text_is_no_sections(self):
        self.assertEqual({"sections": [], "tasks": None}, parse_goal(""))


class GoalJobIdsTests(unittest.TestCase):
    def ids(self, text):
        return goal_job_ids(parse_goal(text))

    def test_the_tasks_job_id_column_counts_by_token(self):
        # `job-b (af87197, merged efa24ae)` is an annotated cell; its first token is the id.
        self.assertLessEqual({"job-a", "job-b"}, self.ids(f"## Tasks\n{TASKS}"))

    def test_backticked_ids_count(self):
        table = "| id | jobId |\n| --- | --- |\n| T1 | `job-a` |"
        self.assertIn("job-a", self.ids(f"## Tasks\n{table}"))

    def test_other_columns_never_count(self):
        table = "| id | task | jobId |\n| --- | --- | --- |\n| T1 | rework of job-x | - |"
        self.assertNotIn("job-x", self.ids(f"## Tasks\n{table}"))

    def test_only_the_id_right_after_a_round_marker_counts(self):
        text = ("## Spec Review\nstatus: consensus\nround 1: job-r1 \u2014 job-quoted was declined\n"
                "round 2: job-r2\nsee round 3: job-prose elsewhere in a sentence")
        found = self.ids(text)
        self.assertLessEqual({"job-r1", "job-r2"}, found)
        self.assertNotIn("job-quoted", found)
        self.assertNotIn("job-prose", found)

    def test_a_round_line_outside_spec_review_is_prose(self):
        self.assertEqual(set(), self.ids("## Notes\nround 1: job-r1 \u2014 x"))

    def test_only_the_third_field_of_an_arbitration_line_counts(self):
        text = ("## Arbitration\nspec \u00b7 plan \u00b7 job-arb \u00b7 approve \u00b7 job-reason said so\n"
                "review \u00b7 T1 \u00b7 no arbiter available \u00b7 no verdict \u00b7 r\nnone")
        found = self.ids(text)
        self.assertIn("job-arb", found)
        self.assertNotIn("job-reason", found)
        self.assertNotIn("T1", found)

    def test_notes_and_goal_prose_never_count(self):
        self.assertEqual(set(), self.ids("## Goal\njob-a\n## Notes\njob-b"))


class JobStateTests(unittest.TestCase):
    """A live job is never read as dead, and a finished one is never FAILED."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.job = Path(self.temp.name)

    def test_a_refused_signal_is_a_live_process(self):
        # A sandboxed shell gets EPERM for a process outside it. That is a
        # refusal to signal, not a missing process, so the job is RUNNING.
        with patch("handoff_runtime.os.kill", side_effect=PermissionError(1, "not permitted")):
            self.assertTrue(_pid_alive(4321))
        (self.job / "pid").write_text("4321\n")
        with patch("handoff_runtime.os.kill", side_effect=PermissionError(1, "not permitted")):
            self.assertEqual("RUNNING", job_state(self.job))

    def test_a_missing_process_is_dead(self):
        with patch("handoff_runtime.os.kill", side_effect=ProcessLookupError(3, "no such process")):
            self.assertFalse(_pid_alive(4321))
        (self.job / "pid").write_text("4321\n")
        with patch("handoff_runtime.os.kill", side_effect=ProcessLookupError(3, "no such process")):
            self.assertEqual("FAILED", job_state(self.job))

    def test_a_pid_below_one_names_no_process(self):
        # os.kill(0, 0) signals this process group and a negative pid another
        # group; neither names the worker whose pid was written.
        for pid in (0, -1):
            with self.subTest(pid=pid):
                with patch("handoff_runtime.os.kill") as kill:
                    self.assertFalse(_pid_alive(pid))
                kill.assert_not_called()
        for raw in ("0", "-1"):
            with self.subTest(raw=raw):
                (self.job / "pid").write_text(raw + "\n")
                self.assertEqual("FAILED", job_state(self.job))

    def test_an_exit_code_written_while_the_pid_is_probed_is_read(self):
        # A worker that writes exit_code and exits between the two reads is
        # DONE or FAILED by that code, never FAILED by the missing pid.
        for code, expected in (("0", "DONE"), ("1", "FAILED")):
            with self.subTest(code=code):
                (self.job / "pid").write_text("4321\n")
                (self.job / "exit_code").unlink(missing_ok=True)

                def die(_pid, _signal):
                    (self.job / "exit_code").write_text(code + "\n")
                    raise ProcessLookupError(3, "no such process")

                with patch("handoff_runtime.os.kill", side_effect=die):
                    self.assertEqual(expected, job_state(self.job))

    def test_an_exit_code_that_appears_with_no_pid_file_is_read(self):
        # The same race with no pid file at all: the first read saw nothing and
        # the worker finished before the second. The shell twin reads exit_code
        # again here too, so this must not answer FAILED by default.
        for code, expected in (("0", "DONE"), ("1", "FAILED")):
            with self.subTest(code=code):
                (self.job / "exit_code").unlink(missing_ok=True)
                (self.job / "pid").unlink(missing_ok=True)
                (self.job / "exit_code").write_text(code + "\n")
                real_is_file = Path.is_file
                seen = []

                def hidden_once(path):
                    # The worker writes exit_code after the first read, so the
                    # first look at it misses and every later look finds it.
                    if path.name == "exit_code":
                        seen.append(path)
                        if len(seen) == 1:
                            return False
                    return real_is_file(path)

                with patch.object(Path, "is_file", autospec=True, side_effect=hidden_once):
                    self.assertEqual(expected, job_state(self.job))
                self.assertGreaterEqual(len(seen), 2, "exit_code was read only once")

    def test_a_pid_that_is_not_ascii_digits_is_dead(self):
        # `²`.isdigit() is True and int("²") raises, so the digit test alone is
        # not enough: a non-ASCII digit must read as dead, never as a traceback.
        for raw in ("²", "٣", "½", "1 2", "0x10", "١٢٣"):
            with self.subTest(raw=raw):
                (self.job / "pid").write_text(raw + "\n")
                (self.job / "exit_code").unlink(missing_ok=True)
                self.assertEqual("FAILED", job_state(self.job))


class ReceiptSessionTests(unittest.TestCase):
    """Which session a stored receipt names: one field, never both."""

    def test_a_codex_session_wins_over_a_none_claude_session(self):
        self.assertEqual(("codex", "thread-1"),
                         receipt_session({"claude_session": "none", "codex_session": "thread-1"}))

    def test_a_claude_session_is_named_when_no_codex_field_is_present(self):
        self.assertEqual(("claude", "sid-1"), receipt_session({"claude_session": "sid-1"}))

    def test_no_session_is_none(self):
        self.assertEqual(("none", "none"), receipt_session({"claude_session": "none"}))
        # A receipt from before the field existed carries no claude_session either.
        self.assertEqual(("none", "none"), receipt_session({}))

    def test_two_sessions_are_refused_rather_than_guessed(self):
        with self.assertRaises(ValueError) as caught:
            receipt_session({"claude_session": "sid-1", "codex_session": "thread-1"})
        self.assertIn("sid-1", str(caught.exception))
        self.assertIn("thread-1", str(caught.exception))

    def test_a_codex_session_of_none_is_refused(self):
        # The validator already refuses it, and the readers must agree: `none`
        # would name a folder that a run with no Codex session must not open.
        with self.assertRaises(ValueError) as caught:
            receipt_session({"claude_session": "none", "codex_session": "none"})
        self.assertIn("codex_session", str(caught.exception))


class CurrentSessionTests(unittest.TestCase):
    """The session this shell runs in, from the two variables that name one."""

    def test_the_claude_variable_alone_is_a_claude_session(self):
        self.assertEqual(("claude", "sid-1"), current_session({SESSION_ENV: "sid-1"}))

    def test_the_codex_variable_alone_is_a_codex_session(self):
        self.assertEqual(("codex", "thread-1"), current_session({CODEX_SESSION_ENV: "thread-1"}))

    def test_both_variables_are_ambiguous_and_name_no_session(self):
        # One agent started from the other's shell; a guess would file the run
        # under the wrong session, so neither is used.
        self.assertEqual(("none", "none"), current_session(
            {SESSION_ENV: "sid-1", CODEX_SESSION_ENV: "thread-1"}))

    def test_neither_variable_is_no_session(self):
        self.assertEqual(("none", "none"), current_session({}))
        self.assertEqual(("none", "none"), current_session({SESSION_ENV: "", CODEX_SESSION_ENV: ""}))

    def test_the_codex_variable_is_the_thread_id(self):
        self.assertEqual("CODEX_THREAD_ID", CODEX_SESSION_ENV)


if __name__ == "__main__":
    unittest.main()
