from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cursor_support  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "handoff-setup.py"
SPEC = importlib.util.spec_from_file_location("handoff_setup", SCRIPT)
handoff_setup = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = handoff_setup
SPEC.loader.exec_module(handoff_setup)


class SetupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.home = self.root / "home"
        self.xdg = self.root / "xdg"
        self.codex_home = self.root / "codex-home"
        self.repo.mkdir()
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        claude = self.bin / "claude"
        claude.write_text(
            "#!/bin/sh\n"
            "if [ -n \"${HANDOFF_TEST_CLAUDE_ARGS:-}\" ]; then\n"
            "  printf '%s\\n' \"$@\" > \"$HANDOFF_TEST_CLAUDE_ARGS\"\n"
            "fi\n"
            "if [ -n \"${HANDOFF_TEST_CLAUDE_ENV:-}\" ]; then\n"
            "  env > \"$HANDOFF_TEST_CLAUDE_ENV\"\n"
            "fi\n"
            "printf 'HANDOFF_SMOKE_OK\\n'\n",
            encoding="utf-8",
        )
        claude.chmod(0o755)
        codex = self.bin / "codex"
        codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        codex.chmod(0o755)
        self.env = os.environ.copy()
        self.env.pop("HANDOFF_CURSOR_BIN", None)
        # A developer shell may export it. These suites copy os.environ, and a real agy must
        # never be reached: the fakes below are found on PATH instead.
        self.env.pop("HANDOFF_ANTIGRAVITY_BIN", None)
        # Smoke calls `delegate-job.sh submit --dry-run`, which refuses inside
        # Codex's sandbox. The suite also runs inside one, as a Codex worker.
        for name in ("CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"):
            self.env.pop(name, None)
        # Nor may a developer's Cursor login or config: they decide the token, the model
        # API call and which cli-config.json smoke rewrites.
        cursor_support.drop_cursor_env(self.env)
        cursor_support.block_cursor_reach(self, handoff_setup)
        self.env.update(
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.xdg),
                "CODEX_HOME": str(self.codex_home),
                "PATH": f"{self.bin}:/usr/bin:/bin",
            }
        )
        self.write_codex_native()

    def run_cli(self, *arguments):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = handoff_setup.main(list(arguments), env=self.env)
        return status, stdout.getvalue(), stderr.getvalue()

    def claude_args(self, action="--apply", *extra):
        return (
            action,
            "--repo",
            str(self.repo),
            "--exclude-choice",
            "track",
            *extra,
        )

    def custom_args(self, choices, action="--apply"):
        arguments = list(self.claude_args(action, "--mode", "custom"))
        for identity in handoff_setup.IDENTITIES:
            if identity not in choices:
                continue
            backend, model, effort = choices[identity]
            arguments.extend(("--role-backend", f"{identity}={backend}"))
            arguments.extend(("--role-model", f"{identity}={model}"))
            arguments.extend(("--role-effort", f"{identity}={effort}"))
        return tuple(arguments)

    def write_codex_native(self, model="gpt-detected", effort="xhigh"):
        self.codex_home.mkdir(parents=True, exist_ok=True)
        (self.codex_home / "config.toml").write_text(
            f'model = "{model}"\nmodel_reasoning_effort = "{effort}"\n',
            encoding="utf-8",
        )

    def snapshot(self):
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file()
        }

    def test_permission_mode_plan_apply_status_and_bad_value(self):
        args = ("--role-permission-mode", "fast_worker=allow-all")
        status, output, error = self.run_cli(*self.claude_args("--preview", *args))
        self.assertEqual(0, status, error)
        self.assertIn("permission=allow-all", output)
        status, _, error = self.run_cli(*self.claude_args("--apply", *args))
        self.assertEqual(0, status, error)
        status, output, error = self.run_cli("--status", "--repo", str(self.repo))
        self.assertEqual(0, status, error)
        self.assertIn("permission=allow-all", next(line for line in output.splitlines() if line.startswith("fast_worker:")))
        self.assertIn("permission=default", output)
        status, _, error = self.run_cli(*self.claude_args(
            "--preview", "--role-permission-mode", "fast_worker=invalid"))
        self.assertNotEqual(0, status)
        self.assertIn("--role-permission-mode", error)

    def test_terminal_custom_wizard_asks_each_permission(self):
        from unittest.mock import patch
        answers = ["4", "1", "n", "n", "", "", "n", "n"]
        for identity in handoff_setup.CORE_IDENTITIES:
            answers.extend(["claude", "opus", "high", "allow-all" if identity == "fast_worker" else ""])
        answers.append("n")
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=answers) as prompt:
            status, output, error = self.run_cli("--interactive", "--repo", str(self.repo))
        self.assertEqual(0, status, error)
        for identity in handoff_setup.CORE_IDENTITIES:
            self.assertIn(unittest.mock.call(f"{identity} permission [default/allow-all] (default): "),
                          prompt.call_args_list)
        self.assertIn(unittest.mock.call("Also configure the optional e2e_tester identity? [y/N]: "),
                      prompt.call_args_list)
        self.assertIn(unittest.mock.call("Also configure the optional operator identity? [y/N]: "),
                      prompt.call_args_list)
        self.assertIn("permission=allow-all", output)
        self.assertIn("permission=default", output)
        self.assertFalse((self.repo / ".handoff" / "config.toml").exists())

    def test_terminal_custom_wizard_asks_about_each_optional_identity_on_its_own(self):
        from unittest.mock import call, patch
        for optional_answers, expected in (
            (("y", "n"), ("deep_reasoner", "fast_worker", "arbiter", "e2e_tester")),
            (("n", "y"), ("deep_reasoner", "fast_worker", "arbiter", "operator")),
            (("y", "y"), handoff_setup.IDENTITIES),
        ):
            with self.subTest(optional_answers=optional_answers):
                answers = ["4", "1", "n", "n", "", "", *optional_answers]
                for _ in expected:
                    answers.extend(["claude", "opus", "high", ""])
                answers.append("n")
                with patch("sys.stdin.isatty", return_value=True), \
                        patch("builtins.input", side_effect=answers) as prompt:
                    status, output, error = self.run_cli("--interactive", "--repo", str(self.repo))
                self.assertEqual(0, status, error)
                asked = [
                    entry.args[0] for entry in prompt.call_args_list
                    if entry.args[0].endswith(" backend [claude/codex/copilot/cursor/antigravity]: ")
                ]
                self.assertEqual(
                    [f"{identity} backend [claude/codex/copilot/cursor/antigravity]: " for identity in expected],
                    asked,
                )
                for identity in handoff_setup.OPTIONAL_IDENTITIES:
                    self.assertEqual(
                        identity in expected,
                        f"{identity}: backend=claude [custom]" in output,
                        identity,
                    )

    def test_preview_is_zero_write_and_lists_every_target_with_diffs(self):
        before = self.snapshot()
        status, output, error = self.run_cli(
            *self.claude_args("--preview", "--routing-block")
        )
        self.assertEqual((0, ""), (status, error))
        self.assertEqual(before, self.snapshot())
        repo = self.repo.resolve()
        targets = (
            repo / ".handoff" / "config.toml",
            repo / ".claude" / "agents" / "handoff-deep-reasoner.md",
            repo / ".handoff" / ".generated-manifest",
            repo / "CLAUDE.md",
        )
        for target in targets:
            self.assertIn(str(target), output)
            self.assertIn(f"Diff: {target}", output)
        self.assertGreaterEqual(output.count("--- /dev/null"), len(targets))

    def test_custom_effort_must_match_selected_backend(self):
        choices = {
            "deep_reasoner": ("claude", "opus", "max"),
            "fast_worker": ("codex", "gpt-detected", "high"),
            "arbiter": ("codex", "gpt-detected", "xhigh"),
        }
        status, _, error = self.run_cli(*self.custom_args(choices, action="--preview"))
        self.assertEqual((0, ""), (status, error))

        for codex_only in ("minimal", "ultra"):
            choices["deep_reasoner"] = ("claude", "opus", codex_only)
            status, _, error = self.run_cli(*self.custom_args(choices, action="--preview"))
            self.assertEqual(2, status)
            self.assertIn("backend=claude", error)

        choices["deep_reasoner"] = ("claude", "opus", "high")
        choices["fast_worker"] = ("codex", "gpt-detected", "ultra")
        status, _, error = self.run_cli(*self.custom_args(choices, action="--preview"))
        self.assertEqual((0, ""), (status, error))

        choices["fast_worker"] = ("codex", "gpt-detected", "supreme")
        status, _, error = self.run_cli(*self.custom_args(choices, action="--preview"))
        self.assertEqual(2, status)
        self.assertIn("backend=codex", error)

    def test_apply_is_idempotent_for_config_and_agents(self):
        self.assertEqual(0, self.run_cli(*self.claude_args())[0])
        config = self.repo / ".handoff" / "config.toml"
        agents = sorted((self.repo / ".claude" / "agents").glob("*.md"))
        before = {path: path.read_bytes() for path in [config, *agents]}
        status, output, error = self.run_cli(*self.claude_args())
        self.assertEqual((0, ""), (status, error))
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertIn("UNCHANGED", output)

    def test_user_agent_is_refused_while_other_files_are_written(self):
        agent_dir = self.repo / ".claude" / "agents"
        agent_dir.mkdir(parents=True)
        protected = agent_dir / "handoff-deep-reasoner.md"
        protected.write_text("user content\n", encoding="utf-8")
        status, _, error = self.run_cli(*self.claude_args("--apply", "--mode", "quality"))
        self.assertEqual(1, status)
        self.assertIn("REFUSED", error)
        self.assertIn("references/setup-wizard.md", error)
        self.assertEqual("user content\n", protected.read_text(encoding="utf-8"))
        self.assertTrue((agent_dir / "handoff-fast-worker.md").is_file())
        self.assertTrue((self.repo / ".handoff" / "config.toml").is_file())
        manifest = json.loads(
            (self.repo / ".handoff" / ".generated-manifest").read_text(encoding="utf-8")
        )
        self.assertNotIn(str(protected), manifest)

    def test_managed_block_apply_and_remove_restore_original_bytes(self):
        target = self.repo / "CLAUDE.md"
        original = "# User rules\n\nKeep this byte-for-byte.\n"
        target.write_text(original, encoding="utf-8")
        self.assertEqual(
            0,
            self.run_cli(
                *self.claude_args("--apply", "--no-write-agents", "--routing-block")
            )[0],
        )
        managed = target.read_text(encoding="utf-8")
        self.assertIn(handoff_setup.BEGIN_MARKER, managed)
        self.assertNotIn("opus", managed)
        self.assertNotIn("high", managed)
        self.assertEqual(
            0,
            self.run_cli(
                *self.claude_args(
                    "--apply", "--no-write-agents", "--remove-routing-block"
                )
            )[0],
        )
        self.assertEqual(original, target.read_text(encoding="utf-8"))

    def test_managed_block_five_fail_closed_cases_and_force_boundary(self):
        valid = handoff_setup.render_managed_block(handoff_setup.CORE_IDENTITIES)
        digest_at = valid.index("sha256:") + len("sha256:")
        wrong_digit = "0" if valid[digest_at] != "0" else "1"
        hash_mismatch = valid[:digest_at] + wrong_digit + valid[digest_at + 1 :]
        malformed = {
            "missing_half": handoff_setup.BEGIN_MARKER + "\n",
            "duplicate": (
                handoff_setup.BEGIN_MARKER
                + "\n"
                + handoff_setup.BEGIN_MARKER
                + "\n"
                + handoff_setup.END_MARKER
                + "\n"
            ),
            "reversed": handoff_setup.END_MARKER + "\n" + handoff_setup.BEGIN_MARKER + "\n",
            "hash_mismatch": hash_mismatch,
            "hash_missing": (
                handoff_setup.BEGIN_MARKER
                + "\nchanged policy\n"
                + handoff_setup.END_MARKER
                + "\n"
            ),
        }
        for name, text in malformed.items():
            with self.subTest(name=name):
                with self.assertRaises(handoff_setup.SetupError):
                    handoff_setup.update_managed_block(text, handoff_setup.CORE_IDENTITIES)
        self.assertIn(
            handoff_setup.HASH_PREFIX,
            handoff_setup.update_managed_block(malformed["hash_missing"], handoff_setup.CORE_IDENTITIES, force=True),
        )
        with self.assertRaises(handoff_setup.SetupError):
            handoff_setup.update_managed_block(malformed["missing_half"], handoff_setup.CORE_IDENTITIES, force=True)
        empty = handoff_setup.BEGIN_MARKER + "\n" + handoff_setup.END_MARKER + "\n"
        self.assertIn(handoff_setup.HASH_PREFIX, handoff_setup.update_managed_block(empty, handoff_setup.CORE_IDENTITIES))

    def test_rollback_restores_latest_pre_apply_state_and_keeps_three_backups(self):
        modes = ("balanced", "quality", "cost", "balanced")
        previous = b""
        for index, mode in enumerate(modes, 1):
            config = self.repo / ".handoff" / "config.toml"
            previous = config.read_bytes() if config.exists() else b""
            status, _, error = self.run_cli(
                *self.claude_args(
                    "--apply",
                    "--mode",
                    mode,
                    "--timestamp",
                    f"20260720T00000{index}Z",
                )
            )
            self.assertEqual((0, ""), (status, error))
        backups = sorted((self.repo / ".handoff" / "backups").glob("*/manifest.json"))
        self.assertEqual(3, len(backups))
        status, _, error = self.run_cli(
            "--rollback",
            "--repo",
            str(self.repo),
        )
        self.assertEqual((0, ""), (status, error))
        self.assertEqual(previous, (self.repo / ".handoff" / "config.toml").read_bytes())

    def test_git_exclude_is_added_once(self):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        arguments = (
            "--apply",
            "--repo",
            str(self.repo),
            "--no-write-agents",
        )
        self.assertEqual(0, self.run_cli(*arguments)[0])
        self.assertEqual(0, self.run_cli(*arguments)[0])
        exclude = self.repo / ".git" / "info" / "exclude"
        self.assertEqual(1, exclude.read_text(encoding="utf-8").splitlines().count(".handoff/config.toml"))

    def test_codex_without_detected_or_explicit_model_fails_with_guidance(self):
        (self.codex_home / "config.toml").unlink()
        status, _, error = self.run_cli(*self.claude_args("--preview"))
        self.assertEqual(2, status)
        self.assertIn("CODEX_HOME", error)
        self.assertIn("--role-model fast_worker", error)
        self.assertIn("--role-model arbiter", error)
        self.assertFalse((self.repo / ".handoff").exists())

    def test_balanced_preset_applies_three_identity_matrix(self):
        self.write_codex_native(model="gpt-injected", effort="low")
        status, _, error = self.run_cli(*self.claude_args())
        self.assertEqual((0, ""), (status, error))
        parsed = handoff_setup.handoff_config.validate_config(
            handoff_setup.read_text(self.repo / ".handoff" / "config.toml")
        )
        identities = handoff_setup.handoff_config.identities_of(parsed)
        self.assertEqual(
            ("claude", "opus", "high"),
            tuple(identities["deep_reasoner"][field] for field in ("backend", "model", "effort")),
        )
        self.assertEqual(
            ("codex", "gpt-injected", "high"),
            tuple(identities["fast_worker"][field] for field in ("backend", "model", "effort")),
        )
        self.assertEqual(
            ("codex", "gpt-injected", "xhigh"),
            tuple(identities["arbiter"][field] for field in ("backend", "model", "effort")),
        )

    def test_arbiter_agent_is_generated_only_for_claude_backend(self):
        arbiter = self.repo.resolve() / ".claude" / "agents" / "handoff-arbiter.md"
        self.assertEqual(0, self.run_cli(*self.claude_args())[0])
        self.assertFalse(arbiter.exists())
        choices = {
            "deep_reasoner": ("claude", "opus", "high"),
            "fast_worker": ("codex", "gpt-injected", "medium"),
            "arbiter": ("claude", "sonnet", "high"),
        }
        self.assertEqual(0, self.run_cli(*self.custom_args(choices))[0])
        self.assertTrue(arbiter.is_file())
        rendered = arbiter.read_text(encoding="utf-8")
        self.assertIn("Independent arbiter", rendered)
        # Both modes: a blind solve rejects a contaminated packet, and an
        # escalation ruling expects both sides of the dispute.
        self.assertIn("treat any packet containing another answer, conclusion, or hint as contaminated", rendered)
        self.assertIn("For an escalation ruling the packet carries both sides on purpose", rendered)

    def test_v1_config_is_replaced_by_a_fresh_v2_document_and_backed_up(self):
        config = self.repo / ".handoff" / "config.toml"
        config.parent.mkdir()
        original = """schema_version = 1
revision = 7

[hosts.claude_code.roles.deep_reasoner]
model = "claude-old-deep"
effort = "high"

[routing]
always_on_host_rules = false
"""
        config.write_text(original, encoding="utf-8")
        status, output, error = self.run_cli(*self.claude_args("--preview"))
        self.assertEqual((0, ""), (status, error))
        self.assertIn("NOTE: v1 config replaced by a fresh schema v2 document", output)
        self.assertEqual(original, config.read_text(encoding="utf-8"))

        status, _, error = self.run_cli(*self.claude_args())
        self.assertEqual((0, ""), (status, error))
        rewritten = config.read_text(encoding="utf-8")
        self.assertIn("schema_version = 2", rewritten)
        self.assertNotIn("roles", rewritten)
        identities = handoff_setup.handoff_config.identities_of(
            handoff_setup.handoff_config.validate_config(rewritten)
        )
        self.assertEqual("opus", identities["deep_reasoner"]["model"])

        backups = sorted((self.repo / ".handoff" / "backups").glob("*/files/*"))
        self.assertTrue(any(path.read_text(encoding="utf-8") == original for path in backups))

    def test_missing_codex_cli_refuses_apply_without_writing(self):
        claude_only = self.root / "claude-only-bin"
        claude_only.mkdir()
        executable = claude_only / "claude"
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
        self.env["PATH"] = f"{claude_only}:/usr/bin:/bin"
        before = self.snapshot()
        status, output, error = self.run_cli(*self.claude_args("--preview"))
        self.assertEqual((0, ""), (status, error))
        self.assertIn("fast_worker: backend=codex", output)
        self.assertIn("availability=unavailable", output)
        self.assertEqual(before, self.snapshot())
        status, _, error = self.run_cli(*self.claude_args())
        self.assertEqual(2, status)
        self.assertIn("required backend CLI unavailable", error)
        self.assertIn("codex", error)
        self.assertEqual(before, self.snapshot())

    def test_same_vendor_note_is_shown(self):
        choices = {
            "deep_reasoner": ("claude", "opus", "high"),
            "fast_worker": ("claude", "sonnet", "medium"),
            "arbiter": ("claude", "opus", "high"),
        }
        status, output, error = self.run_cli(*self.custom_args(choices, "--preview"))
        self.assertEqual((0, ""), (status, error))
        self.assertIn("NOTE: blind-review value reduced (same-vendor)", output)

    def test_switching_agent_backend_to_codex_deletes_tracked_file(self):
        all_claude = {
            "deep_reasoner": ("claude", "opus", "high"),
            "fast_worker": ("claude", "sonnet", "medium"),
            "arbiter": ("claude", "opus", "high"),
        }
        self.assertEqual(0, self.run_cli(*self.custom_args(all_claude))[0])
        arbiter = self.repo.resolve() / ".claude" / "agents" / "handoff-arbiter.md"
        self.assertTrue(arbiter.is_file())
        switched = dict(all_claude)
        switched["arbiter"] = ("codex", "gpt-injected", "xhigh")
        status, preview, error = self.run_cli(*self.custom_args(switched, "--preview"))
        self.assertEqual((0, ""), (status, error))
        self.assertIn(f"[DELETE] {arbiter}", preview)
        status, _, error = self.run_cli(*self.custom_args(switched))
        self.assertEqual((0, ""), (status, error))
        self.assertFalse(arbiter.exists())
        manifest = json.loads(
            (self.repo / ".handoff" / ".generated-manifest").read_text(encoding="utf-8")
        )
        self.assertNotIn(str(arbiter), manifest)

    def test_codex_smoke_records_exact_timestamp(self):
        self.write_codex_native()
        self.assertEqual(0, self.run_cli(*self.claude_args())[0])
        timestamp = "2026-07-20T01:02:03Z"
        status, output, error = self.run_cli(
            "--smoke",
            "--repo",
            str(self.repo),
            "--timestamp",
            timestamp,
        )
        self.assertEqual((0, ""), (status, error))
        self.assertEqual(3, output.count("PASS"))
        parsed = handoff_setup.handoff_config.validate_config(
            handoff_setup.read_text(self.repo / ".handoff" / "config.toml")
        )
        identities = handoff_setup.handoff_config.identities_of(parsed)
        for identity in handoff_setup.ordered(identities):
            self.assertTrue(identities[identity]["verified"])
            self.assertEqual(timestamp, identities[identity]["verified_at"])

        status, status_output, error = self.run_cli(
            "--status", "--repo", str(self.repo)
        )
        self.assertEqual((0, ""), (status, error))
        self.assertIn("config_source=project", status_output)
        self.assertIn("model=gpt-detected", status_output)
        self.assertIn("effort=high", status_output)
        self.assertIn("verified=true", status_output)
        self.assertIn(f"verified_at={timestamp}", status_output)

    def test_uninstall_removes_manifest_tracked_agents_and_updates_manifest(self):
        self.assertEqual(0, self.run_cli(*self.claude_args())[0])
        deep_agent = self.repo.resolve() / ".claude" / "agents" / "handoff-deep-reasoner.md"
        fast_agent = self.repo.resolve() / ".claude" / "agents" / "handoff-fast-worker.md"
        self.assertTrue(deep_agent.is_file())
        self.assertFalse(fast_agent.exists())

        status, output, error = self.run_cli(
            "--uninstall", "--repo", str(self.repo)
        )
        self.assertEqual((0, ""), (status, error))
        self.assertIn(f"REMOVED {deep_agent}", output)
        self.assertFalse(deep_agent.exists())
        self.assertFalse(fast_agent.exists())
        manifest = json.loads(
            (self.repo / ".handoff" / ".generated-manifest").read_text(encoding="utf-8")
        )
        self.assertNotIn(str(deep_agent), manifest)
        self.assertNotIn(str(fast_agent), manifest)
        # Config itself is untouched by a plain uninstall.
        self.assertTrue((self.repo / ".handoff" / "config.toml").is_file())

    def test_uninstall_skips_agent_modified_since_generation(self):
        self.assertEqual(0, self.run_cli(*self.claude_args())[0])
        deep_agent = self.repo.resolve() / ".claude" / "agents" / "handoff-deep-reasoner.md"
        deep_agent.write_text("hand-edited by the user\n", encoding="utf-8")

        status, _, error = self.run_cli(
            "--uninstall", "--repo", str(self.repo)
        )
        self.assertEqual(0, status)
        self.assertIn("modified since generation", error)
        self.assertEqual("hand-edited by the user\n", deep_agent.read_text(encoding="utf-8"))

    def test_uninstall_dry_run_removes_nothing(self):
        self.assertEqual(0, self.run_cli(*self.claude_args())[0])
        deep_agent = self.repo.resolve() / ".claude" / "agents" / "handoff-deep-reasoner.md"
        before = deep_agent.read_bytes()

        status, output, error = self.run_cli(
            "--uninstall", "--repo", str(self.repo), "--dry-run"
        )
        self.assertEqual((0, ""), (status, error))
        self.assertIn(f"WOULD_REMOVE {deep_agent}", output)
        self.assertTrue(deep_agent.exists())
        self.assertEqual(before, deep_agent.read_bytes())

    def test_uninstall_removes_managed_block_and_restores_user_content(self):
        target = self.repo / "CLAUDE.md"
        original = "# User rules\n\nKeep this byte-for-byte.\n"
        target.write_text(original, encoding="utf-8")
        self.assertEqual(
            0,
            self.run_cli(*self.claude_args("--apply", "--no-write-agents", "--routing-block"))[0],
        )
        self.assertIn(handoff_setup.BEGIN_MARKER, target.read_text(encoding="utf-8"))

        status, output, error = self.run_cli(
            "--uninstall", "--repo", str(self.repo)
        )
        self.assertEqual((0, ""), (status, error))
        self.assertIn("managed routing block", output)
        self.assertEqual(original, target.read_text(encoding="utf-8"))

    def test_uninstall_remove_config_clears_only_the_owned_identities(self):
        self.write_codex_native()
        self.assertEqual(0, self.run_cli(*self.claude_args())[0])
        self.assertEqual(0, self.run_cli(*self.claude_args())[0])
        config = self.repo / ".handoff" / "config.toml"
        # A config written by a dual-host version still carries this block.
        stale = (
            "\n[hosts.codex.identities.deep_reasoner]\n"
            'backend = "codex"\n'
            'model = "stale-model" # keep this byte-for-byte\n'
            'effort = "xhigh"\n'
        )
        config.write_text(
            handoff_setup.read_text(config) + stale, encoding="utf-8"
        )
        codex_before = "".join(
            chunk.text
            for chunk in handoff_setup.handoff_config.split_sections(handoff_setup.read_text(config))
            if chunk.name and chunk.name.startswith("hosts.codex.identities.")
        )
        self.assertIn("stale-model", codex_before)

        status, output, error = self.run_cli(
            "--uninstall", "--repo", str(self.repo), "--remove-config"
        )
        self.assertEqual((0, ""), (status, error))
        self.assertIn("identities cleared", output)
        parsed = handoff_setup.handoff_config.validate_config(
            handoff_setup.read_text(config)
        )
        self.assertEqual({}, handoff_setup.handoff_config.identities_of(parsed))
        codex_after = "".join(
            chunk.text
            for chunk in handoff_setup.handoff_config.split_sections(handoff_setup.read_text(config))
            if chunk.name and chunk.name.startswith("hosts.codex.identities.")
        )
        self.assertEqual(codex_before, codex_after)

    def test_uninstall_remove_config_clears_legacy_and_bare_identities_alike(self):
        config = self.repo / ".handoff" / "config.toml"
        config.parent.mkdir(parents=True)
        codex = (
            "[hosts.codex.identities.deep_reasoner]\n"
            'backend = "codex"\n'
            'model = "stale-model" # keep this byte-for-byte\n'
            'effort = "xhigh"\n'
        )
        config.write_text(
            "schema_version = 2\nrevision = 0\n\n"
            "[hosts.claude_code.identities.deep_reasoner]\n"
            'backend = "claude"\nmodel = "opus"\neffort = "high"\n\n'
            "[fast_worker]\n"
            'backend = "codex"\nmodel = "gpt-test"\neffort = "high"\n\n'
            + codex,
            encoding="utf-8",
        )
        status, output, error = self.run_cli(
            "--uninstall", "--repo", str(self.repo), "--remove-config"
        )
        self.assertEqual((0, ""), (status, error))
        self.assertIn("identities cleared", output)
        text = handoff_setup.read_text(config)
        self.assertEqual(
            {}, handoff_setup.handoff_config.identities_of(handoff_setup.handoff_config.validate_config(text))
        )
        self.assertNotIn("hosts.claude_code", text)
        self.assertNotIn("[fast_worker]", text)
        self.assertIn(codex, text)

    def test_claude_smoke_uses_fresh_session_and_records_verified(self):
        self.assertEqual(0, self.run_cli(*self.claude_args())[0])
        arguments_log = self.root / "claude-smoke-args.txt"
        self.env["HANDOFF_TEST_CLAUDE_ARGS"] = str(arguments_log)
        status, output, error = self.run_cli(
            "--smoke",
            "--repo",
            str(self.repo),
            "--timestamp",
            "2026-07-20T01:02:03Z",
        )
        self.assertEqual((0, ""), (status, error))
        self.assertIn("PASS (fresh Claude session)", output)
        arguments = arguments_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("--no-session-persistence", arguments)
        self.assertIn("--no-chrome", arguments)
        self.assertIn("--tools", arguments)
        self.assertIn("--agent", arguments)
        self.assertIn("handoff-deep-reasoner", arguments)
        parsed = handoff_setup.handoff_config.validate_config(
            handoff_setup.read_text(self.repo / ".handoff" / "config.toml")
        )
        identities = handoff_setup.handoff_config.identities_of(parsed)
        for identity in handoff_setup.ordered(identities):
            self.assertTrue(identities[identity]["verified"])
            self.assertEqual(
                "2026-07-20T01:02:03Z", identities[identity]["verified_at"]
            )

    def test_nested_claude_env_strips_host_credential_vars(self):
        source = {
            "PATH": "/usr/bin",
            "HOME": "/home/carl",
            "ANTHROPIC_BASE_URL": "https://poisoned.example",
            "ANTHROPIC_AUTH_TOKEN": "poisoned-token",
            "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
            "CLAUDE_CODE_SSE_PORT": "12345",
            "CLAUDECODE": "1",
        }
        cleaned = handoff_setup.clean_claude_env(source)
        for key in cleaned:
            self.assertFalse(key.startswith("ANTHROPIC_"), key)
            self.assertFalse(key.startswith("CLAUDE_CODE_"), key)
        self.assertEqual("", cleaned["CLAUDECODE"])
        self.assertEqual("/usr/bin", cleaned["PATH"])
        self.assertEqual("/home/carl", cleaned["HOME"])

    def test_claude_smoke_strips_host_credential_env_vars(self):
        self.assertEqual(0, self.run_cli(*self.claude_args())[0])
        env_log = self.root / "claude-smoke-env.txt"
        self.env["HANDOFF_TEST_CLAUDE_ENV"] = str(env_log)
        self.env["ANTHROPIC_BASE_URL"] = "https://poisoned.example"
        self.env["ANTHROPIC_AUTH_TOKEN"] = "poisoned-token"
        self.env["CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST"] = "1"
        self.env["CLAUDECODE"] = "1"
        status, output, error = self.run_cli(
            "--smoke",
            "--repo",
            str(self.repo),
            "--timestamp",
            "2026-07-20T01:02:03Z",
        )
        self.assertEqual((0, ""), (status, error))
        self.assertIn("PASS (fresh Claude session)", output)
        captured = dict(
            line.split("=", 1)
            for line in env_log.read_text(encoding="utf-8").splitlines()
            if "=" in line
        )
        for key in captured:
            self.assertFalse(key.startswith("ANTHROPIC_"), key)
            self.assertFalse(key.startswith("CLAUDE_CODE_"), key)
        self.assertEqual("", captured.get("CLAUDECODE", ""))

    def test_claude_smoke_failure_keeps_only_that_identity_unverified(self):
        self.assertEqual(0, self.run_cli(*self.claude_args())[0])
        claude = self.bin / "claude"
        claude.write_text(
            "#!/bin/sh\nprintf 'model unavailable\\n' >&2\nexit 3\n",
            encoding="utf-8",
        )
        status, output, error = self.run_cli(
            "--smoke",
            "--repo",
            str(self.repo),
            "--timestamp",
            "2026-07-20T01:02:03Z",
        )
        self.assertEqual(1, status)
        self.assertIn("deep_reasoner: FAIL", error)
        self.assertIn("model unavailable", error)
        self.assertEqual(2, output.count("PASS"))
        parsed = handoff_setup.handoff_config.validate_config(
            handoff_setup.read_text(self.repo / ".handoff" / "config.toml")
        )
        identities = handoff_setup.handoff_config.identities_of(parsed)
        self.assertFalse(identities["deep_reasoner"]["verified"])
        self.assertTrue(identities["fast_worker"]["verified"])
        self.assertTrue(identities["arbiter"]["verified"])

    def configured(self):
        config = self.repo / ".handoff" / "config.toml"
        parsed = handoff_setup.handoff_config.validate_config(
            config.read_text(encoding="utf-8")
        )
        return handoff_setup.handoff_config.identities_of(parsed)

    def test_default_apply_writes_core_identities_only(self):
        status, _, error = self.run_cli(*self.claude_args("--apply", "--mode", "balanced"))
        self.assertEqual((0, ""), (status, error))
        identities = self.configured()
        self.assertEqual(
            ["deep_reasoner", "fast_worker", "arbiter"],
            [name for name in handoff_setup.IDENTITIES if name in identities],
        )

    def test_with_e2e_writes_the_e2e_tester_only(self):
        status, _, error = self.run_cli(
            *self.claude_args("--apply", "--mode", "balanced", "--with-e2e")
        )
        self.assertEqual((0, ""), (status, error))
        identities = self.configured()
        self.assertEqual("xhigh", identities["e2e_tester"]["effort"])
        self.assertEqual("codex", identities["e2e_tester"]["backend"])
        self.assertNotIn("operator", identities)

    def test_with_operator_writes_the_operator_only(self):
        status, _, error = self.run_cli(
            *self.claude_args("--apply", "--mode", "balanced", "--with-operator")
        )
        self.assertEqual((0, ""), (status, error))
        identities = self.configured()
        self.assertEqual("high", identities["operator"]["effort"])
        self.assertEqual("codex", identities["operator"]["backend"])
        self.assertNotIn("e2e_tester", identities)

    def test_the_two_optional_flags_are_independent(self):
        for index, (with_e2e, with_operator) in enumerate(
            ((False, False), (True, False), (False, True), (True, True))
        ):
            with self.subTest(with_e2e=with_e2e, with_operator=with_operator):
                self.repo = self.root / f"repo-{index}"
                self.repo.mkdir()
                status, _, error = self.run_cli(*self.claude_args(
                    "--apply", "--mode", "balanced",
                    "--with-e2e" if with_e2e else "--no-with-e2e",
                    "--with-operator" if with_operator else "--no-with-operator",
                ))
                self.assertEqual((0, ""), (status, error))
                expected = list(handoff_setup.identities_for(with_e2e, with_operator))
                self.assertEqual(
                    expected,
                    [name for name in handoff_setup.IDENTITIES if name in self.configured()],
                )
                text = (self.repo / ".handoff" / "config.toml").read_text(encoding="utf-8")
                self.assertEqual(
                    expected,
                    [
                        chunk.name for chunk in handoff_setup.handoff_config.split_sections(text)
                        if chunk.name and chunk.name != "review"
                    ],
                )

    def test_the_name_tables_cover_exactly_the_identity_set(self):
        identities = set(handoff_setup.IDENTITIES)
        self.assertEqual(identities, set(handoff_setup.ROUTING_LINES))
        self.assertEqual(identities, set(handoff_setup.AGENT_TEXT))
        for mode, preset in handoff_setup.PRESETS.items():
            with self.subTest(mode=mode):
                self.assertEqual(identities, set(preset))
        # e2e_tester takes the retired e2e_specifier column in every preset.
        self.assertEqual(
            {"balanced": ("codex", None, "xhigh"), "quality": ("claude", "opus", "high"), "cost": ("codex", None, "high")},
            {mode: preset["e2e_tester"] for mode, preset in handoff_setup.PRESETS.items()},
        )
        self.assertEqual(
            {"balanced": ("codex", None, "high"), "quality": ("codex", None, "high"), "cost": ("codex", None, "medium")},
            {mode: preset["operator"] for mode, preset in handoff_setup.PRESETS.items()},
        )

    def test_apply_succeeds_without_the_optional_identities(self):
        # The "identities are not configured" gate must be scoped to core:
        # an absent optional identity is a deliberate state, not a broken setup.
        status, _, error = self.run_cli(*self.claude_args("--apply", "--mode", "balanced"))
        self.assertEqual((0, ""), (status, error))
        status, _, error = self.run_cli(*self.claude_args("--smoke"))
        self.assertEqual((0, ""), (status, error))

    def test_status_lists_unconfigured_optional_identities_as_unset(self):
        self.run_cli(*self.claude_args("--apply", "--mode", "balanced"))
        status, output, _ = self.run_cli(*self.claude_args("--status"))
        self.assertEqual(0, status)
        self.assertIn("e2e_tester: backend=<unset>", output)
        self.assertIn("operator: backend=<unset>", output)
        listed = [line.split(":", 1)[0] for line in output.splitlines()]
        self.assertEqual(
            list(handoff_setup.IDENTITIES),
            [name for name in listed if name in handoff_setup.IDENTITIES],
        )

    def test_custom_mode_requires_optional_settings_only_with_the_flag(self):
        core = {
            "deep_reasoner": ("claude", "opus", "high"),
            "fast_worker": ("codex", "gpt-detected", "medium"),
            "arbiter": ("codex", "gpt-detected", "xhigh"),
        }
        status, _, error = self.run_cli(*self.custom_args(core))
        self.assertEqual((0, ""), (status, error))
        status, _, error = self.run_cli(*self.custom_args(core), "--with-e2e")
        self.assertNotEqual(0, status)
        self.assertIn("e2e_tester", error)
        self.assertNotIn("operator", error)
        status, _, error = self.run_cli(*self.custom_args(core), "--with-operator")
        self.assertNotEqual(0, status)
        self.assertIn("operator", error)
        self.assertNotIn("e2e_tester", error)

    def test_claude_backend_optional_identity_generates_an_agent(self):
        choices = {
            "deep_reasoner": ("claude", "opus", "high"),
            "fast_worker": ("codex", "gpt-detected", "medium"),
            "arbiter": ("codex", "gpt-detected", "xhigh"),
            "e2e_tester": ("claude", "sonnet", "high"),
            "operator": ("codex", "gpt-detected", "high"),
        }
        status, _, error = self.run_cli(
            *self.custom_args(choices), "--with-e2e", "--with-operator", "--write-agents"
        )
        self.assertEqual((0, ""), (status, error))
        agents = self.repo / ".claude" / "agents"
        tester = agents / "handoff-e2e-tester.md"
        self.assertTrue(tester.exists())
        self.assertIn("name: handoff-e2e-tester", tester.read_text(encoding="utf-8"))
        # backend=codex identities never get a Claude subagent definition
        self.assertFalse((agents / "handoff-operator.md").exists())

    def test_claude_backend_operator_generates_an_agent(self):
        choices = {
            "deep_reasoner": ("claude", "opus", "high"),
            "fast_worker": ("codex", "gpt-detected", "medium"),
            "arbiter": ("codex", "gpt-detected", "xhigh"),
            "operator": ("claude", "sonnet", "medium"),
        }
        status, _, error = self.run_cli(
            *self.custom_args(choices), "--with-operator", "--write-agents"
        )
        self.assertEqual((0, ""), (status, error))
        operator = self.repo / ".claude" / "agents" / "handoff-operator.md"
        text = operator.read_text(encoding="utf-8")
        self.assertIn("name: handoff-operator", text)
        self.assertIn("Never overwrite an existing file.", text)
        self.assertFalse((self.repo / ".claude" / "agents" / "handoff-e2e-tester.md").exists())


