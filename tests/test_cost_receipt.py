from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "render-cost-receipt.py"
SPEC = importlib.util.spec_from_file_location("render_cost_receipt", SCRIPT)
rcr = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = rcr
SPEC.loader.exec_module(rcr)
# render-cost-receipt.py puts scripts/ on sys.path, which is what makes this importable.
hr = importlib.import_module("handoff_runtime")


def receipt_text(**overrides) -> str:
    base = {
        "phase": "review",
        "claude_session": "abc123",
        "duration": "74min 05sec",
        "checks": "python3 -m unittest discover -s tests",
        "anomalies": "none",
        "codex_jobs": "1",
        "codex_job_durations": "job-a=1min 00sec",
        "cc_jobs": "1",
        "cc_job_durations": "job-b=2min 00sec",
        "copilot_jobs": "1",
        "copilot_job_durations": "job-c=3min 00sec",
        "cursor_jobs": "1",
        "cursor_job_durations": "job-d=4min 00sec",
        "antigravity_jobs": "1",
        "antigravity_job_durations": "job-e=5min 00sec",
        "scope": "project",
        "config_source": "project",
        "roles_used": "none",
        "receipt_schema_version": "8",
    }
    base.update(overrides)
    body = "\n".join(f"{k}: {v}" for k, v in base.items())
    return f"[Handoff session receipt]\n{body}\n"


def make_repo(tmp: Path, jobs: dict[str, str]) -> Path:
    """jobs maps jobId -> backend. Creates minimal job dirs."""
    for job_id, backend in jobs.items():
        job = tmp / ".handoff" / "jobs" / job_id
        job.mkdir(parents=True)
        (job / "meta").write_text(f"backend={backend}\nmodel=m\nrole=r\nlabel=l\n")
        (job / "exit_code").write_text("0\n")
    return tmp


class LoadReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        make_repo(self.tmp, {"job-a": "codex", "job-b": "claude", "job-c": "copilot",
                             "job-d": "cursor", "job-e": "antigravity"})

    def assert_refused(self, text, needle, repo=None):
        with self.assertRaises(rcr.ReceiptError) as caught:
            rcr.load_receipt(text, repo or self.tmp)
        self.assertIn(needle, str(caught.exception))

    def test_valid_receipt_loads_jobs_in_order(self):
        loaded = rcr.load_receipt(receipt_text(), self.tmp)
        self.assertEqual([j["job_id"] for j in loaded["jobs"]],
                         ["job-a", "job-b", "job-c", "job-d", "job-e"])
        self.assertEqual([j["backend"] for j in loaded["jobs"]],
                         ["codex", "claude", "copilot", "cursor", "antigravity"])
        self.assertEqual([j["running"] for j in loaded["jobs"]], [False] * 5)

    def test_two_receipt_blocks_are_refused(self):
        self.assert_refused(receipt_text() + "\n" + receipt_text(), "exactly one")

    def test_duplicate_field_key_is_refused(self):
        self.assert_refused(receipt_text() + "phase: review\n", "duplicate field")

    def test_schema_version_five_is_refused(self):
        self.assert_refused(receipt_text(receipt_schema_version="5"), "schema_version")
        self.assert_refused(receipt_text(receipt_schema_version="6"), "schema_version")
        self.assert_refused(receipt_text(receipt_schema_version="7"), "schema_version")

    def test_an_antigravity_count_disagreeing_with_entries_is_refused(self):
        self.assert_refused(receipt_text(antigravity_jobs="2"), "antigravity_jobs")

    def test_an_antigravity_job_listed_under_the_wrong_pair_is_refused(self):
        self.assert_refused(
            receipt_text(cursor_job_durations="job-e=4min 00sec",
                         antigravity_job_durations="job-d=5min 00sec"), "backend")

    def test_a_cursor_count_disagreeing_with_entries_is_refused(self):
        self.assert_refused(receipt_text(cursor_jobs="2"), "cursor_jobs")

    def test_job_id_with_path_separator_is_refused(self):
        self.assert_refused(
            receipt_text(codex_job_durations="../../etc/passwd=1min 00sec"), "path")

    def test_job_id_duplicated_across_lists_is_refused(self):
        self.assert_refused(
            receipt_text(cc_job_durations="job-a=2min 00sec"), "duplicate job")

    def test_a_copilot_count_disagreeing_with_entries_is_refused(self):
        self.assert_refused(receipt_text(copilot_jobs="2"), "copilot_jobs")

    def test_count_disagreeing_with_entries_is_refused(self):
        self.assert_refused(receipt_text(codex_jobs="2"), "codex_jobs")

    def test_backend_disagreeing_with_meta_is_refused(self):
        self.assert_refused(
            receipt_text(codex_job_durations="job-b=1min 00sec",
                         cc_job_durations="job-a=2min 00sec"), "backend")

    def test_missing_job_directory_is_refused(self):
        self.assert_refused(
            receipt_text(codex_job_durations="job-gone=1min 00sec"), "job-gone")

    def test_running_entry_is_carried_not_dropped(self):
        loaded = rcr.load_receipt(receipt_text(cc_job_durations="job-b=running"), self.tmp)
        self.assertEqual([j["running"] for j in loaded["jobs"]], [False, True, False, False, False])

    def test_none_contributes_no_jobs(self):
        loaded = rcr.load_receipt(
            receipt_text(codex_jobs="0", codex_job_durations="none",
                         cc_jobs="0", cc_job_durations="none",
                         copilot_jobs="0", copilot_job_durations="none",
                         cursor_jobs="0", cursor_job_durations="none",
                         antigravity_jobs="0", antigravity_job_durations="none"), self.tmp)
        self.assertEqual(loaded["jobs"], [])

    def test_a_copilot_job_listed_under_the_wrong_pair_is_refused(self):
        self.assert_refused(
            receipt_text(cc_job_durations="job-c=2min 00sec",
                         copilot_job_durations="job-b=3min 00sec"), "backend")

    def test_a_receipt_naming_two_sessions_is_refused(self):
        self.assert_refused(receipt_text(codex_session="thread-1"), "two sessions")

    def test_a_receipt_naming_codex_session_none_is_refused(self):
        # The validator refuses it, so the reader must agree rather than open a
        # folder no Codex run owns.
        self.assert_refused(receipt_text(claude_session="none", codex_session="none"),
                            "codex_session")

    def test_a_codex_receipt_loads_with_no_claude_session(self):
        loaded = rcr.load_receipt(
            receipt_text(claude_session="none", codex_session="thread-1"), self.tmp)
        self.assertEqual("none", loaded["fields"]["claude_session"])
        self.assertEqual("thread-1", loaded["fields"]["codex_session"])

    def test_a_stored_receipt_without_the_field_still_loads(self):
        loaded = rcr.load_receipt(receipt_text(), self.tmp)
        self.assertNotIn("codex_session", loaded["fields"])


CODEX_TURN = {"type": "turn.completed", "usage": {
    "input_tokens": 100, "cached_input_tokens": 60, "cache_write_input_tokens": 0,
    "output_tokens": 10, "reasoning_output_tokens": 4}}

CLAUDE_RESULT = {"type": "result", "total_cost_usd": 6.633623999999999,
                 "usage": {"input_tokens": 160, "cache_creation_input_tokens": 132345,
                           "cache_read_input_tokens": 8222548, "output_tokens": 47924,
                           "output_tokens_details": {"thinking_tokens": 6602}},
                 "modelUsage": {"claude-opus-5": {"costUSD": 6.633623999999999}},
                 "permission_denials": [{"tool_name": "Bash"}] * 11}


