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
SCRIPT = ROOT / "scripts" / "validate-receipt.py"
SPEC = importlib.util.spec_from_file_location("validate_receipt", SCRIPT)
validate_receipt = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = validate_receipt
SPEC.loader.exec_module(validate_receipt)

MAKE_SCRIPT = ROOT / "scripts" / "make-receipt.py"
MAKE_SPEC = importlib.util.spec_from_file_location("make_receipt", MAKE_SCRIPT)
make_receipt = importlib.util.module_from_spec(MAKE_SPEC)
assert MAKE_SPEC.loader is not None
sys.modules[MAKE_SPEC.name] = make_receipt
MAKE_SPEC.loader.exec_module(make_receipt)


def fields(**overrides) -> dict:
    base = {
        "phase": "review",
        "claude_session": "abc123",
        "duration": "74min 05sec",
        "checks": "python3 -m unittest discover -s tests",
        "anomalies": "none",
        "codex_jobs": "2",
        "codex_job_durations": "none",
        "cc_jobs": "1",
        "cc_job_durations": "none",
        "copilot_jobs": "1",
        "copilot_job_durations": "none",
        "cursor_jobs": "1",
        "cursor_job_durations": "none",
        "antigravity_jobs": "1",
        "antigravity_job_durations": "none",
        "scope": "project",
        "config_source": "project",
        "roles_used": "none",
        "receipt_schema_version": "8",
    }
    base.update(overrides)
    return base