class ReviewCapsSetupTests(SetupTests):
    def resolved_review(self):
        return handoff_setup.handoff_config.resolve_config(self.repo, env=self.env)["review"]

    def config_text(self):
        return (self.repo / ".handoff" / "config.toml").read_text(encoding="utf-8")

    def test_default_apply_writes_both_defaults(self):
        status, _, error = self.run_cli(*self.claude_args("--apply", "--mode", "balanced"))
        self.assertEqual((0, ""), (status, error))
        self.assertIn("[review]\nspec_max_rounds = 1\nimplementation_max_rounds = 3\n", self.config_text())

    def test_flags_set_the_caps_and_a_bare_reapply_keeps_them(self):
        status, _, error = self.run_cli(*self.claude_args(
            "--apply", "--mode", "balanced", "--spec-max-rounds", "2", "--implementation-max-rounds", "4"
        ))
        self.assertEqual((0, ""), (status, error))
        self.assertEqual({"spec_max_rounds": 2, "implementation_max_rounds": 4}, self.resolved_review())
        first = self.config_text()
        status, _, error = self.run_cli(*self.claude_args("--apply", "--mode", "balanced"))
        self.assertEqual((0, ""), (status, error))
        self.assertEqual(first, self.config_text())

    def test_a_cap_below_one_is_refused_without_writing(self):
        status, _, error = self.run_cli(*self.claude_args(
            "--apply", "--mode", "balanced", "--spec-max-rounds", "0"
        ))
        self.assertNotEqual(0, status)
        self.assertIn("--spec-max-rounds must be at least 1", error)
        self.assertFalse((self.repo / ".handoff" / "config.toml").exists())

    def test_the_retired_toggle_is_dropped_on_the_next_apply(self):
        self.run_cli(*self.claude_args("--apply", "--mode", "balanced"))
        path = self.repo / ".handoff" / "config.toml"
        header = "[deep_reasoner]\n"
        path.write_text(
            path.read_text(encoding="utf-8").replace(header, header + "auto_review_spec = true\n"),
            encoding="utf-8",
        )
        status, _, error = self.run_cli(*self.claude_args("--apply", "--mode", "balanced"))
        self.assertEqual((0, ""), (status, error))
        self.assertNotIn("auto_review_spec", self.config_text())

    def test_the_spec_review_flag_is_gone(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            handoff_setup.main(
                list(self.claude_args("--apply", "--mode", "balanced", "--spec-review")), env=self.env
            )

    def test_status_reports_the_caps(self):
        self.run_cli(*self.claude_args("--apply", "--mode", "balanced"))
        status, output, _ = self.run_cli(*self.claude_args("--status"))
        self.assertEqual(0, status)
        self.assertIn("review: spec_max_rounds=1 implementation_max_rounds=3", output)
        self.assertNotIn("spec_review=", output)

    def test_a_bare_project_apply_keeps_inherited_global_caps(self):
        global_path = handoff_setup.handoff_config.global_config_path(self.env)
        global_path.parent.mkdir(parents=True, exist_ok=True)
        global_path.write_text(
            "schema_version = 2\nrevision = 0\n"
            "[review]\nspec_max_rounds = 2\nimplementation_max_rounds = 5\n",
            encoding="utf-8",
        )
        status, _, error = self.run_cli(*self.claude_args("--apply", "--mode", "balanced"))
        self.assertEqual((0, ""), (status, error))
        self.assertEqual({"spec_max_rounds": 2, "implementation_max_rounds": 5}, self.resolved_review())
        self.assertIn("[review]\nspec_max_rounds = 2\nimplementation_max_rounds = 5\n", self.config_text())


# What `copilot --help` lists, trimmed to the lines Handoff's session-sync rule
# reads. 1.0.109 lists --sync-session and none of the old remote flags; 1.0.98
# lists the remote flags and no --sync-session. The fake answers with whichever
# HANDOFF_TEST_COPILOT_HELP holds.
COPILOT_HELP_CURRENT = (
    "Usage: copilot [options] [command]\n"
    "  --reasoning-effort <level>  Set the reasoning effort level\n"
    "  --sync-session[=<on|off>]   Enable or disable read-only account history sync for this run only\n"
)
COPILOT_HELP_LEGACY = (
    "Usage: copilot [options] [command]\n"
    "  --reasoning-effort <level>  Set the reasoning effort level\n"
    "  --remote                    Enable remote sessions\n"
    "  --remote-export             Enable remote export\n"
    "  --no-remote                 Disable remote sessions\n"
    "  --no-remote-export          Disable remote export\n"
)
COPILOT_HELP_NEITHER = (
    "Usage: copilot [options] [command]\n"
    "  --reasoning-effort <level>  Set the reasoning effort level\n"
)

# --help is answered before the argument log: it is Handoff's own read of the
# CLI, not an invocation, and an assertion that no -p session ran counts the log.
COPILOT_FAKE = """#!/bin/sh
case "$1" in
  --version) printf 'GitHub Copilot CLI 1.0.83.\\n'; exit 0 ;;
  --help) printf '%s' "${HANDOFF_TEST_COPILOT_HELP-}"; exit 0 ;;
esac
if [ -n "${HANDOFF_TEST_COPILOT_ARGS:-}" ]; then
  printf '%s\\n' "$@" >> "$HANDOFF_TEST_COPILOT_ARGS"
fi
if [ -n "${HANDOFF_TEST_COPILOT_STDERR:-}" ]; then
  printf '%s\\n' "$HANDOFF_TEST_COPILOT_STDERR" >&2
  exit 1
fi
if [ -n "${HANDOFF_TEST_COPILOT_STREAM:-}" ]; then
  printf '%s\\n' "$HANDOFF_TEST_COPILOT_STREAM"
  exit 1
fi
printf 'HANDOFF_SMOKE_OK\\n'
"""

# AWS Copilot CLI shares the binary name and is the whole reason the identity
# check exists.
AWS_COPILOT_FAKE = "#!/bin/sh\nprintf 'copilot version: v1.34.1\\n'\nexit 0\n"


class CopilotSetupTests(SetupTests):
    """Task 4: the copilot backend in the setup engine and the smoke path."""

    def setUp(self):
        super().setUp()
        self.copilot_args_log = self.root / "copilot-args.txt"
        self.write_copilot(self.bin / "copilot", COPILOT_FAKE)
        self.env["HANDOFF_TEST_COPILOT_ARGS"] = str(self.copilot_args_log)
        self.env["HANDOFF_TEST_COPILOT_HELP"] = COPILOT_HELP_CURRENT

    def write_copilot(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def copilot_choices(self, model="mai-code-1.1-flash", effort="medium"):
        return {
            "deep_reasoner": ("claude", "opus", "high"),
            "fast_worker": ("copilot", model, effort),
            "arbiter": ("codex", "gpt-detected", "xhigh"),
        }

    def copilot_invocations(self):
        if not self.copilot_args_log.exists():
            return []
        return self.copilot_args_log.read_text(encoding="utf-8").splitlines()

    def test_copilot_effort_enum_is_the_cli_superset(self):
        self.assertEqual(
            ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
            handoff_setup.BACKEND_EFFORTS["copilot"],
        )
        status, _, error = self.run_cli(
            *self.custom_args(self.copilot_choices(effort="none"), action="--preview")
        )
        self.assertEqual((0, ""), (status, error))
        # ultra is codex-only; the enums are per CLI, never one shared list.
        status, _, error = self.run_cli(
            *self.custom_args(self.copilot_choices(effort="ultra"), action="--preview")
        )
        self.assertEqual(2, status)
        self.assertIn("--role-effort for fast_worker with backend=copilot", error)
        # and none stays rejected on the backends whose enum lacks it
        choices = self.copilot_choices()
        choices["deep_reasoner"] = ("claude", "opus", "none")
        status, _, error = self.run_cli(*self.custom_args(choices, action="--preview"))
        self.assertEqual(2, status)
        self.assertIn("backend=claude", error)

    def test_model_auto_is_refused_at_setup_validation_before_apply(self):
        before = self.snapshot()
        status, _, error = self.run_cli(
            *self.custom_args(self.copilot_choices(model="auto"), action="--preview")
        )
        self.assertEqual(2, status)
        self.assertIn("'auto', which is refused on copilot", error)
        status, _, error = self.run_cli(
            *self.custom_args(self.copilot_choices(model="auto"))
        )
        self.assertEqual(2, status)
        self.assertIn("'auto', which is refused on copilot", error)
        self.assertEqual(before, self.snapshot())
        # refused on the config, never on the CLI: no request was spent finding out
        self.assertEqual([], self.copilot_invocations())

    def test_availability_uses_the_version_identity_check_not_which(self):
        aws_only = self.root / "aws-only-bin"
        aws_only.mkdir()
        self.write_copilot(aws_only / "copilot", AWS_COPILOT_FAKE)
        for name in ("claude", "codex"):
            shutil_source = self.bin / name
            (aws_only / name).write_bytes(shutil_source.read_bytes())
            (aws_only / name).chmod(0o755)
        self.env["PATH"] = f"{aws_only}:/usr/bin:/bin"
        self.assertFalse(handoff_setup.cli_available("copilot", self.env))
        before = self.snapshot()
        status, output, error = self.run_cli(
            *self.custom_args(self.copilot_choices(), action="--preview")
        )
        self.assertEqual((0, ""), (status, error))
        self.assertIn("availability=unavailable", output)
        status, _, error = self.run_cli(*self.custom_args(self.copilot_choices()))
        self.assertEqual(2, status)
        self.assertIn("required backend CLI unavailable", error)
        self.assertIn("copilot", error)
        self.assertEqual(before, self.snapshot())

    def test_github_copilot_is_found_behind_aws_copilot_on_path(self):
        first = self.root / "aws-first"
        first.mkdir()
        self.write_copilot(first / "copilot", AWS_COPILOT_FAKE)
        real = str(self.bin / "copilot")
        self.env["PATH"] = f"{first}:{self.bin}:/usr/bin:/bin"
        self.assertEqual(real, handoff_setup.copilot_bin(self.env))
        self.env["PATH"] = f"{self.bin}:{first}:/usr/bin:/bin"
        self.assertEqual(real, handoff_setup.copilot_bin(self.env))

    def test_handoff_copilot_bin_override_runs_through_the_same_identity_check(self):
        aws = self.write_copilot(self.root / "aws" / "copilot", AWS_COPILOT_FAKE)
        self.env["HANDOFF_COPILOT_BIN"] = str(aws)
        self.assertIsNone(handoff_setup.copilot_bin(self.env))
        self.assertFalse(handoff_setup.cli_available("copilot", self.env))
        self.env["HANDOFF_COPILOT_BIN"] = str(self.bin / "copilot")
        self.assertEqual(str(self.bin / "copilot"), handoff_setup.copilot_bin(self.env))

    def test_apply_never_asks_the_copilot_cli_about_a_pair(self):
        # The wizard offers only models the entitlement catalogue lists, at the
        # efforts that model accepts, so apply has nothing left to ask. The
        # terminal path inherits that: claude and codex never had such a check
        # either, and smoke is where all three are proved.
        choices = self.copilot_choices()
        choices["arbiter"] = ("copilot", "mai-code-1.1-flash", "medium")
        status, _, error = self.run_cli(*self.custom_args(choices))
        self.assertEqual((0, ""), (status, error))
        self.assertEqual([], self.copilot_invocations())

    def test_smoke_reports_the_cli_refusal_in_the_cli_own_wording(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.copilot_choices()))[0])
        refusal = (
            'Error: Reasoning effort "max" is not supported for model '
            '"mai-code-1.1-flash".'
        )
        self.env["HANDOFF_TEST_COPILOT_STDERR"] = refusal
        status, _, error = self.run_cli(
            "--smoke", "--repo", str(self.repo), "--timestamp", "2026-07-20T01:02:03Z"
        )
        self.assertEqual(1, status)
        # the CLI's own wording reaches the user, not a Handoff rewording:
        # it names the exact pair to change.
        self.assertIn(refusal, error)
        self.assertFalse(self.configured()["fast_worker"]["verified"])

    def test_smoke_surfaces_an_api_layer_session_error_with_empty_stderr(self):
        # The API-layer rejection shape: stderr empty, the detail only in the
        # JSON stream.
        self.assertEqual(0, self.run_cli(*self.custom_args(self.copilot_choices()))[0])
        message = (
            "Execution failed: 400 Unsupported value: 'none' is not supported "
            "with the 'mai-code-1-flash-2026-06-02' model."
        )
        self.env["HANDOFF_TEST_COPILOT_STREAM"] = json.dumps(
            {
                "type": "session.error",
                "data": {"message": message, "statusCode": 400},
            }
        )
        status, _, error = self.run_cli(
            "--smoke", "--repo", str(self.repo), "--timestamp", "2026-07-20T01:02:03Z"
        )
        self.assertEqual(1, status)
        self.assertIn(message, error)
        self.assertIn("statusCode 400", error)
        self.assertFalse(self.configured()["fast_worker"]["verified"])

    def test_copilot_smoke_validates_the_pair_and_records_verified(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.copilot_choices()))[0])
        self.copilot_args_log.unlink(missing_ok=True)
        status, output, error = self.run_cli(
            "--smoke",
            "--repo",
            str(self.repo),
            "--timestamp",
            "2026-07-20T01:02:03Z",
        )
        self.assertEqual((0, ""), (status, error))
        self.assertIn("fast_worker: PASS (model and effort accepted by Copilot)", output)
        arguments = self.copilot_invocations()
        # read-only: plan mode, never --allow-all-tools, and egress stays off
        self.assertIn("--mode", arguments)
        self.assertIn("plan", arguments)
        self.assertNotIn("--allow-all-tools", arguments)
        self.assertIn("--sync-session=off", arguments)
        self.assertIn("--reasoning-effort", arguments)
        for retired in ("--no-remote", "--no-remote-export", "--effort"):
            self.assertNotIn(retired, arguments)
        self.assertIn("mai-code-1.1-flash", arguments)
        self.assertIn("medium", arguments)
        self.assertTrue(self.configured()["fast_worker"]["verified"])

    def test_copilot_smoke_forwards_the_legacy_egress_flags_the_dry_run_detected(self):
        # The detection rule lives in delegate-job.sh only; this proves Python
        # passes on what the dry-run printed rather than choosing for itself.
        self.assertEqual(0, self.run_cli(*self.custom_args(self.copilot_choices()))[0])
        self.env["HANDOFF_TEST_COPILOT_HELP"] = COPILOT_HELP_LEGACY
        status, output, error = self.run_cli(
            "--smoke", "--repo", str(self.repo), "--timestamp", "2026-07-20T01:02:03Z"
        )
        self.assertEqual((0, ""), (status, error))
        self.assertIn("fast_worker: PASS (model and effort accepted by Copilot)", output)
        arguments = self.copilot_invocations()
        self.assertIn("--no-remote", arguments)
        self.assertIn("--no-remote-export", arguments)
        self.assertNotIn("--sync-session=off", arguments)
        self.assertIn("--reasoning-effort", arguments)
        self.assertTrue(self.configured()["fast_worker"]["verified"])

    def test_copilot_smoke_fails_before_the_paid_check_when_help_offers_no_opt_out(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.copilot_choices()))[0])
        self.env["HANDOFF_TEST_COPILOT_HELP"] = COPILOT_HELP_NEITHER
        status, output, error = self.run_cli(
            "--smoke", "--repo", str(self.repo), "--timestamp", "2026-07-20T01:02:03Z"
        )
        self.assertEqual(1, status)
        self.assertIn("fast_worker: FAIL", error)
        self.assertIn("lists neither --sync-session nor --no-remote-export", error)
        self.assertEqual(2, output.count("PASS"))
        # --help is not logged, so an empty log means no paid -p session ran.
        self.assertEqual([], self.copilot_invocations())
        identities = self.configured()
        self.assertFalse(identities["fast_worker"]["verified"])
        self.assertTrue(identities["arbiter"]["verified"])

    def test_copilot_smoke_failure_keeps_only_that_identity_unverified(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.copilot_choices()))[0])
        refusal = 'Error: Model "mai-code-1.1-flash" from --model flag is not available.'
        self.env["HANDOFF_TEST_COPILOT_STDERR"] = refusal
        status, output, error = self.run_cli(
            "--smoke",
            "--repo",
            str(self.repo),
            "--timestamp",
            "2026-07-20T01:02:03Z",
        )
        self.assertEqual(1, status)
        self.assertIn("fast_worker: FAIL", error)
        self.assertIn(refusal, error)
        self.assertEqual(2, output.count("PASS"))
        identities = self.configured()
        self.assertFalse(identities["fast_worker"]["verified"])
        self.assertTrue(identities["arbiter"]["verified"])


