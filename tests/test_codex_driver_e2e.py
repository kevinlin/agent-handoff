"""Acceptance gate for Codex as a second Handoff driver (4.2.0).

One method per scenario in tests/features/codex_driver.feature, named for its
id. Every expected value is a literal from docs/specs/plan_codex-driver.md.

The real scripts run as subprocesses, from the outside, in a throwaway HOME,
CODEX_HOME and Git repository, against fake worker CLIs. No test starts a real
worker, and nothing reads the real ~/.codex, ~/.claude, ~/.agents or this
repository's .handoff/.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DELEGATE = ROOT / "scripts" / "delegate-job.sh"
MAKE_RECEIPT = ROOT / "scripts" / "make-receipt.py"
VALIDATE = ROOT / "scripts" / "validate-receipt.py"
COST_RECEIPT = ROOT / "scripts" / "render-cost-receipt.py"
SESSION_UI = ROOT / "scripts" / "handoff-session-ui.py"
INSTALL = ROOT / "install.sh"

THREAD = "0199c0de-7a11-7b2e-9f6a-2b1c3d4e5f60"
SANDBOX_REFUSAL = (
    "{command} cannot run inside the Codex sandbox: a worker CLI would inherit it "
    "and fail to start or lose its session. Run the same command again with "
    "sandbox_permissions=require_escalated. No job was created or changed."
)
COMPRESSED_NOTE = "transcript is compressed (.jsonl.zst); install zstd to read it"
NO_USAGE_NOTE = "transcript has no usage record in this run's interval"

# The variables that mark a sandboxed or nested shell. Every environment this
# module builds starts without them, so a developer's own shell cannot change
# what a scenario means.
STRIPPED = (
    "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_THREAD_ID",
    "CODEX_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
)


# --------------------------------------------------------------------------
# Fixtures and launch scaffolding
# --------------------------------------------------------------------------

def write_fake(path: Path, body: str) -> Path:
    """An executable fake CLI, as tests/test_delegate_role.py builds one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/usr/bin/env bash\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def fake_codex(pause: float = 0.0, message: str = "ok") -> str:
    """A fake `codex exec --json`: its --version, a short stream, then exit 0."""
    return (
        'if [ "${1:-}" = "--version" ]; then printf \'codex-cli 0.180.0\\n\'; exit 0; fi\n'
        f"sleep {pause}\n"
        "printf '%s\\n' '{\"type\":\"thread.started\",\"thread_id\":\"thread-1\"}'\n"
        "printf '%s\\n' '{\"type\":\"item.completed\",\"item\":"
        "{\"type\":\"agent_message\",\"text\":\"" + message + "\"}}'\n"
        "printf '%s\\n' '{\"type\":\"turn.completed\","
        "\"usage\":{\"input_tokens\":10,\"output_tokens\":2}}'\n"
    )


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def fake_codex_log(message: str) -> str:
    """The log a fake codex leaves, for a job a test writes directly."""
    return "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
        json.dumps({"type": "item.completed",
                    "item": {"type": "agent_message", "text": message}}),
        json.dumps({"type": "turn.completed",
                    "usage": {"input_tokens": 10, "output_tokens": 2}}),
    ]) + "\n"


def base_env(root: Path, **overrides: str) -> dict[str, str]:
    """A short allowlist, never a copy of the developer's shell.

    HOME, XDG_CONFIG_HOME and CODEX_HOME all point inside the test's own tree,
    so no script can reach the real session folders.
    """
    env = {
        "HOME": str(root / "home"),
        "XDG_CONFIG_HOME": str(root / "xdg"),
        "CODEX_HOME": str(root / "codex-home"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TERM": "dumb",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Gate",
        "GIT_AUTHOR_EMAIL": "gate@example.com",
        "GIT_COMMITTER_NAME": "Gate",
        "GIT_COMMITTER_EMAIL": "gate@example.com",
    }
    for name in STRIPPED:
        env.pop(name, None)
    env.update(overrides)
    return env


def git(repo: Path, *arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *arguments],
        env=base_env(repo.parent), text=True, capture_output=True, check=False,
    )


def make_repo(root: Path) -> Path:
    """A Git repository with one commit, so a worktree can be cut from HEAD."""
    repo = root / "repo"
    repo.mkdir(parents=True)
    (repo / "README.md").write_text("gate fixture\n", encoding="utf-8")
    git(repo, "init", "--quiet", "-b", "main")
    git(repo, "add", "README.md")
    git(repo, "commit", "--quiet", "-m", "fixture")
    return repo


def write_job(repo: Path, job_id: str, *, backend: str = "codex",
              submitted: datetime | None = None, exit_code: str | None = "0",
              exit_mtime: datetime | None = None, log: str = "",
              pid: str | None = None) -> Path:
    """A job directory with the files `job_state` and the readers inspect."""
    job = repo / ".handoff" / "jobs" / job_id
    job.mkdir(parents=True)
    submitted = submitted or datetime.now(timezone.utc) - timedelta(minutes=5)
    (job / "meta").write_text(
        f"label={job_id.split('-')[-1]}\nbackend={backend}\nmodel=gpt-6.2-sol\n"
        f"role=fast_worker\neffort=high\nsubmitted_at={stamp(submitted)}\n",
        encoding="utf-8",
    )
    (job / "log.jsonl").write_text(log, encoding="utf-8")
    if exit_code is not None:
        (job / "exit_code").write_text(exit_code + "\n", encoding="utf-8")
        if exit_mtime is not None:
            os.utime(job / "exit_code", (exit_mtime.timestamp(), exit_mtime.timestamp()))
    if pid is not None:
        (job / "pid").write_text(pid, encoding="utf-8")
    return job


