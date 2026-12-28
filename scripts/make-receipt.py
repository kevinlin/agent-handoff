#!/usr/bin/env python3
"""Generate a valid Handoff Session Receipt.

Receipts written by hand drift in format and invite optimistic guesses.
This tool builds the receipt from arguments, validates the result with
scripts/validate-receipt.py logic before printing, and persists it under
the target repo's .handoff/sessions/<date>_<session>/ unless --no-save
says otherwise. The folder is looked up by session id: a session that already
has one keeps it, and a new one takes the date of the receipt's own stamp.

A save also keeps the run's goal: .handoff/goal.md is rewritten per run, so a
copy goes beside the receipt as goal-<stamp>.md (same stamp). It is written only
when goal.md records a jobId the receipt indexes (Tasks jobId column, a Spec
Review round id, or an Arbitration ruling's jobId), never for a goal that merely
mentions one, so a tryout or a regenerated past receipt cannot take the current
run's goal. The copy is published atomically from the one read the check ran on,
and before the receipt: a failed copy exits 1 with no receipt saved, so a retry
writes both. --no-save writes neither file.

Usage:
    python3 make-receipt.py --start --repo PATH        # Phase 0: stamp the start
    python3 make-receipt.py --phase "final fix" [--claude-session ID | --codex-session ID] \
        --checks "npm test; bash lint.sh" --codex-jobs 2 --cc-jobs 1 \
        --copilot-jobs 1 --cursor-jobs 1 --antigravity-jobs 1 \
        [--scope project] [--config-source project] [--roles-used '[]'] \
        [--anomalies none] [--started-at ISO8601] [--ended-at ISO8601] \
        [--no-save] [--repo PATH]

The session id is read, not recalled. Claude Code sets CLAUDE_CODE_SESSION_ID in
every Bash tool subprocess and Codex sets CODEX_THREAD_ID in its tool shell, so
with both flags omitted the receipt records whichever one is set: a Claude Code
run keeps `claude_session: <id>`, and a Codex run writes `claude_session: none`
with `codex_session: <thread id>` on the next line. A receipt names at most one
session. Both variables set is refused, naming both ids and both flags, because
one agent was started from the other's shell and nothing here can tell which is
driving. An explicit id wins, which is how a past run's receipt is regenerated
from another session. `--claude-session none` is for a run no Claude Code
session drove, and is refused while either variable is set; `--codex-session
none` is refused outright, since a receipt with no Codex session simply omits
the field. An omitted flag with neither variable set is refused too. The id is
part of the session folder's name, so it is checked as a path segment before
anything is printed.

Tip: get --codex-jobs, --cc-jobs, --copilot-jobs, --cursor-jobs and
--antigravity-jobs from the job directories under <repo>/.handoff/jobs/ instead
of recalling how many were submitted; each job's meta names the backend that
executed it.

Duration is wall clock: --start writes <repo>/.handoff/session-start, and the
receipt run measures against it, so time blocked on a human approval counts.
--ended-at pins the far end instead of the current clock, which is what lets a
past run's receipt be regenerated without the elapsed time growing to today.
Per-job durations come from each job's meta submitted_at and the mtime of its
exit_code, partitioned by that job's backend; only jobs submitted inside the
[start, end] window count, so an earlier or later run is left out.

The declared --codex-jobs, --cc-jobs, --copilot-jobs, --cursor-jobs and
--antigravity-jobs counts are checked against those measured durations and a
mismatch refuses to emit. A count that disagrees with the job directories means
the window is wrong -- most often a session-start marker stamped after the run's
first job -- and a receipt that indexes fewer jobs than it counts is the one
failure the downstream cost renderer cannot work around.

A receipt indexes a run's delegated jobs, so a run that delegated none gets no
receipt: when every backend's measured durations come back `none`, generation
refuses rather than emit a receipt that carries only a wall-clock duration and
fields the driver typed by hand -- the hand-written summary this tool exists to
replace.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from handoff_runtime import (  # noqa: E402
    CODEX_SESSION_ENV, SESSION_ENV, EvidencePathError, goal_job_ids, job_state,
    legacy_layout_note, parse_goal, receipt_job_ids, session_path)


def load_validator():
    spec = importlib.util.spec_from_file_location("validate_receipt", SCRIPT_DIR / "validate-receipt.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def marker_path(repo: str) -> Path:
    return Path(repo).resolve() / ".handoff" / "session-start"


def parse_iso(text: str) -> datetime:
    """Parse an ISO 8601 UTC stamp; 3.9's fromisoformat rejects a literal Z."""

    parsed = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def format_duration(seconds: float) -> str:
    whole = int(max(0.0, seconds))
    return f"{whole // 60}min {whole % 60:02d}sec"