class CursorTokenTests(unittest.TestCase):
    """The token reader: CURSOR_AUTH_TOKEN, the macOS keychain, the Linux auth.json."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        cursor_support.block_cursor_reach(self, handoff_setup)

    def platform(self, name):
        patcher = mock.patch.object(sys, "platform", name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def keychain(self, **result):
        fake = mock.Mock(return_value=subprocess.CompletedProcess([], **result))
        patcher = mock.patch.object(handoff_setup, "_cursor_security_run", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def test_the_environment_token_wins_and_nothing_else_is_read(self):
        self.platform("darwin")
        fake = self.keychain(returncode=0, stdout="keychain-token\n")
        self.assertEqual("env-token", handoff_setup.cursor_auth_token({"CURSOR_AUTH_TOKEN": " env-token \n"}))
        fake.assert_not_called()

    def test_a_blank_environment_token_falls_through_and_the_api_key_is_never_read(self):
        self.platform("darwin")
        fake = self.keychain(returncode=0, stdout="keychain-token\n")
        env = {"CURSOR_AUTH_TOKEN": "  ", "CURSOR_API_KEY": "key-not-exchanged"}
        self.assertEqual("keychain-token", handoff_setup.cursor_auth_token(env))
        self.assertEqual(1, fake.call_count)

    def test_macos_reads_the_login_item_under_a_five_second_limit(self):
        self.platform("darwin")
        fake = self.keychain(returncode=0, stdout="keychain-token\n")
        env = {"PATH": "/usr/bin"}
        self.assertEqual("keychain-token", handoff_setup.cursor_auth_token(env))
        fake.assert_called_once_with(
            ["security", "find-generic-password", "-s", "cursor-access-token", "-a", "cursor-user", "-w"],
            env, 5,
        )

    def test_macos_without_a_usable_item_gives_no_token(self):
        self.platform("darwin")
        for label, result in (
            ("not found", {"returncode": 44, "stdout": "", "stderr": "could not be found"}),
            ("empty", {"returncode": 0, "stdout": "\n"}),
        ):
            with self.subTest(label):
                self.keychain(**result)
                self.assertIsNone(handoff_setup.cursor_auth_token({}))
        for error in (subprocess.TimeoutExpired("security", 5), FileNotFoundError("security")):
            with self.subTest(error=type(error).__name__):
                patcher = mock.patch.object(handoff_setup, "_cursor_security_run", side_effect=error)
                patcher.start()
                self.addCleanup(patcher.stop)
                self.assertIsNone(handoff_setup.cursor_auth_token({}))

    def write_auth(self, directory: Path, text: str):
        (directory / "cursor").mkdir(parents=True)
        (directory / "cursor" / "auth.json").write_text(text, encoding="utf-8")

    def test_linux_reads_access_token_from_xdg_then_home_and_never_runs_security(self):
        self.platform("linux")
        fake = self.keychain(returncode=0, stdout="keychain-token\n")
        xdg, home = self.root / "xdg", self.root / "home"
        self.write_auth(xdg, json.dumps({"accessToken": " xdg-token "}))
        self.write_auth(home / ".config", json.dumps({"accessToken": "home-token"}))
        self.assertEqual("xdg-token", handoff_setup.cursor_auth_token(
            {"XDG_CONFIG_HOME": str(xdg), "HOME": str(home)}))
        self.assertEqual("home-token", handoff_setup.cursor_auth_token({"HOME": str(home)}))
        self.assertEqual("home-token", handoff_setup.cursor_auth_token(
            {"XDG_CONFIG_HOME": " ", "HOME": str(home)}))
        fake.assert_not_called()

    def test_linux_gives_no_token_for_a_missing_or_unusable_auth_file(self):
        self.platform("linux")
        home = self.root / "home"
        self.assertIsNone(handoff_setup.cursor_auth_token({"HOME": str(home)}))
        for label, text in (("not json", "{"), ("array", "[]"), ("no key", "{}"),
                            ("not a string", '{"accessToken": 5}'), ("blank", '{"accessToken": " "}')):
            with self.subTest(label):
                directory = self.root / label.replace(" ", "-")
                self.write_auth(directory / ".config", text)
                self.assertIsNone(handoff_setup.cursor_auth_token({"HOME": str(directory)}))

    def test_another_platform_gives_no_token(self):
        self.platform("win32")
        fake = self.keychain(returncode=0, stdout="keychain-token\n")
        self.assertIsNone(handoff_setup.cursor_auth_token({}))
        fake.assert_not_called()

    def test_the_suite_cannot_run_security_or_open_a_connection(self):
        # block_cursor_reach is what stops a stray test: with it in place, the
        # default seams fail loudly instead of reaching the keychain or Cursor.
        self.platform("darwin")
        with self.assertRaisesRegex(AssertionError, "real macOS keychain or the Cursor network"):
            handoff_setup.cursor_auth_token({})
        with self.assertRaisesRegex(AssertionError, "real macOS keychain or the Cursor network"):
            handoff_setup.cursor_available_models({"CURSOR_AUTH_TOKEN": cursor_support.TOKEN})


class CursorModelApiTests(unittest.TestCase):
    """The model API reader: one fixed request, and a reason for every way it can fail."""

    ENV = {"CURSOR_AUTH_TOKEN": cursor_support.TOKEN}

    def setUp(self):
        cursor_support.block_cursor_reach(self, handoff_setup)
        self.api = cursor_support.install_cursor_api(self, cursor_support.CursorApi(), handoff_setup)

    def read(self, env=None):
        return handoff_setup.cursor_available_models(self.ENV if env is None else env)

    def http_error(self, code):
        return HTTPError(handoff_setup.CURSOR_MODELS_URL, code, "status", {}, io.BytesIO(b""))

    def test_the_request_is_the_fixed_connect_post(self):
        models, error = self.read()
        self.assertEqual(("", 3), (error, len(models)))
        (request,) = self.api.requests
        self.assertEqual("https://api2.cursor.sh/aiserver.v1.AiService/AvailableModels",
                         handoff_setup.CURSOR_MODELS_URL)
        self.assertEqual(handoff_setup.CURSOR_MODELS_URL, request.full_url)
        self.assertEqual("POST", request.get_method())
        self.assertEqual(
            {"Authorization": f"Bearer {cursor_support.TOKEN}", "Content-type": "application/json",
             "Connect-protocol-version": "1"},
            dict(request.header_items()),
        )
        self.assertEqual({"useModelParameters": True, "doNotUseMarkdown": True}, json.loads(request.data))
        self.assertEqual([10], self.api.timeouts)

    def test_redirects_are_refused_the_way_the_copilot_reader_refuses_them(self):
        handler = handoff_setup._NoCursorRedirect()
        request = handoff_setup.Request(handoff_setup.CURSOR_MODELS_URL)
        for code in (301, 302, 303, 307, 308):
            self.assertIsNone(handler.redirect_request(request, None, code, "moved", {}, "https://elsewhere.example/"))

    def test_every_unreadable_catalogue_has_a_reason_and_none_carries_the_token(self):
        cases = [
            ("no token", {}, None, "no Cursor access token found", ("cursor-agent login", "CURSOR_AUTH_TOKEN")),
            ("401", self.ENV, self.http_error(401), "refused the login (HTTP 401)", ("cursor-agent login",)),
            ("403", self.ENV, self.http_error(403), "refused the login (HTTP 403)", ("cursor-agent login",)),
            ("500", self.ENV, self.http_error(500), "failed (HTTP 500)", ("check your network",)),
            ("redirect", self.ENV, self.http_error(302), "redirected the request (HTTP 302)", ("refuses",)),
            ("timeout", self.ENV, TimeoutError("timed out"), "timed out after 10 seconds", ("check your network",)),
            ("url timeout", self.ENV, URLError(TimeoutError("timed out")), "timed out after 10 seconds", ()),
            ("unreachable", self.ENV, URLError("Name or service not known"), "could not reach", ("check your network",)),
        ]
        for label, env, failure, message, fixes in cases:
            with self.subTest(label):
                self.api.fail(failure)
                with mock.patch.object(sys, "platform", "win32"):  # no keychain, no auth.json
                    models, error = self.read(env)
                self.assertIsNone(models)
                self.assertIn(message, error)
                for fix in fixes:
                    self.assertIn(fix, error)
                self.assertNotIn(cursor_support.TOKEN, error)

    def test_a_body_that_is_not_json_or_lacks_a_models_list_is_unreadable(self):
        for label, body, message in (
            ("not json", b"<html>", "not JSON"),
            ("not utf-8", b"\xff\xfe", "not JSON"),
            ("an array", b"[]", "no `models` list"),
            ("models missing", b"{}", "no `models` list"),
            ("models not a list", b'{"models": {}}', "no `models` list"),
            ("models null", b'{"models": null}', "no `models` list"),
        ):
            with self.subTest(label):
                self.api.error, self.api.body = None, body
                models, error = self.read()
                self.assertIsNone(models)
                self.assertIn(message, error)
                self.assertNotIn(cursor_support.TOKEN, error)

    def test_an_empty_models_list_is_readable(self):
        self.api.body = b'{"models": []}'
        self.assertEqual(([], ""), self.read())


class CursorClassifierTests(unittest.TestCase):
    """The CLI's own rule: the first variant naming the slug decides."""

    variant = staticmethod(cursor_support.api_variant)
    model = staticmethod(cursor_support.api_model)

    def classify(self, models, slug="s"):
        return handoff_setup.classify_cursor_slug(models, slug)

    def test_the_first_match_decides_whichever_order_the_variants_come_in(self):
        for label, models, expected in (
            ("non-Max first, one model",
             [self.model("M", [self.variant("s", max_mode=False), self.variant("s", max_mode=True)])], "non_max"),
            ("Max first, one model",
             [self.model("M", [self.variant("s", max_mode=True), self.variant("s", max_mode=False)])], "max"),
            ("non-Max first, two models",
             [self.model("A", [self.variant("s")]), self.model("B", [self.variant("s", max_mode=True)])], "non_max"),
            ("Max first, two models",
             [self.model("A", [self.variant("s", max_mode=True)]), self.model("B", [self.variant("s")])], "max"),
        ):
            with self.subTest(label):
                self.assertEqual(expected, self.classify(models)[0])

    def test_either_flag_alone_means_max(self):
        self.assertEqual("max", self.classify([self.model("M", [self.variant("s")], non_max=False)])[0])
        self.assertEqual("max", self.classify([self.model("M", [self.variant("s", max_mode=True)])])[0])
        self.assertEqual("non_max", self.classify([self.model("M", [self.variant("s", max_mode=False)])])[0])

    def test_an_absent_flag_is_false(self):
        # isMaxMode absent is false (not Max); supportsNonMaxMode absent is false (Max).
        self.assertEqual("non_max", self.classify([self.model("M", [self.variant("s")])])[0])
        self.assertEqual("max", self.classify([self.model("M", [self.variant("s")], non_max=None)])[0])
        self.assertEqual("max", self.classify(
            [{"name": "M", "variants": [{"legacySlug": "s"}]}])[0])

    def test_either_slug_field_matches(self):
        self.assertEqual("non_max", self.classify(
            [self.model("M", [self.variant("s", string_form=True)])])[0])
        self.assertEqual("non_max", self.classify(
            [self.model("M", [{"legacySlug": "other", "variantStringRepresentation": "s"}])])[0])

    def test_the_context_is_the_matched_variants_context_parameter_upper_cased(self):
        models = [self.model("M", [self.variant("s", context="300k"), self.variant("s", context="1m", max_mode=True)])]
        self.assertEqual(("non_max", "300K"), self.classify(models))
        self.assertEqual(("non_max", ""), self.classify([self.model("M", [self.variant("s")])]))

    def test_a_malformed_entry_before_the_match_makes_the_slug_unclassifiable(self):
        good = self.model("Good", [self.variant("s")])
        for label, before in (
            ("model not an object", "not a model"),
            ("variants not a list", {"name": "M", "supportsNonMaxMode": True, "variants": {}}),
            ("variant not an object", self.model("M", ["x"])),
            ("legacySlug not a string", self.model("M", [{"legacySlug": 5}])),
            ("variantStringRepresentation not a string", self.model("M", [{"variantStringRepresentation": []}])),
            ("isMaxMode not a boolean", self.model("M", [{"legacySlug": "a", "isMaxMode": "false"}])),
            ("supportsNonMaxMode not a boolean", {"name": "M", "supportsNonMaxMode": "yes", "variants": []}),
        ):
            with self.subTest(label):
                self.assertEqual(("unclassifiable", ""), self.classify([before, good]))
        self.assertEqual("non_max", self.classify([good, "not a model"])[0])

    def test_a_slug_no_variant_names_is_unclassifiable(self):
        self.assertEqual(("unclassifiable", ""), self.classify([self.model("M", [self.variant("other")])]))
        self.assertEqual(("unclassifiable", ""), self.classify([]))
        self.assertEqual(("unclassifiable", ""), self.classify([{"name": "auto"}]))