class FoldUsageTests(unittest.TestCase):
    def test_codex_usage_sums_across_turns(self):
        folded = rcr.fold_usage([CODEX_TURN, CODEX_TURN], "codex")
        self.assertEqual(folded["usage"]["input"], 200)
        self.assertEqual(folded["usage"]["reasoning"], 8)
        self.assertIsNone(folded["cost_usd"])

    def test_codex_sums_completed_and_failed_turns(self):
        failed = {"type": "turn.failed", "usage": {"input_tokens": 5, "output_tokens": 1}}
        folded = rcr.fold_usage([CODEX_TURN, failed], "codex")
        self.assertEqual(folded["usage"]["input"], 105)
        self.assertEqual(folded["usage"]["output"], 11)

    def test_claude_result_yields_cost_models_and_denials(self):
        folded = rcr.fold_usage([CLAUDE_RESULT], "claude")
        self.assertEqual(folded["cost_usd"], 6.633623999999999)
        self.assertEqual(folded["models"], ["claude-opus-5"])
        self.assertEqual(folded["denials"], 11)
        self.assertEqual(folded["usage"]["cache_read"], 8222548)
        self.assertEqual(folded["usage"]["reasoning"], 6602)

    def test_model_usage_is_never_added_to_usage(self):
        folded = rcr.fold_usage([CLAUDE_RESULT], "claude")
        self.assertEqual(folded["usage"]["input"], 160)

    def test_repeated_claude_result_takes_the_last_and_flags_it(self):
        second = dict(CLAUDE_RESULT, total_cost_usd=1.5)
        folded = rcr.fold_usage([CLAUDE_RESULT, second], "claude")
        self.assertEqual(folded["cost_usd"], 1.5)
        self.assertTrue(folded["repeated"])

    def test_no_terminal_record_yields_unknown_counters(self):
        folded = rcr.fold_usage([], "claude")
        self.assertEqual(set(folded["usage"].values()), {None})

    def test_missing_individual_counter_is_unknown_not_zero(self):
        partial = {"type": "turn.completed", "usage": {"input_tokens": 7}}
        folded = rcr.fold_usage([partial], "codex")
        self.assertEqual(folded["usage"]["input"], 7)
        self.assertIsNone(folded["usage"]["output"])

    def test_measured_zero_is_kept_as_zero(self):
        zeroed = {"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}}
        folded = rcr.fold_usage([zeroed], "codex")
        self.assertEqual(folded["usage"]["input"], 0)


# Probe-log 11: one parent copilot job and its fix round on the same session.
# tokenDetails and modelMetrics are per invocation; the top-level
# totalPremiumRequestCost and totalNanoAiu are cumulative for the session.
COPILOT_PARENT_USAGE = {
    "totalPremiumRequestCost": 1, "totalUserRequests": 1, "totalNanoAiu": 84828000,
    "tokenDetails": {"input": {"tokenCount": 587}, "cache_read": {"tokenCount": 31744},
                     "cache_write": {"tokenCount": 0}, "output": {"tokenCount": 80}},
    "modelMetrics": {"mai-code-1.1-flash": {
        "requests": {"count": 1, "cost": 1},
        "usage": {"reasoningTokens": 0},
        "totalNanoAiu": 84828000}},
}
COPILOT_RESUME_USAGE = {
    "totalPremiumRequestCost": 2, "totalUserRequests": 1, "totalNanoAiu": 130944000,
    "tokenDetails": {"input": {"tokenCount": 231}, "cache_read": {"tokenCount": 16128},
                     "cache_write": {"tokenCount": 0}, "output": {"tokenCount": 77}},
    "modelMetrics": {"mai-code-1.1-flash": {
        "requests": {"count": 1, "cost": 1},
        "usage": {"reasoningTokens": 0},
        "totalNanoAiu": 46116000}},
}
# Probe-log 12 and 15: a rejection before any session writes a real file of zeros.
COPILOT_ZEROED_USAGE = {
    "totalPremiumRequestCost": 0, "totalUserRequests": 0, "totalNanoAiu": 0,
    "modelMetrics": {}, "agentMetrics": {},
    "lastCallInputTokens": 0, "lastCallOutputTokens": 0,
}
COPILOT_DENIAL = {"type": "tool.execution_complete", "data": {
    "toolCallId": "t1",
    "error": {"message": "Permission to run this tool was denied", "code": "denied"}}}
COPILOT_OK_TOOL = {"type": "tool.execution_complete",
                   "data": {"toolCallId": "t2", "error": None}}

CURSOR_INIT = {"type": "system", "subtype": "init", "session_id": "s1",
               "model": "GPT-5.4 Mini Low", "permissionMode": "default"}
CURSOR_THINKING = {"type": "thinking", "subtype": "delta", "text": "hm", "session_id": "s1"}
CURSOR_REJECTED = {"type": "tool_call", "subtype": "completed", "call_id": "call_X\nfc_1",
                   "tool_call": {"shellToolCall": {"result": {"rejected": {
                       "command": "curl https://example.com", "reason": ""}}}},
                   "session_id": "s1"}
CURSOR_RESULT = {"type": "result", "subtype": "success", "is_error": False,
                 "result": "first message second message", "session_id": "s1",
                 "usage": {"inputTokens": 130, "outputTokens": 17,
                           "cacheReadTokens": 17408, "cacheWriteTokens": 0}}


class CursorFoldTests(unittest.TestCase):
    def test_tokens_come_from_the_last_result_and_reasoning_is_unknown(self):
        folded = rcr.fold_usage([CURSOR_INIT, CURSOR_THINKING, CURSOR_RESULT], "cursor")
        self.assertEqual({"input": 130, "cache_read": 17408, "cache_write": 0,
                          "output": 17, "reasoning": None}, folded["usage"])
        self.assertIsNone(folded["cost_usd"])
        self.assertEqual(["GPT-5.4 Mini Low"], folded["models"])

    def test_only_the_last_result_counts(self):
        earlier = {**CURSOR_RESULT, "usage": {"inputTokens": 5, "outputTokens": 1,
                                              "cacheReadTokens": 0, "cacheWriteTokens": 0}}
        folded = rcr.fold_usage([earlier, CURSOR_RESULT], "cursor")
        self.assertEqual(130, folded["usage"]["input"])
        self.assertTrue(folded["repeated"])

    def test_denials_count_typed_rejections(self):
        folded = rcr.fold_usage([CURSOR_REJECTED, CURSOR_RESULT, CURSOR_REJECTED], "cursor")
        self.assertEqual(2, folded["denials"])

    def test_no_result_is_unknown_never_zero(self):
        folded = rcr.fold_usage([CURSOR_INIT], "cursor")
        self.assertEqual({c: None for c in rcr.COUNTERS}, folded["usage"])

    def test_a_cursor_log_never_reaches_the_claude_parser(self):
        claude = rcr.fold_usage([CURSOR_REJECTED, CURSOR_RESULT], "claude")
        cursor = rcr.fold_usage([CURSOR_REJECTED, CURSOR_RESULT], "cursor")
        self.assertEqual((None, 0), (claude["usage"]["input"], claude["denials"]))
        self.assertEqual((130, 1), (cursor["usage"]["input"], cursor["denials"]))

    def test_an_unknown_backend_reads_nothing(self):
        folded = rcr.fold_usage([CURSOR_RESULT], "gemini")
        self.assertEqual({c: None for c in rcr.COUNTERS}, folded["usage"])
        self.assertIsNone(folded["denials"])

    def test_an_unexpected_tool_call_shape_is_skipped(self):
        odd = [{"type": "tool_call", "subtype": "completed", "tool_call": {"shellToolCall": None}},
               {"type": "tool_call", "subtype": "completed",
                "tool_call": {"newToolCall": {"result": "rejected"}}},
               {"type": "tool_call", "subtype": "completed", "tool_call": []}]
        self.assertEqual(0, rcr.fold_usage(odd, "cursor")["denials"])


class CursorJobRowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def write_job(self, job_id, meta, events=()):
        job = self.tmp / ".handoff" / "jobs" / job_id
        job.mkdir(parents=True)
        (job / "meta").write_text(meta)
        (job / "exit_code").write_text("0\n")
        (job / "log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))

    def row(self, job_id):
        return rcr.job_row(self.tmp, {"job_id": job_id, "backend": "cursor", "running": False})

    def test_the_model_column_shows_what_ran_then_falls_back_to_the_slug(self):
        self.write_job("job-k", "backend=cursor\nmodel=gpt-5.4-mini\n", [CURSOR_INIT, CURSOR_RESULT])
        self.write_job("job-k-r2", "backend=cursor\nmodel=inherit\nparent=job-k\n",
                       [CURSOR_INIT, CURSOR_RESULT])
        self.write_job("job-k-r3", "backend=cursor\nmodel=inherit\nparent=job-k-r2\n")
        self.write_job("job-e", "backend=cursor\nmodel=no-such-model\n")
        self.assertEqual("GPT-5.4 Mini Low", self.row("job-k")["model"])
        self.assertEqual("GPT-5.4 Mini Low", self.row("job-k-r2")["model"])
        self.assertEqual("gpt-5.4-mini", self.row("job-k-r3")["model"])
        self.assertEqual("no-such-model", self.row("job-e")["model"])
        self.assertEqual({c: None for c in rcr.COUNTERS}, self.row("job-e")["usage"])

    def test_a_parent_and_its_fix_round_sum_and_carry_no_cost(self):
        self.write_job("job-k", "backend=cursor\nmodel=gpt-5.4-mini\n", [CURSOR_INIT, CURSOR_RESULT])
        self.write_job("job-k-r2", "backend=cursor\nmodel=inherit\nparent=job-k\n",
                       [CURSOR_INIT, CURSOR_RESULT])
        summary = rcr.summarize([self.row("job-k"), self.row("job-k-r2")])
        self.assertEqual(260, summary["outside_driver"]["usage"]["input"]["value"])
        self.assertEqual(2, summary["cursor_meter"]["jobs"])
        self.assertEqual(260, summary["cursor_meter"]["usage"]["input"]["value"])
        self.assertIsNone(summary["cursor_meter"]["cost_usd"])
        self.assertFalse(summary["outside_driver"]["cost_applicable"])


# Antigravity logs, in the shapes of the probe records with paths and tool
# lists trimmed. A step_update carries usage on its closing agent_response
# step only; denials are listed on the terminal result and nowhere else.
def agy_usage(input_tokens, output_tokens, thinking=0, cache_read=0):
    return {"input_tokens": input_tokens, "output_tokens": output_tokens,
            "thinking_tokens": thinking, "cache_read_tokens": cache_read,
            "total_tokens": input_tokens + output_tokens}


def agy_step(index, step_type, state="DONE", **extra):
    return {"event": "step_update", "step_update": {
        "conversation_id": "c-1", "step_index": index, "state": state,
        "step_type": step_type, **extra}}


def agy_result(usage, status="SUCCESS", **extra):
    return {"event": "result", "result": {
        "conversation_id": "c-1", "status": status, "response": "", "usage": usage, **extra}}


AGY_INIT = {"event": "init", "conversation_id": "c-1", "init": {
    "model": "gemini-3.8-flash-low", "cwd": "<repo>", "tools": ["run_command"],
    "permission_mode": "always-proceed"}}
# P3's shape, and P0's: two steps close with usage, and a tool step that was
# denied still ends DONE with no error.
AGY_STEPS = [
    AGY_INIT,
    agy_step(0, "user_input"),
    agy_step(1, "agent_response", usage=agy_usage(100, 10, thinking=4, cache_read=60)),
    agy_step(2, "tool", tool_name="write_to_file",
             tool_info={"name": "write_to_file", "parameters": {"TargetFile": "<repo>/a.txt"}}),
    agy_step(3, "agent_response", usage=agy_usage(30, 5, thinking=2, cache_read=0)),
]
AGY_DENIED = [*AGY_STEPS, agy_result(
    agy_usage(130, 15, thinking=6, cache_read=60),
    denied_actions=[{"action": "write_file", "display_name": "WriteToFile"},
                    {"action": "command", "display_name": "RunCommand"}])]
# RPARENT, then RSAME: the round's own steps used 12,143 input tokens, but its
# result reports 23,989, the whole conversation (11,846 + 12,143).
AGY_PARENT = [AGY_INIT,
              agy_step(1, "agent_response", usage=agy_usage(11846, 1)),
              agy_result(agy_usage(11846, 1))]
AGY_RESUME = [AGY_INIT,
              agy_step(2, "user_input"),
              agy_step(3, "system_message", duration_seconds=0.000285),
              agy_step(4, "agent_response", usage=agy_usage(12143, 99, thinking=90)),
              agy_result(agy_usage(23989, 100, thinking=90))]
# MUNKNOWN: a launch rejection writes one result, with an empty conversation id.
AGY_REJECTED = [{"event": "result", "result": {
    "conversation_id": "", "status": "ERROR", "response": "",
    "error": "invalid model selection (--model \"no-such-model-xyz\")",
    "duration_seconds": 0, "num_turns": 0, "usage": agy_usage(0, 0)}}]


class AntigravityFoldTests(unittest.TestCase):
    def test_tokens_are_the_step_sum_and_reasoning_is_known(self):
        folded = rcr.fold_usage(AGY_DENIED, "antigravity")
        self.assertEqual({"input": 130, "cache_read": 60, "cache_write": None,
                          "output": 15, "reasoning": 6}, folded["usage"])
        self.assertIsNone(folded["cost_usd"])
        self.assertEqual([], folded["models"])
        self.assertEqual({key: None for key in rcr.CREDITS}, folded["credits"])

    def test_an_antigravity_resume_counts_only_its_own_steps(self):
        """RSAME: result.usage is cumulative over the conversation, so the round
        reads its own steps and the chain total is the parent plus the round."""
        parent = rcr.fold_usage(AGY_PARENT, "antigravity")["usage"]
        round_ = rcr.fold_usage(AGY_RESUME, "antigravity")["usage"]
        self.assertEqual((12143, 99, 90), (round_["input"], round_["output"], round_["reasoning"]))
        self.assertNotEqual(23989, round_["input"])
        self.assertEqual(23989, parent["input"] + round_["input"])
        self.assertEqual(100, parent["output"] + round_["output"])

    def test_an_antigravity_job_without_result_has_unknown_usage(self):
        for events in (AGY_STEPS, [AGY_INIT], []):
            folded = rcr.fold_usage(events, "antigravity")
            self.assertEqual({c: None for c in rcr.COUNTERS}, folded["usage"])
            self.assertIsNone(folded["denials"])

    def test_a_launch_rejection_is_a_measured_zero_with_no_denials(self):
        folded = rcr.fold_usage(AGY_REJECTED, "antigravity")
        self.assertEqual({"input": 0, "cache_read": 0, "cache_write": None,
                          "output": 0, "reasoning": 0}, folded["usage"])
        self.assertEqual(0, folded["denials"])

    def test_antigravity_denials_come_from_the_result_list(self):
        self.assertEqual(2, rcr.fold_usage(AGY_DENIED, "antigravity")["denials"])
        # A clean run omits the key, and a tool step in the ERROR state (P2R) is
        # not a denial by itself: only the list counts.
        errored = agy_step(2, "tool", state="ERROR", tool_name="write_to_file", tool_info={
            "name": "write_to_file", "error": {"type": "TOOL_ERROR", "message": "denied"}})
        clean = [*AGY_STEPS[:3], errored, agy_result(agy_usage(130, 15))]
        self.assertEqual(0, rcr.fold_usage(clean, "antigravity")["denials"])

    def test_an_unexpected_antigravity_shape_is_skipped(self):
        odd = [None, "text", [], 7,
               {"event": "step_update", "step_update": None},
               {"event": "step_update", "step_update": "text"},
               agy_step(1, "agent_response", usage="lots"),
               agy_step(2, "agent_response", usage=[1, 2]),
               agy_step(3, "agent_response", usage={"input_tokens": "5", "output_tokens": True}),
               agy_step(4, "agent_response", usage=agy_usage(30, 5)),
               {"event": "result", "result": "done"}]
        folded = rcr.fold_usage(odd, "antigravity")
        self.assertEqual(30, folded["usage"]["input"])
        self.assertEqual(5, folded["usage"]["output"])
        self.assertEqual(0, folded["denials"])
        for denied in (None, "WriteToFile", {"display_name": "WriteToFile"}):
            events = [agy_result(agy_usage(1, 1), denied_actions=denied)]
            self.assertEqual(0, rcr.fold_usage(events, "antigravity")["denials"])

    def test_no_log_is_read_by_another_backends_parser(self):
        """R7.4: the backend decides the parser, in both directions."""
        for backend in ("codex", "claude", "copilot", "cursor"):
            folded = rcr.fold_usage(AGY_DENIED, backend)
            self.assertEqual({c: None for c in rcr.COUNTERS}, folded["usage"], backend)
            self.assertIn(folded["denials"], (None, 0), backend)
        for foreign in ([CODEX_TURN], [CLAUDE_RESULT], [CURSOR_REJECTED, CURSOR_RESULT],
                        [COPILOT_DENIAL]):
            folded = rcr.fold_usage(foreign, "antigravity")
            self.assertEqual({c: None for c in rcr.COUNTERS}, folded["usage"])
            self.assertIsNone(folded["denials"])


class AntigravityJobRowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def write_job(self, job_id, meta, events=(), exit_code="0"):
        job = self.tmp / ".handoff" / "jobs" / job_id
        job.mkdir(parents=True)
        (job / "meta").write_text(meta)
        (job / "exit_code").write_text(exit_code + "\n")
        (job / "log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))

    def row(self, job_id):
        return rcr.job_row(self.tmp, {"job_id": job_id, "backend": "antigravity",
                                      "running": False})

    def test_the_model_column_is_the_slug_from_meta_not_the_log(self):
        self.write_job("job-g", "backend=antigravity\nmodel=claude-sonnet-4-6\n", AGY_STEPS)
        self.write_job("job-g-r2", "backend=antigravity\nmodel=inherit\nparent=job-g\n", AGY_STEPS)
        self.assertEqual("claude-sonnet-4-6", self.row("job-g")["model"])
        self.assertEqual("claude-sonnet-4-6", self.row("job-g-r2")["model"])

    def test_a_parent_and_its_fix_round_sum_their_own_steps_and_carry_no_cost(self):
        self.write_job("job-g", "backend=antigravity\nmodel=gemini-3.8-flash-low\n", AGY_PARENT)
        self.write_job("job-g-r2", "backend=antigravity\nmodel=gemini-3.8-flash-low\n"
                       "parent=job-g\nresumed_session=c-1\n", AGY_RESUME)
        summary = rcr.summarize([self.row("job-g"), self.row("job-g-r2")])
        for figure in ("antigravity_meter", "outside_driver"):
            self.assertEqual(23989, summary[figure]["usage"]["input"]["value"], figure)
            self.assertEqual(100, summary[figure]["usage"]["output"]["value"], figure)
            self.assertEqual(90, summary[figure]["usage"]["reasoning"]["value"], figure)
        self.assertEqual(2, summary["antigravity_meter"]["jobs"])
        self.assertIsNone(summary["antigravity_meter"]["cost_usd"])
        self.assertFalse(summary["outside_driver"]["cost_applicable"])
        # Cache writes are not reported, so that column stays unknown.
        self.assertIsNone(summary["antigravity_meter"]["usage"]["cache_write"]["value"])

    def test_a_job_with_no_log_or_no_result_is_unknown_not_zero(self):
        self.write_job("job-cut", "backend=antigravity\nmodel=m\n", AGY_STEPS, exit_code="143")
        self.write_job("job-none", "backend=antigravity\nmodel=m\n", exit_code="1")
        for job_id in ("job-cut", "job-none"):
            row = self.row(job_id)
            self.assertEqual({c: None for c in rcr.COUNTERS}, row["usage"], job_id)
            self.assertIsNone(row["denials"], job_id)

    def test_a_launch_rejection_row_is_failed_with_zero_tokens(self):
        self.write_job("job-bad", "backend=antigravity\nmodel=no-such-model-xyz\n",
                       AGY_REJECTED, exit_code="1")
        row = self.row("job-bad")
        self.assertEqual(("FAILED", 0, 0), (row["state"], row["usage"]["input"], row["denials"]))
        self.assertEqual("no-such-model-xyz", row["model"])


class FiveBackendRoundTripTests(unittest.TestCase):
    def test_one_job_per_backend_makes_a_receipt_both_readers_accept(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        started = datetime.now(timezone.utc) - timedelta(minutes=30)
        backends = ("codex", "claude", "copilot", "cursor", "antigravity")
        for offset, backend in enumerate(backends):
            job = tmp / ".handoff" / "jobs" / f"job-{backend}"
            job.mkdir(parents=True)
            submitted = (started + timedelta(minutes=offset + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (job / "meta").write_text(
                f"backend={backend}\nmodel=m\nrole=fast_worker\nlabel=l\nsubmitted_at={submitted}\n")
            (job / "exit_code").write_text("0\n")
        # `none` is refused while a session variable is set, so say none is:
        # the result must be the same inside Claude Code, inside Codex, and in CI.
        env = {key: value for key, value in os.environ.items()
               if key not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID")}
        made = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "make-receipt.py"), "--repo", str(tmp),
             "--phase", "delegated implementation", "--claude-session", "none",
             "--checks", "unittest", "--codex-jobs", "1", "--cc-jobs", "1",
             "--copilot-jobs", "1", "--cursor-jobs", "1", "--antigravity-jobs", "1",
             "--started-at", started.strftime("%Y-%m-%dT%H:%M:%SZ"),
             "--roles-used", '[{"role":"fast_worker","host":"antigravity","model":"m",'
                             '"effort":"model","verified":false}]'],
            capture_output=True, text=True, check=False, env=env)
        self.assertEqual(0, made.returncode, made.stderr)
        receipt = next((tmp / ".handoff" / "sessions" / "none").glob("receipt-*.md"))
        checked = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate-receipt.py"), str(receipt)],
            capture_output=True, text=True, check=False)
        self.assertEqual(0, checked.returncode, checked.stdout)
        loaded = rcr.load_receipt(receipt.read_text(encoding="utf-8"), tmp)
        self.assertEqual(list(backends), [job["backend"] for job in loaded["jobs"]])
        for field in ("codex_jobs", "cc_jobs", "copilot_jobs", "cursor_jobs", "antigravity_jobs"):
            self.assertEqual("1", loaded["fields"][field])
        # The renderer accepts the receipt it was handed, end to end.
        rendered = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "render-cost-receipt.py"), str(receipt),
             "--repo", str(tmp), "--no-open"], capture_output=True, text=True, check=False)
        self.assertEqual(0, rendered.returncode, rendered.stderr)
        # The cost receipt lands beside the receipt it was rendered from.
        self.assertEqual(
            [f"cost-receipt-{receipt.stem.removeprefix('receipt-')}.html",
             f"cost-receipt-{receipt.stem.removeprefix('receipt-')}.md", receipt.name],
            sorted(p.name for p in receipt.parent.iterdir()))