BACKENDS = ("codex", "claude", "copilot", "cursor", "antigravity")


def job_durations(repo: str, started: datetime, ended: datetime) -> dict[str, str]:
    """Per-job wall clock from job state, oldest first, split by backend.

    Keyed by BACKENDS. A job directory written before backend dispatch carries
    no `backend=` line and is codex by construction, as is one naming a backend
    this version does not know.
    """

    measured: dict[str, list[tuple[datetime, str]]] = {b: [] for b in BACKENDS}
    for meta in Path(repo).resolve().glob(".handoff/jobs/job-*/meta"):
        text = meta.read_text(encoding="utf-8")
        found = re.search(r"^submitted_at=(.+)$", text, re.M)
        if not found:
            continue
        submitted = parse_iso(found.group(1))
        if not started <= submitted <= ended:
            continue
        exit_code = meta.with_name("exit_code")
        # No exit_code alone is not running: a killed worker never writes one,
        # so read the state `status` reports (running, failed or cancelled).
        # job_state reads exit_code again after a dead pid, so a job that
        # finished during the probe answers DONE with the file now present;
        # either way a job with an exit_code gets its measured duration, and
        # `done` is not a state the receipt grammar accepts.
        if exit_code.is_file():
            value = format_duration(exit_code.stat().st_mtime - submitted.timestamp())
        else:
            state = job_state(meta.parent)
            value = (format_duration(exit_code.stat().st_mtime - submitted.timestamp())
                     if state == "DONE" else state.lower())
        backend = re.search(r"^backend=(.+)$", text, re.M)
        named = backend.group(1).strip() if backend else ""
        bucket = named if named in BACKENDS else "codex"
        measured[bucket].append((submitted, f"{meta.parent.name}={value}"))

    return {
        backend: "; ".join(entry for _, entry in sorted(entries)) or "none"
        for backend, entries in measured.items()
    }


def multiline_fields(fields: dict[str, str]) -> list[str]:
    """Values carrying a newline, which serialize into an unreadable receipt.

    The receipt is one field per line, so a value containing a newline splits
    into a line extract_block() cannot parse and every field after it is lost.
    Field validation passes -- the value itself is fine -- so this is checked
    here, before anything is printed or written.
    """

    return [
        f"{key} contains a newline; the receipt is one line per field, so this "
        "value would truncate the block. Join it onto a single line."
        for key, value in fields.items()
        if "\n" in value or "\r" in value
    ]


def count_mismatches(fields: dict[str, str]) -> list[str]:
    """Declared job counts that disagree with the measured durations."""

    failures = []
    for backend in BACKENDS:
        count_field = "cc_jobs" if backend == "claude" else f"{backend}_jobs"
        durations_field = count_field.replace("_jobs", "_job_durations")
        declared = fields[count_field].strip()
        if not declared.isdigit():
            continue  # validate_receipt already reports a non-integer count
        value = fields[durations_field].strip()
        measured = 0 if value == "none" else len([e for e in value.split(";") if e.strip()])
        if int(declared) != measured:
            failures.append(
                f"{count_field} is {declared} but {durations_field} has {measured} "
                "measured entries; the session window is excluding jobs this run "
                "submitted -- check .handoff/session-start against the job "
                "directories, or pass --started-at/--ended-at"
            )
    return failures