# `cursor-agent models` on build 2026.09.28-64d2043, trimmed to four entries.
CURSOR_MODELS_OUTPUT = (
    "Available models\n\n"
    "auto - Auto (default)\n"
    "gpt-5.4-mini-low - GPT-5.4 Mini Low\n"
    "claude-opus-5-5-high - Claude Opus 5.5 1M High\n"
    "composer-2.5 - Composer 2.5\n\n"
    "Tip: use --model <id> (or /model <id> in interactive mode) to switch. "
    "Parameterized models also accept quoted overrides, e.g. --model "
    "'claude-opus-4-8[context=1m,effort=high,fast=false]'.\n"
)

CURSOR_FAKE = """#!__PYTHON__
import json, os, sys
log = os.environ.get("HANDOFF_TEST_CURSOR_ARGS")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:2] == ["--version"]:
    print("2026.09.28-64d2043")
    sys.exit(0)
if sys.argv[1:2] == ["models"]:
    if os.environ.get("HANDOFF_TEST_CURSOR_MODELS_ERROR"):
        sys.stderr.write(os.environ["HANDOFF_TEST_CURSOR_MODELS_ERROR"] + "\\n")
        sys.exit(1)
    sys.stdout.write(__MODELS__)
    sys.exit(0)
if os.environ.get("HANDOFF_TEST_MAXMODE_LOG"):
    # The maxMode this run would request: the saved flag at entry.
    with open(os.path.join(os.environ["CURSOR_CONFIG_DIR"], "cli-config.json"), encoding="utf-8") as saved:
        seen = json.load(saved).get("maxMode")
    with open(os.environ["HANDOFF_TEST_MAXMODE_LOG"], "a", encoding="utf-8") as record:
        record.write(repr(seen) + "\\n")
if os.environ.get("HANDOFF_TEST_CURSOR_STDERR"):
    sys.stderr.write(os.environ["HANDOFF_TEST_CURSOR_STDERR"] + "\\n")
    sys.exit(1)
# Cursor emits one assistant event per message, and result.result runs them together.
narration = os.environ.get("HANDOFF_TEST_CURSOR_NARRATION", "Checking.")
reply = os.environ.get("HANDOFF_TEST_CURSOR_REPLY", "HANDOFF_SMOKE_OK")
for event in (
    {"type": "system", "subtype": "init", "session_id": "s", "model": "GPT-5.4 Mini Low"},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": narration}]}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": reply}]}},
    {"type": "result", "subtype": "success", "result": narration + reply,
     "usage": {"inputTokens": 1}},
):
    print(json.dumps(event))
""".replace("__PYTHON__", sys.executable).replace("__MODELS__", repr(CURSOR_MODELS_OUTPUT))


