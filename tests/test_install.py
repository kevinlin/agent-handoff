from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path("install.sh")

CLAUDE_DEST = Path(".claude/skills/agent-handoff")
CODEX_DEST = Path(".agents/skills/agent-handoff")


def run_install(env: dict[str, str], *arguments: str):
    return subprocess.run(
        ["bash", str(SCRIPT), *arguments],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


class InstallTests(unittest.TestCase):
    """install.sh, always against a temporary HOME: never the real one."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = os.environ.copy()
        self.env["HOME"] = str(self.home)

    def install(self, *arguments: str):
        return run_install(self.env, *arguments)

    def assert_installed(self, relative: Path):
        dest = self.home / relative
        self.assertTrue((dest / "SKILL.md").is_file(), dest)
        self.assertTrue((dest / "scripts" / "delegate-job.sh").is_file(), dest)
        self.assertTrue((dest / ".install-meta").is_file(), dest)

    def test_without_the_flag_only_the_claude_location_is_written(self):
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assert_installed(CLAUDE_DEST)
        self.assertFalse((self.home / CODEX_DEST).exists())
        self.assertIn("Done. Try:", result.stdout)

    def test_the_codex_flag_installs_where_codex_reads_skills(self):
        result = self.install("--codex")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assert_installed(CODEX_DEST)
        self.assertFalse((self.home / CLAUDE_DEST).exists())
        self.assertIn("Done. In Codex, try: $agent-handoff config", result.stdout)

    def test_a_dry_run_writes_nothing_for_either_target(self):
        for arguments in ((), ("--codex",)):
            with self.subTest(arguments=arguments):
                result = self.install(*arguments, "--dry-run")
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertFalse((self.home / CLAUDE_DEST).exists())
                self.assertFalse((self.home / CODEX_DEST).exists())
                self.assertIn("Install Agent Handoff ->", result.stdout)

    def test_status_names_both_locations(self):
        missing = self.install("--status")
        self.assertEqual(0, missing.returncode, missing.stderr)
        self.assertIn(f"MISSING  {self.home / CLAUDE_DEST}", missing.stdout)
        self.assertIn(f"MISSING  {self.home / CODEX_DEST}", missing.stdout)

        self.assertEqual(0, self.install("--codex").returncode)
        current = self.install("--status")
        self.assertEqual(0, current.returncode, current.stderr)
        self.assertIn(f"CURRENT  {self.home / CODEX_DEST}", current.stdout)
        self.assertIn(f"MISSING  {self.home / CLAUDE_DEST}", current.stdout)


if __name__ == "__main__":
    unittest.main()