def no_job_in_window(durations: dict[str, str], started: datetime, ended: datetime) -> list[str]:
    """One failure when every backend's measured durations are `none`.

    Measured from `durations`, never from the declared --*-jobs values: a run
    that delegated nothing gets no receipt, whatever count the driver typed.
    """

    if any(value != "none" for value in durations.values()):
        return []
    start_stamp = started.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_stamp = ended.strftime("%Y-%m-%dT%H:%M:%SZ")
    return [
        f"no delegated job was submitted between {start_stamp} and {end_stamp}, and a "
        "run that delegated nothing gets no receipt. If this run did submit a job, the "
        "session window is wrong: check .handoff/session-start against the job "
        "directories, or pass --started-at/--ended-at"
    ]


def goal_snapshot(repo: str, receipt: str) -> tuple[bytes | None, str]:
    """`goal.md` read once, as bytes, and the verdict on it: (bytes, "") when it
    records a job this receipt indexes, else (None, the reason it was not kept).

    The guard and the copy share these bytes, so a goal-sync.py write between the
    two cannot make the file that was checked differ from the file that is saved.
    """
    goal = Path(repo).resolve() / ".handoff" / "goal.md"
    try:
        raw = goal.read_bytes()
    except FileNotFoundError:
        return None, f"no goal file at {goal}"
    except OSError as error:
        return None, f"cannot read {goal}: {error}"
    recorded = goal_job_ids(parse_goal(raw.decode("utf-8", errors="replace")))
    if not recorded & receipt_job_ids(receipt):
        return None, "goal.md records no jobId this receipt indexes"
    return raw, ""