class CopilotFoldTests(unittest.TestCase):
    def test_tokens_come_from_token_details_and_model_metrics(self):
        folded = rcr.fold_usage([], "copilot", COPILOT_PARENT_USAGE)
        self.assertEqual(folded["usage"]["input"], 587)
        self.assertEqual(folded["usage"]["cache_read"], 31744)
        self.assertEqual(folded["usage"]["output"], 80)
        self.assertEqual(folded["usage"]["reasoning"], 0)
        self.assertEqual(folded["models"], ["mai-code-1.1-flash"])

    def test_a_copilot_job_reports_no_usd(self):
        self.assertIsNone(rcr.fold_usage([], "copilot", COPILOT_PARENT_USAGE)["cost_usd"])

    def test_credits_are_the_per_invocation_model_metrics(self):
        folded = rcr.fold_usage([], "copilot", COPILOT_RESUME_USAGE)
        # NOT the cumulative top-level 130944000.
        self.assertEqual(folded["credits"]["nano_aiu"], 46116000)
        self.assertEqual(folded["credits"]["premium_requests"], 1)

    def test_tokens_sum_across_a_parent_and_its_fix_round_credits_do_not(self):
        """Probe-log 11. Tokens are per invocation, so they add. The top-level
        credit meter is cumulative, so adding it double-counts the parent."""
        parent = rcr.fold_usage([], "copilot", COPILOT_PARENT_USAGE)
        resume = rcr.fold_usage([], "copilot", COPILOT_RESUME_USAGE)
        self.assertEqual(parent["usage"]["input"] + resume["usage"]["input"], 818)

        session_total = parent["credits"]["nano_aiu"] + resume["credits"]["nano_aiu"]
        self.assertEqual(session_total, COPILOT_RESUME_USAGE["totalNanoAiu"])
        self.assertNotEqual(
            session_total,
            COPILOT_PARENT_USAGE["totalNanoAiu"] + COPILOT_RESUME_USAGE["totalNanoAiu"])

    def test_absent_usage_file_is_unknown(self):
        folded = rcr.fold_usage([], "copilot", None)
        self.assertEqual(set(folded["usage"].values()), {None})
        self.assertIsNone(folded["credits"]["nano_aiu"])
        self.assertIsNone(folded["credits"]["premium_requests"])

    def test_a_zeroed_usage_file_is_a_measured_zero_not_unknown(self):
        folded = rcr.fold_usage([], "copilot", COPILOT_ZEROED_USAGE)
        self.assertEqual(folded["usage"]["input"], 0)
        self.assertEqual(folded["credits"]["nano_aiu"], 0)
        self.assertEqual(folded["credits"]["premium_requests"], 0)

    def test_denials_are_counted_from_the_typed_event(self):
        folded = rcr.fold_usage([COPILOT_DENIAL, COPILOT_OK_TOOL, COPILOT_DENIAL],
                                "copilot", COPILOT_PARENT_USAGE)
        self.assertEqual(folded["denials"], 2)

    def test_denials_are_counted_even_with_no_usage_file(self):
        self.assertEqual(rcr.fold_usage([COPILOT_DENIAL], "copilot", None)["denials"], 1)

    def test_a_copilot_result_event_is_not_read_as_a_claude_one(self):
        """Copilot's terminal event is also type "result", with a different
        payload. The backend decides the parser, never the event shape."""
        copilot_result = {"type": "result", "sessionId": "s1", "exitCode": 0,
                          "usage": {"premiumRequests": 1}}
        folded = rcr.fold_usage([copilot_result], "copilot", None)
        self.assertEqual(set(folded["usage"].values()), {None})
        self.assertIsNone(folded["cost_usd"])


class CopilotJobRowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def write(self, job_id, usage=None, events=()):
        job = self.tmp / ".handoff" / "jobs" / job_id
        job.mkdir(parents=True)
        (job / "meta").write_text("backend=copilot\nmodel=mai-code-1.1-flash\n"
                                  "role=fast_worker\nlabel=impl\n")
        (job / "exit_code").write_text("0\n")
        if usage is not None:
            (job / "usage.json").write_text(json.dumps(usage))
        if events:
            (job / "log.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
        return {"job_id": job_id, "backend": "copilot", "running": False}

    def test_row_carries_tokens_credits_and_denials(self):
        row = rcr.job_row(self.tmp, self.write("job-cp", COPILOT_PARENT_USAGE,
                                               [COPILOT_DENIAL]))
        self.assertEqual(row["usage"]["input"], 587)
        self.assertEqual(row["premium_requests"], 1)
        self.assertEqual(row["nano_aiu"], 84828000)
        self.assertEqual(row["denials"], 1)
        self.assertEqual(row["model"], "mai-code-1.1-flash")

    def test_missing_usage_file_leaves_the_credits_unknown(self):
        row = rcr.job_row(self.tmp, self.write("job-killed"))
        self.assertIsNone(row["nano_aiu"])
        self.assertIsNone(row["usage"]["input"])

    def test_a_corrupt_usage_file_is_unknown_not_a_crash(self):
        job = self.write("job-bad", COPILOT_PARENT_USAGE)
        (self.tmp / ".handoff" / "jobs" / "job-bad" / "usage.json").write_text('{"tok')
        self.assertIsNone(rcr.job_row(self.tmp, job)["nano_aiu"])

    def test_a_codex_row_reports_no_credits(self):
        job = self.tmp / ".handoff" / "jobs" / "job-cx"
        job.mkdir(parents=True)
        (job / "meta").write_text("backend=codex\nmodel=m\n")
        (job / "exit_code").write_text("0\n")
        row = rcr.job_row(self.tmp, {"job_id": "job-cx", "backend": "codex",
                                     "running": False})
        self.assertIsNone(row["premium_requests"])
        self.assertIsNone(row["nano_aiu"])


class JobRowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.jobs = self.tmp / ".handoff" / "jobs"

    def write_job(self, job_id, meta_lines, events=(), exit_code="0"):
        job = self.jobs / job_id
        job.mkdir(parents=True)
        (job / "meta").write_text("\n".join(meta_lines) + "\n")
        if events:
            (job / "log.jsonl").write_text(
                "\n".join(json.dumps(e) for e in events) + "\n")
        if exit_code is not None:
            (job / "exit_code").write_text(exit_code + "\n")
        return job

    def test_done_codex_job_row(self):
        self.write_job("job-a", ["backend=codex", "model=gpt-6-astra",
                                 "role=deep_reasoner", "label=spec"], [CODEX_TURN])
        row = rcr.job_row(self.tmp, {"job_id": "job-a", "backend": "codex", "running": False})
        self.assertEqual(row["state"], "DONE")
        self.assertEqual(row["model"], "gpt-6-astra")
        self.assertEqual(row["usage"]["input"], 100)

    def test_no_exit_code_and_no_pid_is_failed_not_running(self):
        self.write_job("job-x", ["backend=codex", "model=m"], exit_code=None)
        row = rcr.job_row(self.tmp, {"job_id": "job-x", "backend": "codex", "running": False})
        self.assertEqual(row["state"], "FAILED")

    def test_cancelled_job(self):
        job = self.write_job("job-c", ["backend=codex", "model=m"], exit_code=None)
        (job / "cancelled").write_text("")
        row = rcr.job_row(self.tmp, {"job_id": "job-c", "backend": "codex", "running": False})
        self.assertEqual(row["state"], "CANCELLED")

    def test_truncated_jsonl_yields_unknown_not_a_crash(self):
        job = self.write_job("job-t", ["backend=codex", "model=m"])
        (job / "log.jsonl").write_text('{"type": "turn.compl')
        row = rcr.job_row(self.tmp, {"job_id": "job-t", "backend": "codex", "running": False})
        self.assertIsNone(row["usage"]["input"])

    def test_model_inherit_resolves_through_parent(self):
        self.write_job("job-p", ["backend=claude", "model=opus"])
        self.write_job("job-p-r2", ["backend=claude", "model=inherit", "parent=job-p"])
        row = rcr.job_row(self.tmp, {"job_id": "job-p-r2", "backend": "claude", "running": False})
        self.assertEqual(row["model"], "opus")

    def test_model_inherit_without_parent_is_named_unresolved(self):
        self.write_job("job-o", ["backend=claude", "model=inherit", "parent=gone"])
        row = rcr.job_row(self.tmp, {"job_id": "job-o", "backend": "claude", "running": False})
        self.assertEqual(row["model"], "inherit (unresolved)")

    def test_job_without_backend_line_is_codex_by_construction(self):
        self.write_job("job-legacy", ["model=m"], [CODEX_TURN])
        row = rcr.job_row(self.tmp, {"job_id": "job-legacy", "backend": "codex", "running": False})
        self.assertEqual(row["usage"]["input"], 100)


from datetime import datetime, timedelta, timezone


def transcript_line(ts: str, tokens: int) -> str:
    return json.dumps({
        "type": "assistant", "timestamp": ts,
        "message": {"model": "claude-opus-5",
                    "usage": {"input_tokens": tokens, "output_tokens": 1}}})


def rollout_line(ts: str, tokens: int, *, model: str = "gpt-6.2-sol",
                 cumulative: int = 0, kind: str = "token_usage_record") -> str:
    """One rollout line: `usage` is that model call's own, `thread_token_usage` cumulative."""
    return json.dumps({
        "timestamp": ts, "type": kind,
        "payload": {"thread_id": "t", "response_id": "r", "model": model,
                    "usage": {"input_tokens": tokens, "cached_input_tokens": 1,
                              "cache_write_input_tokens": 0, "output_tokens": 2,
                              "reasoning_output_tokens": 0, "total_tokens": tokens + 2},
                    "thread_token_usage": {"input_tokens": cumulative}}})


class CodexDriverRowTests(unittest.TestCase):
    """The driver row for a Codex-driven run, read from its rollout."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.codex_home = self.tmp / "codex-home"
        self.rollout = (self.codex_home / "sessions" / "2026" / "12" / "28"
                        / "rollout-2026-12-28T23-08-42-thread-1.jsonl")
        self.rollout.parent.mkdir(parents=True)
        self.interval = (datetime(2026, 12, 28, 15, 39, 0, tzinfo=timezone.utc),
                         datetime(2026, 12, 28, 15, 50, 1, tzinfo=timezone.utc))
        self.env = unittest.mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def write(self, *lines: str, path: Path | None = None) -> Path:
        target = path or self.rollout
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return target

    def test_the_row_sums_only_the_calls_inside_the_interval(self):
        self.write(rollout_line("2026-12-28T15:00:00.000Z", 10),
                   rollout_line("2026-12-28T15:45:00.000Z", 100),
                   rollout_line("2026-12-28T16:30:00.000Z", 1000))
        row = rcr.codex_driver_row("thread-1", self.interval)
        self.assertEqual("measured", row["state"])
        self.assertEqual(100, row["usage"]["input"])
        self.assertEqual(1, row["usage"]["cache_read"])
        self.assertEqual(2, row["usage"]["output"])
        self.assertEqual(["gpt-6.2-sol"], row["models"])
        self.assertIsNone(row["cost_usd"])
        self.assertEqual(rcr.DRIVER_NOTE["measured"], row["note"])

    def test_the_cumulative_totals_are_never_read(self):
        # thread_token_usage grows by the running total; only each call's own
        # usage counts, so the row is 100 + 200 and never 100 + 300.
        self.write(rollout_line("2026-12-28T15:45:00.000Z", 100, cumulative=100),
                   rollout_line("2026-12-28T15:46:00.000Z", 200, cumulative=300))
        self.assertEqual(300, rcr.codex_driver_row("thread-1", self.interval)["usage"]["input"])

    def test_only_token_usage_records_count(self):
        # Other line types carry a usage or info object of their own; counting
        # one would inflate the row.
        self.write(rollout_line("2026-12-28T15:45:00.000Z", 100),
                   rollout_line("2026-12-28T15:46:00.000Z", 999, kind="turn.completed"),
                   json.dumps({"timestamp": "2026-12-28T15:47:00.000Z", "type": "event_msg",
                               "payload": {"type": "token_count", "info": {"total_token_usage":
                                                                           {"input_tokens": 5}}}}))
        self.assertEqual(100, rcr.codex_driver_row("thread-1", self.interval)["usage"]["input"])

    def test_models_are_collected_from_the_records(self):
        self.write(rollout_line("2026-12-28T15:45:00.000Z", 1, model="gpt-6.2-sol"),
                   rollout_line("2026-12-28T15:46:00.000Z", 1, model="gpt-6.2-sol-mini"))
        self.assertEqual(["gpt-6.2-sol", "gpt-6.2-sol-mini"],
                         rcr.codex_driver_row("thread-1", self.interval)["models"])

    def test_a_rollout_with_no_record_in_the_interval_says_so(self):
        self.write(rollout_line("2026-12-28T15:00:00.000Z", 10),
                   rollout_line("2026-12-28T16:30:00.000Z", 1000))
        row = rcr.codex_driver_row("thread-1", self.interval)
        self.assertEqual("unavailable", row["state"])
        self.assertEqual(set(row["usage"].values()), {None})
        self.assertEqual("transcript has no usage record in this run's interval", row["note"])

    def test_no_rollout_for_the_thread_is_unavailable_with_the_existing_note(self):
        row = rcr.codex_driver_row("thread-absent", self.interval)
        self.assertEqual("unavailable", row["state"])
        self.assertEqual(rcr.DRIVER_NOTE["unavailable"], row["note"])

    def test_the_interval_is_read_from_the_rollouts_directory_it_finds(self):
        # CODEX_HOME is read at call time, so a second home answers for itself.
        other_home = self.tmp / "other-home"
        other = (other_home / "sessions" / "2026" / "12" / "28"
                 / "rollout-2026-12-28T23-08-42-thread-1.jsonl")
        other.parent.mkdir(parents=True)
        self.write(rollout_line("2026-12-28T15:45:00.000Z", 7), path=other)
        with unittest.mock.patch.dict(os.environ, {"CODEX_HOME": str(other_home)}):
            self.assertEqual(7, rcr.codex_driver_row("thread-1", self.interval)["usage"]["input"])

    def test_the_default_home_is_codex_under_the_users_home(self):
        # ~/.codex when CODEX_HOME is unset.
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("CODEX_HOME", None)
            self.assertEqual(Path.home() / ".codex" / "sessions",
                             rcr.codex_rollouts_root())

    def test_an_unreadable_line_is_skipped_and_counted(self):
        self.write(rollout_line("2026-12-28T15:45:00.000Z", 100),
                   "{not json",
                   rollout_line("2026-12-28T15:46:00.000Z", 50))
        row = rcr.codex_driver_row("thread-1", self.interval)
        self.assertEqual(150, row["usage"]["input"])
        self.assertEqual("measured", row["state"])
        self.assertEqual(rcr.DRIVER_NOTE["measured"]
                         + "; 1 unreadable line(s) skipped, so the counts may be low",
                         row["note"])

    def test_a_usage_record_with_a_bad_field_is_unreadable_not_fatal(self):
        """A damaged record must not crash either evidence view.

        Each of these is a complete line that is a `token_usage_record` but
        carries a field of the wrong type. The row skips it and counts it, and
        the good records beside it still count.
        """
        good = rollout_line("2026-12-28T15:45:00.000Z", 100)
        damaged = {
            "timestamp with no timezone": {
                "timestamp": "2026-12-28T15:46:00.000000", "type": "token_usage_record",
                "payload": {"model": "gpt-6.2-sol", "usage": {"input_tokens": 50}}},
            "timestamp not a string": {
                "timestamp": 1782921600, "type": "token_usage_record",
                "payload": {"model": "gpt-6.2-sol", "usage": {"input_tokens": 50}}},
            "model not a string": {
                "timestamp": "2026-12-28T15:46:00.000Z", "type": "token_usage_record",
                "payload": {"model": ["gpt-6.2-sol"], "usage": {"input_tokens": 50}}},
            "usage not an object": {
                "timestamp": "2026-12-28T15:46:00.000Z", "type": "token_usage_record",
                "payload": {"model": "gpt-6.2-sol", "usage": 50}},
            "counter not a number": {
                "timestamp": "2026-12-28T15:46:00.000Z", "type": "token_usage_record",
                "payload": {"model": "gpt-6.2-sol",
                            "usage": {"input_tokens": "50", "output_tokens": 2}}},
            "counter a boolean": {
                "timestamp": "2026-12-28T15:46:00.000Z", "type": "token_usage_record",
                "payload": {"model": "gpt-6.2-sol",
                            "usage": {"input_tokens": True, "output_tokens": 2}}},
        }
        for name, event in damaged.items():
            with self.subTest(damage=name):
                self.write(good, json.dumps(event),
                           rollout_line("2026-12-28T15:47:00.000Z", 10))
                row = rcr.codex_driver_row("thread-1", self.interval)
                self.assertEqual(110, row["usage"]["input"], row["note"])
                self.assertEqual(rcr.DRIVER_NOTE["measured"]
                                 + "; 1 unreadable line(s) skipped, so the counts may be low",
                                 row["note"])

    def test_a_record_with_no_model_is_still_counted(self):
        # Only the counters have to be present; a missing model is not damage.
        self.write(json.dumps({"timestamp": "2026-12-28T15:45:00.000Z",
                               "type": "token_usage_record",
                               "payload": {"usage": {"input_tokens": 100}}}))
        row = rcr.codex_driver_row("thread-1", self.interval)
        self.assertEqual(100, row["usage"]["input"])
        self.assertEqual([], row["models"])
        self.assertEqual(rcr.DRIVER_NOTE["measured"], row["note"])

    def test_nothing_counted_keeps_the_damage_in_the_note(self):
        # Damage is the reason there is no record to count, so the note must
        # say both: nothing usable in the interval, and how many lines were lost.
        self.write(rollout_line("2026-12-28T16:30:00.000Z", 1000),
                   "{not json",
                   json.dumps({"timestamp": "2026-12-28T15:46:00.000000",
                               "type": "token_usage_record",
                               "payload": {"model": "gpt-6.2-sol",
                                           "usage": {"input_tokens": 50}}}))
        row = rcr.codex_driver_row("thread-1", self.interval)
        self.assertEqual("unavailable", row["state"])
        self.assertEqual(set(row["usage"].values()), {None})
        self.assertEqual("transcript has no usage record in this run's interval; "
                         "2 unreadable line(s) skipped", row["note"])

    def test_an_unterminated_last_line_is_a_write_in_progress_not_unreadable(self):
        # The driver is appending to the rollout as the row is read.
        self.write(rollout_line("2026-12-28T15:45:00.000Z", 100))
        with self.rollout.open("a", encoding="utf-8") as handle:
            handle.write('{"timestamp":"2026-12-28T15:46:00.000Z","type":"token_usa')
        row = rcr.codex_driver_row("thread-1", self.interval)
        self.assertEqual(100, row["usage"]["input"])
        self.assertEqual(rcr.DRIVER_NOTE["measured"], row["note"])

    def test_the_session_id_is_a_literal_not_a_glob(self):
        self.write(rollout_line("2026-12-28T15:45:00.000Z", 100))
        self.assertEqual("unavailable", rcr.codex_driver_row("thread-*", self.interval)["state"])

    def test_a_plain_and_a_compressed_copy_are_counted_once(self):
        # Both copies are readable and hold different numbers, so a reader that
        # counted both would answer 1100. Through the fake `zstd`, the plain
        # copy wins and the compressed one is never read.
        self.fake_zstd()
        self.write(rollout_line("2026-12-28T15:45:00.000Z", 100))
        compressed = self.rollout.with_name(self.rollout.name + ".zst")
        compressed.write_text(rollout_line("2026-12-28T15:45:00.000Z", 1000), encoding="utf-8")
        row = rcr.codex_driver_row("thread-1", self.interval)
        self.assertEqual(100, row["usage"]["input"])
        # The compressed copy is not even opened: no damage is reported either.
        self.assertEqual(rcr.DRIVER_NOTE["measured"], row["note"])

    def test_the_plain_copy_wins_when_it_is_the_only_one_zstd_could_read(self):
        # The mirror case: with no plain copy, the compressed one is read and
        # its numbers count, so the precedence is what decides and not a filter.
        self.fake_zstd()
        compressed = self.rollout.with_name(self.rollout.name + ".zst")
        compressed.write_text(rollout_line("2026-12-28T15:45:00.000Z", 1000), encoding="utf-8")
        row = rcr.codex_driver_row("thread-1", self.interval)
        self.assertEqual("measured", row["state"])
        self.assertEqual(1000, row["usage"]["input"])

    def test_a_compressed_rollout_without_zstd_says_so(self):
        compressed = self.rollout.with_name(self.rollout.name + ".zst")
        compressed.write_bytes(b"\x28\xb5\x2f\xfd")
        with unittest.mock.patch.object(rcr.shutil, "which", return_value=None):
            row = rcr.codex_driver_row("thread-1", self.interval)
        self.assertEqual("compressed", row["state"])
        self.assertEqual("transcript is compressed (.jsonl.zst); install zstd to read it",
                         row["note"])
        self.assertEqual(set(row["usage"].values()), {None})

    def test_a_compressed_rollout_zstd_cannot_read_says_so(self):
        compressed = self.rollout.with_name(self.rollout.name + ".zst")
        compressed.write_bytes(b"\x28\xb5\x2f\xfd damaged")
        with unittest.mock.patch.object(rcr.shutil, "which", return_value="/usr/bin/zstd"), \
                unittest.mock.patch.object(rcr.subprocess, "run",
                                           return_value=unittest.mock.Mock(returncode=1, stdout=b"")):
            row = rcr.codex_driver_row("thread-1", self.interval)
        self.assertEqual("compressed", row["state"])
        self.assertEqual("transcript is compressed (.jsonl.zst) and zstd could not read it",
                         row["note"])

    def fake_zstd(self):
        """A `zstd` on PATH that prints the file's bytes, so this runs everywhere.

        The reader asks it for `-dc <path>` and nothing else, so the fake has no
        more to do than print the last argument.
        """
        folder = self.tmp / "bin"
        folder.mkdir(exist_ok=True)
        script = folder / "zstd"
        script.write_text("#!/bin/sh\nfor last; do :; done\ncat \"$last\"\n", encoding="utf-8")
        script.chmod(0o755)
        environment = unittest.mock.patch.dict(
            os.environ, {"PATH": str(folder) + os.pathsep + os.environ.get("PATH", "")})
        environment.start()
        self.addCleanup(environment.stop)
        return script

    def test_a_compressed_rollout_is_read_through_zstd(self):
        self.fake_zstd()
        plain = self.write(rollout_line("2026-12-28T15:45:00.000Z", 100))
        compressed = plain.with_name(plain.name + ".zst")
        compressed.write_bytes(plain.read_bytes())
        plain.unlink()
        row = rcr.codex_driver_row("thread-1", self.interval)
        self.assertEqual("measured", row["state"])
        self.assertEqual(100, row["usage"]["input"])
        self.assertEqual(["gpt-6.2-sol"], row["models"])

    def test_driver_transcripts_lists_the_rollout_for_each_driver(self):
        self.write(rollout_line("2026-12-28T15:45:00.000Z", 100))
        self.assertEqual([self.rollout], rcr.driver_transcripts("codex", "thread-1"))
        self.assertEqual([], rcr.driver_transcripts("none", "thread-1"))
        projects = self.tmp / "projects"
        (projects / "slug").mkdir(parents=True)
        (projects / "slug" / "sid-1.jsonl").write_text("")
        with unittest.mock.patch.object(rcr, "DEFAULT_PROJECTS", projects):
            self.assertEqual([projects / "slug" / "sid-1.jsonl"],
                             rcr.driver_transcripts("claude", "sid-1"))


class IntervalTests(unittest.TestCase):
    def test_parse_duration(self):
        self.assertEqual(rcr.parse_duration("74min 05sec"), 74 * 60 + 5)
        self.assertEqual(rcr.parse_duration("0min 00sec"), 0)

    def test_saved_receipt_name_yields_an_interval(self):
        path = Path("/x/.handoff/sessions/20260908_abc123/receipt-20260908T155001Z.md")
        start, end = rcr.run_interval(path, "11min 01sec")
        self.assertEqual(end, datetime(2026, 9, 8, 15, 50, 1, tzinfo=timezone.utc))
        self.assertEqual((end - start).total_seconds(), 661)

    def test_unstamped_input_has_no_interval(self):
        self.assertIsNone(rcr.run_interval(Path("/x/notes.md"), "11min 01sec"))


class DriverRowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.projects = self.tmp / "projects"
        (self.projects / "slug").mkdir(parents=True)
        self.path = self.projects / "slug" / "sid-1.jsonl"
        self.path.write_text("\n".join([
            transcript_line("2026-09-08T15:00:00.000Z", 10),   # before
            transcript_line("2026-09-08T15:45:00.000Z", 100),  # inside
            transcript_line("2026-09-08T16:30:00.000Z", 1000),  # after
        ]) + "\n")
        self.interval = (datetime(2026, 9, 8, 15, 39, 0, tzinfo=timezone.utc),
                         datetime(2026, 9, 8, 15, 50, 1, tzinfo=timezone.utc))

    def test_interval_scopes_the_row(self):
        row = rcr.driver_row("sid-1", self.interval, self.projects)
        self.assertEqual(row["state"], "measured")
        self.assertEqual(row["usage"]["input"], 100)
        self.assertEqual(row["models"], ["claude-opus-5"])
        self.assertIsNone(row["cost_usd"])

    def test_transcript_growth_after_the_receipt_does_not_change_the_row(self):
        before = rcr.driver_row("sid-1", self.interval, self.projects)
        with self.path.open("a") as handle:
            handle.write(transcript_line("2026-09-08T17:00:00.000Z", 9999) + "\n")
        self.assertEqual(rcr.driver_row("sid-1", self.interval, self.projects), before)

    def test_two_intervals_in_one_session_give_different_rows(self):
        later = (datetime(2026, 9, 8, 16, 0, 0, tzinfo=timezone.utc),
                 datetime(2026, 9, 8, 17, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(rcr.driver_row("sid-1", later, self.projects)["usage"]["input"], 1000)

    def test_no_interval_is_unscoped_and_totals_the_session(self):
        row = rcr.driver_row("sid-1", None, self.projects)
        self.assertEqual(row["state"], "unscoped")
        self.assertEqual(row["usage"]["input"], 1110)

    def test_missing_transcript_is_unavailable(self):
        row = rcr.driver_row("sid-absent", self.interval, self.projects)
        self.assertEqual(row["state"], "unavailable")
        self.assertEqual(set(row["usage"].values()), {None})

    def test_session_id_is_a_literal_not_a_glob(self):
        row = rcr.driver_row("sid-*", self.interval, self.projects)
        self.assertEqual(row["state"], "unavailable")


def row(job_id, backend, input_tokens, cost=None, state="DONE", denials=None,
        premium_requests=None, nano_aiu=None):
    usage = {c: None for c in rcr.COUNTERS}
    usage["input"] = input_tokens
    return {"job_id": job_id, "label": "", "role": "", "backend": backend,
            "model": "m", "state": state, "usage": usage, "cost_usd": cost,
            "denials": denials, "models": [], "repeated": False,
            "premium_requests": premium_requests, "nano_aiu": nano_aiu}


class SummaryTests(unittest.TestCase):
    def test_denials_sum_across_claude_copilot_and_cursor_jobs(self):
        summary = rcr.summarize([row("a", "claude", 1, denials=1),
                                 row("b", "copilot", 1, denials=2),
                                 row("c", "cursor", 1, denials=3)])
        self.assertEqual(6, summary["denials"])

    def test_denials_sum_across_all_four_reporting_backends(self):
        summary = rcr.summarize([row("a", "claude", 1, denials=1),
                                 row("b", "copilot", 1, denials=2),
                                 row("c", "cursor", 1, denials=3),
                                 row("d", "antigravity", 1, denials=4)])
        self.assertEqual(10, summary["denials"])

    def test_an_antigravity_job_with_unknown_denials_adds_none(self):
        self.assertIsNone(rcr.summarize([row("a", "antigravity", 1, denials=None)])["denials"])
        self.assertEqual(0, rcr.summarize([row("a", "antigravity", 1, denials=0)])["denials"])

    def test_a_run_without_antigravity_has_no_antigravity_jobs(self):
        self.assertEqual(0, rcr.summarize([row("a", "codex", 1)])["antigravity_meter"]["jobs"])

    def test_the_antigravity_figure_counts_only_antigravity_jobs(self):
        summary = rcr.summarize([row("a", "codex", 100), row("g", "antigravity", 130)])
        self.assertEqual(130, summary["antigravity_meter"]["usage"]["input"]["value"])
        self.assertEqual(1, summary["antigravity_meter"]["jobs"])
        self.assertEqual(230, summary["outside_driver"]["usage"]["input"]["value"])
        self.assertEqual(0, summary["cursor_meter"]["jobs"])
        self.assertIsNone(summary["antigravity_meter"]["cost_usd"])
        self.assertFalse(summary["outside_driver"]["cost_applicable"])

    def test_a_run_without_cursor_has_no_cursor_jobs(self):
        self.assertEqual(0, rcr.summarize([row("a", "codex", 1)])["cursor_meter"]["jobs"])

    def test_the_cursor_figure_counts_only_cursor_jobs(self):
        summary = rcr.summarize([row("a", "codex", 100), row("c", "cursor", 130)])
        self.assertEqual(130, summary["cursor_meter"]["usage"]["input"]["value"])
        self.assertEqual(230, summary["outside_driver"]["usage"]["input"]["value"])

    def test_codex_jobs_appear_in_both_figures(self):
        summary = rcr.summarize([row("a", "codex", 100), row("b", "claude", 10, cost=2.5)])
        self.assertEqual(summary["codex_subscription"]["usage"]["input"]["value"], 100)
        self.assertEqual(summary["codex_subscription"]["jobs"], 1)
        self.assertEqual(summary["outside_driver"]["usage"]["input"]["value"], 110)
        self.assertEqual(summary["outside_driver"]["jobs"], 2)

    def test_codex_figure_never_carries_a_cost(self):
        summary = rcr.summarize([row("a", "codex", 100)])
        self.assertIsNone(summary["codex_subscription"]["cost_usd"])

    def test_cost_is_the_sum_of_claude_jobs_only_and_unrounded(self):
        summary = rcr.summarize([row("a", "codex", 1),
                                 row("b", "claude", 1, cost=6.633623999999999)])
        self.assertEqual(summary["outside_driver"]["cost_usd"], 6.633623999999999)

    def test_the_two_figures_are_not_addends(self):
        summary = rcr.summarize([row("a", "codex", 100), row("b", "claude", 10)])
        combined = (summary["codex_subscription"]["usage"]["input"]["value"]
                    + summary["outside_driver"]["usage"]["input"]["value"])
        self.assertNotEqual(summary["outside_driver"]["usage"]["input"]["value"], combined)

    def test_an_unmeasured_row_marks_the_column_incomplete(self):
        summary = rcr.summarize([row("a", "codex", 100),
                                 row("b", "codex", None, state="RUNNING")])
        column = summary["codex_subscription"]["usage"]["input"]
        self.assertEqual(column["value"], 100)
        self.assertFalse(column["complete"])
        self.assertEqual((column["measured"], column["total"]), (1, 2))

    def test_a_fully_measured_column_is_complete(self):
        column = rcr.summarize([row("a", "codex", 100)])["codex_subscription"]["usage"]["input"]
        self.assertTrue(column["complete"])

    def test_missing_cost_on_a_claude_job_marks_cost_incomplete(self):
        summary = rcr.summarize([row("b", "claude", 1, cost=None)])
        self.assertFalse(summary["outside_driver"]["cost_complete"])

    def test_denials_sum_across_claude_jobs(self):
        summary = rcr.summarize([row("b", "claude", 1, denials=11),
                                 row("c", "claude", 1, denials=2)])
        self.assertEqual(summary["denials"], 13)

    def test_credit_figure_sums_the_per_invocation_readings(self):
        summary = rcr.summarize([
            row("job-cp", "copilot", 587, premium_requests=1, nano_aiu=84828000),
            row("job-cp-r2", "copilot", 231, premium_requests=1, nano_aiu=46116000)])
        credits = summary["copilot_credits"]
        self.assertEqual(credits["jobs"], 2)
        self.assertEqual(credits["nano_aiu"]["value"], 130944000)
        self.assertEqual(credits["premium_requests"]["value"], 2)
        self.assertTrue(credits["nano_aiu"]["complete"])

    def test_an_unread_copilot_job_marks_the_credit_column_incomplete(self):
        summary = rcr.summarize([
            row("job-cp", "copilot", 587, premium_requests=1, nano_aiu=84828000),
            row("job-dead", "copilot", None, state="FAILED")])
        column = summary["copilot_credits"]["nano_aiu"]
        self.assertEqual(column["value"], 84828000)
        self.assertFalse(column["complete"])

    def test_a_run_without_copilot_has_no_credit_jobs(self):
        self.assertEqual(rcr.summarize([row("a", "codex", 1)])["copilot_credits"]["jobs"], 0)

    def test_a_copilot_job_contributes_no_usd(self):
        summary = rcr.summarize([row("job-cp", "copilot", 587, nano_aiu=1)])
        self.assertFalse(summary["outside_driver"]["cost_applicable"])
        self.assertIsNone(summary["outside_driver"]["cost_usd"])

    def test_denials_sum_across_claude_and_copilot_jobs(self):
        summary = rcr.summarize([row("b", "claude", 1, denials=11),
                                 row("c", "copilot", 1, denials=2)])
        self.assertEqual(summary["denials"], 13)

    def test_denials_are_none_when_no_claude_job_reported_any(self):
        self.assertIsNone(rcr.summarize([row("a", "codex", 1)])["denials"])

    def test_codex_only_run_has_no_applicable_cost(self):
        summary = rcr.summarize([row("a", "codex", 100)])
        self.assertFalse(summary["outside_driver"]["cost_applicable"])

    def test_a_claude_job_makes_the_cost_applicable_even_when_unread(self):
        summary = rcr.summarize([row("b", "claude", 1, cost=None)])
        self.assertTrue(summary["outside_driver"]["cost_applicable"])
        self.assertIsNone(summary["outside_driver"]["cost_usd"])


class MarkdownTests(unittest.TestCase):
    def test_a_cursor_job_reads_no_cost_figure_rather_than_unknown(self):
        out = rcr.render_markdown(self.payload([row("job-cu", "cursor", 130)]))
        line = next(l for l in out.splitlines() if l.startswith("| `job-cu`"))
        self.assertTrue(line.endswith("| n/a - no cost figure |"), line)

    def test_the_summary_names_the_cursor_meter_only_when_it_ran(self):
        out = rcr.render_markdown(self.payload([row("job-cu", "cursor", 130)]))
        self.assertIn("**Ran on the Cursor meter** (1 job). Cursor reports tokens but no "
                      "cost figure", out)
        self.assertNotIn("Cursor meter", rcr.render_markdown(self.payload()))

    def test_the_cursor_meter_shows_its_tokens(self):
        out = rcr.render_markdown(self.payload([row("job-a", "codex", 100),
                                                row("job-cu", "cursor", 130)]))
        summary = out.split("## Delegated jobs")[0]
        cursor = summary.split("**Ran on the Cursor meter**")[1].split("**Ran outside")[0]
        self.assertIn("| 130 | unknown | unknown | unknown | unknown |", cursor)

    def test_the_outside_figure_follows_copilot_and_cursor(self):
        out = rcr.render_markdown(self.payload([row("job-a", "codex", 100),
                                                row("job-cu", "cursor", 130)]))
        order = [out.index(s) for s in ("Ran on a Codex subscription", "Copilot AI-credit meter",
                                        "Ran on the Cursor meter",
                                        "Ran outside the driver session", "not addends")]
        self.assertEqual(sorted(order), order)

    def test_an_antigravity_cost_cell_reads_no_cost_figure(self):
        out = rcr.render_markdown(self.payload([row("job-ag", "antigravity", 130)]))
        line = next(l for l in out.splitlines() if l.startswith("| `job-ag`"))
        self.assertTrue(line.endswith("| n/a - no cost figure |"), line)
        # The HTML cell is built in the page, so the template is what is read.
        html = TEMPLATE.read_text(encoding="utf-8")
        self.assertRegex(html, r'j\.backend === "antigravity"\) \? absent\("n/a - no cost figure"\)')
        self.assertIn('absent("unknown")', html)

    def test_the_summary_names_the_antigravity_meter_only_when_it_ran(self):
        out = rcr.render_markdown(self.payload([row("job-ag", "antigravity", 130)]))
        self.assertIn("**Ran on the Antigravity meter** (1 job). Antigravity reports tokens "
                      "but no cost figure", out)
        self.assertNotIn("Antigravity meter", rcr.render_markdown(self.payload()))

    def test_the_antigravity_meter_shows_its_tokens(self):
        out = rcr.render_markdown(self.payload([row("job-a", "codex", 100),
                                                row("job-ag", "antigravity", 130)]))
        summary = out.split("## Delegated jobs")[0]
        meter = summary.split("**Ran on the Antigravity meter**")[1].split("**Ran outside")[0]
        self.assertIn("| 130 | unknown | unknown | unknown | unknown |", meter)

    def test_the_antigravity_meter_sits_between_cursor_and_the_outside_figure(self):
        out = rcr.render_markdown(self.payload([row("job-cu", "cursor", 130),
                                                row("job-ag", "antigravity", 130)]))
        order = [out.index(s) for s in ("Ran on a Codex subscription", "Copilot AI-credit meter",
                                        "Ran on the Cursor meter", "Ran on the Antigravity meter",
                                        "Ran outside the driver session", "not addends")]
        self.assertEqual(sorted(order), order)

    def test_the_antigravity_denials_are_summed_into_the_sentence(self):
        out = rcr.render_markdown(self.payload([row("job-ag", "antigravity", 1, denials=2)]))
        self.assertIn("antigravity-backed jobs: **2**", out)

    def test_the_caveat_names_every_double_counted_backend(self):
        self.assertIn("Codex, Cursor, and Antigravity jobs are counted in their own figure",
                      rcr.render_markdown(self.payload()))

    def test_denials_name_every_reporting_backend(self):
        out = rcr.render_markdown(self.payload([row("c", "cursor", 1, denials=2)]))
        self.assertIn("claude-backed, copilot-backed, cursor-backed, "
                      "and antigravity-backed jobs: **2**", out)

    def payload(self, rows=None, driver=None, fields=None):
        rows = rows if rows is not None else [
            row("job-a", "codex", 779279), row("job-b", "claude", 160, cost=6.633623999999999)]
        driver = driver or {"state": "measured", "usage": {c: None for c in rcr.COUNTERS},
                            "models": ["claude-opus-5"], "cost_usd": None}
        return rcr.build_payload(
            {"fields": fields or {"claude_session": "sid-1", "duration": "11min 01sec"}},
            rows, driver, None, ["/x/.handoff/jobs/job-a/log.jsonl"])

    def test_both_figures_are_present_with_their_labels(self):
        out = rcr.render_markdown(self.payload())
        self.assertIn("Ran on a Codex subscription", out)
        self.assertIn("Ran outside the driver session", out)

    def test_cost_is_unrounded(self):
        self.assertIn("6.633623999999999", rcr.render_markdown(self.payload()))

    def test_cost_is_labelled_cli_reported(self):
        self.assertIn("CLI-reported cost", rcr.render_markdown(self.payload()))

    def test_no_savings_language_anywhere(self):
        out = rcr.render_markdown(self.payload()).lower()
        for banned in ("saved", "savings", "avoided", "cheaper", "instead of"):
            self.assertNotIn(banned, out)

    def test_the_overlap_is_stated(self):
        self.assertIn("not addends", rcr.render_markdown(self.payload()))

    def test_a_claude_driver_is_named_in_the_payload_and_the_driver_section(self):
        payload = self.payload()
        self.assertEqual("Claude Code", payload["driver"]["agent"])
        self.assertIsNone(payload["codex_session"])
        self.assertEqual("sid-1", payload["claude_session"])
        self.assertIn("Driver: Claude Code", rcr.render_markdown(payload))

    def test_a_codex_driver_is_named_in_the_payload_and_the_driver_section(self):
        payload = self.payload(fields={"claude_session": "none", "codex_session": "thread-1",
                                       "duration": "11min 01sec"})
        self.assertEqual("Codex", payload["driver"]["agent"])
        self.assertEqual("thread-1", payload["codex_session"])
        self.assertEqual("none", payload["claude_session"])
        out = rcr.render_markdown(payload)
        self.assertIn("Driver: Codex", out)
        # The id the reader needs is the one that is set, not a bare `none`.
        self.assertIn("- Session: `thread-1`", out)

    def test_a_receipt_with_neither_session_names_no_driver(self):
        payload = self.payload(fields={"claude_session": "none", "duration": "11min 01sec"})
        self.assertEqual("not recorded", payload["driver"]["agent"])
        self.assertIn("Driver: not recorded", rcr.render_markdown(payload))
        self.assertIn("- Session: `none`", rcr.render_markdown(payload))

    def test_a_rows_own_note_replaces_the_state_note_in_both_outputs(self):
        note = "transcript has no usage record in this run's interval"
        driver = {"state": "unavailable", "usage": {c: None for c in rcr.COUNTERS},
                  "models": [], "cost_usd": None, "note": note}
        payload = self.payload(driver=driver)
        self.assertEqual(note, payload["driver"]["note"])
        self.assertIn(f"State: unavailable - {note}.", rcr.render_markdown(payload))
        html = rcr.inject(TEMPLATE.read_text(encoding="utf-8"), payload)
        match = re.search(r'<script id="handoff-payload" type="application/json">(.*?)</script>',
                          html, re.S)
        self.assertEqual(note, json.loads(match.group(1))["driver"]["note"])

    def test_a_row_with_no_note_keeps_the_existing_text(self):
        payload = self.payload()
        self.assertEqual(rcr.DRIVER_NOTE["measured"], payload["driver"]["note"])

    def test_no_line_equals_the_sum_of_the_two_figures(self):
        out = rcr.render_markdown(self.payload())
        self.assertNotIn(str(779279 + 779279 + 160), out)

    def test_incomplete_column_renders_a_floor(self):
        rows = [row("job-a", "codex", 100), row("job-b", "codex", None, state="RUNNING")]
        self.assertIn("≥ 100", rcr.render_markdown(self.payload(rows=rows)))

    def test_unscoped_driver_row_is_labelled(self):
        driver = {"state": "unscoped", "usage": {c: None for c in rcr.COUNTERS},
                  "models": [], "cost_usd": None}
        self.assertIn("unscoped", rcr.render_markdown(self.payload(driver=driver)))

    def test_pipe_in_a_label_is_escaped(self):
        self.assertEqual(rcr.md_cell("a|b"), "a\\|b")

    def test_none_renders_as_unknown(self):
        self.assertEqual(rcr.md_cell(None), "unknown")

    def test_measured_zero_renders_as_zero(self):
        self.assertEqual(rcr.md_cell(0), "0")

    def test_a_single_job_figure_is_not_pluralised(self):
        out = rcr.render_markdown(self.payload(rows=[row("job-a", "codex", 100)]))
        self.assertIn("(1 job)", out)
        self.assertNotIn("1 jobs", out)

    def test_two_jobs_are_pluralised(self):
        self.assertIn("(2 jobs)", rcr.render_markdown(self.payload()))

    def test_codex_only_run_states_there_were_no_claude_jobs(self):
        out = rcr.render_markdown(self.payload(rows=[row("job-a", "codex", 100)]))
        self.assertIn("no claude-backed jobs", out)
        self.assertNotIn("cost of the claude-backed jobs: unknown", out)

    def test_an_unread_claude_cost_still_renders_unknown(self):
        out = rcr.render_markdown(self.payload(rows=[row("job-b", "claude", 1, cost=None)]))
        self.assertIn("cost of the claude-backed jobs: unknown", out)

    def test_credit_meter_sentence_names_credits_not_dollars(self):
        rows = [row("job-cp", "copilot", 587, premium_requests=1, nano_aiu=84828000)]
        out = rcr.render_markdown(self.payload(rows=rows))
        self.assertIn("Copilot AI-credit meter", out)
        self.assertIn("84,828,000", out)
        self.assertIn("AI credits", out)
        self.assertNotIn("$", out)

    def test_a_run_without_copilot_says_nothing_was_metered(self):
        self.assertIn("No job ran on the Copilot AI-credit meter",
                      rcr.render_markdown(self.payload()))

    def test_job_table_carries_the_credit_columns(self):
        rows = [row("job-cp", "copilot", 587, premium_requests=1, nano_aiu=84828000),
                row("job-a", "codex", 100)]
        out = rcr.render_markdown(self.payload(rows=rows))
        self.assertIn("| Premium requests | Nano-AIU |", out)
        # A codex row has no credit meter to read, which is not an unknown.
        self.assertRegex(out, r"\| codex \|.*\| n/a \| n/a \|")

    def test_a_copilot_job_reports_no_currency_rather_than_unknown(self):
        rows = [row("job-cp", "copilot", 587, premium_requests=1, nano_aiu=1)]
        out = rcr.render_markdown(self.payload(rows=rows))
        job_line = next(l for l in out.splitlines() if l.startswith("| `job-cp`"))
        self.assertTrue(job_line.endswith("| n/a - AI credits |"), job_line)

    def test_denials_are_attributed_to_four_reporting_backends(self):
        rows = [row("job-cp", "copilot", 1, denials=2)]
        out = rcr.render_markdown(self.payload(rows=rows))
        self.assertIn("claude-backed, copilot-backed, cursor-backed, and antigravity-backed jobs", out)

    def test_denial_command_strings_never_reach_the_output(self):
        rows = [row("job-b", "claude", 1, denials=11)]
        out = rcr.render_markdown(self.payload(rows=rows))
        self.assertIn("11", out)
        self.assertNotIn("curl", out)


TEMPLATE = ROOT / "assets" / "cost-receipt.html"


class TemplateTests(unittest.TestCase):
    def test_template_renders_the_cursor_meter_and_cost_cell(self):
        for needle in ("cursor_meter", "Ran on the Cursor meter", "n/a - no cost figure",
                       "cursor-backed, and antigravity-backed jobs"):
            self.assertIn(needle, self.html)

    def test_the_outside_card_sits_above_the_reading_card(self):
        order = [self.html.index(s) for s in (
            '"Ran on a Codex subscription"', '"Ran on the Copilot AI-credit meter "',
            '"Ran on the Cursor meter"', '"Ran outside the driver session"',
            '"Reading the figures"')]
        self.assertEqual(sorted(order), order)

    def test_the_antigravity_card_renders_its_counters_between_cursor_and_outside(self):
        self.assertIn('if (antigravity.jobs) figureCard("Ran on the Antigravity meter", antigravity,',
                      self.html)
        self.assertIn("const antigravity = data.summary.antigravity_meter;", self.html)
        self.assertIn("Antigravity reports tokens but no cost figure, so none is shown.", self.html)
        order = [self.html.index(s) for s in ('"Ran on the Cursor meter"',
                                              '"Ran on the Antigravity meter"',
                                              '"Ran outside the driver session"')]
        self.assertEqual(sorted(order), order)

    def test_the_caveat_card_names_antigravity_among_the_counted_twice(self):
        self.assertIn("Codex, Cursor, and Antigravity jobs are counted in their own figure",
                      self.html)

    def test_the_cursor_card_renders_its_counters(self):
        self.assertIn('figureCard("Ran on the Cursor meter", cursor,', self.html)

    def test_the_template_shows_the_session_that_is_set_and_the_driver_agent(self):
        self.assertIn('[["session", data.codex_session || data.claude_session]',
                      self.html)
        self.assertIn('`Driver: ${data.driver.agent || "not recorded"}.`', self.html)

    def test_only_the_outside_card_sets_counters_in_the_figure_face(self):
        self.assertIn("costNote(data.summary.outside_driver), true);", self.html)
        self.assertEqual(1, self.html.count("), true);"))

    def test_a_partial_lead_figure_says_how_many_jobs_were_measured(self):
        self.assertIn("${c.measured} of ${c.total} jobs measured", self.html)

    def setUp(self):
        self.html = TEMPLATE.read_text(encoding="utf-8")

    def test_template_has_a_payload_slot(self):
        self.assertIn('<script id="handoff-payload" type="application/json">', self.html)

    def test_template_is_self_contained(self):
        for banned in ("http://", "https://cdn", "<link rel=\"stylesheet\""):
            self.assertNotIn(banned, self.html)

    def test_template_supports_both_themes(self):
        self.assertIn("light-dark(", self.html)

    def test_template_renders_the_credit_columns_and_summary(self):
        for needle in ("copilot_credits", "Premium requests", "Nano-AIU",
                       "Copilot AI-credit meter", "j.premium_requests", "j.nano_aiu"):
            self.assertIn(needle, self.html)

    def test_template_attributes_denials_to_four_reporting_backends(self):
        self.assertIn("claude-backed, copilot-backed, ", self.html)
        self.assertIn("cursor-backed, and antigravity-backed jobs", self.html)
        self.assertNotIn("denials across claude-backed jobs", self.html)

    def test_page_never_uses_inner_html(self):
        self.assertNotIn("innerHTML", self.html)

    def test_closing_script_in_a_value_cannot_break_out_of_the_slot(self):
        hostile = 'x </script><img src=x onerror=alert(1)>'
        out = rcr.inject(self.html, {"claude_session": hostile})
        self.assertNotIn("</script><img", out)
        match = re.search(
            r'<script id="handoff-payload" type="application/json">(.*?)</script>',
            out, re.S)
        self.assertEqual(json.loads(match.group(1))["claude_session"], hostile)


class SourcePathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.sources = [str(self.tmp / ".handoff" / "sessions" / "20260910_sid-1" / "receipt-x.md"),
                        str(self.tmp / ".handoff" / "jobs" / "job-a" / "log.jsonl"),
                        "/somewhere/else/outside.jsonl"]
        self.payload = rcr.build_payload(
            {"fields": {"claude_session": "sid-1", "duration": "11min 01sec"}},
            [row("job-a", "codex", 100)],
            {"state": "measured", "usage": {c: None for c in rcr.COUNTERS},
             "models": [], "cost_usd": None},
            None, self.sources, self.tmp)

    def test_no_source_is_absolute_or_names_the_repo_root(self):
        for source in self.payload["sources"]:
            self.assertFalse(source.startswith("/"))
            self.assertNotIn(str(self.tmp), source)

    def test_a_path_outside_the_repo_keeps_only_its_basename(self):
        self.assertIn("outside.jsonl", self.payload["sources"])

    def test_markdown_carries_no_absolute_path(self):
        out = rcr.render_markdown(self.payload)
        self.assertNotIn(str(self.tmp), out)
        self.assertIn(".handoff/jobs/job-a/log.jsonl", out)

    def test_injected_html_payload_carries_no_absolute_path(self):
        html = rcr.inject(TEMPLATE.read_text(encoding="utf-8"), self.payload)
        match = re.search(
            r'<script id="handoff-payload" type="application/json">(.*?)</script>',
            html, re.S)
        for source in json.loads(match.group(1))["sources"]:
            self.assertFalse(source.startswith("/"))
            self.assertNotIn(str(self.tmp), source)


import contextlib
import io


class CliTests(unittest.TestCase):
    """One job per backend, so the CLI path exercises the five-way partition."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        jobs = self.tmp / ".handoff" / "jobs"
        codex = jobs / "job-a"
        codex.mkdir(parents=True)
        (codex / "meta").write_text("backend=codex\nmodel=m\nrole=r\nlabel=l\n")
        (codex / "exit_code").write_text("0\n")
        (codex / "log.jsonl").write_text(json.dumps(CODEX_TURN) + "\n")
        claude = jobs / "job-b"
        claude.mkdir(parents=True)
        (claude / "meta").write_text("backend=claude\nmodel=opus\nrole=r\nlabel=l\n")
        (claude / "exit_code").write_text("0\n")
        (claude / "log.jsonl").write_text(json.dumps(CLAUDE_RESULT) + "\n")
        copilot = jobs / "job-c"
        copilot.mkdir(parents=True)
        (copilot / "meta").write_text(
            "backend=copilot\nmodel=mai-code-1.1-flash\nrole=fast_worker\nlabel=l\n")
        (copilot / "exit_code").write_text("0\n")
        (copilot / "log.jsonl").write_text(json.dumps(COPILOT_DENIAL) + "\n")
        (copilot / "usage.json").write_text(json.dumps(COPILOT_PARENT_USAGE))
        cursor = jobs / "job-d"
        cursor.mkdir(parents=True)
        (cursor / "meta").write_text("backend=cursor\nmodel=gpt-5.4-mini\nrole=fast_worker\nlabel=l\n")
        (cursor / "exit_code").write_text("0\n")
        (cursor / "log.jsonl").write_text(
            "\n".join(json.dumps(e) for e in (CURSOR_INIT, CURSOR_REJECTED, CURSOR_REJECTED,
                                               CURSOR_RESULT)) + "\n")
        antigravity = jobs / "job-e"
        antigravity.mkdir(parents=True)
        (antigravity / "meta").write_text(
            "backend=antigravity\nmodel=gemini-3.8-flash-low\nrole=fast_worker\nlabel=l\n")
        (antigravity / "exit_code").write_text("0\n")
        (antigravity / "log.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in AGY_DENIED))
        # receipt_text() names session abc123, and outputs follow that field. The
        # folder carries the date of the stamps these tests use, 20260908.
        self.sessions = self.tmp / ".handoff" / "sessions"
        self.receipts = self.sessions / "20260908_abc123"
        self.receipts.mkdir(parents=True)
        self.text = receipt_text(
            codex_jobs="1", codex_job_durations="job-a=1min 00sec",
            cc_jobs="1", cc_job_durations="job-b=2min 00sec",
            copilot_jobs="1", copilot_job_durations="job-c=3min 00sec",
            cursor_jobs="1", cursor_job_durations="job-d=4min 00sec",
            antigravity_jobs="1", antigravity_job_durations="job-e=5min 00sec",
            roles_used='[{"role":"fast_worker","host":"copilot",'
                       '"model":"mai-code-1.1-flash","effort":"medium","verified":true}]')

    def write(self, name):
        path = self.receipts / name
        path.write_text(self.text)
        return path

    def run_cli(self, *args):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = rcr.main([*args, "--repo", str(self.tmp), "--no-open"])
        return code, err.getvalue()

    def test_a_relative_repo_still_opens_the_page(self):
        """A relative --repo made as_uri() raise after both files were written."""
        self.write("receipt-20260908T155001Z.md")
        opened = []
        import os
        with unittest.mock.patch.object(rcr.webbrowser, "open", opened.append), \
                contextlib.redirect_stdout(io.StringIO()):
            cwd = os.getcwd()
            os.chdir(self.tmp.parent)
            self.addCleanup(os.chdir, cwd)
            code = rcr.main(["--repo", self.tmp.name])
        self.assertEqual(code, 0)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].startswith("file://"))

    def test_last_picks_the_greatest_stamp_not_the_newest_mtime(self):
        old = self.write("receipt-20260908T100000Z.md")
        new = self.write("receipt-20260908T155001Z.md")
        Path(old).touch()  # older stamp, newer mtime
        # Resolved, so /var/... and /private/var/... name one file.
        self.assertEqual(rcr.resolve_receipt(self.tmp, None), new.resolve())

    def test_explicit_missing_path_exits_two(self):
        code, err = self.run_cli(str(self.tmp / "nope.md"))
        self.assertEqual(code, 2)
        self.assertIn("no such receipt file", err)

    def test_writes_both_outputs_named_for_the_stamp(self):
        self.write("receipt-20260908T155001Z.md")
        code, _ = self.run_cli()
        self.assertEqual(code, 0)
        out = self.receipts
        self.assertTrue((out / "cost-receipt-20260908T155001Z.md").is_file())
        self.assertTrue((out / "cost-receipt-20260908T155001Z.html").is_file())

    def test_arbitrary_input_is_named_for_its_basename(self):
        other = self.tmp / "notes.md"
        other.write_text(self.text)
        self.assertEqual(self.run_cli(str(other))[0], 0)
        self.assertTrue((self.receipts / "cost-receipt-notes.md").is_file())

    def test_no_receipt_and_no_selector_exits_two(self):
        code, err = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("`make-receipt.py`", err)

    def test_invalid_receipt_exits_two_and_writes_nothing(self):
        self.text = receipt_text(receipt_schema_version="4")
        self.write("receipt-20260908T155001Z.md")
        code, err = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("schema_version", err)
        self.assertEqual([], sorted(p.name for p in self.receipts.glob("cost-receipt-*")))

    def test_rerun_overwrites_in_place(self):
        self.write("receipt-20260908T155001Z.md")
        self.run_cli()
        out = self.receipts / "cost-receipt-20260908T155001Z.md"
        first = out.read_text()
        self.run_cli()
        self.assertIn("Handoff Cost Receipt", out.read_text())
        self.assertEqual(first.splitlines()[0], out.read_text().splitlines()[0])

    def payload_from_html(self):
        html = (self.receipts / "cost-receipt-20260908T155001Z.html").read_text()
        match = re.search(
            r'<script id="handoff-payload" type="application/json">(.*?)</script>',
            html, re.S)
        return json.loads(match.group(1))

    def test_html_output_carries_the_payload(self):
        self.write("receipt-20260908T155001Z.md")
        self.run_cli()
        self.assertEqual(self.payload_from_html()["jobs"][0]["job_id"], "job-a")

    def test_a_mixed_five_backend_run_renders(self):
        self.write("receipt-20260908T155001Z.md")
        self.assertEqual(self.run_cli()[0], 0)
        payload = self.payload_from_html()
        self.assertEqual([j["backend"] for j in payload["jobs"]],
                         ["codex", "claude", "copilot", "cursor", "antigravity"])
        antigravity = payload["jobs"][4]
        self.assertEqual((130, 6, 2, "gemini-3.8-flash-low", None),
                         (antigravity["usage"]["input"], antigravity["usage"]["reasoning"],
                          antigravity["denials"], antigravity["model"], antigravity["cost_usd"]))
        self.assertEqual(130, payload["summary"]["antigravity_meter"]["usage"]["input"]["value"])
        copilot = payload["jobs"][2]
        self.assertEqual(copilot["premium_requests"], 1)
        self.assertEqual(copilot["nano_aiu"], 84828000)
        self.assertEqual(copilot["denials"], 1)
        self.assertEqual(payload["summary"]["copilot_credits"]["nano_aiu"]["value"],
                         84828000)
        # The copilot job contributes no USD; the figure is the claude job's.
        self.assertEqual(payload["summary"]["outside_driver"]["cost_usd"],
                         6.633623999999999)

    def test_markdown_of_a_mixed_run_names_the_credit_meter(self):
        self.write("receipt-20260908T155001Z.md")
        self.run_cli()
        out = (self.receipts / "cost-receipt-20260908T155001Z.md").read_text()
        self.assertIn("Copilot AI-credit meter", out)
        self.assertIn("84,828,000", out)
        self.assertIn("claude-backed, copilot-backed, cursor-backed, and antigravity-backed jobs", out)
        self.assertIn("Ran on the Antigravity meter", out)

    def put(self, session, name, text=None, date="20260908"):
        """A receipt file in another session's folder, which carries `date`."""
        folder = self.sessions / f"{date}_{session}"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text(self.text if text is None else text)
        return path

    def test_outputs_follow_the_receipts_session_field_not_the_folder_it_sits_in(self):
        self.text = self.text.replace("claude_session: abc123", "claude_session: field-7")
        self.write("receipt-20260908T155001Z.md")
        self.assertEqual(0, self.run_cli()[0])
        # The session had no folder, so it takes the date of the receipt's stamp.
        folder = self.sessions / "20260908_field-7"
        self.assertEqual(["cost-receipt-20260908T155001Z.html", "cost-receipt-20260908T155001Z.md"],
                         sorted(p.name for p in folder.iterdir()))
        self.assertEqual([], list(self.receipts.glob("cost-receipt-*")))

    def test_a_receipt_with_no_folder_yet_creates_one_dated_from_its_stamp(self):
        # Not today's date, and not the date of any other folder.
        self.text = self.text.replace("claude_session: abc123", "claude_session: field-7")
        self.write("receipt-20250102T030405Z.md")
        self.assertEqual(0, self.run_cli(str(self.receipts / "receipt-20250102T030405Z.md"))[0])
        self.assertEqual(["cost-receipt-20250102T030405Z.html", "cost-receipt-20250102T030405Z.md"],
                         sorted(p.name for p in (self.sessions / "20250102_field-7").iterdir()))
        self.assertEqual(["20250102_field-7", "20260908_abc123"],
                         sorted(p.name for p in self.sessions.iterdir()))

    def test_a_receipt_with_no_stamp_and_no_folder_takes_today(self):
        # notes.md has no stamp, so there is no date to take but the clock's.
        self.text = self.text.replace("claude_session: abc123", "claude_session: field-7")
        other = self.tmp / "notes.md"
        other.write_text(self.text)
        with unittest.mock.patch.object(hr, "datetime") as clock:
            clock.now.return_value = datetime(2026, 10, 31, 23, 59, tzinfo=timezone.utc)
            self.assertEqual(0, self.run_cli(str(other))[0])
        self.assertEqual(["cost-receipt-notes.html", "cost-receipt-notes.md"],
                         sorted(p.name for p in (self.sessions / "20261031_field-7").iterdir()))

    def test_a_session_with_a_folder_keeps_it_whatever_date_its_stamp_has(self):
        # The receipt's stamp says 20260909; the session already has a 20260908 folder.
        self.write("receipt-20260909T155001Z.md")
        self.assertEqual(0, self.run_cli()[0])
        self.assertEqual(["cost-receipt-20260909T155001Z.html", "cost-receipt-20260909T155001Z.md",
                          "receipt-20260909T155001Z.md"],
                         sorted(p.name for p in self.receipts.iterdir()))
        self.assertEqual(["20260908_abc123"], sorted(p.name for p in self.sessions.iterdir()))

    def test_a_none_receipt_writes_into_the_none_folder(self):
        self.text = self.text.replace("claude_session: abc123", "claude_session: none")
        self.write("receipt-20260908T155001Z.md")
        self.assertEqual(0, self.run_cli()[0])
        self.assertTrue((self.sessions / "none" / "cost-receipt-20260908T155001Z.md").is_file())

    def test_last_spans_every_session_folder(self):
        self.put("aaa", "receipt-20260908T100000Z.md")
        newest = self.put("bbb", "receipt-20260908T200000Z.md")
        self.put("ccc", "receipt-20260907T230000Z.md")
        self.assertEqual(newest.resolve(), rcr.resolve_receipt(self.tmp, None))
        self.assertEqual(newest.resolve(), rcr.resolve_receipt(self.tmp, "last"))

    def test_a_tied_stamp_goes_to_the_greater_session_id(self):
        self.put("aaa", "receipt-20260908T100000Z.md")
        winner = self.put("bbb", "receipt-20260908T100000Z.md")
        self.assertEqual(winner.resolve(), rcr.resolve_receipt(self.tmp, None))

    def test_last_ranks_by_stamp_not_by_folder_date(self):
        # The older run sits in the later-dated folder, so a ranking that read the
        # folder name would pick it. The stamp is what says which run is newer.
        self.put("old", "receipt-20260908T100000Z.md", date="20261231")
        newest = self.put("new", "receipt-20260909T100000Z.md", date="20260101")
        self.assertEqual(newest.resolve(), rcr.resolve_receipt(self.tmp, None))
        self.assertEqual(newest.resolve(), rcr.resolve_receipt(self.tmp, "last"))

    def test_a_tied_stamp_ignores_the_folder_dates_too(self):
        self.put("aaa", "receipt-20260908T100000Z.md", date="20261231")
        winner = self.put("bbb", "receipt-20260908T100000Z.md", date="20260101")
        self.assertEqual(winner.resolve(), rcr.resolve_receipt(self.tmp, None))

    def test_a_bare_or_malformed_folder_is_not_a_session_folder(self):
        winner = self.put("aaa", "receipt-20260908T100000Z.md")
        for name in ("zzz", "20260908_none", "2026090_zzz", "20260908_", "20260908_.hidden"):
            with self.subTest(folder=name):
                folder = self.sessions / name
                folder.mkdir()
                (folder / "receipt-20261231T000000Z.md").write_text(self.text)
                self.assertEqual(winner.resolve(), rcr.resolve_receipt(self.tmp, None))

    def test_a_greater_stamp_beats_a_greater_session_id(self):
        winner = self.put("aaa", "receipt-20260908T100001Z.md")
        self.put("zzz", "receipt-20260908T100000Z.md")
        self.assertEqual(winner.resolve(), rcr.resolve_receipt(self.tmp, None))

    def test_a_non_stamped_receipt_loses_to_a_stamped_one_and_a_bad_folder_is_ignored(self):
        winner = self.put("aaa", "receipt-20260908T100000Z.md")
        self.put("zzz", "receipt-notes.md")
        self.put(".hidden", "receipt-20261231T000000Z.md")
        self.assertEqual(winner.resolve(), rcr.resolve_receipt(self.tmp, None))

    def test_a_non_stamped_receipt_is_still_found_when_it_is_the_only_one(self):
        only = self.put("aaa", "receipt-notes.md")
        self.assertEqual(only.resolve(), rcr.resolve_receipt(self.tmp, None))

    def test_the_not_found_error_names_sessions_and_carries_the_legacy_note(self):
        legacy = self.tmp / ".handoff" / "receipts"
        legacy.mkdir()
        code, err = self.run_cli()
        self.assertEqual(2, code)
        self.assertIn("no saved receipt found under .handoff/sessions/. "
                      "Wrap up a run, or generate one with `make-receipt.py`.", err)
        self.assertIn("migrate-sessions.py --repo", err)
        self.assertIn("--apply", err)

    def test_the_not_found_error_has_no_note_without_a_legacy_folder(self):
        code, err = self.run_cli()
        self.assertEqual(2, code)
        self.assertIn("no saved receipt found under .handoff/sessions/", err)
        self.assertNotIn("migrate-sessions.py", err)

    def test_a_legacy_receipt_is_not_read(self):
        legacy = self.tmp / ".handoff" / "receipts"
        legacy.mkdir()
        (legacy / "receipt-20260908T155001Z.md").write_text(self.text)
        code, err = self.run_cli()
        self.assertEqual(2, code)
        self.assertEqual([], list(self.receipts.glob("cost-receipt-*")))
        self.assertIn("migrate-sessions.py", err)

    def test_a_symlink_input_is_named_for_its_target_by_both_entry_points(self):
        target = self.write("receipt-20260908T155001Z.md")
        link = self.tmp / "notes.md"
        link.symlink_to(target)
        self.assertEqual(target.resolve(), rcr.resolve_receipt(self.tmp, str(link)))
        self.assertEqual(0, self.run_cli(str(link))[0])
        self.assertEqual(["cost-receipt-20260908T155001Z.html", "cost-receipt-20260908T155001Z.md",
                          "receipt-20260908T155001Z.md"],
                         sorted(p.name for p in self.receipts.iterdir()))

    def test_the_default_input_is_returned_resolved(self):
        saved = self.write("receipt-20260908T155001Z.md")
        self.assertEqual(saved.resolve(), rcr.resolve_receipt(self.tmp, None))
        self.assertTrue(rcr.resolve_receipt(self.tmp, None).is_absolute())

    def test_an_unsafe_session_id_in_the_receipt_is_refused_before_anything_is_written(self):
        # The cost reader never calls validate(), so the id check has to live
        # where the path is built.
        base = self.text
        for session in ("../x", "a/b", "..", "-x", ".hidden"):
            with self.subTest(session=session):
                self.text = base.replace("claude_session: abc123", f"claude_session: {session}")
                self.write("receipt-20260908T155001Z.md")
                code, err = self.run_cli()
                self.assertEqual(2, code)
                self.assertTrue(err.startswith("ERROR: "), err)
                self.assertEqual([], list(self.receipts.glob("cost-receipt-*")))
                self.assertFalse((self.tmp / ".handoff" / "x").exists())
                self.assertFalse((self.tmp / "x").exists())

    def test_a_symlinked_sessions_folder_is_refused_and_nothing_is_written(self):
        self.write("receipt-20260908T155001Z.md")
        # The receipt is read through its real location; the outputs are not
        # allowed to follow the symlink that stands where sessions/ should be.
        moved = self.tmp / "moved-sessions"
        self.sessions.rename(moved)
        self.sessions.symlink_to(moved, target_is_directory=True)
        code, err = self.run_cli(str(moved / "20260908_abc123" / "receipt-20260908T155001Z.md"))
        self.assertEqual(2, code)
        self.assertTrue(err.startswith("ERROR: "), err)
        self.assertEqual([], list((moved / "20260908_abc123").glob("cost-receipt-*")))

    def test_a_symlinked_session_folder_is_refused(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        self.text = self.text.replace("claude_session: abc123", "claude_session: linked")
        self.write("receipt-20260908T155001Z.md")
        (self.sessions / "20260908_linked").symlink_to(outside, target_is_directory=True)
        code, err = self.run_cli()
        self.assertEqual(2, code)
        self.assertTrue(err.startswith("ERROR: "), err)
        self.assertEqual([], list(outside.iterdir()))

    def test_a_symlink_at_an_output_file_is_refused_and_its_target_left_alone(self):
        self.write("receipt-20260908T155001Z.md")
        victim = self.tmp / "victim.txt"
        victim.write_text("keep me")
        (self.receipts / "cost-receipt-20260908T155001Z.html").symlink_to(victim)
        code, err = self.run_cli()
        self.assertEqual(2, code)
        self.assertTrue(err.startswith("ERROR: "), err)
        self.assertEqual("keep me", victim.read_text())
        self.assertFalse((self.receipts / "cost-receipt-20260908T155001Z.md").exists())

    def test_the_stamp_pattern_is_kept_under_its_old_name(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        self.addCleanup(sys.path.remove, str(ROOT / "scripts"))
        import handoff_runtime
        self.assertIs(handoff_runtime.RECEIPT_STAMP, rcr.RECEIPT_STAMP)

    def test_the_fail_closed_reader_still_refuses_an_older_schema(self):
        self.text = receipt_text(receipt_schema_version="6")
        self.write("receipt-20260908T155001Z.md")
        code, err = self.run_cli()
        self.assertEqual(2, code)
        self.assertIn("receipt_schema_version must be 8", err)

    def test_a_cursor_job_with_two_rejections_reports_two(self):
        row = rcr.job_row(self.tmp, {"job_id": "job-d", "backend": "cursor", "running": False})
        self.assertEqual((2, "GPT-5.4 Mini Low"), (row["denials"], row["model"]))
        self.write("receipt-20260908T155001Z.md")
        self.assertEqual(0, self.run_cli()[0])
        md = (self.receipts / "cost-receipt-20260908T155001Z.md").read_text()
        line = next(l for l in md.splitlines() if l.startswith("| `job-d`"))
        self.assertIn("GPT-5.4 Mini Low", line)
        self.assertIn("n/a - no cost figure", line)


class CodexDriverCliTests(unittest.TestCase):
    """A Codex receipt end to end: generated, validated, and rendered by both readers."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.codex_home = self.tmp / "codex-home"
        self.rollout = (self.codex_home / "sessions" / "2026" / "12" / "28"
                        / "rollout-2026-12-28T23-08-42-thread-1.jsonl")
        self.rollout.parent.mkdir(parents=True)
        job = self.tmp / ".handoff" / "jobs" / "job-a"
        job.mkdir(parents=True)
        self.started = datetime.now(timezone.utc) - timedelta(minutes=10)
        (job / "meta").write_text(
            "backend=codex\nmodel=m\nrole=r\nlabel=l\nsubmitted_at="
            + self.started.strftime("%Y-%m-%dT%H:%M:%SZ") + "\n")
        (job / "exit_code").write_text("0\n")
        (job / "log.jsonl").write_text(json.dumps(CODEX_TURN) + "\n")
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID")}
        self.env["CODEX_HOME"] = str(self.codex_home)

    def make(self, *extra):
        started = datetime.now(timezone.utc) - timedelta(minutes=10)
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "make-receipt.py"), "--repo", str(self.tmp),
             "--phase", "review", "--checks", "unittest", "--codex-jobs", "1",
             "--scope", "project", "--config-source", "project", "--roles-used", "[]",
             "--started-at", started.strftime("%Y-%m-%dT%H:%M:%SZ"), *extra],
            capture_output=True, text=True, check=False, env=self.env)

    def test_a_codex_receipt_end_to_end(self):
        started = self.started
        # One record inside the run's window and one well before it.
        self.rollout.write_text("\n".join([
            rollout_line((started - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z"), 5000),
            rollout_line((started + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"), 100),
        ]) + "\n")
        made = self.make("--codex-session", "thread-1")
        self.assertEqual(0, made.returncode, made.stderr)
        block = made.stdout
        self.assertIn("claude_session: none\ncodex_session: thread-1\n", block)
        checked = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate-receipt.py"), "-"],
            input=block, capture_output=True, text=True, check=False)
        self.assertEqual(0, checked.returncode, checked.stdout)
        saved = next((self.tmp / ".handoff" / "sessions").glob("*/receipt-*.md"))
        rendered = subprocess.run(
            [sys.executable, str(SCRIPT), str(saved), "--repo", str(self.tmp), "--no-open"],
            capture_output=True, text=True, check=False, env=self.env)
        self.assertEqual(0, rendered.returncode, rendered.stderr)
        # The outputs land in the thread's folder, not `none`.
        outputs = sorted(p.name for p in saved.parent.iterdir())
        self.assertEqual([f"cost-receipt-{saved.stem.removeprefix('receipt-')}.html",
                          f"cost-receipt-{saved.stem.removeprefix('receipt-')}.md", saved.name],
                         outputs)
        md = (saved.parent / f"cost-receipt-{saved.stem.removeprefix('receipt-')}.md").read_text()
        self.assertIn("- Session: `thread-1`", md)
        self.assertIn("Driver: Codex", md)
        # Only the call inside the interval was counted.
        driver = md.split("## Driver session")[1]
        self.assertIn("| 100 |", driver)
        self.assertNotIn("5,100", driver)


if __name__ == "__main__":
    unittest.main()
