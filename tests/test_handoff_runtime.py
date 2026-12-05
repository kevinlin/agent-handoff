from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from handoff_runtime import goal_job_ids, parse_goal  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