class CursorSetupTests(SetupTests):
    """The cursor backend in the setup engine, the terminal wizard, and smoke."""

    def setUp(self):
        super().setUp()
        self.cursor_args_log = self.root / "cursor-args.txt"
        cursor = self.bin / "cursor-agent"
        cursor.write_text(CURSOR_FAKE, encoding="utf-8")
        cursor.chmod(0o755)
        self.env["HANDOFF_TEST_CURSOR_ARGS"] = str(self.cursor_args_log)
        # The model API is a fake that answers for the three slugs the fake CLI lists.
        self.env["CURSOR_AUTH_TOKEN"] = cursor_support.TOKEN
        self.cursor_api = cursor_support.install_cursor_api(self, cursor_support.CursorApi(), handoff_setup)

    def cursor_choices(self, model="gpt-5.4-mini-low", effort="model"):
        return {
            "deep_reasoner": ("claude", "opus", "high"),
            "fast_worker": ("cursor", model, effort),
            "arbiter": ("codex", "gpt-detected", "xhigh"),
        }

    def cursor_calls(self):
        """Invocations other than delegate-job.sh's --version probe."""

        if not self.cursor_args_log.exists():
            return []
        return [line for line in self.cursor_args_log.read_text(encoding="utf-8").splitlines()
                if line != "--version"]

    def smoke(self):
        return self.run_cli("--smoke", "--repo", str(self.repo), "--timestamp", "2026-09-30T01:02:03Z")

    def test_effort_is_the_model_id_and_nothing_else(self):
        self.assertEqual(("model",), handoff_setup.BACKEND_EFFORTS["cursor"])
        status, _, error = self.run_cli(*self.custom_args(self.cursor_choices(), action="--preview"))
        self.assertEqual((0, ""), (status, error))
        status, _, error = self.run_cli(
            *self.custom_args(self.cursor_choices(effort="high"), action="--preview"))
        self.assertEqual(2, status)
        self.assertIn("with backend=cursor must be one of model", error)
        self.assertIn("Cursor carries effort in the model id", error)

    def test_a_preset_override_onto_cursor_fills_the_effort(self):
        status, _, error = self.run_cli(*self.claude_args(
            "--apply", "--role-backend", "fast_worker=cursor",
            "--role-model", "fast_worker=gpt-5.4-mini-low"))
        self.assertEqual((0, ""), (status, error))
        self.assertEqual("model", self.configured()["fast_worker"]["effort"])

    def test_auto_is_refused_and_the_fix_is_named(self):
        status, _, error = self.run_cli(
            *self.custom_args(self.cursor_choices(model="auto"), action="--preview"))
        self.assertEqual(2, status)
        self.assertIn("'auto', which is refused on cursor", error)
        self.assertIn("handoff-config.py set", error)
        self.assertEqual([], self.cursor_calls())

    def test_no_preset_names_cursor(self):
        self.assertNotIn("cursor", {
            backend for preset in handoff_setup.PRESETS.values()
            for backend, _, _ in preset.values()})

    def test_a_bracket_model_is_refused_at_setup(self):
        for model in ("claude-sonnet-5-5[context=1m,reasoning_effort=high]", "gpt-5.4 mini"):
            with self.subTest(model=model):
                with self.assertRaises(handoff_setup.SetupError) as refusal:
                    handoff_setup.validate_backend_models(
                        {"fast_worker": {"backend": "cursor", "model": model, "effort": "model"}})
                for part in ("bracket form", "1M context (Max Mode)", "cursor-agent models", "handoff-config.py set"):
                    self.assertIn(part, str(refusal.exception))

    def test_availability_is_cursor_agent_never_the_ide_or_agent(self):
        self.assertTrue(handoff_setup.cli_available("cursor", self.env))
        elsewhere = self.root / "ide-only"
        elsewhere.mkdir()
        for name in ("cursor", "agent"):
            (elsewhere / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (elsewhere / name).chmod(0o755)
        self.env["PATH"] = f"{elsewhere}:/usr/bin:/bin"
        self.assertIsNone(handoff_setup.cursor_bin(self.env))
        self.assertFalse(handoff_setup.cli_available("cursor", self.env))
        self.env["HANDOFF_CURSOR_BIN"] = str(self.bin / "cursor-agent")
        self.assertEqual(str(self.bin / "cursor-agent"), handoff_setup.cursor_bin(self.env))

    def test_the_catalogue_reader_keeps_only_real_slugs(self):
        models, error = handoff_setup.cursor_catalogue(str(self.bin / "cursor-agent"), self.env)
        self.assertEqual("", error)
        self.assertEqual(
            [("gpt-5.4-mini-low", "GPT-5.4 Mini Low"),
             ("claude-opus-5-5-high", "Claude Opus 5.5 1M High"),
             ("composer-2.5", "Composer 2.5")],
            models,
        )

    def test_an_unreadable_catalogue_names_the_login_fix(self):
        self.env["HANDOFF_TEST_CURSOR_MODELS_ERROR"] = (
            "Error: Authentication required. Run 'agent login', pass --api-key/--auth-token, "
            "or set CURSOR_API_KEY/CURSOR_AUTH_TOKEN.")
        models, error = handoff_setup.cursor_catalogue(str(self.bin / "cursor-agent"), self.env)
        self.assertEqual([], models)
        self.assertIn("Authentication required", error)
        self.assertIn("cursor-agent login", error)

    def test_smoke_checks_membership_then_runs_one_read_only_request(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices()))[0])
        status, output, error = self.smoke()
        self.assertEqual((0, ""), (status, error))
        self.assertIn("fast_worker: PASS", output)
        calls = self.cursor_calls()
        self.assertEqual("models", calls[0])
        self.assertEqual(2, len(calls))
        self.assertIn("--output-format stream-json --trust --model gpt-5.4-mini-low --mode ask", calls[1])
        self.assertNotIn("--force", calls[1])  # risk-ok: Cursor CLI flag name
        self.assertTrue(self.configured()["fast_worker"]["verified"])

    def test_smoke_refuses_a_base_name_before_the_paid_run(self):
        # Cursor would run `gpt-5.4-mini` as a variant it picks itself.
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices(model="gpt-5.4-mini")))[0])
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn("gpt-5.4-mini is not in `cursor-agent models`", error)
        self.assertEqual(["models"], self.cursor_calls())
        self.assertFalse(self.configured()["fast_worker"]["verified"])

    def test_smoke_quotes_cursors_refusal_verbatim(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices()))[0])
        refusal = "Cannot use this model: gpt-5.4-mini-low. Available models: auto, composer-2.5"
        self.env["HANDOFF_TEST_CURSOR_STDERR"] = refusal
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn(refusal, error)
        self.assertFalse(self.configured()["fast_worker"]["verified"])

    def test_smoke_reads_the_sentinel_from_the_last_assistant_message_only(self):
        # The sentinel sits in an earlier message and in result.result, not in
        # the last assistant event, so a pass here would mean the wrong event.
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices()))[0])
        self.env["HANDOFF_TEST_CURSOR_NARRATION"] = "HANDOFF_SMOKE_OK"
        self.env["HANDOFF_TEST_CURSOR_REPLY"] = "Sure, happy to help."
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn("unexpected response", error)

    def test_smoke_names_the_login_when_the_catalogue_is_unreadable(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices()))[0])
        self.env["HANDOFF_TEST_CURSOR_MODELS_ERROR"] = "Error: Authentication required."
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn("cursor-agent login", error)
        self.assertEqual(["models"], self.cursor_calls())

    def paid_runs(self):
        """The `-p` invocations the fake CLI saw: the smoke runs that cost a request."""

        return [line for line in self.cursor_calls() if line.startswith("-p")]

    def use_cursor_config(self, text):
        config_dir = self.root / "cursor-config"
        config_dir.mkdir(exist_ok=True)
        self.env["CURSOR_CONFIG_DIR"] = str(config_dir)
        self.maxmode_log = self.root / "maxmode.log"
        self.env["HANDOFF_TEST_MAXMODE_LOG"] = str(self.maxmode_log)
        config = config_dir / "cli-config.json"
        config.write_text(text, encoding="utf-8")
        return config

    def test_smoke_passes_a_slug_that_runs_without_max_mode_and_says_so(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices()))[0])
        status, output, error = self.smoke()
        self.assertEqual((0, ""), (status, error))
        self.assertIn(
            "fast_worker: PASS (slug in cursor-agent models, runs without Max Mode, run accepted by Cursor)",
            output)
        self.assertEqual(1, len(self.cursor_api.requests))

    def test_smoke_refuses_a_slug_that_requires_max_mode_before_any_paid_run(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices(model="claude-opus-5-5-high")))[0])
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn(
            "claude-opus-5-5-high requires Cursor Max Mode, and Handoff runs cursor jobs with Max Mode off; "
            "name a slug the setup wizard offers", error)
        self.assertEqual([], self.paid_runs())
        self.assertFalse(self.configured()["fast_worker"]["verified"])

    def test_smoke_refuses_a_slug_it_cannot_classify_before_any_paid_run(self):
        # composer-2.5 is in `cursor-agent models` but no variant in the API names it.
        self.cursor_api.models = [m for m in self.cursor_api.models if m["name"] != "Composer 2.5"]
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices(model="composer-2.5")))[0])
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn(
            "composer-2.5 cannot be classified from Cursor's model API (no variant names it, or an entry "
            "has an unexpected shape), so it is treated as requiring Max Mode; "
            "name a slug the setup wizard offers", error)
        self.assertEqual([], self.paid_runs())

    def test_smoke_names_the_fix_when_the_model_api_cannot_be_read_and_makes_no_paid_run(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices()))[0])
        self.cursor_api.fail(HTTPError(handoff_setup.CURSOR_MODELS_URL, 401, "Unauthorized", {}, io.BytesIO(b"")))
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn("Cursor's model API refused the login (HTTP 401); run `cursor-agent login`", error)
        self.assertNotIn(cursor_support.TOKEN, error)
        self.assertEqual([], self.paid_runs())

    def test_membership_comes_before_the_model_api(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices(model="gpt-5.4-mini")))[0])
        self.smoke()
        self.assertEqual([], self.cursor_api.requests)

    def test_smoke_turns_a_saved_max_mode_off_before_the_paid_run(self):
        config = self.use_cursor_config(json.dumps(
            {"maxMode": True, "maxModeAutoEnabled": True, "model": {"n": 1}}, indent=2) + "\n")
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices()))[0])
        status, _, error = self.smoke()
        self.assertEqual((0, ""), (status, error))
        self.assertEqual(["False"], self.maxmode_log.read_text().split())
        self.assertEqual({"maxMode": False, "maxModeAutoEnabled": False, "model": {"n": 1}},
                         json.loads(config.read_text()))
        self.assertEqual(1, len(self.paid_runs()))

    def test_smoke_leaves_the_config_alone_when_the_slug_is_refused(self):
        text = json.dumps({"maxMode": True}, indent=2) + "\n"
        config = self.use_cursor_config(text)
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices(model="claude-opus-5-5-high")))[0])
        self.assertEqual(1, self.smoke()[0])
        self.assertEqual(text, config.read_text())

    def test_smoke_refuses_when_the_reset_does_and_makes_no_paid_run(self):
        config = self.use_cursor_config("{not json")
        self.assertEqual(0, self.run_cli(*self.custom_args(self.cursor_choices()))[0])
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn(f"{config} is not valid JSON", error)
        self.assertEqual([], self.paid_runs())
        self.assertEqual("{not json", config.read_text())
        self.assertFalse(self.configured()["fast_worker"]["verified"])

    def test_terminal_wizard_names_five_backends_and_fills_cursor_effort(self):
        from unittest.mock import call, patch
        answers = ["4", "1", "n", "n", "", "", "n", "n"]
        for identity in handoff_setup.CORE_IDENTITIES:
            if identity == "fast_worker":
                answers.extend(["cursor", "gpt-5.4-mini-low", ""])  # no effort question
            else:
                answers.extend(["claude", "opus", "high", ""])
        answers.append("n")
        with patch("sys.stdin.isatty", return_value=True), \
                patch("builtins.input", side_effect=answers) as prompt:
            status, output, error = self.run_cli("--interactive", "--repo", str(self.repo))
        self.assertEqual(0, status, error)
        self.assertIn(call("fast_worker backend [claude/codex/copilot/cursor/antigravity]: "),
                      prompt.call_args_list)
        self.assertNotIn(call("fast_worker effort: "), prompt.call_args_list)
        self.assertIn("fast_worker: backend=cursor [custom], model=gpt-5.4-mini-low [custom], "
                      "effort=model [custom]", output)

# `agy --help` on agy 1.3.5 (HELP). The real CLI prints it on stderr and exits 0, which is why the
# identity check reads both streams.
AGY_HELP = """Usage of agy:
  --add-dir                       Add a directory to the workspace (repeatable) (default [])
  --agent                         Agent for the current CLI session
  -c                              Short alias for --continue
  --continue                      Continue the most recent conversation
  --conversation                  Resume a previous conversation by ID
  --dangerously-skip-permissions  Auto-approve all tool permission requests without prompting
  --disable-slash-commands        Disable slash command and skill expansion in print mode
  --effort                        Reasoning effort for the current CLI session (low|medium|high|xhigh|max)
  -i                              Short alias for --prompt-interactive
  --input-format                  Input format for print mode (text, stream-json). stream-json reads one NDJSON message per line from stdin and runs a turn for each; it requires --output-format stream-json (default text)
  --json-schema                   Optional JSON schema string or path to a schema file to enforce structured output (for stream-json, only applicable to the final result)
  --log-file                      Override CLI log file path
  --mode                          Set the agent execution mode for this session (accept-edits, auto, plan)
  --model                         Model for the current CLI session
  --new-project                   Create a new project for this session
  --output-format                 Output format for print mode (text, json, stream-json) (default text)
  -p                              Short alias for --print
  --print                         Run a single prompt non-interactively and print the response
  --print-timeout                 Optional time limit for print mode; 0 waits until the turn completes (default 0s)
  --project                       Project ID or project name for the current CLI session
  --prompt                        Alias for --print
  --prompt-interactive            Run an initial prompt interactively and continue the session
  --remote-control                Create a remote connection for the CLI session on start up
  --sandbox                       Run in a sandbox with terminal restrictions enabled

Available subcommands:
  agent           List available agents
  agents          List available agents
  changelog       Show changelog and release notes
  help            Show help for subcommands
  install         Configure environment paths and shell settings
  mcp             Manage MCP servers (add, remove, list, enable, disable)
  mic-serve       Serve this machine's microphone to a CLI on another host
  models          List available models
  plugin          Manage plugins (install, uninstall, list, enable, disable)
  plugins         Alias for plugin
  remote-control  Manage the remote-control background daemon (start, status, stop)
  update          Update CLI
"""

# `agy --output-format json models`, stdout only (MJSONGLOBAL). The CLI prints "Fetching available
# models..." on stderr.
AGY_MODELS_STDOUT = r'''{"conversation_id":"","status":"SUCCESS","response":"gemini-3.8-flash-high\tGemini 3.8 Flash (High)\ngemini-3.8-flash-medium\tGemini 3.8 Flash (Medium)\ngemini-3.8-flash-low\tGemini 3.8 Flash (Low)\nclaude-sonnet-4-6\tClaude Sonnet 4.6 (Thinking)\nclaude-opus-4-6-thinking\tClaude Opus 4.6 (Thinking)\ngpt-oss-120b-medium\tGPT-OSS 120B (Medium)\n","duration_seconds":0,"num_turns":0,"usage":{"input_tokens":0,"output_tokens":0,"thinking_tokens":0,"cache_read_tokens":0,"total_tokens":0},"command":{"name":"models","data":{"models":[{"id":"gemini-3.8-flash-high","label":"Gemini 3.8 Flash (High)"},{"id":"gemini-3.8-flash-medium","label":"Gemini 3.8 Flash (Medium)"},{"id":"gemini-3.8-flash-low","label":"Gemini 3.8 Flash (Low)"},{"id":"claude-sonnet-4-6","label":"Claude Sonnet 4.6 (Thinking)"},{"id":"claude-opus-4-6-thinking","label":"Claude Opus 4.6 (Thinking)"},{"id":"gpt-oss-120b-medium","label":"GPT-OSS 120B (Medium)"}]}}}
'''

# A launch rejection (MUNKNOWN): exit 1, one `result` event with an empty conversation_id, and the
# same message on stderr.
AGY_REFUSAL_STDOUT = r'''{"event":"result","result":{"conversation_id":"","status":"ERROR","response":"","error":"invalid model selection (--model \"no-such-model-xyz\" --effort \"\"): model no-such-model-xyz is not recognized as a known model or custom model in settings\nAvailable models:\n  Gemini 3.8 Flash (High)\n  Gemini 3.8 Flash (Medium)\n  Gemini 3.8 Flash (Low)\n  Claude Sonnet 4.6 (Thinking)\n  Claude Opus 4.6 (Thinking)\n  GPT-OSS 120B (Medium)","duration_seconds":0,"num_turns":0,"usage":{"input_tokens":0,"output_tokens":0,"thinking_tokens":0,"cache_read_tokens":0,"total_tokens":0}}}
'''
AGY_REFUSAL_STDERR = r'''error: invalid model selection (--model "no-such-model-xyz" --effort ""): model no-such-model-xyz is not recognized as a known model or custom model in settings
Available models:
  Gemini 3.8 Flash (High)
  Gemini 3.8 Flash (Medium)
  Gemini 3.8 Flash (Low)
  Claude Sonnet 4.6 (Thinking)
  Claude Opus 4.6 (Thinking)
  GPT-OSS 120B (Medium)
'''

# A fake `agy`. A reply run takes DRV_SMOKE's shape: init, a user_input step, one agent_response
# step as an ACTIVE delta then a DONE one carrying usage, and a result.
AGY_FAKE = """#!__PYTHON__
import json, os, sys
args = sys.argv[1:]
log = os.environ.get("HANDOFF_TEST_AGY_ARGS")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(" ".join(args) + "\\n")
if args == ["--version"]:
    print("1.3.5")
    sys.exit(0)
if args == ["--help"]:
    sys.stderr.write(__HELP__)
    sys.exit(0)
if args == ["--output-format", "json", "models"]:
    sys.stderr.write("Fetching available models...\\n")
    if os.environ.get("HANDOFF_TEST_AGY_MODELS_ERROR"):
        sys.stderr.write(os.environ["HANDOFF_TEST_AGY_MODELS_ERROR"] + "\\n")
        sys.exit(1)
    sys.stdout.write(os.environ.get("HANDOFF_TEST_AGY_MODELS_STDOUT") or __MODELS__)
    sys.exit(0)
if args[:1] != ["-p"]:
    sys.exit(0)
if os.environ.get("HANDOFF_TEST_AGY_REFUSE"):
    sys.stdout.write(__REFUSAL_STDOUT__)
    sys.stderr.write(__REFUSAL_STDERR__)
    sys.exit(1)
conversation = "8304749a-b8fc-47cf-9745-bfa3584d1ad5"
steps = json.loads(os.environ.get("HANDOFF_TEST_AGY_STEPS", '["HANDOFF_SMOKE_OK"]'))
usage = {"input_tokens": 11846, "output_tokens": 7, "thinking_tokens": 0,
         "cache_read_tokens": 0, "total_tokens": 11853}
def emit(event):
    print(json.dumps(event, separators=(",", ":")), flush=True)
def step(index, state, step_type, **extra):
    emit({"event": "step_update", "step_update": dict(
        conversation_id=conversation, step_index=index, state=state, step_type=step_type, **extra)})
emit({"event": "init", "conversation_id": conversation, "init": {
    "model": args[args.index("--model") + 1], "cwd": os.getcwd(),
    "tools": ["run_command", "view_file", "write_to_file"], "permission_mode": "request-review"}})
step(0, "DONE", "user_input")
for number, text in enumerate(steps, start=1):
    step(number, "ACTIVE", "agent_response", text_delta=text)
    step(number, "DONE", "agent_response", text_delta="\\n", duration_seconds=3.72, usage=usage)
status = os.environ.get("HANDOFF_TEST_AGY_STATUS", "SUCCESS")
result = {"conversation_id": conversation, "status": status,
          "response": os.environ.get("HANDOFF_TEST_AGY_RESPONSE")
                      or "".join(text + "\\n" for text in steps),
          "duration_seconds": 3.74, "num_turns": 1, "usage": usage}
if status == "ERROR":
    result["error"] = "the model is at capacity"
emit({"event": "result", "result": result})
""".replace("__PYTHON__", sys.executable).replace("__HELP__", repr(AGY_HELP)) \
   .replace("__MODELS__", repr(AGY_MODELS_STDOUT)) \
   .replace("__REFUSAL_STDOUT__", repr(AGY_REFUSAL_STDOUT)) \
   .replace("__REFUSAL_STDERR__", repr(AGY_REFUSAL_STDERR))

# What an IDE launcher installed as `agy` plausibly does: help without agy's flags, exit 0. Its own
# help was never probed (the research doc lists that as open), so the test rests on the two flags.
AGY_IDE_LAUNCHER = """#!/bin/sh
printf '%s\\n' "$*" >> "$HANDOFF_TEST_AGY_DECOY_ARGS"
if [ "$1" = "--help" ]; then
  printf 'Usage: antigravity [options] [paths...]\\n  --goto <file:line>  Open a file at a line.\\n'
fi
exit 0
"""