class ValidateReceiptTests(unittest.TestCase):
    def test_roles_used_accepts_the_optional_roles_and_the_retired_e2e_pair(self):
        # e2e_specifier and e2e_verifier were retired in 4.0.0; receipts written
        # before then still name them and must keep validating.
        for role in ("e2e_tester", "operator", "e2e_specifier", "e2e_verifier"):
            with self.subTest(role=role):
                self.assertEqual(
                    [],
                    validate_receipt.validate(
                        fields(
                            roles_used=f'[{{"role": "{role}", "host": "codex", '
                            '"model": "gpt-x", "effort": "high", "verified": true}]'
                        )
                    ),
                )

    def test_roles_match_the_schema_enum(self):
        schema = json.loads((ROOT / "assets" / "receipt-schema.json").read_text(encoding="utf-8"))
        array = next(option for option in schema["properties"]["roles_used"]["oneOf"] if option.get("type") == "array")
        enum = array["items"]["properties"]["role"]["enum"]
        self.assertEqual(len(enum), len(set(enum)))
        self.assertEqual(validate_receipt.ROLES, set(enum))

    def test_roles_used_still_rejects_an_unknown_role(self):
        self.assert_one_failure(
            "roles_used is invalid",
            roles_used='[{"role": "cleaner", "host": "codex", '
            '"model": "gpt-x", "effort": "high", "verified": true}]',
        )

    def assert_one_failure(self, needle: str, **overrides):
        failures = validate_receipt.validate(fields(**overrides))
        self.assertTrue(failures, f"expected a failure mentioning {needle!r}")
        self.assertIn(needle, " ".join(failures))

    def test_valid_receipt_passes(self):
        self.assertEqual([], validate_receipt.validate(fields()))
        self.assertEqual(
            [],
            validate_receipt.validate(
                fields(
                    roles_used='[{"role": "arbiter", "host": "codex", '
                    '"model": "gpt-x", "effort": "high", "verified": true}]'
                )
            ),
        )

    def test_unknown_phase_fails(self):
        self.assert_one_failure("phase must be one of", phase="vibes")

    def test_template_placeholder_fails(self):
        self.assert_one_failure("template placeholder", claude_session="<session id>")

    def test_a_uuid_and_none_are_valid_session_ids(self):
        for session in ("7ee39fd0-93b5-4118-827b-6b6e3ca081ba", "none", "abc123", "A.b_c-1"):
            with self.subTest(session=session):
                self.assertEqual([], validate_receipt.validate(fields(claude_session=session)))

    def test_an_unsafe_session_id_fails_naming_the_value(self):
        # The id names a folder, so a value that could leave .handoff/sessions/ fails here.
        for session in ("../x", "a/b", ".", "..", "-x", ".hidden", "a b", "a\\b"):
            with self.subTest(session=session):
                failures = validate_receipt.validate(fields(claude_session=session))
                self.assertEqual(1, len(failures), failures)
                self.assertIn("claude_session", failures[0])
                self.assertIn(repr(session), failures[0])

    def test_a_placeholder_session_is_reported_once_as_a_placeholder(self):
        failures = validate_receipt.validate(fields(claude_session="<session id>"))
        self.assertEqual(1, len(failures), failures)
        self.assertIn("template placeholder", failures[0])

    def test_the_session_grammar_is_the_runtime_helper_s_grammar(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        self.addCleanup(sys.path.remove, str(ROOT / "scripts"))
        import handoff_runtime
        self.assertIs(handoff_runtime.SESSION_ID, validate_receipt.SESSION_ID)
        self.assertEqual(r"[A-Za-z0-9][A-Za-z0-9._-]*", handoff_runtime.SESSION_ID.pattern)

    def test_a_codex_session_is_accepted_against_a_none_claude_session(self):
        self.assertEqual([], validate_receipt.validate(
            fields(claude_session="none", codex_session="01a2bd3a-ef2b-7382-b9c6-f1142a5b82a2")))

    def test_a_codex_session_of_none_or_an_unsafe_id_fails(self):
        for value in ("none", "../x", "a/b", ".", "..", "-x", ".hidden", "a b", "a\\b"):
            with self.subTest(value=value):
                failures = validate_receipt.validate(
                    fields(claude_session="none", codex_session=value))
                self.assertEqual(1, len(failures), failures)
                self.assertIn("codex_session", failures[0])
                self.assertIn(repr(value), failures[0])

    def test_both_session_fields_set_fails(self):
        failures = validate_receipt.validate(fields(codex_session="thread-1"))
        self.assertEqual(1, len(failures), failures)
        self.assertIn("claude_session: none", failures[0])

    def test_a_stored_v8_receipt_without_the_field_still_validates(self):
        self.assertEqual([], validate_receipt.validate(fields()))
        self.assertNotIn("codex_session", fields())

    def test_the_schema_carries_codex_session_as_optional(self):
        schema = json.loads((ROOT / "assets" / "receipt-schema.json").read_text(encoding="utf-8"))
        self.assertNotIn("codex_session", schema["required"])
        codex = schema["properties"]["codex_session"]
        self.assertEqual("^(?!none$)[A-Za-z0-9][A-Za-z0-9._-]*$", codex["pattern"])
        # The same grammar as the validator, minus the literal `none`.
        for candidate in ("01a2bd3a-ef2b", "none", "../x", "a/b", ".", "-x", "a b"):
            with self.subTest(candidate=candidate):
                by_schema = re.search(codex["pattern"], candidate) is not None
                by_validator = validate_receipt.validate(
                    fields(claude_session="none", codex_session=candidate)) == []
                self.assertEqual(by_schema, by_validator)

    def test_the_schema_itself_requires_claude_session_none_beside_codex_session(self):
        """The rule is in the schema, not only in a description.

        A receipt naming a Claude id and a Codex thread must fail the schema as
        well as the validator, so a third-party validator reaches the same
        answer. Read and applied with the standard library: no JSON-Schema
        dependency. `if`/`then` here is the one conditional the contract uses,
        so the check is an explicit reading of that rule, not a general engine.
        """
        schema = json.loads((ROOT / "assets" / "receipt-schema.json").read_text(encoding="utf-8"))
        conditional = next(
            (rule for rule in schema.get("allOf", [])
             if isinstance(rule, dict) and "if" in rule and "then" in rule
             and "codex_session" in json.dumps(rule["if"])),
            None)
        self.assertIsNotNone(conditional, "the schema has no codex_session rule")
        # The condition fires when the field is present, which is what `required` says.
        self.assertIn("codex_session", conditional["if"].get("required", []))
        self.assertEqual({"claude_session": {"const": "none"}}, conditional["then"].get("properties"))

        def schema_accepts(instance: dict) -> bool:
            # `if` is `required`: a missing field never fires it. `then` is the
            # one `const`, so the whole rule is this line.
            if any(name not in instance for name in conditional["if"]["required"]):
                return True
            return instance["claude_session"] == conditional["then"]["properties"]["claude_session"]["const"]

        for candidate in ("none", "sid-1", "abc123"):
            with self.subTest(claude_session=candidate):
                instance = {"claude_session": candidate, "codex_session": "thread-1"}
                by_schema = schema_accepts(instance)
                by_validator = validate_receipt.validate(
                    fields(claude_session=candidate, codex_session="thread-1")) == []
                self.assertEqual(by_schema, by_validator)
        # A receipt with no codex_session is unaffected by the rule.
        self.assertTrue(schema_accepts({"claude_session": "sid-1"}))

    def test_a_receipt_naming_two_sessions_fails_the_schema_and_the_validator(self):
        for candidate in ("sid-1", "7ee39fd0-93b5-4118-827b-6b6e3ca081ba"):
            with self.subTest(claude_session=candidate):
                failures = validate_receipt.validate(
                    fields(claude_session=candidate, codex_session="thread-1"))
                self.assertEqual(1, len(failures), failures)
                self.assertIn("claude_session: none", failures[0])

    def test_the_schema_pattern_accepts_exactly_what_the_validator_accepts(self):
        schema = json.loads((ROOT / "assets" / "receipt-schema.json").read_text(encoding="utf-8"))
        session = schema["properties"]["claude_session"]
        self.assertEqual("^(none|[A-Za-z0-9][A-Za-z0-9._-]*)$", session["pattern"])
        self.assertIn("session folder", session["description"])
        # The grammar narrows under the same schema version: every stored receipt conforms.
        self.assertEqual(8, schema["properties"]["receipt_schema_version"]["const"])
        for candidate in ("none", "abc123", "7ee39fd0-93b5-4118-827b-6b6e3ca081ba",
                          "../x", "a/b", ".", "..", "-x", ".hidden", "a b"):
            with self.subTest(candidate=candidate):
                by_schema = re.search(session["pattern"], candidate) is not None
                by_validator = validate_receipt.validate(fields(claude_session=candidate)) == []
                self.assertEqual(by_schema, by_validator)

    def test_non_integer_job_counts_fail(self):
        self.assert_one_failure("codex_jobs must be an integer", codex_jobs="two")
        self.assert_one_failure("cc_jobs must be an integer", cc_jobs="two")
        self.assert_one_failure("copilot_jobs must be an integer", copilot_jobs="two")
        self.assert_one_failure("cursor_jobs must be an integer", cursor_jobs="two")
        self.assert_one_failure("antigravity_jobs must be an integer", antigravity_jobs="two")

    def test_delegated_implementation_is_a_phase(self):
        self.assertEqual([], validate_receipt.validate(fields(phase="delegated implementation")))

    def test_malformed_roles_used_fails(self):
        self.assert_one_failure("roles_used is invalid", roles_used='[{"role": "arbiter"}]')
        self.assert_one_failure("roles_used is invalid", roles_used='[{"role": "boss", '
                                '"host": "codex", "model": "m", "effort": "high", "verified": true}]')

    def test_missing_and_unknown_fields_fail(self):
        missing = fields()
        del missing["checks"]
        self.assertIn("missing field: checks", " ".join(validate_receipt.validate(missing)))
        self.assert_one_failure("unknown fields: direction", direction="claude")

    def test_old_schema_version_fails(self):
        self.assert_one_failure("receipt_schema_version must be 8", receipt_schema_version="6")
        self.assert_one_failure("receipt_schema_version must be 8", receipt_schema_version="7")

    def test_a_v7_receipt_no_longer_validates(self):
        v7 = fields(receipt_schema_version="7")
        del v7["antigravity_jobs"]
        del v7["antigravity_job_durations"]
        failures = " ".join(validate_receipt.validate(v7))
        self.assertIn("missing field: antigravity_jobs", failures)
        self.assertIn("missing field: antigravity_job_durations", failures)

    def test_a_v6_receipt_no_longer_validates(self):
        v6 = fields(receipt_schema_version="6")
        del v6["cursor_jobs"]
        del v6["cursor_job_durations"]
        failures = " ".join(validate_receipt.validate(v6))
        self.assertIn("missing field: cursor_jobs", failures)
        self.assertIn("missing field: cursor_job_durations", failures)

    def test_a_v5_receipt_no_longer_validates(self):
        v5 = fields(receipt_schema_version="5")
        del v5["copilot_jobs"]
        del v5["copilot_job_durations"]
        failures = " ".join(validate_receipt.validate(v5))
        self.assertIn("missing field: copilot_jobs", failures)
        self.assertIn("missing field: copilot_job_durations", failures)

    def test_roles_used_accepts_a_copilot_host(self):
        self.assertEqual(
            [],
            validate_receipt.validate(
                fields(
                    roles_used='[{"role": "fast_worker", "host": "copilot", '
                    '"model": "mai-code-1.1-flash", "effort": "medium", "verified": true}]'
                )
            ),
        )

    def test_roles_used_accepts_a_cursor_host(self):
        self.assertEqual([], validate_receipt.validate(fields(
            roles_used='[{"role": "fast_worker", "host": "cursor", '
            '"model": "claude-opus-5-5-high", "effort": "model", "verified": true}]')))

    def test_an_antigravity_host_is_accepted_in_roles_used(self):
        # The host is the CLI that executed the role, here agy.
        self.assertEqual([], validate_receipt.validate(fields(
            roles_used='[{"role": "fast_worker", "host": "antigravity", '
            '"model": "gemini-3.8-flash-low", "effort": "model", "verified": true}]')))

    def test_roles_used_rejects_an_unknown_host(self):
        self.assert_one_failure(
            "unknown host",
            roles_used='[{"role": "fast_worker", "host": "gemini", '
            '"model": "m", "effort": "medium", "verified": true}]',
        )

    def test_a_v4_receipt_no_longer_validates(self):
        v4 = fields(receipt_schema_version="4")
        del v4["cc_jobs"]
        del v4["cc_job_durations"]
        failures = " ".join(validate_receipt.validate(v4))
        self.assertIn("missing field: cc_jobs", failures)
        self.assertIn("missing field: cc_job_durations", failures)

    def test_malformed_duration_fails(self):
        for bad in ("74 min", "74min 5sec", "74min 99sec", "a while"):
            self.assert_one_failure("duration must look like", duration=bad)

    def test_job_durations_accept_measured_entries_and_reject_junk(self):
        for field in ("codex_job_durations", "cc_job_durations",
                      "copilot_job_durations", "cursor_job_durations",
                      "antigravity_job_durations"):
            with self.subTest(field=field):
                self.assertEqual(
                    [],
                    validate_receipt.validate(
                        fields(**{field: "job-a-t1=12min 04sec; job-a-t1-r2=running; "
                                     "job-b=failed; job-c=cancelled"})
                    ),
                )
                self.assert_one_failure(f"{field} must be", **{field: "job-a-t1"})
                self.assert_one_failure(f"{field} must be", **{field: "job-a-t1=soon"})

    def test_an_all_zero_schema_8_block_still_validates(self):
        # The validator doesn't change: a receipt stored before generation
        # started refusing a zero-job run must keep validating.
        self.assertEqual([], validate_receipt.validate(fields(
            codex_jobs="0", codex_job_durations="none",
            cc_jobs="0", cc_job_durations="none",
            copilot_jobs="0", copilot_job_durations="none",
            cursor_jobs="0", cursor_job_durations="none",
            antigravity_jobs="0", antigravity_job_durations="none",
        )))

    def test_block_is_extracted_from_surrounding_markdown(self):
        text = "# notes\n\n[Handoff session receipt]\n" + "\n".join(
            f"{key}: {value}" for key, value in fields().items()
        ) + "\n\nmore prose\n"
        self.assertEqual([], validate_receipt.validate(validate_receipt.extract_block(text)))
        self.assertIsNone(validate_receipt.extract_block("no receipt here"))


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


RECEIPT_ARGS = (
    "--phase", "review", "--claude-session", "abc123",
    "--checks", "unittest", "--codex-jobs", "0", "--cc-jobs", "0",
    "--copilot-jobs", "0", "--cursor-jobs", "0",
    "--scope", "project", "--config-source", "project", "--roles-used", "[]",
)
# The same receipt with the session left to the generator.
NO_SESSION_ARGS = (
    "--phase", "review",
    "--checks", "unittest", "--codex-jobs", "0", "--cc-jobs", "0",
    "--copilot-jobs", "0", "--cursor-jobs", "0",
    "--scope", "project", "--config-source", "project", "--roles-used", "[]",
)
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
CODEX_SESSION_ENV = "CODEX_THREAD_ID"


class MakeReceiptTests(unittest.TestCase):
    def temp_repo(self) -> Path:
        repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repo)
        return Path(repo)

    def run_make(self, *arguments, session_env: str | None = None, codex_env: str | None = None):
        """Inside Claude Code the variable is set and in CI it is not, so every
        run states it: removed unless `session_env` sets it (possibly to "").
        The Codex pair is dropped the same way: inside a Codex driver's shell
        both are set, and the suite must give one answer there too."""
        env = {key: value for key, value in os.environ.items()
               if key not in (SESSION_ENV, CODEX_SESSION_ENV, "CODEX_SESSION_ID")}
        if session_env is not None:
            env[SESSION_ENV] = session_env
        if codex_env is not None:
            env[CODEX_SESSION_ENV] = codex_env
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "make-receipt.py"), *arguments],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def make_receipt_fields(self, repo: Path, *extra) -> dict:
        made = self.run_make("--repo", str(repo), *RECEIPT_ARGS, *extra)
        self.assertEqual(0, made.returncode, made.stderr)
        return validate_receipt.extract_block(made.stdout)

    def test_generated_receipt_validates(self):
        repo = self.temp_repo()
        started = datetime.now(timezone.utc)
        self.write_job(repo, "job-a", started, None)
        made = self.run_make(
            "--repo", str(repo), *RECEIPT_ARGS, "--codex-jobs", "1",
            "--started-at", stamp(started), "--no-save",
        )
        self.assertEqual(0, made.returncode, made.stderr)
        checked = subprocess.run(
            [sys.executable, str(SCRIPT), "-"],
            input=made.stdout, capture_output=True, text=True, check=False,
        )
        self.assertEqual(0, checked.returncode, checked.stdout)

    def test_wrap_up_saves_the_receipt_without_being_asked(self):
        repo = self.temp_repo()
        ended = datetime.now(timezone.utc)
        started = ended - timedelta(minutes=5)
        self.write_job(repo, "job-a", started + timedelta(minutes=1), started + timedelta(minutes=2))
        made = self.run_make(
            "--repo", str(repo), *RECEIPT_ARGS, "--codex-jobs", "1",
            "--started-at", stamp(started),
            "--ended-at", stamp(ended),
        )
        self.assertEqual(0, made.returncode, made.stderr)

        saved = sorted((repo / ".handoff" / "sessions" / f"{ended:%Y%m%d}_abc123").glob("receipt-*.md"))
        self.assertEqual(1, len(saved), saved)
        self.assertEqual(f"receipt-{ended.strftime('%Y%m%dT%H%M%SZ')}.md", saved[0].name)

        checked = subprocess.run(
            [sys.executable, str(SCRIPT), str(saved[0])],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(0, checked.returncode, checked.stdout)

    def make_with_session(self, repo: Path, *flag, session_env: str | None = None, save: bool = False):
        """Run the generator with the session left to `flag` and the environment.

        Writes one in-window job with a matching count, so the new no-job
        guard cannot decide a caller's outcome; a session-resolution refusal
        fires before that window is even measured, so it is unaffected either way.
        """
        started = datetime.now(timezone.utc)
        self.write_job(repo, "job-a", started, None)
        extra = () if save else ("--no-save",)
        return self.run_make(
            "--repo", str(repo), *NO_SESSION_ARGS, "--codex-jobs", "1", *flag,
            "--started-at", stamp(started), *extra,
            session_env=session_env,
        )

    def recorded_session(self, made) -> str:
        self.assertEqual(0, made.returncode, made.stderr)
        return validate_receipt.extract_block(made.stdout)["claude_session"]

    def test_an_omitted_flag_records_the_env_session(self):
        made = self.make_with_session(self.temp_repo(), session_env="env-session-1")
        self.assertEqual("env-session-1", self.recorded_session(made))

    def test_an_omitted_flag_without_the_env_value_is_refused(self):
        for session_env in (None, ""):
            with self.subTest(session_env=session_env):
                repo = self.temp_repo()
                made = self.make_with_session(repo, session_env=session_env, save=True)
                self.assertEqual(1, made.returncode)
                self.assertEqual("", made.stdout)
                self.assertIn(
                    "FAIL no Claude Code session id: CLAUDE_CODE_SESSION_ID is not set in this "
                    "shell. Pass --claude-session <id>, or --claude-session none for a run no "
                    "Claude Code session drove.", made.stderr)
                self.assertFalse((repo / ".handoff" / "sessions").exists())

    def test_none_inside_a_claude_code_session_is_refused(self):
        repo = self.temp_repo()
        made = self.make_with_session(repo, "--claude-session", "none",
                                      session_env="env-session-1", save=True)
        self.assertEqual(1, made.returncode)
        self.assertEqual("", made.stdout)
        self.assertIn(
            "FAIL --claude-session none, but this shell runs inside Claude Code session "
            "env-session-1. Omit --claude-session to record it. To regenerate a receipt for a "
            "run no Claude Code session drove, unset CLAUDE_CODE_SESSION_ID for that one "
            "command.", made.stderr)
        self.assertFalse((repo / ".handoff" / "sessions").exists())

    def test_none_outside_a_claude_code_session_records_none(self):
        for session_env in (None, ""):
            with self.subTest(session_env=session_env):
                repo = self.temp_repo()
                made = self.make_with_session(repo, "--claude-session", "none",
                                              session_env=session_env, save=True)
                self.assertEqual("none", self.recorded_session(made))
                self.assertEqual(1, len(list((repo / ".handoff" / "sessions" / "none")
                                             .glob("receipt-*.md"))))

    def test_an_explicit_id_is_recorded_whatever_the_env_says(self):
        for session_env in (None, "", "env-session-1"):
            with self.subTest(session_env=session_env):
                made = self.make_with_session(self.temp_repo(), "--claude-session", "past-run-7",
                                              session_env=session_env)
                self.assertEqual("past-run-7", self.recorded_session(made))

    def test_the_save_lands_in_the_session_folder_named_for_the_stamp(self):
        repo = self.temp_repo()
        ended = datetime.now(timezone.utc)
        started = ended - timedelta(minutes=5)
        self.write_job(repo, "job-a", started + timedelta(minutes=1), started + timedelta(minutes=2))
        made = self.run_make(
            "--repo", str(repo), *NO_SESSION_ARGS, "--codex-jobs", "1",
            "--started-at", stamp(started), "--ended-at", stamp(ended),
            session_env="env-session-1",
        )
        self.assertEqual(0, made.returncode, made.stderr)
        expected = (repo / ".handoff" / "sessions" / f"{ended:%Y%m%d}_env-session-1"
                    / f"receipt-{ended.strftime('%Y%m%dT%H%M%SZ')}.md")
        self.assertTrue(expected.is_file())
        self.assertEqual(made.stdout.rstrip("\n"), expected.read_text(encoding="utf-8").rstrip("\n"))
        self.assertIn(f"saved: {expected.resolve()}", made.stderr)
        self.assertEqual([], list((repo / ".handoff").glob("receipts*")))

    def run_ended(self, repo: Path, ended: datetime, *session_args, session_env: str | None = None):
        """A save whose receipt ends at `ended`, five minutes after it started.

        Writes one in-window job with a matching count for this call's own
        window, named for `ended` so repeat calls on the same repo each get
        their own job and neither call's window picks up the other's.
        """
        started = ended - timedelta(minutes=5)
        self.write_job(repo, f"job-{ended:%Y%m%dT%H%M%S}",
                       started + timedelta(minutes=1), started + timedelta(minutes=2))
        return self.run_make(
            "--repo", str(repo), *NO_SESSION_ARGS, "--codex-jobs", "1", *session_args,
            "--started-at", stamp(started), "--ended-at", stamp(ended),
            session_env=session_env)

    def test_a_new_session_folder_takes_the_date_the_receipt_ended_on(self):
        repo = self.temp_repo()
        ended = datetime.now(timezone.utc) - timedelta(days=3)
        made = self.run_ended(repo, ended, session_env="env-session-1")
        self.assertEqual(0, made.returncode, made.stderr)
        sessions = repo / ".handoff" / "sessions"
        self.assertEqual([f"{ended:%Y%m%d}_env-session-1"], sorted(p.name for p in sessions.iterdir()))
        self.assertEqual([f"receipt-{ended:%Y%m%dT%H%M%SZ}.md"],
                         sorted(p.name for p in (sessions / f"{ended:%Y%m%d}_env-session-1").iterdir()))

    def test_a_later_run_on_a_later_date_lands_in_the_first_runs_folder(self):
        repo = self.temp_repo()
        first = datetime.now(timezone.utc) - timedelta(days=3)
        second = first + timedelta(days=1)
        for ended in (first, second):
            made = self.run_ended(repo, ended, "--claude-session", "abc123")
            self.assertEqual(0, made.returncode, made.stderr)
        sessions = repo / ".handoff" / "sessions"
        # One session, one folder: the date it was created with, never the second run's.
        self.assertEqual([f"{first:%Y%m%d}_abc123"], sorted(p.name for p in sessions.iterdir()))
        self.assertEqual([f"receipt-{first:%Y%m%dT%H%M%SZ}.md", f"receipt-{second:%Y%m%dT%H%M%SZ}.md"],
                         sorted(p.name for p in (sessions / f"{first:%Y%m%d}_abc123").iterdir()))
        self.assertIn(f"saved: {(sessions / f'{first:%Y%m%d}_abc123').resolve()}", made.stderr)

    def test_a_none_receipt_stays_in_the_one_bare_folder_whatever_its_date(self):
        repo = self.temp_repo()
        first = datetime.now(timezone.utc) - timedelta(days=3)
        for ended in (first, first + timedelta(days=1)):
            made = self.run_ended(repo, ended, "--claude-session", "none")
            self.assertEqual(0, made.returncode, made.stderr)
        sessions = repo / ".handoff" / "sessions"
        self.assertEqual(["none"], sorted(p.name for p in sessions.iterdir()))
        self.assertEqual(2, len(list((sessions / "none").glob("receipt-*.md"))))

    def test_an_unsafe_id_is_refused_before_anything_is_printed_or_written(self):
        for unsafe in ("../x", "a/b", ".", "-x", " abc"):
            for extra in ((), ("--no-save",)):
                with self.subTest(unsafe=unsafe, extra=extra):
                    repo = self.temp_repo()
                    made = self.run_make(
                        "--repo", str(repo), *NO_SESSION_ARGS, f"--claude-session={unsafe}",
                        "--started-at", stamp(datetime.now(timezone.utc)), *extra,
                    )
                    self.assertEqual(1, made.returncode, made.stderr)
                    self.assertEqual("", made.stdout)
                    self.assertIn(f"FAIL not a usable session id: {unsafe!r}", made.stderr)
                    self.assertFalse((repo / ".handoff" / "sessions").exists())
                    self.assertFalse((repo / ".handoff" / "x").exists())
                    self.assertFalse((repo / "x").exists())

    def test_a_symlinked_component_is_refused_before_anything_is_printed(self):
        for kind in ("sessions", "session-folder", "file"):
            with self.subTest(kind=kind):
                repo = self.temp_repo()
                outside = repo / "outside"
                outside.mkdir()
                ended = datetime.now(timezone.utc)
                started = ended - timedelta(minutes=5)
                # An in-window job with a matching count, so the new no-job
                # guard cannot decide this test's outcome either.
                self.write_job(repo, "job-a", started + timedelta(minutes=1), started + timedelta(minutes=2))
                sessions = repo / ".handoff" / "sessions"
                sessions.mkdir(parents=True)
                if kind == "sessions":
                    sessions.rmdir()
                    sessions.symlink_to(outside, target_is_directory=True)
                    broken = repo.resolve() / ".handoff" / "sessions"
                elif kind == "session-folder":
                    (sessions / f"{ended:%Y%m%d}_abc123").symlink_to(outside, target_is_directory=True)
                    broken = repo.resolve() / ".handoff" / "sessions" / f"{ended:%Y%m%d}_abc123"
                else:
                    (sessions / f"{ended:%Y%m%d}_abc123").mkdir()
                    (sessions / f"{ended:%Y%m%d}_abc123"
                     / f"receipt-{ended.strftime('%Y%m%dT%H%M%SZ')}.md"
                     ).symlink_to(outside / "elsewhere.md")
                    broken = (repo.resolve() / ".handoff" / "sessions" / f"{ended:%Y%m%d}_abc123"
                              / f"receipt-{ended.strftime('%Y%m%dT%H%M%SZ')}.md")
                made = self.run_make(
                    "--repo", str(repo), *RECEIPT_ARGS, "--codex-jobs", "1",
                    "--started-at", stamp(started), "--ended-at", stamp(ended),
                )
                self.assertEqual(1, made.returncode, made.stderr)
                self.assertEqual("", made.stdout)
                self.assertIn(f"FAIL refusing a symlink in the evidence path: {broken}", made.stderr)
                self.assertEqual([], list(outside.iterdir()))

    def test_a_legacy_folder_adds_a_migration_note_after_a_save(self):
        repo = self.temp_repo()
        (repo / ".handoff" / "receipts").mkdir(parents=True)
        made = self.make_with_session(repo, "--claude-session", "abc123", save=True)
        self.assertEqual(0, made.returncode, made.stderr)
        notes = [line for line in made.stderr.splitlines() if line.startswith("note: ")]
        self.assertEqual(1, len(notes), made.stderr)
        self.assertIn(".handoff/receipts", notes[0])
        self.assertIn("migrate-sessions.py --repo", notes[0])
        self.assertLess(made.stderr.index("saved: "), made.stderr.index("note: "))

    def test_no_note_without_a_legacy_folder_or_without_a_save(self):
        repo = self.temp_repo()
        made = self.make_with_session(repo, "--claude-session", "abc123", save=True)
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertIn("[Handoff session receipt]", made.stdout)
        self.assertNotIn("note:", made.stderr)
        legacy = self.temp_repo()
        (legacy / ".handoff" / "transcripts").mkdir(parents=True)
        made = self.make_with_session(legacy, "--claude-session", "abc123")
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertIn("[Handoff session receipt]", made.stdout)
        self.assertNotIn("note:", made.stderr)

    def test_start_needs_no_session_id(self):
        repo = self.temp_repo()
        self.assertEqual(0, self.run_make("--start", "--repo", str(repo)).returncode)
        self.assertEqual(0, self.run_make("--start", "--repo", str(repo),
                                          session_env="env-session-1").returncode)

    def test_phase_and_checks_stay_required_without_start(self):
        made = self.run_make("--repo", str(self.temp_repo()), "--claude-session", "abc123")
        self.assertEqual(2, made.returncode)
        self.assertIn("--phase and --checks are required unless --start", made.stderr)

    def test_a_multiline_field_is_refused_before_anything_is_written(self):
        repo = self.temp_repo()
        started = datetime.now(timezone.utc)
        self.write_job(repo, "job-a", started, None)
        made = self.run_make(
            "--repo", str(repo),
            "--phase", "review", "--claude-session", "abc123",
            "--checks", "pytest\nnpm test",
            "--codex-jobs", "1", "--cc-jobs", "0", "--copilot-jobs", "0",
            "--scope", "project", "--config-source", "project", "--roles-used", "[]",
            "--started-at", stamp(started),
        )
        self.assertEqual(1, made.returncode)
        self.assertIn("checks contains a newline", made.stderr)
        self.assertNotIn("[Handoff session receipt]", made.stdout)
        self.assertFalse((repo / ".handoff" / "sessions").exists())

    def test_no_save_leaves_nothing_on_disk(self):
        repo = self.temp_repo()
        started = datetime.now(timezone.utc)
        self.write_job(repo, "job-a", started, None)
        made = self.run_make(
            "--repo", str(repo), *RECEIPT_ARGS, "--codex-jobs", "1",
            "--started-at", stamp(started), "--no-save",
        )
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertIn("[Handoff session receipt]", made.stdout)
        self.assertFalse((repo / ".handoff" / "sessions").exists())

    # --- The run's goal is kept beside its receipt -------------------------------

    GOAL_TEMPLATE = (
        "# Handoff Goal\n\n## Goal\nShip it.\n\n## Spec Review\n{spec}\n\n## Tasks\n"
        "| id | task | jobId |\n| --- | --- | --- |\n| T1 | build | {task} |\n\n"
        "## Arbitration\n{arbitration}\n\n## Notes\n{notes}\n")

    def goal(self, task="job-a", spec="status: not run", arbitration="none", notes="n/a") -> bytes:
        return self.GOAL_TEMPLATE.format(
            task=task, spec=spec, arbitration=arbitration, notes=notes).encode("utf-8")

    def save_with_goal(self, repo: Path, goal: bytes | None, *extra, ended: datetime | None = None):
        """One saved receipt for `job-a` (a run's own job) with `goal` as goal.md.

        `ended` pins the stamp, so two calls with the same `ended` are a retry
        of the same run. Returns (process, session folder, stamp text).
        """
        ended = ended or datetime.now(timezone.utc).replace(microsecond=0)
        started = ended - timedelta(minutes=5)
        if not (repo / ".handoff" / "jobs" / "job-a").exists():
            self.write_job(repo, "job-a", started + timedelta(minutes=1), started + timedelta(minutes=2))
        if goal is not None:
            (repo / ".handoff").mkdir(exist_ok=True)
            (repo / ".handoff" / "goal.md").write_bytes(goal)
        made = self.run_make(
            "--repo", str(repo), *RECEIPT_ARGS, "--codex-jobs", "1",
            "--started-at", stamp(started), "--ended-at", stamp(ended), *extra)
        folder = repo / ".handoff" / "sessions" / f"{ended:%Y%m%d}_abc123"
        return made, folder, ended.strftime("%Y%m%dT%H%M%SZ")

    def test_the_goal_is_saved_beside_the_receipt_byte_for_byte(self):
        repo = self.temp_repo()
        # Bytes a text round trip would change: CRLF, a non-ASCII character, an invalid
        # UTF-8 byte and no trailing newline. The copy is of the file, not of a decoding.
        goal = self.goal(notes="caf\u00e9").replace(b"\n", b"\r\n") + b"\xff tail"
        made, folder, run = self.save_with_goal(repo, goal)
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertEqual(goal, (folder / f"goal-{run}.md").read_bytes())
        self.assertIn(f"goal: {(folder / f'goal-{run}.md').resolve()}", made.stderr)
        self.assertIn(f"saved: {(folder / f'receipt-{run}.md').resolve()}", made.stderr)
        # `goal:` is not `saved:`, which the migration greps transcripts for; and the
        # atomic publish leaves no temp file behind.
        self.assertNotIn("saved: " + str(folder / f"goal-{run}.md"), made.stderr)
        self.assertEqual([f"goal-{run}.md", f"receipt-{run}.md"], sorted(p.name for p in folder.iterdir()))

    def test_a_goal_that_names_no_indexed_job_is_not_saved(self):
        # The tryout case: a run that wrote no goal of its own leaves the previous run's goal.md.
        repo = self.temp_repo()
        made, folder, run = self.save_with_goal(repo, self.goal(task="job-someone-elses"))
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertIn("goal: not saved (goal.md records no jobId this receipt indexes)", made.stderr)
        self.assertEqual([f"receipt-{run}.md"], sorted(p.name for p in folder.iterdir()))
        self.assertIn(f"saved: {(folder / f'receipt-{run}.md').resolve()}", made.stderr)

    def test_no_goal_file_means_no_snapshot_and_the_receipt_still_saves(self):
        repo = self.temp_repo()
        made, folder, run = self.save_with_goal(repo, None)
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertIn(f"goal: not saved (no goal file at {repo.resolve() / '.handoff' / 'goal.md'})", made.stderr)
        self.assertEqual([f"receipt-{run}.md"], sorted(p.name for p in folder.iterdir()))

    def test_no_save_writes_neither_file(self):
        repo = self.temp_repo()
        made, _, _ = self.save_with_goal(repo, self.goal(), "--no-save")
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertIn("[Handoff session receipt]", made.stdout)
        self.assertNotIn("goal:", made.stderr)
        self.assertFalse((repo / ".handoff" / "sessions").exists())

    def test_a_spec_review_round_id_alone_is_enough(self):
        # A `planning` receipt, where only the spec review and the arbiter ran.
        repo = self.temp_repo()
        goal = self.goal(task="-", spec="status: consensus\nround 1: job-a \u2014 2 blocking, both accepted")
        made, folder, run = self.save_with_goal(repo, goal)
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertEqual(goal, (folder / f"goal-{run}.md").read_bytes())

    def test_an_arbitration_rulings_job_id_alone_is_enough(self):
        repo = self.temp_repo()
        goal = self.goal(task="-", arbitration="spec gate \u00b7 plan \u00b7 job-a \u00b7 approve \u00b7 fine \u00b7 same-vendor")
        made, folder, run = self.save_with_goal(repo, goal)
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertTrue((folder / f"goal-{run}.md").is_file())

    def test_a_job_mentioned_only_in_a_reason_or_in_notes_does_not_count(self):
        cases = {
            "review reason": dict(spec="round 1: job-other \u2014 job-a was flagged as slow"),
            "ruling reason": dict(arbitration="spec gate \u00b7 plan \u00b7 job-other \u00b7 approve \u00b7 job-a looked fine"),
            "notes": dict(notes="job-a is the job of this run, says a note"),
            "round id not first": dict(spec="round 1: job-other and job-a \u2014 both"),
            "ruling gate or task field": dict(arbitration="job-a \u00b7 job-a \u00b7 job-other \u00b7 approve \u00b7 r"),
        }
        for name, parts in cases.items():
            with self.subTest(name=name):
                repo = self.temp_repo()
                made, folder, run = self.save_with_goal(repo, self.goal(task="job-other", **parts))
                self.assertEqual(0, made.returncode, made.stderr)
                self.assertIn("goal: not saved (goal.md records no jobId this receipt indexes)", made.stderr)
                self.assertFalse((folder / f"goal-{run}.md").exists())

    def test_an_annotated_job_id_cell_still_matches(self):
        repo = self.temp_repo()
        goal = self.goal(task="job-a (af87197, merged efa24ae)")
        made, folder, run = self.save_with_goal(repo, goal)
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertEqual(goal, (folder / f"goal-{run}.md").read_bytes())

    def test_a_symlink_at_the_snapshot_path_is_refused_before_anything_is_printed(self):
        repo = self.temp_repo()
        outside = repo / "outside"
        outside.mkdir()
        ended = datetime.now(timezone.utc).replace(microsecond=0)
        run = ended.strftime("%Y%m%dT%H%M%SZ")
        folder = repo / ".handoff" / "sessions" / f"{ended:%Y%m%d}_abc123"
        folder.mkdir(parents=True)
        (folder / f"goal-{run}.md").symlink_to(outside / "elsewhere.md")
        made, _, _ = self.save_with_goal(repo, self.goal(), ended=ended)
        self.assertEqual(1, made.returncode, made.stderr)
        self.assertEqual("", made.stdout)
        self.assertIn(f"FAIL refusing a symlink in the evidence path: {repo.resolve() / '.handoff' / 'sessions' / folder.name / f'goal-{run}.md'}",
                      made.stderr)
        self.assertEqual([], list(outside.iterdir()))
        self.assertFalse((folder / f"receipt-{run}.md").exists())

    def test_a_failed_snapshot_write_saves_no_receipt_and_a_retry_writes_both(self):
        repo = self.temp_repo()
        ended = datetime.now(timezone.utc).replace(microsecond=0)
        run = ended.strftime("%Y%m%dT%H%M%SZ")
        folder = repo / ".handoff" / "sessions" / f"{ended:%Y%m%d}_abc123"
        (folder / f"goal-{run}.md").mkdir(parents=True)   # something that is not a file stands there
        made, _, _ = self.save_with_goal(repo, self.goal(), ended=ended)
        self.assertEqual(1, made.returncode, made.stderr)
        self.assertEqual("", made.stdout)
        self.assertIn(f"FAIL cannot save the goal snapshot to {folder.resolve() / f'goal-{run}.md'}:", made.stderr)
        self.assertNotIn("saved:", made.stderr)
        self.assertEqual([f"goal-{run}.md"], sorted(p.name for p in folder.iterdir()))   # no receipt, no temp file
        (folder / f"goal-{run}.md").rmdir()
        made, _, _ = self.save_with_goal(repo, self.goal(), ended=ended)
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertEqual([f"goal-{run}.md", f"receipt-{run}.md"], sorted(p.name for p in folder.iterdir()))

    def test_a_same_stamp_retry_overwrites_both_files(self):
        repo = self.temp_repo()
        ended = datetime.now(timezone.utc).replace(microsecond=0)
        made, folder, run = self.save_with_goal(repo, self.goal(notes="first"), ended=ended)
        self.assertEqual(0, made.returncode, made.stderr)
        receipt = folder / f"receipt-{run}.md"
        receipt.write_text("stale\n")
        later = self.goal(notes="second")
        made, _, _ = self.save_with_goal(repo, later, ended=ended)
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertEqual(later, (folder / f"goal-{run}.md").read_bytes())
        self.assertEqual(made.stdout.rstrip("\n"), receipt.read_text().rstrip("\n"))

    def test_a_regenerated_receipt_whose_goal_no_longer_matches_leaves_the_old_snapshot(self):
        repo = self.temp_repo()
        ended = datetime.now(timezone.utc).replace(microsecond=0)
        first = self.goal(notes="the run's own goal")
        made, folder, run = self.save_with_goal(repo, first, ended=ended)
        self.assertEqual(0, made.returncode, made.stderr)
        made, _, _ = self.save_with_goal(repo, self.goal(task="job-a-later-run"), ended=ended)
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertIn("goal: not saved (goal.md records no jobId this receipt indexes)", made.stderr)
        # Not deleted, not replaced: the reader ignores it unless it matches the receipt.
        self.assertEqual(first, (folder / f"goal-{run}.md").read_bytes())

    def test_invalid_arguments_refuse_to_emit_a_receipt(self):
        made = self.run_make(
            "--repo", str(self.temp_repo()),
            "--phase", "vibes", "--claude-session", "abc123",
            "--checks", "unittest", "--codex-jobs", "1",
            "--started-at", stamp(datetime.now(timezone.utc)),
        )
        self.assertEqual(1, made.returncode)
        self.assertNotIn("[Handoff session receipt]", made.stdout)
        self.assertIn("FAIL phase must be one of", made.stderr)

    def test_start_marker_is_what_the_receipt_measures(self):
        repo = self.temp_repo()
        started = self.run_make("--start", "--repo", str(repo))
        self.assertEqual(0, started.returncode, started.stderr)
        marker = repo / ".handoff" / "session-start"
        self.assertTrue(marker.is_file())
        # One job, submitted after the marker: it falls inside both windows
        # measured below, the narrow one and the 74-minute-wide one.
        self.write_job(repo, "job-a", datetime.now(timezone.utc), None)

        # The subprocess reads the clock after the marker is stamped; allow a slow runner a few seconds.
        self.assertRegex(self.make_receipt_fields(repo, "--codex-jobs", "1")["duration"], r"^0min 0[0-4]sec$")

        marker.write_text(stamp(datetime.now(timezone.utc) - timedelta(minutes=74)) + "\n")
        self.assertRegex(self.make_receipt_fields(repo, "--codex-jobs", "1")["duration"], r"^74min 0[0-4]sec$")

    def test_missing_start_marker_refuses_to_emit_a_receipt(self):
        made = self.run_make("--repo", str(self.temp_repo()), *RECEIPT_ARGS)
        self.assertEqual(1, made.returncode)
        self.assertNotIn("[Handoff session receipt]", made.stdout)
        self.assertIn("no session start recorded", made.stderr)

    @staticmethod
    def write_job(repo: Path, name: str, submitted: datetime,
                  ended: datetime | None, backend: str | None = None,
                  live: bool = True) -> Path:
        job = repo / ".handoff" / "jobs" / name
        job.mkdir(parents=True)
        backend_line = f"backend={backend}\n" if backend else ""
        (job / "meta").write_text(f"label=t\n{backend_line}submitted_at={stamp(submitted)}\n")
        if ended is not None:
            (job / "exit_code").write_text("0\n")
            os.utime(job / "exit_code", (ended.timestamp(), ended.timestamp()))
        elif live:
            # This test process stands in for the worker that is still running.
            (job / "pid").write_text(f"{os.getpid()}\n")
        return job

    def test_job_durations_are_measured_from_job_state(self):
        repo = self.temp_repo()
        started = datetime.now(timezone.utc) - timedelta(hours=1)

        self.write_job(repo, "job-earlier-run", started - timedelta(minutes=1), started)
        self.write_job(repo, "job-a-t1", started + timedelta(minutes=1),
                       started + timedelta(minutes=3, seconds=5))
        self.write_job(repo, "job-a-t1-r2", started + timedelta(minutes=2), None)

        emitted = self.make_receipt_fields(repo, "--started-at", stamp(started),
                                           "--codex-jobs", "2")
        self.assertEqual(
            "job-a-t1=2min 05sec; job-a-t1-r2=running",
            emitted["codex_job_durations"],
        )
        # A job dir with no backend= line predates backend dispatch: codex.
        self.assertEqual("none", emitted["cc_job_durations"])

    def test_a_job_that_ended_without_exit_code_reads_its_state(self):
        """A worker killed before it wrote exit_code is not running.

        The 2026-12-06 Cursor tryout lost four jobs to a SIGKILL, and the receipt
        listed all four as running. It reads what `status` reports instead.
        """
        repo = self.temp_repo()
        started = datetime.now(timezone.utc) - timedelta(hours=1)
        self.write_job(repo, "job-a", started + timedelta(minutes=1), None, live=False)
        cancelled = self.write_job(repo, "job-b", started + timedelta(minutes=2), None, live=False)
        (cancelled / "cancelled").touch()
        self.write_job(repo, "job-c", started + timedelta(minutes=3), None)

        emitted = self.make_receipt_fields(repo, "--started-at", stamp(started),
                                           "--codex-jobs", "3")
        self.assertEqual("job-a=failed; job-b=cancelled; job-c=running",
                         emitted["codex_job_durations"])

    def test_a_job_that_finishes_during_the_probe_gets_its_measured_duration(self):
        """A finished job must not become an entry the validator refuses.

        `job_state` now reads exit_code again after a dead pid, so it can answer
        DONE for a job that had none when the durations were first measured. The
        entry then has to be a measured duration, never `job-a=done`.
        """
        # A worker that failed finishes the same way, and is measured the same way.
        for code in ("0", "1"):
            with self.subTest(exit_code=code):
                repo = self.temp_repo()
                # Truncated, as stamp() writes it: a submitted_at with no microseconds
                # must not sort before the window's own start.
                started = (datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1))
                ended = started + timedelta(minutes=2, seconds=5)
                job = self.write_job(repo, "job-a", started + timedelta(minutes=1), None, live=False)
                (job / "exit_code").write_text(code + "\n")
                os.utime(job / "exit_code", (ended.timestamp(), ended.timestamp()))

                real_is_file = Path.is_file
                seen = []

                def hidden_once(path):
                    # The first look at exit_code misses; the worker writes it before
                    # the next look, which is the one job_state makes after the dead pid.
                    # Compared by name: job_durations globs a resolved repo path.
                    if path.name == "exit_code":
                        seen.append(path)
                        if len(seen) == 1:
                            return False
                    return real_is_file(path)

                with unittest.mock.patch.object(Path, "is_file", autospec=True,
                                                side_effect=hidden_once):
                    durations = make_receipt.job_durations(repo, started, started + timedelta(hours=1))
                self.assertGreaterEqual(len(seen), 2, "exit_code was read only once")
                # Submitted one minute in, finished 65 seconds later.
                self.assertEqual("job-a=1min 05sec", durations["codex"])

    def test_mixed_backend_jobs_are_partitioned_by_their_meta(self):
        repo = self.temp_repo()
        started = datetime.now(timezone.utc) - timedelta(hours=1)

        self.write_job(repo, "job-cx", started + timedelta(minutes=1),
                       started + timedelta(minutes=2), backend="codex")
        self.write_job(repo, "job-cc", started + timedelta(minutes=3),
                       started + timedelta(minutes=5, seconds=30), backend="claude")
        self.write_job(repo, "job-cc-r2", started + timedelta(minutes=6), None,
                       backend="claude")

        self.write_job(repo, "job-cp", started + timedelta(minutes=7),
                       started + timedelta(minutes=8, seconds=15), backend="copilot")
        self.write_job(repo, "job-cu", started + timedelta(minutes=9),
                       started + timedelta(minutes=13), backend="cursor")

        emitted = self.make_receipt_fields(repo, "--started-at", stamp(started),
                                           "--codex-jobs", "1", "--cc-jobs", "2",
                                           "--copilot-jobs", "1", "--cursor-jobs", "1")
        self.assertEqual("job-cx=1min 00sec", emitted["codex_job_durations"])
        self.assertEqual("job-cc=2min 30sec; job-cc-r2=running", emitted["cc_job_durations"])
        self.assertEqual("job-cp=1min 15sec", emitted["copilot_job_durations"])
        self.assertEqual("job-cu=4min 00sec", emitted["cursor_job_durations"])

    def test_jobs_split_five_ways(self):
        """R7.2: one job directory per backend gives five correct counts."""
        repo = self.temp_repo()
        started = datetime.now(timezone.utc) - timedelta(hours=1)
        for offset, backend in enumerate(("codex", "claude", "copilot", "cursor", "antigravity")):
            self.write_job(repo, f"job-{backend}", started + timedelta(minutes=1 + 2 * offset),
                           started + timedelta(minutes=2 + 2 * offset), backend=backend)

        counts = ("--codex-jobs", "1", "--cc-jobs", "1", "--copilot-jobs", "1",
                  "--cursor-jobs", "1", "--antigravity-jobs", "1")
        emitted = self.make_receipt_fields(repo, "--started-at", stamp(started), *counts)
        for field, backend in (("codex", "codex"), ("cc", "claude"), ("copilot", "copilot"),
                               ("cursor", "cursor"), ("antigravity", "antigravity")):
            self.assertEqual("1", emitted[f"{field}_jobs"], field)
            self.assertEqual(f"job-{backend}=1min 00sec", emitted[f"{field}_job_durations"], field)
        self.assertEqual("8", emitted["receipt_schema_version"])
        checked = subprocess.run(
            [sys.executable, str(SCRIPT), "-"],
            input="[Handoff session receipt]\n" + "\n".join(f"{k}: {v}" for k, v in emitted.items()),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(0, checked.returncode, checked.stdout)

        # An antigravity job is never folded into the codex count: declaring it
        # there, as an engine older than v8 would have counted it, is refused.
        made = self.run_make("--repo", str(repo), *RECEIPT_ARGS, "--started-at", stamp(started),
                             "--codex-jobs", "2", "--cc-jobs", "1", "--copilot-jobs", "1",
                             "--cursor-jobs", "1", "--antigravity-jobs", "0")
        self.assertEqual(1, made.returncode)
        self.assertIn("antigravity_jobs is 0 but antigravity_job_durations has 1", made.stderr)

    def test_an_unknown_backend_line_buckets_as_codex(self):
        repo = self.temp_repo()
        started = datetime.now(timezone.utc) - timedelta(hours=1)
        self.write_job(repo, "job-x", started + timedelta(minutes=1),
                       started + timedelta(minutes=2), backend="gemini")
        emitted = self.make_receipt_fields(repo, "--started-at", stamp(started),
                                           "--codex-jobs", "1")
        self.assertEqual("job-x=1min 00sec", emitted["codex_job_durations"])
        self.assertEqual("none", emitted["copilot_job_durations"])
        self.assertEqual("none", emitted["cursor_job_durations"])
        self.assertEqual("none", emitted["antigravity_job_durations"])

    def test_ended_at_pins_the_far_end_of_the_duration(self):
        repo = self.temp_repo()
        started = datetime.now(timezone.utc) - timedelta(hours=9)
        ended = started + timedelta(minutes=74)
        self.write_job(repo, "job-a", started + timedelta(minutes=1), started + timedelta(minutes=2))
        emitted = self.make_receipt_fields(
            repo, "--started-at", stamp(started), "--ended-at", stamp(ended), "--codex-jobs", "1")
        self.assertEqual("74min 00sec", emitted["duration"])

    def test_ended_at_in_the_future_refuses_to_emit(self):
        made = self.run_make(
            "--repo", str(self.temp_repo()), *RECEIPT_ARGS,
            "--started-at", stamp(datetime.now(timezone.utc) - timedelta(hours=1)),
            "--ended-at", stamp(datetime.now(timezone.utc) + timedelta(hours=1)),
        )
        self.assertEqual(1, made.returncode)
        self.assertNotIn("[Handoff session receipt]", made.stdout)
        self.assertIn("is in the future", made.stderr)

    def test_a_job_submitted_after_the_end_is_a_later_run(self):
        repo = self.temp_repo()
        started = datetime.now(timezone.utc) - timedelta(hours=2)
        ended = started + timedelta(minutes=30)
        self.write_job(repo, "job-inside", started + timedelta(minutes=1),
                       started + timedelta(minutes=4))
        self.write_job(repo, "job-later-run", ended + timedelta(minutes=1),
                       ended + timedelta(minutes=2))
        emitted = self.make_receipt_fields(
            repo, "--started-at", stamp(started), "--ended-at", stamp(ended),
            "--codex-jobs", "1")
        self.assertEqual("job-inside=3min 00sec", emitted["codex_job_durations"])

    def test_a_count_the_durations_do_not_support_refuses_to_emit(self):
        """The defect that produced receipt-20260910T022551Z: a session-start
        marker stamped after the run's first job silently drops that job from
        the durations while the hand-passed count still claims it."""

        repo = self.temp_repo()
        started = datetime.now(timezone.utc) - timedelta(hours=1)
        self.write_job(repo, "job-before-the-marker", started - timedelta(minutes=20),
                       started - timedelta(minutes=14))
        self.write_job(repo, "job-after", started + timedelta(minutes=1),
                       started + timedelta(minutes=3))

        made = self.run_make("--repo", str(repo), *RECEIPT_ARGS,
                             "--started-at", stamp(started), "--codex-jobs", "2")
        self.assertEqual(1, made.returncode)
        self.assertNotIn("[Handoff session receipt]", made.stdout)
        self.assertIn("codex_jobs is 2 but codex_job_durations has 1", made.stderr)

    def test_widening_the_window_makes_that_receipt_emit(self):
        repo = self.temp_repo()
        started = datetime.now(timezone.utc) - timedelta(hours=1)
        self.write_job(repo, "job-first", started - timedelta(minutes=20),
                       started - timedelta(minutes=14))
        self.write_job(repo, "job-after", started + timedelta(minutes=1),
                       started + timedelta(minutes=3))

        emitted = self.make_receipt_fields(
            repo, "--started-at", stamp(started - timedelta(minutes=20)),
            "--codex-jobs", "2")
        self.assertEqual(
            "job-first=6min 00sec; job-after=2min 00sec",
            emitted["codex_job_durations"],
        )

    def test_zero_jobs_in_the_window_is_refused(self):
        for extra in ((), ("--no-save",)):
            with self.subTest(extra=extra):
                repo = self.temp_repo()
                made = self.run_make(
                    "--repo", str(repo), *RECEIPT_ARGS,
                    "--started-at", stamp(datetime.now(timezone.utc)), *extra,
                )
                self.assertEqual(1, made.returncode, made.stderr)
                self.assertEqual("", made.stdout)
                self.assertIn("no delegated job was submitted between", made.stderr)
                self.assertIn("a run that delegated nothing gets no receipt", made.stderr)
                self.assertFalse((repo / ".handoff" / "sessions").exists())

    def test_a_job_only_before_the_start_does_not_count_and_is_refused(self):
        repo = self.temp_repo()
        started = datetime.now(timezone.utc) - timedelta(hours=1)
        self.write_job(repo, "job-too-early", started - timedelta(minutes=10),
                       started - timedelta(minutes=5))
        made = self.run_make(
            "--repo", str(repo), *RECEIPT_ARGS, "--started-at", stamp(started),
        )
        self.assertEqual(1, made.returncode, made.stderr)
        self.assertEqual("", made.stdout)
        self.assertIn("no delegated job was submitted between", made.stderr)
        self.assertIn("a run that delegated nothing gets no receipt", made.stderr)
        self.assertFalse((repo / ".handoff" / "sessions").exists())

    def test_one_job_alone_suffices_for_each_backend(self):
        """R: a repo holding only one backend's job, with only that backend's
        count set to 1, is enough to pass the no-job guard and save."""
        count_flag = {"codex": "--codex-jobs", "claude": "--cc-jobs", "copilot": "--copilot-jobs",
                      "cursor": "--cursor-jobs", "antigravity": "--antigravity-jobs"}
        count_field = {"codex": "codex_jobs", "claude": "cc_jobs", "copilot": "copilot_jobs",
                       "cursor": "cursor_jobs", "antigravity": "antigravity_jobs"}
        for backend in ("codex", "claude", "copilot", "cursor", "antigravity"):
            with self.subTest(backend=backend):
                repo = self.temp_repo()
                started = datetime.now(timezone.utc) - timedelta(minutes=10)
                self.write_job(repo, f"job-{backend}", started + timedelta(minutes=1),
                               started + timedelta(minutes=2), backend=backend)
                made = self.run_make(
                    "--repo", str(repo), *RECEIPT_ARGS, count_flag[backend], "1",
                    "--started-at", stamp(started),
                )
                self.assertEqual(0, made.returncode, made.stderr)
                emitted = validate_receipt.extract_block(made.stdout)
                self.assertEqual("1", emitted[count_field[backend]])
                for other, field in count_field.items():
                    if other != backend:
                        self.assertEqual("none", emitted[field.replace("_jobs", "_job_durations")])
                saved = sorted((repo / ".handoff" / "sessions").glob("*/receipt-*.md"))
                self.assertEqual(1, len(saved), saved)

    def make_with_both_sessions(self, repo: Path, *flags, claude_env=None, codex_env=None,
                                 save: bool = False):
        """Run the generator with both session flags left to `flags` and the two variables."""
        started = datetime.now(timezone.utc)
        self.write_job(repo, "job-a", started, None)
        extra = () if save else ("--no-save",)
        return self.run_make(
            "--repo", str(repo), *NO_SESSION_ARGS, "--codex-jobs", "1", *flags,
            "--started-at", stamp(started), *extra,
            session_env=claude_env, codex_env=codex_env,
        )

    def test_every_row_of_the_session_flag_table(self):
        """The table in plan_codex-driver.md, row by row, as the generator answers it."""
        # (claude flag, codex flag, claude var, codex var) -> ("claude"|"codex"|"none", id) or a refusal
        rows = [
            (None, None, "sid-1", None, ("claude", "sid-1")),
            (None, None, None, "thread-1", ("codex", "thread-1")),
            (None, None, "sid-1", "thread-1", "refuse: both"),
            (None, None, None, None, "refuse: neither"),
            ("past-7", None, None, None, ("claude", "past-7")),
            ("past-7", None, "sid-1", "thread-1", ("claude", "past-7")),
            ("none", None, None, None, ("none", "none")),
            ("none", None, "sid-1", None, "refuse: omit"),
            ("none", None, None, "thread-1", "refuse: omit"),
            (None, "thread-1", None, None, ("codex", "thread-1")),
            (None, "thread-1", "sid-1", "thread-1", ("codex", "thread-1")),
            (None, "none", None, None, "refuse: give an id"),
            (None, "none", "sid-1", "thread-1", "refuse: give an id"),
            ("sid-1", "thread-1", None, None, "refuse: at most one"),
            ("sid-1", "thread-1", "sid-1", "thread-1", "refuse: at most one"),
        ]
        for claude_flag, codex_flag, claude_var, codex_var, expected in rows:
            with self.subTest(claude=claude_flag, codex=codex_flag,
                              claude_env=claude_var, codex_env=codex_var):
                repo = self.temp_repo()
                flags = []
                if claude_flag is not None:
                    flags += ["--claude-session", claude_flag]
                if codex_flag is not None:
                    flags += ["--codex-session", codex_flag]
                made = self.make_with_both_sessions(repo, *flags, claude_env=claude_var,
                                                    codex_env=codex_var, save=True)
                if isinstance(expected, str):
                    self.assertEqual(1, made.returncode, made.stderr)
                    self.assertEqual("", made.stdout)
                    self.assertFalse((repo / ".handoff" / "sessions").exists())
                    if expected == "refuse: both":
                        # Both ids and both flags, so the driver can see which to drop.
                        for needle in ("sid-1", "thread-1", "--claude-session", "--codex-session"):
                            self.assertIn(needle, made.stderr)
                    elif expected == "refuse: omit":
                        self.assertIn("Omit", made.stderr)
                    elif expected == "refuse: give an id":
                        self.assertIn("--codex-session", made.stderr)
                    elif expected == "refuse: at most one":
                        self.assertIn("at most one", made.stderr)
                    else:
                        self.assertIn("no Claude Code session id", made.stderr)
                        self.assertIn("--codex-session <id>", made.stderr)
                    continue
                self.assertEqual(0, made.returncode, made.stderr)
                emitted = validate_receipt.extract_block(made.stdout)
                driver, session = expected
                self.assertEqual(session, emitted.get("claude_session") if driver != "codex" else emitted.get("codex_session"))
                if driver == "codex":
                    self.assertEqual("none", emitted["claude_session"])
                else:
                    self.assertNotIn("codex_session", emitted)
                self.assertEqual([], validate_receipt.validate(dict(emitted)))

    def test_a_codex_receipt_names_the_thread_on_the_line_after_claude_session(self):
        repo = self.temp_repo()
        made = self.make_with_both_sessions(repo, codex_env="01a2bd3a-ef2b", save=True)
        self.assertEqual(0, made.returncode, made.stderr)
        block = made.stdout.splitlines()
        at = block.index("claude_session: none")
        self.assertEqual("codex_session: 01a2bd3a-ef2b", block[at + 1])
        # A receipt that names a Claude session carries no codex_session line at all.
        claude = self.make_with_both_sessions(self.temp_repo(), claude_env="sid-1")
        self.assertNotIn("codex_session", claude.stdout)

    def test_a_codex_receipt_saves_into_the_threads_folder(self):
        repo = self.temp_repo()
        made = self.make_with_both_sessions(repo, codex_env="thread-9", save=True)
        self.assertEqual(0, made.returncode, made.stderr)
        saved = sorted((repo / ".handoff" / "sessions").glob("*/receipt-*.md"))
        self.assertEqual(1, len(saved), saved)
        self.assertTrue(saved[0].parent.name.endswith("_thread-9"), saved[0])
        self.assertEqual(0, subprocess.run(
            [sys.executable, str(SCRIPT), str(saved[0])],
            capture_output=True, text=True, check=False).returncode)

    def test_the_claude_refusals_still_say_what_they_said(self):
        """4.1.1's two refusals keep their text, with the Codex flag added to the first."""
        repo = self.temp_repo()
        made = self.make_with_both_sessions(repo, save=True)
        self.assertEqual(1, made.returncode)
        self.assertIn("FAIL no Claude Code session id: CLAUDE_CODE_SESSION_ID is not set",
                      made.stderr)
        self.assertIn("--codex-session <id>", made.stderr)
        repo = self.temp_repo()
        made = self.make_with_both_sessions(repo, "--claude-session", "none",
                                            claude_env="env-session-1", save=True)
        self.assertEqual(1, made.returncode)
        self.assertIn("FAIL --claude-session none, but this shell runs inside Claude Code",
                      made.stderr)


if __name__ == "__main__":
    unittest.main()