def publish_atomically(path: Path, data: bytes) -> None:
    """Write `data` to `path` through a temp file in the same folder, so a reader
    never sees half a file and a failure leaves any earlier copy as it was."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".goal-", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def resolve_session(claude_flag: str | None, codex_flag: str | None,
                    env: Mapping[str, str]) -> tuple[tuple[str, str] | None, str | None]:
    """The session to record and the driver it belongs to, or the reason there is none.

    `(("claude"|"codex"|"none", id), None)` on success, `(None, failure)` otherwise.
    `env` is the process environment: CLAUDE_CODE_SESSION_ID names a Claude Code
    session and CODEX_THREAD_ID a Codex thread.

    The two variables are read only when neither flag is given, and a flag always
    wins: an explicit id is what lets a past run's receipt be regenerated from
    another session. Both variables set is refused rather than guessed -- one
    agent was started from the other's shell, and a wrong guess would file the
    run under the wrong session. `--claude-session none` while a session
    variable is set is refused rather than corrected: a driver still typing it
    is following prose that has since changed, and the value would file a run
    under `none` with no driver row.
    """
    claude_inside = env.get(SESSION_ENV) or ""
    codex_inside = env.get(CODEX_SESSION_ENV) or ""

    if claude_flag is not None and codex_flag is not None:
        return None, (
            f"--claude-session {claude_flag} and --codex-session {codex_flag} were both "
            "given, but a receipt names at most one session. Pass one of the two."
        )
    if codex_flag is not None:
        if codex_flag == "none":
            return None, (
                "--codex-session none, but a receipt either names a Codex thread or carries "
                "no codex_session line at all. Pass --codex-session <id>, or omit the flag "
                "for a run no Codex session drove."
            )
        return ("codex", codex_flag), None
    if claude_flag is not None:
        if claude_flag != "none":
            return ("claude", claude_flag), None
        if claude_inside:
            return None, (
                f"--claude-session none, but this shell runs inside Claude Code session {claude_inside}. "
                "Omit --claude-session to record it. To regenerate a receipt for a run no "
                f"Claude Code session drove, unset {SESSION_ENV} for that one command."
            )
        if codex_inside:
            return None, (
                f"--claude-session none, but this shell runs inside Codex thread {codex_inside}. "
                "Omit --claude-session to record it. To regenerate a receipt for a run no "
                f"Codex session drove, unset {CODEX_SESSION_ENV} for that one command."
            )
        return ("none", "none"), None
    if claude_inside and codex_inside:
        return None, (
            f"both session variables are set: {SESSION_ENV}={claude_inside} and "
            f"{CODEX_SESSION_ENV}={codex_inside}. Nothing here can tell which agent is "
            "driving, and a wrong guess would file the run under the wrong session. "
            "Pass --claude-session <id> or --codex-session <id>."
        )
    if codex_inside:
        return ("codex", codex_inside), None
    if claude_inside:
        return ("claude", claude_inside), None
    return None, (
        f"no Claude Code session id: {SESSION_ENV} is not set in this shell. "
        "Pass --claude-session <id>, or --claude-session none for a run no "
        "Claude Code session drove. For a Codex-driven run, pass --codex-session <id> "
        f"(it would otherwise record ${CODEX_SESSION_ENV})."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate a valid Handoff Session Receipt.")
    parser.add_argument("--start", action="store_true", help="Stamp <repo>/.handoff/session-start and exit.")
    parser.add_argument("--phase")
    parser.add_argument(
        "--claude-session",
        help="Session id, or 'none' for a run no Claude Code session drove. Omit both session "
             f"flags to record ${SESSION_ENV} or ${CODEX_SESSION_ENV}, whichever is set; pass an "
             "id only to regenerate a past run's receipt.")
    parser.add_argument(
        "--codex-session",
        help="Codex thread id for a run Codex drove. Its receipt carries "
             "'claude_session: none' and 'codex_session: <id>'. Omit it to record "
             f"${CODEX_SESSION_ENV}. At most one of this and --claude-session may be given.")
    parser.add_argument("--checks")
    parser.add_argument("--anomalies", default="none")
    parser.add_argument("--codex-jobs", default="0", help="Number of codex-backed delegate-job.sh jobs including fix rounds.")
    parser.add_argument("--cc-jobs", default="0", help="Number of claude-backed delegate-job.sh jobs including fix rounds.")
    parser.add_argument("--copilot-jobs", default="0", help="Number of copilot-backed delegate-job.sh jobs including fix rounds.")
    parser.add_argument("--cursor-jobs", default="0", help="Number of cursor-backed delegate-job.sh jobs including fix rounds.")
    parser.add_argument("--antigravity-jobs", default="0", help="Number of antigravity-backed delegate-job.sh jobs including fix rounds.")
    parser.add_argument("--scope", default="n/a", help="project | global | n/a (default: n/a, when no configured role was touched).")
    parser.add_argument("--config-source", default="n/a", help="session | project | global | default | n/a.")
    parser.add_argument("--roles-used", default="none", help="'none' or a JSON array of {role, host, model, effort, verified}; host is the executing CLI.")
    parser.add_argument("--started-at", help="ISO 8601 session start, overriding the .handoff/session-start marker.")
    parser.add_argument("--ended-at", help="ISO 8601 receipt time, overriding the current clock; use it to regenerate a past run's receipt.")
    parser.add_argument("--no-save", action="store_true", help="Print the receipt without writing it under <repo>/.handoff/sessions/<date>_<session>/.")
    parser.add_argument("--repo", default=".", help="Target repo holding .handoff/ (default: current directory).")
    args = parser.parse_args()

    now = datetime.now(timezone.utc)

    if args.start:
        marker = marker_path(args.repo)
        marker.parent.mkdir(parents=True, exist_ok=True)
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        marker.write_text(stamp + "\n", encoding="utf-8")
        print(f"{stamp} {marker}")
        return 0

    if not (args.phase and args.checks):
        parser.error("--phase and --checks are required unless --start")

    session, refusal = resolve_session(args.claude_session, args.codex_session, os.environ)
    if refusal:
        print(f"FAIL {refusal}", file=sys.stderr)
        return 1
    driver, session_id = session
    # Checked on the raw value before anything is printed: validate() strips,
    # so " abc" would pass it and still be a different folder name.
    try:
        session_path(args.repo, session_id)
    except EvidencePathError as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1

    if args.started_at:
        started = parse_iso(args.started_at)
    else:
        marker = marker_path(args.repo)
        if not marker.is_file():
            print(
                f"FAIL no session start recorded at {marker}; run "
                "'make-receipt.py --start --repo <repo>' at Phase 0, or pass --started-at <ISO8601>",
                file=sys.stderr,
            )
            return 1
        started = parse_iso(marker.read_text(encoding="utf-8"))
    ended = parse_iso(args.ended_at) if args.ended_at else now
    if ended > now:
        print(f"FAIL receipt end {ended.isoformat()} is in the future; check the clock", file=sys.stderr)
        return 1
    elapsed = (ended - started).total_seconds()
    if elapsed < 0:
        print(f"FAIL session start {started.isoformat()} is after the receipt end; check the clock", file=sys.stderr)
        return 1

    durations = job_durations(args.repo, started, ended)
    fields = {
        "phase": args.phase,
        # A Codex-driven run writes `claude_session: none` and then its thread
        # id on the next line. Any other receipt has no codex_session line.
        "claude_session": "none" if driver == "codex" else session_id,
        **({"codex_session": session_id} if driver == "codex" else {}),
        "duration": format_duration(elapsed),
        "checks": args.checks,
        "anomalies": args.anomalies,
        "codex_jobs": args.codex_jobs,
        "codex_job_durations": durations["codex"],
        "cc_jobs": args.cc_jobs,
        "cc_job_durations": durations["claude"],
        "copilot_jobs": args.copilot_jobs,
        "copilot_job_durations": durations["copilot"],
        "cursor_jobs": args.cursor_jobs,
        "cursor_job_durations": durations["cursor"],
        "antigravity_jobs": args.antigravity_jobs,
        "antigravity_job_durations": durations["antigravity"],
        "scope": args.scope,
        "config_source": args.config_source,
        "roles_used": args.roles_used,
        "receipt_schema_version": "8",
    }

    validator = load_validator()
    failures = (
        validator.validate(dict(fields)) + count_mismatches(fields) + multiline_fields(fields)
        + no_job_in_window(durations, started, ended)
    )
    if failures:
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        return 1

    lines = ["[Handoff session receipt]"]
    lines.extend(f"{key}: {value}" for key, value in fields.items())
    receipt = "\n".join(lines)

    # The output file is checked with the rest, before the receipt is printed: a
    # symlink standing where it goes would send the write somewhere else.
    save_path = goal_path = None
    if not args.no_save:
        stamp = ended.strftime("%Y%m%dT%H%M%SZ")
        try:
            # The date only names a folder this session does not have yet; an
            # existing one is found by session id whatever date this run has.
            save_path = session_path(args.repo, session_id, f"receipt-{stamp}.md",
                                     date=ended.strftime("%Y%m%d"))
            goal_path = session_path(args.repo, session_id, f"goal-{stamp}.md",
                                     date=ended.strftime("%Y%m%d"))
        except EvidencePathError as error:
            print(f"FAIL {error}", file=sys.stderr)
            return 1

        # Before the receipt is printed or written: a failed copy then leaves no
        # receipt, and the retry writes both. The prefix is `goal:`, not `saved:`,
        # because the migration greps transcripts for the receipt's `saved:` line.
        snapshot, reason = goal_snapshot(args.repo, receipt)
        if snapshot is None:
            print(f"goal: not saved ({reason})", file=sys.stderr)
        else:
            try:
                publish_atomically(goal_path, snapshot)
            except OSError as error:
                print(f"FAIL cannot save the goal snapshot to {goal_path}: {error}", file=sys.stderr)
                return 1
            print(f"goal: {goal_path}", file=sys.stderr)

    print(receipt)

    if save_path is not None:
        try:
            save_path.parent.mkdir(parents=True, exist_ok=True)
            save_path.write_text(receipt + "\n", encoding="utf-8")
        except OSError as error:
            print(f"FAIL cannot save the receipt to {save_path}: {error}", file=sys.stderr)
            return 1
        print(f"saved: {save_path}", file=sys.stderr)
        note = legacy_layout_note(args.repo)
        if note:
            print(f"note: {note}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