class AntigravitySetupTests(SetupTests):
    """The antigravity backend in the setup engine, the terminal wizard, and smoke."""

    def setUp(self):
        super().setUp()
        # Outside self.root: every plan runs `agy --help` for the identity check, and a log
        # inside the root would break the zero-write snapshots the inherited tests take.
        logs = tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        self.agy_args_log = Path(logs.name) / "agy-args.txt"
        self.decoy_log = Path(logs.name) / "decoy-args.txt"
        agy = self.bin / "agy"
        agy.write_text(AGY_FAKE, encoding="utf-8")
        agy.chmod(0o755)
        self.env["HANDOFF_TEST_AGY_ARGS"] = str(self.agy_args_log)
        self.env["HANDOFF_TEST_AGY_DECOY_ARGS"] = str(self.decoy_log)

    def agy_choices(self, model="gemini-3.8-flash-low", effort="model"):
        return {
            "deep_reasoner": ("claude", "opus", "high"),
            "fast_worker": ("antigravity", model, effort),
            "arbiter": ("codex", "gpt-detected", "xhigh"),
        }

    def agy_calls(self):
        """Invocations other than the --version and --help probes: the catalogue and any run."""

        if not self.agy_args_log.exists():
            return []
        return [line for line in self.agy_args_log.read_text(encoding="utf-8").splitlines()
                if line not in ("--version", "--help")]

    def install_decoy(self, directory, *names):
        """An IDE launcher under each of ``names`` in ``directory``."""

        directory.mkdir(exist_ok=True)
        for name in names:
            path = directory / name
            path.write_text(AGY_IDE_LAUNCHER, encoding="utf-8")
            path.chmod(0o755)
        return directory

    def smoke(self):
        return self.run_cli("--smoke", "--repo", str(self.repo), "--timestamp", "2026-09-30T01:02:03Z")

    def test_effort_is_the_model_id_and_nothing_else(self):
        self.assertEqual(("model",), handoff_setup.BACKEND_EFFORTS["antigravity"])
        status, _, error = self.run_cli(*self.custom_args(self.agy_choices(), action="--preview"))
        self.assertEqual((0, ""), (status, error))
        status, _, error = self.run_cli(
            *self.custom_args(self.agy_choices(effort="high"), action="--preview"))
        self.assertEqual(2, status)
        self.assertIn("with backend=antigravity must be one of model", error)
        self.assertIn("Antigravity carries effort in the model id", error)
        self.assertFalse((self.repo / ".handoff" / "config.toml").exists())

    def test_a_preset_override_onto_antigravity_fills_the_effort(self):
        status, _, error = self.run_cli(*self.claude_args(
            "--apply", "--role-backend", "fast_worker=antigravity",
            "--role-model", "fast_worker=gemini-3.8-flash-low"))
        self.assertEqual((0, ""), (status, error))
        self.assertEqual("model", self.configured()["fast_worker"]["effort"])

    def test_auto_is_refused_and_the_fix_is_named(self):
        status, _, error = self.run_cli(
            *self.custom_args(self.agy_choices(model="auto"), action="--preview"))
        self.assertEqual(2, status)
        self.assertIn("'auto', which is refused on antigravity", error)
        self.assertIn("handoff-config.py set --role fast_worker --backend antigravity --model <model>", error)
        self.assertEqual([], self.agy_calls())

    def test_a_preset_identity_switched_to_antigravity_without_a_model_is_refused(self):
        # The real entry point: a preset names no antigravity model, so this is the refusal an
        # empty model meets before validate_backend_models runs. It names the same fix (R1.3).
        status, _, error = self.run_cli(*self.claude_args(
            "--apply", "--role-backend", "fast_worker=antigravity"))
        self.assertEqual(2, status)
        self.assertIn("--role-backend changes fast_worker from codex to antigravity", error)
        self.assertIn("also pass --role-model fast_worker=<model>", error)
        self.assertIn("handoff-config.py set --role fast_worker --backend antigravity --model <model>", error)
        self.assertFalse((self.repo / ".handoff" / "config.toml").exists())
        self.assertEqual([], self.agy_calls())

    def test_an_empty_role_model_value_is_refused_first_by_its_own_message(self):
        status, _, error = self.run_cli(*self.claude_args(
            "--apply", "--role-backend", "fast_worker=antigravity", "--role-model", "fast_worker="))
        self.assertEqual(2, status)
        self.assertIn("--role-model value for fast_worker must be non-empty", error)
        self.assertFalse((self.repo / ".handoff" / "config.toml").exists())

    def test_an_empty_model_is_refused_with_the_fix_on_all_three_backends(self):
        for backend in ("copilot", "cursor", "antigravity"):
            for empty in ("", "   ", None):
                with self.subTest(backend=backend, model=empty):
                    with self.assertRaises(handoff_setup.SetupError) as refusal:
                        handoff_setup.validate_backend_models(
                            {"fast_worker": {"backend": backend, "model": empty, "effort": "model"}})
                    message = str(refusal.exception)
                    self.assertIn(
                        f"--role-model for fast_worker with backend={backend} must name a model; "
                        "no model name is guessed.", message)
                    self.assertIn(
                        f"handoff-config.py set --role fast_worker --backend {backend} --model <model>",
                        message)
        # Only copilot can use the CLI default for an ad-hoc job.
        with self.assertRaises(handoff_setup.SetupError) as refusal:
            handoff_setup.validate_backend_models(
                {"fast_worker": {"backend": "antigravity", "model": "", "effort": "model"}})
        self.assertIn("a role-less antigravity job must name a model too", str(refusal.exception))
        self.assertNotIn("runs on the CLI's own default", str(refusal.exception))
        with self.assertRaises(handoff_setup.SetupError) as refusal:
            handoff_setup.validate_backend_models(
                {"fast_worker": {"backend": "cursor", "model": "", "effort": "model"}})
        self.assertIn("a role-less cursor job must name a model too", str(refusal.exception))
        self.assertNotIn("runs on the CLI's own default", str(refusal.exception))
        # Codex and Claude identities are not held to this.
        for backend in ("codex", "claude"):
            handoff_setup.validate_backend_models(
                {"fast_worker": {"backend": backend, "model": "", "effort": "high"}})

    def test_no_preset_names_antigravity(self):
        self.assertNotIn("antigravity", {
            backend for preset in handoff_setup.PRESETS.values()
            for backend, _, _ in preset.values()})

    def test_availability_is_the_agy_that_passes_the_help_check(self):
        self.assertTrue(handoff_setup.cli_available("antigravity", self.env))
        self.assertEqual(str(self.bin / "agy"), handoff_setup.antigravity_bin(self.env))
        # an `agy` that fails the check is not availability, however it is named
        (self.bin / "agy").unlink()
        self.env["PATH"] = f"{self.install_decoy(self.root / 'ide', 'agy')}:/usr/bin:/bin"
        self.assertFalse(handoff_setup.cli_available("antigravity", self.env))

    def test_the_ide_launcher_named_agy_is_never_used(self):
        ide = self.install_decoy(self.root / "ide", "agy", "antigravity")
        # the launcher comes first on PATH and the CLI later: the later one is resolved
        self.env["PATH"] = f"{ide}:{self.bin}:/usr/bin:/bin"
        self.assertEqual(str(self.bin / "agy"), handoff_setup.antigravity_bin(self.env))
        self.assertTrue(handoff_setup.cli_available("antigravity", self.env))
        # with only the launcher, nothing resolves, and `antigravity` is never looked up
        (self.bin / "agy").unlink()
        self.assertIsNone(handoff_setup.antigravity_bin(self.env))
        self.assertFalse(handoff_setup.cli_available("antigravity", self.env))
        # the one thing ever asked of the launcher is --help
        asked = set(self.decoy_log.read_text(encoding="utf-8").splitlines())
        self.assertEqual({"--help"}, asked)

    def test_an_override_that_fails_the_check_is_refused_not_skipped(self):
        ide = self.install_decoy(self.root / "ide", "agy")
        self.env["HANDOFF_ANTIGRAVITY_BIN"] = str(ide / "agy")
        self.assertIsNone(handoff_setup.antigravity_bin(self.env))
        self.assertFalse(handoff_setup.cli_available("antigravity", self.env))
        self.env["HANDOFF_ANTIGRAVITY_BIN"] = str(self.bin / "agy")
        self.assertEqual(str(self.bin / "agy"), handoff_setup.antigravity_bin(self.env))
        self.env["HANDOFF_ANTIGRAVITY_BIN"] = str(self.root / "no-such-agy")
        self.assertIsNone(handoff_setup.antigravity_bin(self.env))

    def test_the_identity_check_wants_both_flags_a_zero_exit_and_reads_both_streams(self):
        def stub(name, body):
            path = self.root / name
            path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
            path.chmod(0o755)
            return str(path)

        conversation = "echo '  --conversation  Resume'\n"
        skip = "echo '  --dangerously-skip-permissions  Skip'\n"
        self.assertTrue(handoff_setup.is_antigravity_bin(
            stub("on-stdout", conversation + skip), self.env))
        self.assertTrue(handoff_setup.is_antigravity_bin(
            stub("on-stderr", (conversation + skip).replace("'\n", "' >&2\n")), self.env))
        self.assertFalse(handoff_setup.is_antigravity_bin(stub("one-flag", conversation), self.env))
        self.assertFalse(handoff_setup.is_antigravity_bin(stub("other-flag", skip), self.env))
        self.assertFalse(handoff_setup.is_antigravity_bin(
            stub("fails", conversation + skip + "exit 3\n"), self.env))
        self.assertFalse(handoff_setup.is_antigravity_bin(str(self.root / "missing"), self.env))

    def test_the_catalogue_reader_parses_the_real_output(self):
        models, error = handoff_setup.antigravity_catalogue(str(self.bin / "agy"), self.env)
        self.assertEqual("", error)
        self.assertEqual(
            [("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
             ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
             ("gemini-3.8-flash-low", "Gemini 3.8 Flash (Low)"),
             ("claude-sonnet-4-6", "Claude Sonnet 4.6 (Thinking)"),
             ("claude-opus-4-6-thinking", "Claude Opus 4.6 (Thinking)"),
             ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)")],
            models,
        )
        # MODELJSON: the output flag sits before the subcommand, never after it
        self.assertEqual(["--output-format json models"], self.agy_calls())

    def test_the_catalogue_reader_drops_auto_blank_duplicate_and_unsafe_ids(self):
        self.env["HANDOFF_TEST_AGY_MODELS_STDOUT"] = json.dumps({"command": {"name": "models", "data": {
            "models": [
                {"id": "auto", "label": "Auto"}, {"id": "", "label": "Blank"},
                {"id": "gemini-3.8-flash-low", "label": "Low"},
                {"id": "gemini-3.8-flash-low", "label": "Low again"},
                "not-an-object", {"id": 7, "label": "Number"}, {"id": "bad id", "label": "Space"},
                {"id": "claude-sonnet-4-6"},
            ]}}})
        models, error = handoff_setup.antigravity_catalogue(str(self.bin / "agy"), self.env)
        self.assertEqual("", error)
        self.assertEqual([("gemini-3.8-flash-low", "Low"), ("claude-sonnet-4-6", "")], models)

    def test_non_json_catalogue_output_is_an_error_naming_the_fix(self):
        self.env["HANDOFF_TEST_AGY_MODELS_STDOUT"] = "Available models:\n  Gemini 3.8 Flash (High)\n"
        models, error = handoff_setup.antigravity_catalogue(str(self.bin / "agy"), self.env)
        # an error, never an empty list read as "no models"
        self.assertEqual([], models)
        self.assertIn("something other than JSON", error)
        self.assertIn("HANDOFF_ANTIGRAVITY_BIN", error)
        self.assertIn("`agy`", error)

    def test_a_catalogue_in_an_unexpected_shape_or_with_no_models_is_an_error(self):
        for label, stdout, phrase in (
            ("a list", "[]", "unexpected shape"),
            ("no command", json.dumps({"status": "SUCCESS"}), "unexpected shape"),
            ("models not a list", json.dumps({"command": {"data": {"models": "x"}}}), "unexpected shape"),
            ("no entries", json.dumps({"command": {"data": {"models": []}}}), "listed no models"),
            ("only auto", json.dumps({"command": {"data": {"models": [{"id": "auto"}]}}}), "listed no models"),
        ):
            with self.subTest(label):
                self.env["HANDOFF_TEST_AGY_MODELS_STDOUT"] = stdout
                models, error = handoff_setup.antigravity_catalogue(str(self.bin / "agy"), self.env)
                self.assertEqual([], models)
                self.assertIn(phrase, error)
                self.assertIn("HANDOFF_ANTIGRAVITY_BIN", error)

    def test_an_unreadable_catalogue_quotes_the_cli_and_names_the_fix(self):
        self.env["HANDOFF_TEST_AGY_MODELS_ERROR"] = "error: not signed in"
        models, error = handoff_setup.antigravity_catalogue(str(self.bin / "agy"), self.env)
        self.assertEqual([], models)
        self.assertIn("not signed in", error)
        self.assertIn("HANDOFF_ANTIGRAVITY_BIN", error)
        # the fake prints agy's own progress line first, as MODELS shows; it is not the error
        self.assertNotIn("Fetching available models", error)
        # a failure that says nothing falls back to the exit status
        self.env["HANDOFF_TEST_AGY_MODELS_ERROR"] = "Fetching available models..."
        self.assertIn("exited 1", handoff_setup.antigravity_catalogue(str(self.bin / "agy"), self.env)[1])

    def test_smoke_checks_membership_then_runs_one_request_with_no_posture_flag(self):
        # DRV_SMOKE's shape: a sentinel reply in the last agent_response step, status SUCCESS.
        self.assertEqual(0, self.run_cli(*self.custom_args(self.agy_choices()))[0])
        status, output, error = self.smoke()
        self.assertEqual((0, ""), (status, error))
        self.assertIn("fast_worker: PASS (id in agy models, run accepted by Antigravity)", output)
        calls = self.agy_calls()
        self.assertEqual("--output-format json models", calls[0])
        self.assertEqual(2, len(calls))
        self.assertTrue(calls[1].startswith("-p "))
        self.assertTrue(calls[1].endswith(
            " --output-format stream-json --model gemini-3.8-flash-low"), calls[1])
        # print mode denies what needs approval, so the run takes no posture flag
        self.assertEqual(
            {"--output-format", "--model"},
            {token for token in calls[1].split() if token.startswith("--")})
        self.assertTrue(self.configured()["fast_worker"]["verified"])

    def test_smoke_quotes_the_launch_refusal_verbatim(self):
        # MUNKNOWN's shape: exit 1, an ERROR result with no id, and the message on stderr.
        self.assertEqual(0, self.run_cli(*self.custom_args(self.agy_choices()))[0])
        self.env["HANDOFF_TEST_AGY_REFUSE"] = "1"
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn("fast_worker: FAIL", error)
        self.assertIn(AGY_REFUSAL_STDERR.strip(), error)
        self.assertFalse(self.configured()["fast_worker"]["verified"])

    def test_smoke_membership_failure_makes_no_paid_run(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.agy_choices(model="gemini-3.8-flash-xhigh")))[0])
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn("gemini-3.8-flash-xhigh is not in `agy models`", error)
        self.assertIn("handoff-config.py set", error)
        self.assertEqual(["--output-format json models"], self.agy_calls())
        self.assertFalse(any(call.startswith("-p") for call in self.agy_calls()))
        self.assertFalse(self.configured()["fast_worker"]["verified"])

    def test_smoke_does_not_verify_an_error_result_that_exits_zero(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.agy_choices()))[0])
        self.env["HANDOFF_TEST_AGY_STATUS"] = "ERROR"
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn("ended with status ERROR: the model is at capacity", error)
        self.assertFalse(self.configured()["fast_worker"]["verified"])

    def test_smoke_reads_the_sentinel_from_the_last_agent_step_only(self):
        # The sentinel sits in an earlier step and in result.response, not in the last step.
        self.assertEqual(0, self.run_cli(*self.custom_args(self.agy_choices()))[0])
        self.env["HANDOFF_TEST_AGY_STEPS"] = json.dumps(["HANDOFF_SMOKE_OK", "Sure, happy to help."])
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn("unexpected response", error)
        self.assertFalse(self.configured()["fast_worker"]["verified"])

    def test_smoke_does_not_read_the_sentinel_from_result_response(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.agy_choices()))[0])
        self.env["HANDOFF_TEST_AGY_STEPS"] = json.dumps(["Sure, happy to help."])
        self.env["HANDOFF_TEST_AGY_RESPONSE"] = "HANDOFF_SMOKE_OK\n"
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn("unexpected response", error)
        self.assertFalse(self.configured()["fast_worker"]["verified"])

    def test_the_last_agent_text_joins_the_deltas_of_the_last_step_to_appear(self):
        def line(index, text, step_type="agent_response"):
            return json.dumps({"event": "step_update", "step_update": {
                "step_index": index, "step_type": step_type, "text_delta": text}})

        stdout = "\n".join([
            line(1, "first"), line(2, "HANDOFF_SMOKE"), line(2, "_OK"), line(2, "\n"),
            line(3, "tool text", "tool"), "not json", json.dumps({"event": "result", "result": {
                "response": "first\nHANDOFF_SMOKE_OK\n"}}),
            json.dumps({"event": "step_update", "step_update": None}),
            json.dumps({"event": "step_update", "step_update": "text"}),
        ])
        self.assertEqual("HANDOFF_SMOKE_OK\n", handoff_setup._antigravity_last_agent_text(stdout))
        self.assertEqual("", handoff_setup._antigravity_last_agent_text(""))

    def test_smoke_names_the_fix_when_the_catalogue_is_unreadable(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.agy_choices()))[0])
        self.env["HANDOFF_TEST_AGY_MODELS_ERROR"] = "error: not signed in"
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn("HANDOFF_ANTIGRAVITY_BIN", error)
        self.assertEqual(["--output-format json models"], self.agy_calls())

    def test_smoke_fails_in_the_dry_run_when_no_agy_resolves(self):
        self.assertEqual(0, self.run_cli(*self.custom_args(self.agy_choices()))[0])
        (self.bin / "agy").unlink()
        status, _, error = self.smoke()
        self.assertEqual(1, status)
        self.assertIn("fast_worker: FAIL", error)
        self.assertIn("HANDOFF_ANTIGRAVITY_BIN", error)

    def test_terminal_wizard_names_five_backends_and_skips_the_antigravity_effort_question(self):
        from unittest.mock import call, patch
        answers = ["4", "1", "n", "n", "", "", "n", "n"]
        for identity in handoff_setup.CORE_IDENTITIES:
            if identity == "fast_worker":
                answers.extend(["antigravity", "gemini-3.8-flash-low", ""])  # no effort question
            else:
                answers.extend(["claude", "opus", "high", ""])
        answers.append("n")
        with patch("sys.stdin.isatty", return_value=True), \
                patch("builtins.input", side_effect=answers) as prompt:
            status, output, error = self.run_cli("--interactive", "--repo", str(self.repo))
        self.assertEqual(0, status, error)
        self.assertIn(call("fast_worker backend [claude/codex/copilot/cursor/antigravity]: "),
                      prompt.call_args_list)
        self.assertNotIn(call("fast_worker effort: "), prompt.call_args_list)
        self.assertIn("fast_worker effort: model (set by the Antigravity model id)", output)
        self.assertIn("antigravity=True", output)
        self.assertIn("fast_worker: backend=antigravity [custom], model=gemini-3.8-flash-low [custom], "
                      "effort=model [custom]", output)