def job_dirs(repo: Path) -> list[str]:
    root = repo / ".handoff" / "jobs"
    return sorted(path.name for path in root.iterdir()) if root.is_dir() else []


def tree_digest(root: Path) -> dict[str, str]:
    """Every regular file under `root`, by path and content."""
    digest = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            digest[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest


def run_py(env: dict[str, str], script: Path, *arguments: str, cwd: Path | None = None,
           timeout: float = 20):
    return subprocess.run(
        [sys.executable, str(script), *arguments],
        env=env, cwd=str(cwd or ROOT), text=True, capture_output=True, check=False,
        timeout=timeout,
    )


def run_bash(env: dict[str, str], script: Path, *arguments: str, cwd: Path | None = None):
    return subprocess.run(
        ["bash", str(script), *arguments],
        env=env, cwd=str(cwd or ROOT), text=True, capture_output=True, check=False,
        timeout=30,
    )


def wait_until(predicate, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def receipt_block(**overrides: str) -> str:
    """A v8 receipt block, in the field order make-receipt.py emits."""
    fields = {
        "phase": "review",
        "claude_session": "abc123",
        "duration": "30min 00sec",
        "checks": "gate checks",
        "anomalies": "none",
        "codex_jobs": "1",
        "codex_job_durations": "job-a=20min 00sec",
        "cc_jobs": "0",
        "cc_job_durations": "none",
        "copilot_jobs": "0",
        "copilot_job_durations": "none",
        "cursor_jobs": "0",
        "cursor_job_durations": "none",
        "antigravity_jobs": "0",
        "antigravity_job_durations": "none",
        "scope": "project",
        "config_source": "project",
        "roles_used": "none",
        "receipt_schema_version": "8",
    }
    fields.update(overrides)
    body = "\n".join(f"{key}: {value}" for key, value in fields.items())
    return f"[Handoff session receipt]\n{body}\n"


def codex_receipt(**overrides: str) -> str:
    """A Codex run's receipt: claude_session none, then codex_session."""
    ordered = {"claude_session": "none", "codex_session": THREAD}
    ordered.update(overrides)
    text = receipt_block(**ordered)
    # claude_session must be followed by codex_session, on the next line.
    lines = text.splitlines()
    claude = next(i for i, line in enumerate(lines) if line.startswith("claude_session:"))
    codex = next(i for i, line in enumerate(lines) if line.startswith("codex_session:"))
    lines.insert(claude + 1, lines.pop(codex))
    return "\n".join(lines) + "\n"


def session_folder(repo: Path, session_id: str, date: str = "20260908") -> Path:
    return repo / ".handoff" / "sessions" / f"{date}_{session_id}"


def save_receipt(repo: Path, folder: Path, text: str,
                 name: str = "receipt-20260908T155001Z.md") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return path


def rollout_line(when: str, model: str, cumulative: dict[str, int] | None = None,
                 **usage: int) -> str:
    """One real Codex rollout line: `type` is `token_usage_record` at the top
    level, and `usage` sits beside the cumulative `thread_token_usage` in the
    payload. The cumulative totals are deliberately unlike the per-call ones,
    so reading them instead would change every sum."""
    per_call = dict(usage)
    per_call.setdefault("total_tokens", per_call.get("input_tokens", 0)
                        + per_call.get("output_tokens", 0))
    totals = dict(per_call) if cumulative is None else dict(cumulative)
    return json.dumps({
        "timestamp": when,
        "type": "token_usage_record",
        "payload": {
            "thread_id": THREAD,
            "response_id": "resp_fixture",
            "model": model,
            "usage": per_call,
            "thread_token_usage": totals,
        },
    })


def token_count_line(when: str) -> str:
    """A readable line of another type inside the interval, which is not a
    token_usage_record and must not be counted."""
    return json.dumps({
        "timestamp": when,
        "type": "event_msg",
        "payload": {"type": "token_count", "input_tokens": 424242,
                    "cached_input_tokens": 424242, "output_tokens": 424242,
                    "reasoning_output_tokens": 424242},
    })


def write_rollout(codex_home: Path, records: list[str], *,
                  thread: str = THREAD, day: str = "2026/09/08",
                  name: str | None = None) -> Path:
    folder = codex_home / "sessions" / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name or f"rollout-2026-09-08T15-20-00-{thread}.jsonl")
    path.write_text("\n".join(records) + "\n", encoding="utf-8")
    return path


def payload_of(html: str) -> dict:
    match = re.search(
        r'<script id="handoff-payload" type="application/json">(.*?)</script>', html, re.S)
    if not match:
        raise AssertionError("page carries no handoff-payload block")
    return json.loads(match.group(1))


def values_for(payload, key: str) -> list:
    """Every value held under `key` anywhere in a payload.

    The page may carry its session at the top level, inside `facts`, or in a
    session block; the gate cares that the page names it, not where the page
    puts it.
    """
    found = []
    if isinstance(payload, dict):
        for name, value in payload.items():
            if name == key:
                found.append(value)
            else:
                found.extend(values_for(value, key))
    elif isinstance(payload, list):
        for item in payload:
            found.extend(values_for(item, key))
    return found


class PageServer:
    """The session page, started as a user starts it, with its URL read from stdout."""

    def __init__(self, process: subprocess.Popen, url: str):
        self.process = process
        self.url = url
        self.lines: list[str] = []

    @classmethod
    def start(cls, env: dict[str, str], repo: Path, receipt: Path) -> "PageServer":
        process = subprocess.Popen(
            [sys.executable, str(SESSION_UI), str(receipt), "--repo", str(repo),
             "--no-open", "--allow-missing-diagram"],
            env=env, cwd=str(ROOT), text=True, bufsize=1,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        lines: list[str] = []
        errors: list[str] = []

        def drain(pipe, sink):
            for line in pipe:
                sink.append(line)

        threading.Thread(target=drain, args=(process.stdout, lines), daemon=True).start()
        threading.Thread(target=drain, args=(process.stderr, errors), daemon=True).start()
        deadline = time.monotonic() + 20
        url = None
        while time.monotonic() < deadline:
            found = [line for line in lines if line.startswith("Handoff session: http")]
            if found:
                url = found[0].split("Handoff session: ", 1)[1].strip()
                break
            if process.poll() is not None:
                break
            time.sleep(0.02)
        server = cls(process, url or "")
        server.lines = lines
        if url is None:
            server.stop()
            raise AssertionError(
                "session page never printed a URL: " + "".join(errors) + "".join(lines))
        return server

    def get(self, path: str) -> tuple[int, str]:
        base = self.url.split("?", 1)[0]
        target = path if path.startswith("http") else urllib.parse.urljoin(base, path)
        with urllib.request.urlopen(target, timeout=10) as response:
            return response.status, response.read().decode("utf-8")

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        for pipe in (self.process.stdout, self.process.stderr):
            if pipe is not None and not pipe.closed:
                pipe.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.stop()


def dead_pid() -> int:
    """The pid of a process this test started and reaped."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    return child.pid


def reap(process: subprocess.Popen) -> None:
    """Stop one process this module started, through its handle only: never a
    pattern, never a name, so nothing else on the machine can be hit."""
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def alive(pid: int) -> bool:
    """Whether `pid` still answers a signal. EPERM counts as alive, as the
    scripts' own liveness check does."""
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------

class CodexDriverAcceptance(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = make_repo(self.root)
        # Before the tree is removed, let any job a scenario really launched
        # (today's unrefused submit) settle. Otherwise its worker can still be
        # writing into the tree as cleanup runs, which is a race in the fixture,
        # not a finding about the code.
        self.addCleanup(self.quiesce_jobs)
        (self.root / "home").mkdir()
        (self.root / "codex-home").mkdir()
        self.env = base_env(self.root)
        self.prompt = self.root / "prompt.md"
        self.prompt.write_text("Reply with exactly: HANDOFF_OK\n", encoding="utf-8")
        self.env["HANDOFF_CODEX_BIN"] = str(
            write_fake(self.root / "bin" / "codex", fake_codex()))

    # -- the sandbox ------------------------------------------------------

    def quiesce_jobs(self) -> None:
        """Wait for every job this module really launched to write exit_code and
        for its process to go. Stops nothing: a worker this module started is
        reaped through its own handle, never by name or pattern.

        Only a job with a run.sh was launched by the scripts; the fixture jobs a
        scenario writes by hand have none, so they are left alone (their pid
        files name pid 1 or 0 on purpose).
        """
        jobs = self.repo / ".handoff" / "jobs"
        if not jobs.is_dir():
            return
        for job in jobs.iterdir():
            if not (job / "run.sh").is_file():
                continue
            pid_file = job / "pid"
            if not pid_file.is_file():
                continue
            try:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                continue
            wait_until(lambda: (job / "exit_code").is_file() or not alive(pid), seconds=10)
            wait_until(lambda: not alive(pid), seconds=10)

    def assert_refused(self, result, command: str):
        message = SANDBOX_REFUSAL.format(command=command)
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn(message, result.stdout + result.stderr)

    def test_cdx_01_submit_refused_in_sandbox(self):
        before = tree_digest(self.repo)
        sandboxed = dict(self.env, CODEX_SANDBOX="seatbelt")
        result = run_bash(
            sandboxed, DELEGATE, "submit", "--repo", str(self.repo),
            "--prompt-file", str(self.prompt))
        self.assert_refused(result, "submit")
        self.assertEqual([], job_dirs(self.repo))
        self.assertEqual(before, tree_digest(self.repo))

    def test_cdx_02_resume_cancel_cleanup_refused_in_sandbox(self):
        # A settled job that owns a worktree.
        submitted = run_bash(
            self.env, DELEGATE, "submit", "--repo", str(self.repo),
            "--prompt-file", str(self.prompt), "--label", "task",
            "--worktree", "feat/gate", "--base", "HEAD")
        self.assertEqual(0, submitted.returncode, submitted.stderr)
        settled = submitted.stdout.strip().splitlines()[-1]
        worktree = self.repo / ".handoff" / "worktrees" / settled
        self.assertTrue(wait_until(lambda: (self.repo / ".handoff/jobs" / settled / "exit_code").is_file()))
        self.assertTrue(worktree.is_dir(), "the worktree was not created")

        # A running job that has not written exit_code.
        running = write_job(self.repo, "job-running", exit_code=None, pid=None)
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(reap, sleeper)
        (running / "pid").write_text(str(sleeper.pid), encoding="utf-8")
        before = job_dirs(self.repo)

        sandboxed = dict(self.env, CODEX_SANDBOX="seatbelt")
        for command in ("resume", "cancel", "cleanup"):
            with self.subTest(command=command):
                arguments = {
                    "resume": ("resume", settled, "--repo", str(self.repo),
                               "--prompt-file", str(self.prompt)),
                    "cancel": ("cancel", "job-running", "--repo", str(self.repo)),
                    "cleanup": ("cleanup", settled, "--repo", str(self.repo)),
                }[command]
                result = run_bash(sandboxed, DELEGATE, *arguments)
                self.assert_refused(result, command)

        self.assertEqual(before, job_dirs(self.repo))
        self.assertFalse((self.repo / ".handoff/jobs/job-running/cancelled").exists())
        self.assertEqual(
            "RUNNING",
            run_bash(self.env, DELEGATE, "status", "job-running", "--repo", str(self.repo))
            .stdout.split("state: ")[1].splitlines()[0])
        self.assertTrue(worktree.is_dir())
        self.assertIn(str(worktree), git(self.repo, "worktree", "list").stdout)

    def test_cdx_03_submit_escalated_with_network_variable(self):
        escalated = dict(self.env, CODEX_SANDBOX_NETWORK_DISABLED="1")
        result = run_bash(
            escalated, DELEGATE, "submit", "--repo", str(self.repo),
            "--prompt-file", str(self.prompt), "--label", "task")
        self.assertEqual(0, result.returncode, result.stderr)
        job_id = result.stdout.strip().splitlines()[-1]
        self.assertTrue(job_id.startswith("job-"), result.stdout)
        job = self.repo / ".handoff" / "jobs" / job_id
        self.assertIn("backend=codex", (job / "meta").read_text(encoding="utf-8"))
        self.assertTrue(wait_until(lambda: (job / "exit_code").is_file()))
        self.assertEqual("0", (job / "exit_code").read_text().strip())
        self.assertTrue((job / "log.jsonl").read_text().strip(), "the fake worker did not run")

    def test_cdx_04_status_result_list_inside_sandbox(self):
        # A sandboxed caller often cannot write to the job directory. No cached
        # session_id is there either, so a reader that only works when it can
        # write its cache would lose the id.
        job = write_job(self.repo, "job-a", log=fake_codex_log("ok"))
        self.assertFalse((job / "session_id").exists())
        os.chmod(job, 0o555)
        self.addCleanup(os.chmod, job, 0o755)
        sandboxed = dict(self.env, CODEX_SANDBOX="seatbelt")

        status = run_bash(sandboxed, DELEGATE, "status", "job-a", "--repo", str(self.repo))
        self.assertEqual(0, status.returncode, status.stderr)
        self.assertIn("state: DONE", status.stdout)

        result = run_bash(sandboxed, DELEGATE, "result", "job-a", "--repo", str(self.repo))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("session_id: thread-1", result.stdout)
        self.assertIn("ok", result.stdout)
        self.assertFalse((job / "session_id").exists(), "the reader wrote its cache")

        os.chmod(job, 0o755)
        listing = run_bash(sandboxed, DELEGATE, "list", "--repo", str(self.repo))
        self.assertEqual(0, listing.returncode, listing.stderr)
        self.assertIn("job-a", listing.stdout)
        self.assertIn("DONE", listing.stdout)

    def test_cdx_05_live_job_reads_running_from_caller_that_may_not_signal(self):
        if os.geteuid() == 0:
            self.skipTest("pid 1 is signalable by root, so the EPERM path is unreachable")
        write_job(self.repo, "job-init", exit_code=None, pid="1")

        slow = dict(self.env, HANDOFF_CODEX_BIN=str(
            write_fake(self.root / "bin" / "codex-slow", fake_codex(pause=1.5))))
        submitted = run_bash(
            slow, DELEGATE, "submit", "--repo", str(self.repo),
            "--prompt-file", str(self.prompt), "--label", "task")
        self.assertEqual(0, submitted.returncode, submitted.stderr)
        job_id = submitted.stdout.strip().splitlines()[-1]
        job = self.repo / ".handoff" / "jobs" / job_id

        sandboxed = dict(self.env, CODEX_SANDBOX="seatbelt")
        for job_id_now in ("job-init", job_id):
            with self.subTest(job=job_id_now):
                status = run_bash(sandboxed, DELEGATE, "status", job_id_now,
                                  "--repo", str(self.repo))
                self.assertIn("state: RUNNING", status.stdout)

        self.assertTrue(wait_until(lambda: (job / "exit_code").is_file(), seconds=6))
        self.assertIn(
            "state: DONE",
            run_bash(sandboxed, DELEGATE, "status", job_id, "--repo", str(self.repo)).stdout)

    def test_cdx_06_finished_job_never_read_as_failed(self):
        slow = dict(self.env, HANDOFF_CODEX_BIN=str(
            write_fake(self.root / "bin" / "codex-slow", fake_codex(pause=1.0))))
        submitted = run_bash(
            slow, DELEGATE, "submit", "--repo", str(self.repo),
            "--prompt-file", str(self.prompt), "--label", "task")
        self.assertEqual(0, submitted.returncode, submitted.stderr)
        job_id = submitted.stdout.strip().splitlines()[-1]
        job = self.repo / ".handoff" / "jobs" / job_id

        # Wait until the job has settled: exit_code written and the process gone.
        # The window between those two is the race a unit test covers; sampling it
        # here would make this scenario fail by timing rather than by behaviour.
        self.assertTrue(wait_until(lambda: (job / "exit_code").is_file(), seconds=10))
        pid = int((job / "pid").read_text(encoding="utf-8").strip())
        self.assertTrue(wait_until(lambda: not alive(pid), seconds=10))

        states = set()
        for _ in range(5):
            status = run_bash(self.env, DELEGATE, "status", job_id, "--repo", str(self.repo))
            if "state: " in status.stdout:
                states.add(status.stdout.split("state: ")[1].splitlines()[0])
        self.assertEqual({"DONE"}, states, f"a finished job read as {states}")

        ended = datetime.now(timezone.utc)
        started = ended - timedelta(seconds=90)
        made = run_py(
            self.env, MAKE_RECEIPT, "--repo", str(self.repo), "--phase", "review",
            "--claude-session", "abc123", "--checks", "gate", "--codex-jobs", "1",
            "--scope", "project", "--config-source", "project", "--roles-used", "[]",
            "--started-at", stamp(started), "--ended-at", stamp(ended), "--no-save")
        self.assertEqual(0, made.returncode, made.stderr)
        durations = re.search(r"^codex_job_durations: (.+)$", made.stdout, re.M).group(1)
        self.assertRegex(durations, r"^job-[^=]+=\d+min [0-5]\dsec$")

    def test_cdx_07_bad_pid_files_read_failed(self):
        write_job(self.repo, "job-empty", exit_code=None, pid="")
        write_job(self.repo, "job-zero", exit_code=None, pid="0")
        write_job(self.repo, "job-text", exit_code=None, pid="x")
        write_job(self.repo, "job-ended", exit_code=None, pid=str(dead_pid()))
        for job_id in ("job-empty", "job-zero", "job-text", "job-ended"):
            with self.subTest(job=job_id):
                status = run_bash(self.env, DELEGATE, "status", job_id, "--repo", str(self.repo))
                self.assertIn("state: FAILED", status.stdout)
                self.assertNotIn("RUNNING", status.stdout)
        listing = run_bash(self.env, DELEGATE, "list", "--repo", str(self.repo))
        self.assertNotIn("RUNNING", listing.stdout)
        self.assertEqual(4, listing.stdout.count("FAILED"), listing.stdout)

    # -- the receipt ------------------------------------------------------

    def test_cdx_08_codex_run_receipt_names_its_thread_and_folder(self):
        ended = datetime.now(timezone.utc) - timedelta(seconds=1)
        write_job(self.repo, "job-a", submitted=ended - timedelta(minutes=5),
                  exit_mtime=ended - timedelta(minutes=2))
        codex_env = dict(self.env, CODEX_THREAD_ID=THREAD)
        made = run_py(
            codex_env, MAKE_RECEIPT, "--repo", str(self.repo), "--phase", "review",
            "--checks", "gate", "--codex-jobs", "1", "--scope", "project",
            "--config-source", "project", "--roles-used", "[]",
            "--started-at", stamp(ended - timedelta(minutes=10)),
            "--ended-at", stamp(ended))
        self.assertEqual(0, made.returncode, made.stderr)

        lines = made.stdout.splitlines()
        at = next(i for i, line in enumerate(lines) if line.startswith("claude_session:"))
        self.assertEqual("claude_session: none", lines[at])
        self.assertEqual(f"codex_session: {THREAD}", lines[at + 1])
        self.assertEqual(1, sum(1 for line in lines if line.startswith("codex_session:")))

        validated = subprocess.run(
            [sys.executable, str(VALIDATE), "-"], input=made.stdout, env=self.env,
            text=True, capture_output=True, check=False)
        self.assertEqual(0, validated.returncode, validated.stdout)

        saved = self.repo / ".handoff" / "sessions" / f"{ended:%Y%m%d}_{THREAD}" \
            / f"receipt-{ended:%Y%m%dT%H%M%SZ}.md"
        self.assertTrue(saved.is_file(), f"not saved at {saved}")
        self.assertIn(f"codex_session: {THREAD}", saved.read_text(encoding="utf-8"))

    def test_cdx_09_claude_run_receipt_has_no_codex_session_line(self):
        ended = datetime.now(timezone.utc) - timedelta(seconds=1)
        write_job(self.repo, "job-a", submitted=ended - timedelta(minutes=5),
                  exit_mtime=ended - timedelta(minutes=2))
        made = run_py(
            self.env, MAKE_RECEIPT, "--repo", str(self.repo), "--phase", "review",
            "--claude-session", "abc123", "--checks", "gate", "--codex-jobs", "1",
            "--scope", "project", "--config-source", "project", "--roles-used", "[]",
            "--started-at", stamp(ended - timedelta(minutes=10)),
            "--ended-at", stamp(ended))
        self.assertEqual(0, made.returncode, made.stderr)
        self.assertIn("claude_session: abc123", made.stdout)
        self.assertNotIn("codex_session", made.stdout)
        saved = self.repo / ".handoff" / "sessions" / f"{ended:%Y%m%d}_abc123" \
            / f"receipt-{ended:%Y%m%dT%H%M%SZ}.md"
        self.assertTrue(saved.is_file(), f"not saved at {saved}")

    def test_cdx_10_both_session_variables_refused_naming_both_flags(self):
        ended = datetime.now(timezone.utc) - timedelta(seconds=1)
        write_job(self.repo, "job-a", submitted=ended - timedelta(minutes=5),
                  exit_mtime=ended - timedelta(minutes=2))
        both = dict(self.env, CLAUDE_CODE_SESSION_ID="claude-session-1",
                    CODEX_THREAD_ID="codex-thread-1")
        made = run_py(
            both, MAKE_RECEIPT, "--repo", str(self.repo), "--phase", "review",
            "--checks", "gate", "--codex-jobs", "1",
            "--started-at", stamp(ended - timedelta(minutes=10)),
            "--ended-at", stamp(ended))
        self.assertEqual(1, made.returncode, made.stdout)
        message = made.stdout + made.stderr
        for needle in ("claude-session-1", "codex-thread-1",
                       "--claude-session", "--codex-session"):
            self.assertIn(needle, message)
        self.assertNotIn("[Handoff session receipt]", made.stdout)
        sessions = self.repo / ".handoff" / "sessions"
        self.assertEqual([], list(sessions.rglob("receipt-*.md")) if sessions.is_dir() else [])

    # -- the cost receipt -------------------------------------------------

    def render_cost(self, receipt: Path, env: dict[str, str] | None = None):
        return run_py(env or self.env, COST_RECEIPT, str(receipt),
                      "--repo", str(self.repo), "--no-open")

    def measured_codex_run(self) -> tuple[Path, Path]:
        """A Codex receipt and a rollout whose interval holds known sums."""
        write_job(self.repo, "job-a", submitted=datetime(2026, 9, 8, 15, 40, tzinfo=timezone.utc),
                  exit_mtime=datetime(2026, 9, 8, 15, 49, tzinfo=timezone.utc))
        receipt = save_receipt(self.repo, session_folder(self.repo, THREAD), codex_receipt())
        records = [
            rollout_line("2026-09-08T15:41:00.000Z", "gpt-6.2-sol",
                         cumulative={"input_tokens": 11111, "cached_input_tokens": 22222,
                                     "cache_write_input_tokens": 33333,
                                     "output_tokens": 44444,
                                     "reasoning_output_tokens": 55555},
                         input_tokens=100, cached_input_tokens=60,
                         cache_write_input_tokens=2, output_tokens=10,
                         reasoning_output_tokens=3),
            rollout_line("2026-09-08T15:44:00.000Z", "gpt-6.2-sol",
                         cumulative={"input_tokens": 66666, "cached_input_tokens": 77777,
                                     "cache_write_input_tokens": 88888,
                                     "output_tokens": 99999,
                                     "reasoning_output_tokens": 10101},
                         input_tokens=50, cached_input_tokens=20,
                         cache_write_input_tokens=0, output_tokens=5,
                         reasoning_output_tokens=2),
            token_count_line("2026-09-08T15:42:00.000Z"),
            rollout_line("2026-09-08T15:00:00.000Z", "gpt-6.2-sol",
                         cumulative={"input_tokens": 121212, "cached_input_tokens": 131313,
                                     "cache_write_input_tokens": 141414,
                                     "output_tokens": 151515,
                                     "reasoning_output_tokens": 161616},
                         input_tokens=9999, cached_input_tokens=9999,
                         cache_write_input_tokens=9999, output_tokens=9999,
                         reasoning_output_tokens=9999),
        ]
        write_rollout(self.root / "codex-home", records)
        return receipt, self.root / "codex-home"

    def test_cdx_11_cost_receipt_measures_codex_driver_from_rollout(self):
        receipt, _ = self.measured_codex_run()
        rendered = self.render_cost(receipt)
        self.assertEqual(0, rendered.returncode, rendered.stderr)
        md_path, html_path = [Path(line) for line in rendered.stdout.splitlines() if line.strip()]
        markdown = md_path.read_text(encoding="utf-8")
        payload = payload_of(html_path.read_text(encoding="utf-8"))

        self.assertEqual(THREAD, payload.get("codex_session"))
        self.assertEqual("none", payload.get("claude_session"))
        self.assertEqual("measured", payload["driver"]["state"])
        self.assertEqual("Codex", payload["driver"]["agent"])
        self.assertEqual({"input": 150, "cache_read": 80, "cache_write": 2,
                          "output": 15, "reasoning": 5}, payload["driver"]["usage"])

        self.assertIn(THREAD, markdown)
        driver_section = markdown.split("## Driver session", 1)[1]
        self.assertIn("measured", driver_section)
        self.assertIn("Codex", driver_section)
        self.assertIn("150", driver_section)

        # The same receipt with a rollout whose records all fall outside the
        # interval: the row is unavailable, and says why rather than "not found".
        other = make_repo(self.root / "second")
        write_job(other, "job-a", submitted=datetime(2026, 9, 8, 15, 40, tzinfo=timezone.utc),
                  exit_mtime=datetime(2026, 9, 8, 15, 49, tzinfo=timezone.utc))
        other_receipt = save_receipt(other, session_folder(other, THREAD), codex_receipt())
        measured = next((self.root / "codex-home" / "sessions" / "2026/09/08").glob(
            f"rollout-*-{THREAD}.jsonl"))
        measured.write_text(
            rollout_line("2026-09-08T15:00:00.000Z", "gpt-6.2-sol", input_tokens=7) + "\n",
            encoding="utf-8")
        outside = run_py(self.env, COST_RECEIPT, str(other_receipt),
                         "--repo", str(other), "--no-open")
        self.assertEqual(0, outside.returncode, outside.stderr)
        outside_md = Path(outside.stdout.splitlines()[0]).read_text(encoding="utf-8")
        self.assertIn(NO_USAGE_NOTE, outside_md.split("## Driver session", 1)[1])

    def test_cdx_12_compressed_rollout_without_zstd(self):
        write_job(self.repo, "job-a", submitted=datetime(2026, 9, 8, 15, 40, tzinfo=timezone.utc),
                  exit_mtime=datetime(2026, 9, 8, 15, 49, tzinfo=timezone.utc))
        receipt = save_receipt(self.repo, session_folder(self.repo, THREAD), codex_receipt())
        folder = self.root / "codex-home" / "sessions" / "2026" / "09" / "08"
        folder.mkdir(parents=True)
        (folder / f"rollout-2026-09-08T15-20-00-{THREAD}.jsonl.zst").write_bytes(
            b"\x28\xb5\x2f\xfd" + b"not really compressed")

        # A PATH holding the interpreter and nothing else: no zstd anywhere.
        bare = self.root / "bare-bin"
        bare.mkdir()
        (bare / "python3").symlink_to(sys.executable)
        no_zstd = dict(self.env, PATH=str(bare))
        self.assertIsNone(shutil.which("zstd", path=str(bare)))

        rendered = run_py(no_zstd, COST_RECEIPT, str(receipt),
                          "--repo", str(self.repo), "--no-open")
        self.assertEqual(0, rendered.returncode, rendered.stderr)
        md_path, html_path = [Path(line) for line in rendered.stdout.splitlines() if line.strip()]
        markdown = md_path.read_text(encoding="utf-8")
        payload = payload_of(html_path.read_text(encoding="utf-8"))
        self.assertIn("job-a", markdown)
        self.assertEqual("compressed", payload["driver"]["state"])
        self.assertEqual(COMPRESSED_NOTE, payload["driver"]["note"])
        self.assertIn(COMPRESSED_NOTE, markdown.split("## Driver session", 1)[1])

    # -- the session page -------------------------------------------------

    def test_cdx_13_session_page_of_codex_run_names_that_session(self):
        write_job(self.repo, "job-a", submitted=datetime(2026, 9, 8, 15, 40, tzinfo=timezone.utc),
                  exit_mtime=datetime(2026, 9, 8, 15, 49, tzinfo=timezone.utc),
                  log=fake_codex_log("ok"))
        receipt = save_receipt(self.repo, session_folder(self.repo, THREAD), codex_receipt())
        write_rollout(self.root / "codex-home", [
            rollout_line("2026-09-08T15:41:00.000Z", "gpt-6.2-sol",
                         input_tokens=100, output_tokens=10)])

        with PageServer.start(self.env, self.repo, receipt) as page:
            status, html = page.get("/?token=" + page.url.split("token=", 1)[1])
            self.assertEqual(200, status)
            payload = payload_of(html)
            self.assertEqual(["job-a"], [job["job_id"] for job in payload["jobs"]])
            # The page's own payload names that session, and no other.
            found = values_for(payload, "codex_session")
            self.assertTrue(found, "the page payload carries no codex_session")
            self.assertEqual({THREAD}, set(found))
            cost_status, cost_html = page.get(payload["cost_url"])
            self.assertEqual(200, cost_status)
            self.assertIn(THREAD, cost_html)
            self.assertIn("Codex", cost_html)

        # Every page this run wrote went to the Codex thread's own folder.
        codex_folder = session_folder(self.repo, THREAD)
        self.assertEqual(["cost-receipt-20260908T155001Z.html",
                          "cost-receipt-20260908T155001Z.md"],
                         sorted(path.name for path in codex_folder.glob("cost-receipt-*")))
        self.assertFalse((self.repo / ".handoff" / "sessions" / "none").exists())

    # -- refusals and compatibility ---------------------------------------

    def test_cdx_14_two_sessions_refused_by_validator_and_both_readers(self):
        folder = session_folder(self.repo, "abc123")
        write_job(self.repo, "job-a")
        receipt = save_receipt(self.repo, folder, receipt_block(codex_session="def456"))

        checked = run_py(self.env, VALIDATE, str(receipt))
        self.assertEqual(1, checked.returncode, checked.stdout)
        self.assertIn("FAIL", checked.stdout + checked.stderr)

        cost = self.render_cost(receipt)
        self.assertNotEqual(0, cost.returncode)
        self.assertIn("ERROR", cost.stdout + cost.stderr)

        process = subprocess.Popen(
            [sys.executable, str(SESSION_UI), str(receipt), "--repo", str(self.repo),
             "--no-open", "--allow-missing-diagram"],
            env=self.env, cwd=str(ROOT), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            stdout, stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.communicate(timeout=5)
            self.fail("the session page opened instead of refusing a two-session receipt")
        self.assertEqual(2, process.returncode, stdout + stderr)
        self.assertIn("ERROR", stdout + stderr)
        self.assertEqual([], sorted(folder.glob("cost-receipt-*.html")))
        self.assertEqual([], sorted((self.repo / ".handoff/sessions/none").glob("*"))
                         if (self.repo / ".handoff/sessions/none").is_dir() else [])

    def test_cdx_15_stored_411_receipt_still_opens_in_both_readers(self):
        # The shape 4.1.1 wrote: a Claude session and no codex_session line.
        folder = session_folder(self.repo, "abc123")
        write_job(self.repo, "job-a", submitted=datetime(2026, 9, 8, 15, 40, tzinfo=timezone.utc),
                  exit_mtime=datetime(2026, 9, 8, 15, 49, tzinfo=timezone.utc))
        receipt = save_receipt(self.repo, folder, receipt_block())

        cost = self.render_cost(receipt)
        self.assertEqual(0, cost.returncode, cost.stderr)
        md_path = Path(cost.stdout.splitlines()[0])
        self.assertIn("abc123", md_path.read_text(encoding="utf-8"))

        with PageServer.start(self.env, self.repo, receipt) as page:
            status, html = page.get("/?token=" + page.url.split("token=", 1)[1])
            self.assertEqual(200, status)
            payload = payload_of(html)
            self.assertEqual(["job-a"], [job["job_id"] for job in payload["jobs"]])
            # Compatibility: the payload must not grow a codex_session for a
            # receipt that has none.
            self.assertEqual([], values_for(payload, "codex_session"))
            cost_status, cost_html = page.get(payload["cost_url"])
            self.assertEqual(200, cost_status)
            self.assertIn("abc123", cost_html)
        self.assertTrue(list(folder.glob("cost-receipt-*.html")), "no cost receipt written")
        self.assertFalse((self.repo / ".handoff" / "sessions" / "none").exists())

    # -- the installer ----------------------------------------------------

    def test_cdx_16_installer_codex_target_and_status(self):
        codex_dest = self.root / "home" / ".agents" / "skills" / "agent-handoff"
        claude_dest = self.root / "home" / ".claude" / "skills" / "agent-handoff"

        dry = run_bash(self.env, INSTALL, "--codex", "--dry-run")
        self.assertEqual(0, dry.returncode, dry.stderr)
        self.assertIn(str(codex_dest), dry.stdout)
        self.assertFalse((self.root / "home" / ".agents").exists())
        self.assertFalse((self.root / "home" / ".claude").exists())

        installed = run_bash(self.env, INSTALL, "--codex")
        self.assertEqual(0, installed.returncode, installed.stderr)
        self.assertTrue((codex_dest / "SKILL.md").is_file())
        self.assertIn("Done. In Codex, try: $agent-handoff config", installed.stdout)

        claude = run_bash(self.env, INSTALL)
        self.assertEqual(0, claude.returncode, claude.stderr)
        self.assertTrue((claude_dest / "SKILL.md").is_file())
        self.assertNotIn("In Codex, try", claude.stdout)

        status = run_bash(self.env, INSTALL, "--status")
        self.assertEqual(0, status.returncode, status.stderr)
        lines = [line for line in status.stdout.splitlines() if line.strip()]
        codex_line = [line for line in lines if str(codex_dest) in line]
        claude_line = [line for line in lines if str(claude_dest) in line]
        self.assertEqual(1, len(codex_line), status.stdout)
        self.assertEqual(1, len(claude_line), status.stdout)
        self.assertIn("CURRENT", codex_line[0])
        self.assertIn("CURRENT", claude_line[0])


    # -- a run that changes agents ----------------------------------------

    def test_cdx_17_run_started_by_claude_closed_by_codex(self):
        # Phase 0 under Claude Code: the marker is a bare timestamp, as 4.1.1 wrote it.
        claude_env = dict(self.env, CLAUDE_CODE_SESSION_ID="claude-start-1")
        started = run_py(claude_env, MAKE_RECEIPT, "--start", "--repo", str(self.repo))
        self.assertEqual(0, started.returncode, started.stderr)
        marker = self.repo / ".handoff" / "session-start"
        text = marker.read_text(encoding="utf-8")
        self.assertRegex(text, r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n?\Z")
        self.assertNotIn("session", text)

        first = run_bash(claude_env, DELEGATE, "submit", "--repo", str(self.repo),
                         "--prompt-file", str(self.prompt), "--label", "task")
        self.assertEqual(0, first.returncode, first.stderr)
        first_id = first.stdout.strip().splitlines()[-1]
        first_job = self.repo / ".handoff" / "jobs" / first_id
        self.assertTrue(wait_until(lambda: (first_job / "exit_code").is_file()))

        # Backdated one second before the first job, so its submitted_at is inside
        # the window even when both landed in the same second.
        submitted = re.search(r"^submitted_at=(.+)$", (first_job / "meta").read_text(encoding="utf-8"),
                              re.M).group(1)
        origin = datetime.fromisoformat(submitted.replace("Z", "+00:00")) - timedelta(seconds=1)
        marker.write_text(stamp(origin) + "\n", encoding="utf-8")

        # The run changes hands: only the Codex thread id is set from here on.
        codex_env = dict(self.env, CODEX_THREAD_ID=THREAD)
        second = run_bash(codex_env, DELEGATE, "submit", "--repo", str(self.repo),
                          "--prompt-file", str(self.prompt), "--label", "task")
        self.assertEqual(0, second.returncode, second.stderr)
        second_id = second.stdout.strip().splitlines()[-1]
        second_job = self.repo / ".handoff" / "jobs" / second_id
        self.assertTrue(wait_until(lambda: (second_job / "exit_code").is_file()))

        ended = datetime.now(timezone.utc).replace(microsecond=0)
        made = run_py(
            codex_env, MAKE_RECEIPT, "--repo", str(self.repo), "--phase", "review",
            "--checks", "gate", "--codex-jobs", "2", "--scope", "project",
            "--config-source", "project", "--roles-used", "[]",
            "--anomalies", "driver change: resumed in Codex",
            "--ended-at", stamp(ended))
        self.assertEqual(0, made.returncode, made.stderr)
        lines = made.stdout.splitlines()
        at = next(i for i, line in enumerate(lines) if line.startswith("claude_session:"))
        self.assertEqual("claude_session: none", lines[at])
        self.assertEqual(f"codex_session: {THREAD}", lines[at + 1])
        self.assertIn("anomalies: driver change: resumed in Codex", lines)

        fields = dict(line.split(": ", 1) for line in lines if ": " in line)
        self.assertEqual("2", fields["codex_jobs"])
        durations = fields["codex_job_durations"]
        for job_id in (first_id, second_id):
            self.assertIn(f"{job_id}=", durations)
        self.assertNotIn("failed", durations)
        self.assertNotIn("running", durations)

        # The whole run, measured from the marker Claude Code wrote, not from the
        # agent change: 4.1.1's marker works unchanged.
        expected = int((ended - origin).total_seconds())
        self.assertEqual(f"{expected // 60}min {expected % 60:02d}sec", fields["duration"])

        saved = self.repo / ".handoff" / "sessions" / f"{ended:%Y%m%d}_{THREAD}" \
            / f"receipt-{ended:%Y%m%dT%H%M%SZ}.md"
        self.assertTrue(saved.is_file(), f"not saved at {saved}")
        self.assertFalse((self.repo / ".handoff" / "sessions" /
                          f"{ended:%Y%m%d}_claude-start-1").exists())


if __name__ == "__main__":
    unittest.main()