LEGACY_PREFIX = "hosts.claude_code.identities."
CORE = {
    "deep_reasoner": ("claude", "opus", "high"),
    "fast_worker": ("codex", "gpt-fast", "medium"),
    "arbiter": ("codex", "gpt-arbiter", "xhigh"),
}
ALL_CLAUDE = {
    "deep_reasoner": ("claude", "opus", "high"),
    "fast_worker": ("claude", "sonnet", "medium"),
    "arbiter": ("claude", "opus", "high"),
}
# What a v3.12 setup wrote. The specifier carries a permission and a verified
# state on purpose: the migration must carry the first and never the second.
SPECIFIER = (
    'backend = "codex"\nmodel = "gpt-spec"\neffort = "xhigh"\n'
    'permission_mode = "allow-all"\nverified = true\nverified_at = "2026-01-02T03:04:05Z"\n'
)
VERIFIER = (
    'backend = "claude"\nmodel = "sonnet"\neffort = "high"\n'
    'permission_mode = "default"\nverified = true\nverified_at = "2026-01-02T03:04:06Z"\n'
)
TESTER = (
    'backend = "codex"\nmodel = "gpt-own"\neffort = "high"\n'
    'verified = true\nverified_at = "2026-02-03T04:05:06Z"\n'
)
OPERATOR = (
    'backend = "codex"\nmodel = "gpt-op"\neffort = "medium"\n'
    'verified = true\nverified_at = "2026-03-04T05:06:07Z"\n'
)


def config_text(form: str = "bare", sections=None, core=CORE) -> str:
    """The core three, then ``sections`` (name -> body), every header in ``form``."""

    prefix = LEGACY_PREFIX if form == "legacy" else ""
    parts = ["# project config\nschema_version = 2\nrevision = 3\n\n"]
    for name, (backend, model, effort) in core.items():
        parts.append(f'[{prefix}{name}]\nbackend = "{backend}"\nmodel = "{model}"\neffort = "{effort}"\n\n')
    for name, body in (sections or {}).items():
        parts.append(f"[{prefix}{name}]\n{body}\n")
    parts.append("[review]\nspec_max_rounds = 1\nimplementation_max_rounds = 3\n")
    return "".join(parts)


class RetiredMigrationTests(unittest.TestCase):
    """Setup apply is the migration for the e2e pair retired in 4.0.0.

    Borrows the fixture and helpers of SetupTests without re-running its tests.
    """

    setUp = SetupTests.setUp
    run_cli = SetupTests.run_cli
    claude_args = SetupTests.claude_args
    custom_args = SetupTests.custom_args
    write_codex_native = SetupTests.write_codex_native
    snapshot = SetupTests.snapshot
    configured = SetupTests.configured

    @property
    def config(self) -> Path:
        return self.repo / ".handoff" / "config.toml"

    def write_config(self, text: str) -> Path:
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(text, encoding="utf-8", newline="")
        return self.config

    def text(self) -> str:
        return self.config.read_text(encoding="utf-8")

    def core_args(self, action="--apply", *extra, choices=CORE):
        return (*self.custom_args(choices, action), *extra)

    def fresh_repo(self, name: str) -> None:
        self.repo = self.root / name
        self.repo.mkdir()

    def retired_headers(self, text=None):
        return handoff_setup.handoff_config.retired_headers(self.text() if text is None else text)

    def retired_chunks(self, text: str):
        return {
            chunk.name: chunk.text
            for chunk in handoff_setup.handoff_config.split_sections(text)
            if chunk.name and chunk.name.rsplit(".", 1)[-1] in handoff_setup.RETIRED_IDENTITIES
        }

    def notes(self, output: str):
        return [line for line in output.splitlines() if line.startswith("NOTE: ")]

    def assert_migrates_the_five_identity_file(self, form: str):
        prefix = LEGACY_PREFIX if form == "legacy" else ""
        original = config_text(form, {"e2e_specifier": SPECIFIER, "e2e_verifier": VERIFIER})
        self.write_config(original)
        before = self.snapshot()

        status, preview, error = self.run_cli(*self.core_args("--preview"))
        # The page shows apply's stderr, so the plan notes carry the news, not a notice.
        self.assertEqual((0, ""), (status, error))
        self.assertEqual(before, self.snapshot())
        self.assertIn(f"-[{prefix}e2e_specifier]\n", preview)
        self.assertIn(f"-[{prefix}e2e_verifier]\n", preview)
        self.assertIn("+[e2e_tester]\n", preview)
        removed = f"[{prefix}e2e_specifier], [{prefix}e2e_verifier]"
        filled = (
            "e2e_tester filled from retired e2e_specifier: backend=codex, model=gpt-spec, "
            "effort=xhigh, permission_mode=allow-all; verified starts false"
        )
        self.assertIn(f"NOTE: retired sections removed: {removed}", preview)
        self.assertIn(f"NOTE: {filled}", preview)

        status, output, error = self.run_cli(*self.core_args())
        self.assertEqual((0, ""), (status, error))
        self.assertEqual(self.notes(preview), self.notes(output))
        text = self.text()
        self.assertEqual([], self.retired_headers(text))
        self.assertEqual(1, text.count("[e2e_tester]"))
        self.assertNotIn("hosts.claude_code", text)
        tester = self.configured()["e2e_tester"]
        self.assertEqual(
            ("codex", "gpt-spec", "xhigh", "allow-all"),
            (tester["backend"], tester["model"], tester["effort"], tester["permission_mode"]),
        )
        # The old verification belongs to the old section and is not carried over.
        self.assertIs(False, tester["verified"])
        self.assertNotIn("verified_at", tester)
        self.assertEqual(["deep_reasoner", "fast_worker", "arbiter", "e2e_tester"], list(self.configured()))

        after = self.snapshot()
        status, output, error = self.run_cli(*self.core_args())
        self.assertEqual((0, ""), (status, error))
        self.assertEqual(after, self.snapshot())
        self.assertNotIn("retired sections removed", output)

        status, _, error = self.run_cli("--rollback", "--repo", str(self.repo))
        self.assertEqual((0, ""), (status, error))
        self.assertEqual(original, self.text())

    def test_apply_migrates_a_five_identity_file_and_rollback_restores_it(self):
        self.assert_migrates_the_five_identity_file("bare")

    def test_apply_migrates_the_same_file_in_the_legacy_header_form(self):
        self.assert_migrates_the_five_identity_file("legacy")

    def test_a_lone_verifier_fills_e2e_tester(self):
        self.write_config(config_text("bare", {"e2e_verifier": VERIFIER}))
        status, output, error = self.run_cli(*self.core_args())
        self.assertEqual((0, ""), (status, error))
        self.assertEqual([], self.retired_headers())
        tester = self.configured()["e2e_tester"]
        self.assertEqual(
            ("claude", "sonnet", "high", "default", False),
            (tester["backend"], tester["model"], tester["effort"], tester["permission_mode"], tester["verified"]),
        )
        self.assertIn(
            "NOTE: e2e_tester filled from retired e2e_verifier: backend=claude, model=sonnet, "
            "effort=high, permission_mode=default; verified starts false",
            output,
        )

    def test_an_existing_e2e_tester_wins_and_keeps_its_verified_state(self):
        for label, sections in (
            ("tester first", {"e2e_tester": TESTER, "e2e_specifier": SPECIFIER, "e2e_verifier": VERIFIER}),
            ("retired first", {"e2e_specifier": SPECIFIER, "e2e_tester": TESTER, "e2e_verifier": VERIFIER}),
        ):
            with self.subTest(label):
                self.fresh_repo(f"repo-{label.replace(' ', '-')}")
                self.write_config(config_text("bare", sections))
                status, output, error = self.run_cli(*self.core_args())
                self.assertEqual((0, ""), (status, error))
                text = self.text()
                self.assertEqual(1, text.count("[e2e_tester]"))
                self.assertEqual([], self.retired_headers(text))
                tester = self.configured()["e2e_tester"]
                self.assertEqual(("codex", "gpt-own", "high"), (tester["backend"], tester["model"], tester["effort"]))
                self.assertIs(True, tester["verified"])
                self.assertEqual("2026-02-03T04:05:06Z", tester["verified_at"])
                self.assertIn("NOTE: existing [e2e_tester] wins over the retired sections", output)
                after = self.snapshot()
                self.assertEqual(0, self.run_cli(*self.core_args())[0])
                self.assertEqual(after, self.snapshot())

    def test_preset_mode_writes_the_preset_and_shows_the_old_triple(self):
        old = 'backend = "claude"\nmodel = "opus-old"\neffort = "max"\n'
        self.write_config(config_text("bare", {"e2e_specifier": old}))
        status, output, error = self.run_cli(*self.claude_args("--apply"))
        self.assertEqual((0, ""), (status, error))
        tester = self.configured()["e2e_tester"]
        self.assertEqual(("codex", "gpt-detected", "xhigh"), (tester["backend"], tester["model"], tester["effort"]))
        self.assertEqual([], self.retired_headers())
        self.assertIn(
            "NOTE: e2e_tester takes the balanced preset (backend=codex, model=gpt-detected, effort=xhigh); "
            "retired values not carried over: e2e_specifier (backend=claude, model=opus-old, effort=max)",
            output,
        )

    def test_no_with_e2e_removes_the_retired_sections_and_configures_nothing(self):
        for label, arguments in (("custom", self.core_args), ("preset", self.claude_args)):
            with self.subTest(label):
                self.fresh_repo(f"repo-{label}")
                self.write_config(config_text("bare", {"e2e_specifier": SPECIFIER, "e2e_verifier": VERIFIER}))
                status, output, error = self.run_cli(*arguments("--apply", "--no-with-e2e"))
                self.assertEqual((0, ""), (status, error))
                self.assertEqual([], self.retired_headers())
                self.assertNotIn("e2e_tester", self.configured())
                self.assertIn(
                    "NOTE: e2e_tester not configured because --no-with-e2e was given; retired values not "
                    "carried over: e2e_specifier (backend=codex, model=gpt-spec, effort=xhigh); "
                    "e2e_verifier (backend=claude, model=sonnet, effort=high)",
                    output,
                )

    def test_a_flag_that_names_every_e2e_field_beats_the_retired_values(self):
        self.write_config(config_text("bare", {"e2e_specifier": SPECIFIER}))
        flags = ("--role-backend", "e2e_tester=claude", "--role-model", "e2e_tester=haiku",
                 "--role-effort", "e2e_tester=low", "--role-permission-mode", "e2e_tester=default")
        status, output, error = self.run_cli(*self.core_args("--apply", *flags))
        self.assertEqual((0, ""), (status, error))
        tester = self.configured()["e2e_tester"]
        self.assertEqual(("claude", "haiku", "low", "default"), (
            tester["backend"], tester["model"], tester["effort"], tester["permission_mode"]))
        self.assertIn("NOTE: e2e_tester comes from the --role-* flags; retired values not carried over", output)

    def test_a_flag_fills_only_the_fields_it_names_and_the_rest_come_from_the_file(self):
        self.write_config(config_text("bare", {"e2e_specifier": SPECIFIER}))
        status, output, error = self.run_cli(
            *self.core_args("--apply", "--role-model", "e2e_tester=gpt-new")
        )
        self.assertEqual((0, ""), (status, error))
        tester = self.configured()["e2e_tester"]
        self.assertEqual(("codex", "gpt-new", "xhigh", "allow-all"), (
            tester["backend"], tester["model"], tester["effort"], tester["permission_mode"]))
        self.assertIs(False, tester["verified"])
        self.assertIn("e2e_tester filled from retired e2e_specifier: backend=codex, effort=xhigh, permission_mode=allow-all", output)

    def test_build_plan_never_mutates_its_arguments_and_can_run_twice(self):
        self.write_config(config_text("bare", {"e2e_specifier": SPECIFIER}))
        args = handoff_setup.build_parser().parse_args(list(self.core_args("--apply")))
        args.repo = args.repo.resolve()
        before = {key: (list(value) if isinstance(value, list) else value) for key, value in vars(args).items()}
        first = handoff_setup.build_plan(args, self.env)
        second = handoff_setup.build_plan(args, self.env)
        self.assertEqual(before, vars(args))
        self.assertIsNone(args.with_e2e)
        self.assertEqual([change.new for change in first.changes], [change.new for change in second.changes])
        self.assertEqual(first.notes, second.notes)

    # Toggles. An omitted flag keeps what the file has, so a second flagless
    # apply never drops an identity the first one wrote.

    def test_an_omitted_toggle_keeps_the_sections_the_file_has(self):
        for index, (with_e2e, with_operator) in enumerate(((False, False), (True, False), (False, True), (True, True))):
            for label, arguments in (("custom", self.core_args), ("preset", self.claude_args)):
                with self.subTest(with_e2e=with_e2e, with_operator=with_operator, mode=label):
                    self.fresh_repo(f"repo-{index}-{label}")
                    sections = {}
                    if with_e2e:
                        sections["e2e_tester"] = TESTER
                    if with_operator:
                        sections["operator"] = OPERATOR
                    self.write_config(config_text("bare", sections))
                    expected = list(handoff_setup.identities_for(with_e2e, with_operator))
                    self.assertEqual(0, self.run_cli(*arguments("--apply"))[0])
                    self.assertEqual(expected, list(self.configured()))
                    first = self.snapshot()
                    self.assertEqual(0, self.run_cli(*arguments("--apply"))[0])
                    self.assertEqual(first, self.snapshot())
                    if label == "custom":
                        # Filled from the file, so nothing about the identity changed.
                        for name, body in (("e2e_tester", TESTER), ("operator", OPERATOR)):
                            if name in expected:
                                values = self.configured()[name]
                                self.assertEqual("gpt-own" if name == "e2e_tester" else "gpt-op", values["model"])
                                self.assertIs(True, values["verified"])

    def test_an_omitted_toggle_adds_nothing_the_file_lacks(self):
        for label, arguments in (("custom", self.core_args), ("preset", self.claude_args)):
            with self.subTest(label):
                self.fresh_repo(f"repo-{label}")
                self.write_config(config_text("bare"))
                self.assertEqual(0, self.run_cli(*arguments("--apply"))[0])
                self.assertEqual(list(handoff_setup.CORE_IDENTITIES), list(self.configured()))

    def test_an_explicit_flag_always_wins_over_the_file(self):
        for index, (with_e2e, with_operator) in enumerate(((False, False), (True, False), (False, True), (True, True))):
            with self.subTest(with_e2e=with_e2e, with_operator=with_operator):
                self.fresh_repo(f"repo-{index}")
                self.write_config(config_text("bare", {"e2e_tester": TESTER, "operator": OPERATOR}))
                status, _, error = self.run_cli(*self.claude_args(
                    "--apply",
                    "--with-e2e" if with_e2e else "--no-with-e2e",
                    "--with-operator" if with_operator else "--no-with-operator",
                ))
                self.assertEqual((0, ""), (status, error))
                self.assertEqual(list(handoff_setup.identities_for(with_e2e, with_operator)), list(self.configured()))

    def test_an_explicit_positive_adds_a_section_the_file_lacks_in_preset_mode(self):
        self.write_config(config_text("bare"))
        self.assertEqual(0, self.run_cli(*self.claude_args("--apply", "--with-operator"))[0])
        self.assertEqual("operator", list(self.configured())[-1])

    def test_a_field_still_missing_after_the_fill_raises_the_custom_mode_error(self):
        self.write_config(config_text("bare"))
        before = self.snapshot()
        for extra in (("--with-e2e",), ("--with-e2e", "--role-model", "e2e_tester=gpt-new")):
            with self.subTest(extra):
                status, _, error = self.run_cli(*self.core_args("--apply", *extra))
                self.assertEqual(2, status)
                self.assertIn("custom mode requires --role-backend, --role-model, and --role-effort for:", error)
                self.assertIn("e2e_tester", error)
                self.assertEqual(before, self.snapshot())

    def interactive(self, answers, *extra):
        from unittest.mock import patch
        with patch("sys.stdin.isatty", return_value=True), \
                patch("builtins.input", side_effect=answers) as prompt:
            status, output, error = self.run_cli("--interactive", "--repo", str(self.repo), *extra)
        return status, output, error, [entry.args[0] for entry in prompt.call_args_list]

    def custom_answers(self, optional, identities, scope="1"):
        answers = ["4", scope, "n", "n", "", "", *optional]
        for _ in identities:
            answers.extend(["claude", "opus", "high", ""])
        return [*answers, "n"]

    def test_the_terminal_wizard_default_follows_the_file(self):
        e2e_prompt = "Also configure the optional e2e_tester identity? [{}]: "
        operator_prompt = "Also configure the optional operator identity? [{}]: "
        core = list(handoff_setup.CORE_IDENTITIES)
        cases = (
            ("nothing", config_text("bare"), (), "y/N", "y/N", core),
            ("e2e_tester", config_text("bare", {"e2e_tester": TESTER}), (), "Y/n", "y/N", [*core, "e2e_tester"]),
            ("operator", config_text("bare", {"operator": OPERATOR}), (), "y/N", "Y/n", [*core, "operator"]),
            ("both", config_text("bare", {"e2e_tester": TESTER, "operator": OPERATOR}), (), "Y/n", "Y/n",
             [*core, "e2e_tester", "operator"]),
            ("retired", config_text("bare", {"e2e_specifier": SPECIFIER}), (), "Y/n", "y/N", [*core, "e2e_tester"]),
            ("an explicit flag", config_text("bare", {"e2e_tester": TESTER}), ("--no-with-e2e",), "y/N", "y/N", core),
        )
        for index, (label, text, flags, e2e_default, operator_default, expected) in enumerate(cases):
            with self.subTest(label):
                self.fresh_repo(f"repo-{index}")
                self.write_config(text)
                status, output, error, asked = self.interactive(self.custom_answers(("", ""), expected), *flags)
                self.assertEqual(0, status, error)
                self.assertIn(e2e_prompt.format(e2e_default), asked)
                self.assertIn(operator_prompt.format(operator_default), asked)
                self.assertEqual(
                    [f"{name} backend [claude/codex/copilot/cursor/antigravity]: " for name in expected],
                    [item for item in asked if item.endswith(" backend [claude/codex/copilot/cursor/antigravity]: ")],
                )

    def test_the_terminal_wizard_answer_overrides_the_default_and_a_preset_leaves_it_to_the_plan(self):
        core = list(handoff_setup.CORE_IDENTITIES)
        self.write_config(config_text("bare", {"e2e_tester": TESTER}))
        # Typing n drops it, and typing y keeps it.
        status, output, error, _ = self.interactive(self.custom_answers(("n", ""), core))
        self.assertEqual(0, status, error)
        self.assertNotIn("e2e_tester: backend=", output)
        status, output, error, _ = self.interactive(self.custom_answers(("y", "y"), [*core, "e2e_tester", "operator"]))
        self.assertEqual(0, status, error)
        self.assertIn("e2e_tester: backend=claude [custom]", output)
        self.assertIn("operator: backend=claude [custom]", output)
        # A preset asks nothing about them: the plan keeps what the file has.
        status, output, error, asked = self.interactive(["1", "1", "n", "n", "", "", "n"])
        self.assertEqual(0, status, error)
        self.assertFalse([item for item in asked if "optional" in item])
        self.assertIn("e2e_tester: backend=codex [built-in]", output)

    def test_the_terminal_wizard_reads_the_selected_scope_for_its_default(self):
        core = list(handoff_setup.CORE_IDENTITIES)
        self.write_config(config_text("bare", {"e2e_tester": TESTER}))
        status, _, error, asked = self.interactive(self.custom_answers(("", ""), core, scope="2"))
        self.assertEqual(0, status, error)
        self.assertIn("Also configure the optional e2e_tester identity? [y/N]: ", asked)

    # Agent files and the routing block.

    def retired_agent(self, name: str, content: str = "---\nname: generated\n---\nbody\n") -> Path:
        path = self.repo.resolve() / ".claude" / "agents" / f"handoff-{name.replace('_', '-')}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        manifest = self.repo.resolve() / ".handoff" / ".generated-manifest"
        recorded = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
        recorded[str(path)] = handoff_setup.sha256(content)
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps(recorded, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return path

    def recorded(self):
        return json.loads((self.repo.resolve() / ".handoff" / ".generated-manifest").read_text(encoding="utf-8"))

    def test_apply_removes_a_manifest_matched_retired_agent_file(self):
        for index, name in enumerate(handoff_setup.RETIRED_IDENTITIES):
            with self.subTest(name):
                self.fresh_repo(f"repo-{index}")
                self.write_config(config_text("bare", {"e2e_specifier": SPECIFIER}))
                agent = self.retired_agent(name)
                status, preview, error = self.run_cli(*self.core_args("--preview"))
                self.assertEqual((0, ""), (status, error))
                self.assertIn(f"[DELETE] {agent}", preview)
                self.assertTrue(agent.exists())
                status, output, error = self.run_cli(*self.core_args())
                self.assertEqual((0, ""), (status, error))
                self.assertIn(f"REMOVED {agent}", output)
                self.assertFalse(agent.exists())
                self.assertNotIn(str(agent), self.recorded())

    def test_apply_refuses_a_modified_retired_agent_file_and_still_migrates_the_config(self):
        self.write_config(config_text("bare", {"e2e_specifier": SPECIFIER}))
        agent = self.retired_agent("e2e_specifier")
        agent.write_text("edited by the user\n", encoding="utf-8")
        status, output, error = self.run_cli(*self.core_args())
        self.assertEqual(1, status)
        self.assertIn(f"REFUSED {agent}: refusing to delete an agent file modified since generation", error)
        self.assertEqual("edited by the user\n", agent.read_text(encoding="utf-8"))
        self.assertIn(str(agent), self.recorded())
        self.assertEqual([], self.retired_headers())

    def test_uninstall_removes_a_matched_retired_agent_file_and_skips_a_modified_one(self):
        self.write_config(config_text("bare"))
        matched = self.retired_agent("e2e_specifier")
        modified = self.retired_agent("e2e_verifier")
        modified.write_text("edited by the user\n", encoding="utf-8")
        status, output, error = self.run_cli("--uninstall", "--repo", str(self.repo))
        self.assertEqual(0, status, error)
        self.assertIn(f"REMOVED {matched}", output)
        self.assertFalse(matched.exists())
        self.assertIn(f"SKIPPED {modified}: modified since generation; left in place", error)
        self.assertEqual("edited by the user\n", modified.read_text(encoding="utf-8"))
        self.assertEqual([str(modified)], list(self.recorded()))

    def test_no_write_agents_leaves_a_retired_agent_file_and_a_note_names_it(self):
        self.write_config(config_text("bare", {"e2e_specifier": SPECIFIER}))
        specifier = self.retired_agent("e2e_specifier")
        verifier = self.retired_agent("e2e_verifier")
        manifest = (self.repo.resolve() / ".handoff" / ".generated-manifest").read_bytes()
        status, output, error = self.run_cli(*self.core_args("--preview", "--no-write-agents"))
        self.assertEqual((0, ""), (status, error))
        self.assertIn(
            f"NOTE: retired agent files left in place because --no-write-agents was given: {specifier}, {verifier}",
            output,
        )
        status, output, error = self.run_cli(*self.core_args("--apply", "--no-write-agents"))
        self.assertEqual((0, ""), (status, error))
        self.assertTrue(specifier.exists() and verifier.exists())
        self.assertEqual(manifest, (self.repo.resolve() / ".handoff" / ".generated-manifest").read_bytes())
        self.assertIn("retired agent files left in place", output)
        # With no retired agent file there is nothing to name.
        specifier.unlink()
        verifier.unlink()
        status, output, _ = self.run_cli(*self.core_args("--preview", "--no-write-agents"))
        self.assertNotIn("retired agent files", output)

    RETIRED_POLICY = (
        "Route reasoning-intensive, ambiguous work to handoff-deep-reasoner.\n"
        "Route acceptance-gate authoring to handoff-e2e-specifier.\n"
        "Route acceptance-gate execution to handoff-e2e-verifier.\n"
    )

    def block(self, policy: str, *, tamper: str = "") -> str:
        digest = handoff_setup.sha256(policy)
        if tamper:
            policy = policy.replace("ambiguous", tamper)
        return (
            f"{handoff_setup.BEGIN_MARKER}\n{handoff_setup.HASH_PREFIX}{digest} -->\n"
            f"{policy}{handoff_setup.END_MARKER}\n"
        )

    def write_routing(self, block: str) -> Path:
        path = self.repo / "CLAUDE.md"
        path.write_text(f"# User rules\n\nKeep this.\n\n{block}\nTail rule.\n", encoding="utf-8")
        return path

    def test_a_managed_block_that_names_a_retired_agent_is_refreshed_by_an_apply(self):
        self.write_config(config_text("bare", {"e2e_specifier": SPECIFIER}))
        routing = self.write_routing(self.block(self.RETIRED_POLICY))
        original = routing.read_text(encoding="utf-8")
        status, preview, error = self.run_cli(*self.core_args("--preview"))
        self.assertEqual((0, ""), (status, error))
        self.assertIn(f"[WRITE] {routing.resolve()}", preview)
        self.assertIn("-Route acceptance-gate authoring to handoff-e2e-specifier.", preview)
        self.assertIn("+Route acceptance-gate authoring and execution to handoff-e2e-tester.", preview)
        self.assertEqual(original, routing.read_text(encoding="utf-8"))
        status, _, error = self.run_cli(*self.core_args())
        self.assertEqual((0, ""), (status, error))
        refreshed = routing.read_text(encoding="utf-8")
        expected = original.replace(
            self.block(self.RETIRED_POLICY),
            handoff_setup.render_managed_block(handoff_setup.identities_for(True, False)),
        )
        self.assertEqual(expected, refreshed)
        self.assertTrue(refreshed.startswith("# User rules\n\nKeep this.\n\n"))
        self.assertTrue(refreshed.endswith("\nTail rule.\n"))
        self.assertNotIn("handoff-e2e-specifier", refreshed)
        self.assertNotIn("handoff-e2e-verifier", refreshed)
        # The next apply has nothing left to refresh.
        after = self.snapshot()
        self.assertEqual(0, self.run_cli(*self.core_args())[0])
        self.assertEqual(after, self.snapshot())

    def test_a_hand_edited_block_that_names_a_retired_agent_is_blocked_like_the_explicit_flag(self):
        self.write_config(config_text("bare", {"e2e_specifier": SPECIFIER}))
        routing = self.write_routing(self.block(self.RETIRED_POLICY, tamper="hand-edited"))
        original = routing.read_bytes()
        status, preview, error = self.run_cli(*self.core_args("--preview"))
        self.assertEqual((1, ""), (status, error))
        self.assertIn(f"[REFUSED] {routing.resolve()}", preview)
        reason = "managed routing content hash does not match"
        self.assertIn(f"REFUSED: {reason}", preview)
        status, _, error = self.run_cli(*self.core_args())
        self.assertEqual(1, status)
        self.assertIn(f"REFUSED {routing.resolve()}: {reason}", error)
        self.assertEqual(original, routing.read_bytes())
        # The rest of the plan is applied, as it is when the explicit flag is refused.
        self.assertEqual([], self.retired_headers())
        status, _, flagged = self.run_cli(*self.core_args("--apply", "--routing-block"))
        self.assertEqual(1, status)
        self.assertIn(reason, flagged)

    def test_the_implicit_refresh_needs_a_valid_block_that_names_a_retired_agent_and_an_agent_write(self):
        self.write_config(config_text("bare"))
        untouched = {
            "a block that names no retired agent": self.block(
                handoff_setup.routing_policy(handoff_setup.CORE_IDENTITIES)
            ),
            "a block with a duplicated marker": (
                self.block(self.RETIRED_POLICY) + handoff_setup.BEGIN_MARKER + "\n"
            ),
            "a text that only mentions the name": "The old handoff-e2e-specifier agent is gone.\n",
        }
        for label, block in untouched.items():
            with self.subTest(label):
                routing = self.write_routing(block)
                original = routing.read_bytes()
                status, preview, error = self.run_cli(*self.core_args("--preview"))
                self.assertEqual((0, ""), (status, error))
                self.assertNotIn(str(routing.resolve()), preview)
                self.assertEqual(0, self.run_cli(*self.core_args())[0])
                self.assertEqual(original, routing.read_bytes())
        routing = self.write_routing(self.block(self.RETIRED_POLICY))
        original = routing.read_bytes()
        status, preview, _ = self.run_cli(*self.core_args("--preview", "--no-write-agents"))
        self.assertEqual(0, status)
        self.assertNotIn(str(routing.resolve()), preview)
        self.assertEqual(0, self.run_cli(*self.core_args("--apply", "--no-write-agents"))[0])
        self.assertEqual(original, routing.read_bytes())
        # An explicit removal still removes.
        self.assertEqual(0, self.run_cli(*self.core_args("--apply", "--remove-routing-block"))[0])
        self.assertNotIn(handoff_setup.BEGIN_MARKER, routing.read_text(encoding="utf-8"))

    # Uninstall, notes, and the stderr notice.

    def test_uninstall_remove_config_clears_retired_sections_in_both_forms(self):
        codex = (
            "\n[hosts.codex.identities.deep_reasoner]\n"
            'backend = "codex"\nmodel = "stale-model" # keep this byte-for-byte\neffort = "xhigh"\n'
        )
        for index, form in enumerate(("bare", "legacy")):
            with self.subTest(form):
                self.fresh_repo(f"repo-{index}")
                original = config_text(form, {"e2e_specifier": SPECIFIER, "e2e_verifier": VERIFIER}) + codex
                self.write_config(original)
                before = self.snapshot()
                # Without --remove-config the file is not touched.
                self.assertEqual(0, self.run_cli("--uninstall", "--repo", str(self.repo))[0])
                self.assertEqual(original, self.text())
                self.assertEqual(before, self.snapshot())
                status, output, error = self.run_cli("--uninstall", "--repo", str(self.repo), "--remove-config")
                self.assertEqual((0, ""), (status, error))
                self.assertIn("identities cleared", output)
                text = self.text()
                self.assertEqual([], self.retired_headers(text))
                self.assertEqual({}, handoff_setup.handoff_config.identities_of(
                    handoff_setup.handoff_config.validate_config(text)))
                self.assertIn(codex, text)
                self.assertIn("[review]", text)
                self.assertNotIn(LEGACY_PREFIX, text.replace("hosts.codex.identities.", ""))

    def test_apply_prints_the_plan_notes_and_neither_preview_nor_apply_prints_the_notice(self):
        self.write_config(config_text("bare", {"e2e_specifier": SPECIFIER, "e2e_verifier": VERIFIER}))
        status, preview, preview_error = self.run_cli(*self.core_args("--preview"))
        status_apply, output, apply_error = self.run_cli(*self.core_args())
        self.assertEqual((0, 0), (status, status_apply))
        self.assertEqual("", preview_error)
        self.assertEqual("", apply_error)
        self.assertTrue(self.notes(output))
        self.assertEqual(self.notes(preview), self.notes(output))
        self.assertIn("NOTE: retired sections removed: [e2e_specifier], [e2e_verifier]", output)
        # Notes come before the file actions, in the order print_plan puts them.
        self.assertLess(output.index("NOTE: "), output.index("APPLIED "))

    def notice_lines(self, stderr: str):
        return [line for line in stderr.splitlines() if line.startswith("notice: ")]

    def test_status_and_smoke_print_the_notice_once_and_the_smoke_write_keeps_the_sections(self):
        self.write_config(config_text("bare", {"e2e_specifier": SPECIFIER}, core=ALL_CLAUDE))
        retired = self.retired_chunks(self.text())
        self.assertEqual(1, len(retired))
        status, output, error = self.run_cli("--status", "--repo", str(self.repo))
        self.assertEqual(0, status, error)
        self.assertEqual(1, len(self.notice_lines(error)), error)
        self.assertIn(f"notice: {self.config.resolve()}: [e2e_specifier] retired in 4.0.0", error)
        self.assertEqual("", "".join(line for line in error.splitlines(keepends=True) if "notice:" not in line))
        self.assertNotIn("notice:", output)
        status, output, error = self.run_cli("--smoke", "--repo", str(self.repo))
        self.assertEqual(0, status, error)
        self.assertEqual(1, len(self.notice_lines(error)), error)
        self.assertNotIn("notice:", output)
        self.assertIn("verified=true", self.run_cli("--status", "--repo", str(self.repo))[1])
        # Smoke records `verified` and leaves every retired byte alone.
        self.assertEqual(retired, self.retired_chunks(self.text()))
        # After the migration the notice is gone.
        self.assertEqual(0, self.run_cli(*self.core_args("--apply", choices=ALL_CLAUDE))[0])
        status, _, error = self.run_cli("--status", "--repo", str(self.repo))
        self.assertEqual((0, ""), (status, error))

    def test_status_names_a_retired_section_in_the_global_file_and_the_global_scope_migrates_it(self):
        global_config = self.xdg / "handoff" / "config.toml"
        global_config.parent.mkdir(parents=True)
        global_config.write_text(
            config_text("bare", {"e2e_specifier": SPECIFIER}, core=ALL_CLAUDE), encoding="utf-8", newline=""
        )
        status, _, error = self.run_cli("--status", "--repo", str(self.repo))
        self.assertEqual(0, status, error)
        self.assertEqual(1, len(self.notice_lines(error)), error)
        self.assertIn(f"notice: {global_config}: [e2e_specifier]", error)
        # The command the notice names: --scope global --preview, then --apply.
        scoped = (*self.core_args("--preview", choices=ALL_CLAUDE), "--scope", "global")
        status, preview, error = self.run_cli(*scoped)
        self.assertEqual((0, ""), (status, error))
        self.assertIn("-[e2e_specifier]\n", preview)
        self.assertEqual(0, self.run_cli(*(item if item != "--preview" else "--apply" for item in scoped))[0])
        self.assertEqual([], self.retired_headers(global_config.read_text(encoding="utf-8")))
        status, _, error = self.run_cli("--status", "--repo", str(self.repo))
        self.assertEqual((0, ""), (status, error))

    # Refusals, and the schema v1 path.

    def test_a_retired_section_setup_cannot_read_stops_the_plan_and_names_the_header(self):
        legacy = f"{LEGACY_PREFIX}e2e_verifier"
        cases = {
            "an invalid backend": (
                config_text("bare") + '[e2e_specifier]\nbackend = "gemini"\nmodel = "m"\neffort = "high"\n',
                ["[e2e_specifier]", "backend must be one of"],
            ),
            "a duplicate": (
                config_text("bare", {"e2e_specifier": SPECIFIER})
                + f"[{legacy}]\n{VERIFIER}\n[e2e_verifier]\n{VERIFIER}",
                [f"[{legacy}] and [e2e_verifier]", "defined twice"],
            ),
        }
        for index, (label, (text, expected)) in enumerate(cases.items()):
            with self.subTest(label):
                self.fresh_repo(f"repo-{index}")
                self.write_config(text)
                before = self.snapshot()
                for action in ("--preview", "--apply"):
                    status, output, error = self.run_cli(*self.core_args(action))
                    self.assertEqual((2, ""), (status, output), action)
                    for part in expected:
                        self.assertIn(part, error)
                    self.assertIn("nothing was written", error)
                    self.assertEqual(before, self.snapshot(), action)
                # Reading is not affected.
                self.assertEqual(0, self.run_cli("--status", "--repo", str(self.repo))[0])

    def test_a_schema_v1_file_stays_a_blank_start_and_read_retired_never_sees_it(self):
        from unittest.mock import patch
        original = (
            "schema_version = 1\nrevision = 7\n\n"
            "[hosts.claude_code.roles.deep_reasoner]\nmodel = \"claude-old-deep\"\neffort = \"high\"\n\n"
            # Invalid on purpose: read_retired would refuse it if it were called.
            '[e2e_specifier]\nbackend = "gemini"\n'
        )
        self.write_config(original)
        with patch.object(handoff_setup.handoff_config, "read_retired", side_effect=AssertionError("called")):
            status, preview, error = self.run_cli(*self.claude_args("--preview"))
            self.assertEqual((0, ""), (status, error))
            self.assertIn("NOTE: v1 config replaced by a fresh schema v2 document", preview)
            self.assertNotIn("retired", preview)
            self.assertEqual(original, self.text())
            status, output, error = self.run_cli(*self.claude_args())
            self.assertEqual((0, ""), (status, error))
        rewritten = self.text()
        self.assertIn("schema_version = 2", rewritten)
        self.assertNotIn("e2e_specifier", rewritten)
        self.assertEqual(list(handoff_setup.CORE_IDENTITIES), list(self.configured()))
        backups = sorted((self.repo / ".handoff" / "backups").glob("*/files/*"))
        self.assertTrue(any(path.read_text(encoding="utf-8") == original for path in backups))


if __name__ == "__main__":
    unittest.main()
