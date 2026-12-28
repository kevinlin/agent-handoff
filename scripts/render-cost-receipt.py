#!/usr/bin/env python3
"""Render a Handoff Session Receipt and its job state as a cost receipt.

Numbers come only from measurement: codex jobs yield token counters, claude
jobs yield the CLI's own cost figure, copilot jobs yield token counters plus an
AI-credit meter, cursor and antigravity jobs yield token counters and no cost
figure, and the driver row is scoped to the run interval. Nothing is
estimated, and no saving is computed.

The driver row measures the agent that closed the run: a Claude Code session's
transcript under ~/.claude/projects, or a Codex thread's rollout under
$CODEX_HOME/sessions. A Codex rollout is compressed to .jsonl.zst once it ages,
so it is read through the `zstd` command when that is installed, and the row
says so when it is not.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from handoff_runtime import (  # noqa: E402
    RECEIPT_STAMP, EvidencePathError, inject, job_state, legacy_layout_note, read_meta,
    receipt_session, run_date, run_stamp, saved_receipts, session_path)

DEFAULT_TEMPLATE = Path(__file__).resolve().parents[1] / "assets" / "cost-receipt.html"
RECEIPT_HEADER = "[Handoff session receipt]"
SCHEMA_VERSION = "8"
FIELD_LINE = re.compile(r"^([a-z_]+):\s*(.+)$")
SAFE_JOB_ID = re.compile(r"^[A-Za-z0-9._-]+$")


# Backend -> its receipt count and durations fields. A sixth backend is a row.
BACKEND_FIELDS = {
    "codex": ("codex_jobs", "codex_job_durations"),
    "claude": ("cc_jobs", "cc_job_durations"),
    "copilot": ("copilot_jobs", "copilot_job_durations"),
    "cursor": ("cursor_jobs", "cursor_job_durations"),
    "antigravity": ("antigravity_jobs", "antigravity_job_durations"),
}


class ReceiptError(Exception):
    """The receipt cannot be read as an index of one run."""


def _parse_block(text: str) -> dict[str, str]:
    if text.count(RECEIPT_HEADER) != 1:
        raise ReceiptError(
            f"expected exactly one {RECEIPT_HEADER} block, "
            f"found {text.count(RECEIPT_HEADER)}")
    start = text.index(RECEIPT_HEADER) + len(RECEIPT_HEADER)
    fields: dict[str, str] = {}
    for line in text[start:].splitlines():
        line = line.strip()
        if not line:
            if fields:
                break
            continue
        match = FIELD_LINE.match(line)
        if not match:
            break
        key, value = match.group(1), match.group(2).strip()
        if key in fields:
            raise ReceiptError(f"duplicate field key: {key}")
        fields[key] = value
    return fields


def _entries(value: str) -> list[tuple[str, bool]]:
    """Parse a *_job_durations value into (jobId, is_running) pairs."""
    if value == "none":
        return []
    pairs = []
    for chunk in value.split("; "):
        job_id, separator, measure = chunk.partition("=")
        if not separator:
            raise ReceiptError(f"malformed job duration entry: {chunk!r}")
        pairs.append((job_id.strip(), measure.strip() == "running"))
    return pairs


def load_receipt(text: str, repo: Path) -> dict:
    fields = _parse_block(text)
    if fields.get("receipt_schema_version") != SCHEMA_VERSION:
        raise ReceiptError(
            f"receipt_schema_version must be {SCHEMA_VERSION}, got "
            f"{fields.get('receipt_schema_version')!r}; regenerate with make-receipt.py")
    # The receipt names at most one session, and both readers build every output
    # path from it. A receipt naming two is refused here rather than guessed at.
    try:
        receipt_session(fields)
    except ValueError as error:
        raise ReceiptError(str(error)) from error

    jobs_root = (repo / ".handoff" / "jobs").resolve()
    jobs: list[dict] = []
    seen: set[str] = set()
    for backend, (count_field, durations_field) in BACKEND_FIELDS.items():
        entries = _entries(fields.get(durations_field, "none"))
        if fields.get(count_field, "") != str(len(entries)):
            raise ReceiptError(
                f"{count_field} is {fields.get(count_field)!r} but "
                f"{durations_field} has {len(entries)} entries")
        for job_id, running in entries:
            if not SAFE_JOB_ID.match(job_id):
                raise ReceiptError(f"job id is not a safe path segment: {job_id!r}")
            if job_id in seen:
                raise ReceiptError(f"duplicate job id: {job_id}")
            seen.add(job_id)
            job_dir = (jobs_root / job_id).resolve()
            if jobs_root not in job_dir.parents:
                raise ReceiptError(f"job id escapes the jobs directory: {job_id!r}")
            if not job_dir.is_dir():
                raise ReceiptError(f"no job directory for {job_id}")
            recorded = read_meta(job_dir).get("backend", "codex")
            if recorded != backend:
                raise ReceiptError(
                    f"{job_id} is listed under {durations_field} but its meta "
                    f"records backend={recorded}")
            jobs.append({"job_id": job_id, "backend": backend, "running": running})
    return {"fields": fields, "jobs": jobs}


COUNTERS = ("input", "cache_read", "cache_write", "output", "reasoning")

# Counter -> the field each backend's telemetry calls it. Copilot's own key
# names already match COUNTERS, so it needs no row here.
USAGE_FIELDS = {
    "codex": {
        "input": "input_tokens",
        "cache_read": "cached_input_tokens",
        "cache_write": "cache_write_input_tokens",
        "output": "output_tokens",
        "reasoning": "reasoning_output_tokens",
    },
    "claude": {
        "input": "input_tokens",
        "cache_read": "cache_read_input_tokens",
        "cache_write": "cache_creation_input_tokens",
        "output": "output_tokens",
    },
    # Cursor reports no reasoning count.
    "cursor": {
        "input": "inputTokens",
        "cache_read": "cacheReadTokens",
        "cache_write": "cacheWriteTokens",
        "output": "outputTokens",
    },
    # Antigravity reports no cache-write count. P3: step_update.usage carries
    # input, output, thinking, cache_read, and total tokens, and nothing else.
    "antigravity": {
        "input": "input_tokens",
        "cache_read": "cache_read_tokens",
        "output": "output_tokens",
        "reasoning": "thinking_tokens",
    },
}
CREDITS = ("premium_requests", "nano_aiu")


def read_events(job_dir: Path) -> list[dict]:
    """Every parseable JSONL line. A truncated tail is skipped, not fatal:
    a killed worker leaves a half-written line and its earlier events still count."""
    log = job_dir / "log.jsonl"
    if not log.is_file():
        return []
    events = []
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            events.append(json.loads(line))
        except (json.JSONDecodeError, ValueError):
            continue
    return events


def _blank_usage() -> dict:
    return {counter: None for counter in COUNTERS}


def _add(total: dict, counter: str, value) -> None:
    """Accumulate, keeping None distinct from a measured zero."""
    if not isinstance(value, int):
        return
    total[counter] = value if total[counter] is None else total[counter] + value


def read_usage_json(job_dir: Path):
    """copilot only: the CLI's --usage-output-file. None means the file is
    absent, which is unknown; a file of zeros is a measured zero, and the two
    are different facts. A job killed outright writes no file at all."""
    path = job_dir / "usage.json"
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _fold_copilot(events: list[dict], usage_json: dict | None) -> dict:
    """Tokens and credits are read from usage.json, denials from the log.

    Both meters live in one file but do not have one scope. tokenDetails and
    modelMetrics are per invocation, so a parent and its fix round sum. The
    top-level totalPremiumRequestCost and totalNanoAiu are cumulative for the
    whole session, so summing them across a resume double-counts the parent;
    the per-invocation figures under modelMetrics are read instead.
    """
    denials = sum(
        1 for event in events
        if event.get("type") == "tool.execution_complete"
        and ((event.get("data") or {}).get("error") or {}).get("code") == "denied")
    if usage_json is None:
        return {"usage": _blank_usage(), "cost_usd": None, "denials": denials,
                "models": [], "repeated": False,
                "credits": {key: None for key in CREDITS}}

    # The file is the CLI's own final accounting, so an absent sub-key inside
    # it is a zero rather than a gap.
    usage = _blank_usage()
    token_details = usage_json.get("tokenDetails") or {}
    for counter in COUNTERS:
        _add(usage, counter, (token_details.get(counter) or {}).get("tokenCount", 0))
    credits = {key: 0 for key in CREDITS}
    model_metrics = usage_json.get("modelMetrics") or {}
    for entry in model_metrics.values():
        entry = entry or {}
        _add(usage, "reasoning", (entry.get("usage") or {}).get("reasoningTokens", 0))
        _add(credits, "premium_requests", (entry.get("requests") or {}).get("cost", 0))
        _add(credits, "nano_aiu", entry.get("totalNanoAiu", 0))
    return {"usage": usage, "cost_usd": None, "denials": denials,
            "models": sorted(model_metrics), "repeated": False, "credits": credits}


def cursor_rejections(events: list[dict]) -> list[tuple[str, dict]]:
    """(tool kind, rejected payload) for each completed call Cursor refused."""
    found = []
    for event in events:
        call = event.get("tool_call")
        if (event.get("type") != "tool_call" or event.get("subtype") != "completed"
                or not isinstance(call, dict)):
            continue
        for kind, body in call.items():
            result = body.get("result") if isinstance(body, dict) else None
            if isinstance(result, dict) and "rejected" in result:
                payload = result["rejected"]
                found.append((kind, payload if isinstance(payload, dict) else {}))
    return found


def _fold_cursor(events: list[dict]) -> dict:
    """Use the last result's tokens, typed rejections, and the init model.

    Each invocation has its own usage. No result means unknown usage.
    Cursor reports no reasoning count or cost figure.
    """
    usage = _blank_usage()
    models: list[str] = []
    seen_terminal = 0
    for event in events:
        if event.get("type") == "system" and event.get("subtype") == "init" and event.get("model"):
            models = [event["model"]]
        elif event.get("type") == "result":
            seen_terminal += 1
            usage = _blank_usage()
            raw = event.get("usage") or {}
            for counter, field in USAGE_FIELDS["cursor"].items():
                _add(usage, counter, raw.get(field))
    return {"usage": usage, "cost_usd": None, "denials": len(cursor_rejections(events)),
            "models": models, "repeated": seen_terminal > 1,
            "credits": {key: None for key in CREDITS}}


def _fold_antigravity(events: list[dict]) -> dict:
    """Tokens are the sum of this log's step usage, denials the last result's list.

    result.usage is cumulative over the whole conversation (RSAME: 23,989
    input tokens on a resume whose own steps used 12,143), so it is never
    read. Each log's step usage is per invocation, so a parent and its fix
    round sum correctly. Usage is known only once a result event exists; a
    log cut off before it keeps every counter unknown, never zero. Cache
    writes stay unknown because agy reports none. Antigravity reports no
    cost figure, and init.model echoes the selector Handoff passed (MBASE),
    so the model column keeps the slug from meta.
    """
    usage = _blank_usage()
    result = None
    seen_terminal = 0
    step_usages: list[dict] = []
    for event in events:
        # Not every line of a damaged log is an object; skip what is not one.
        if not isinstance(event, dict):
            continue
        if event.get("event") == "result":
            result = event.get("result")
            seen_terminal += 1
        elif event.get("event") == "step_update":
            step = event.get("step_update")
            raw = step.get("usage") if isinstance(step, dict) else None
            if isinstance(raw, dict):
                step_usages.append(raw)
    if seen_terminal:
        # A result with no steps (a launch rejection, MUNKNOWN) is a measured
        # zero: agy itself reported zero tokens.
        for counter in USAGE_FIELDS["antigravity"]:
            usage[counter] = 0
        for raw in step_usages:
            for counter, field in USAGE_FIELDS["antigravity"].items():
                value = raw.get(field)
                if not isinstance(value, bool):
                    _add(usage, counter, value)
    denied = result.get("denied_actions") if isinstance(result, dict) else None
    # P0: denials are listed on the terminal result and nowhere else, and a
    # clean run omits the key. No result event at all means unknown.
    denials = (len(denied) if isinstance(denied, list) else 0) if seen_terminal else None
    return {"usage": usage, "cost_usd": None, "denials": denials,
            "models": [], "repeated": seen_terminal > 1,
            "credits": {key: None for key in CREDITS}}


def fold_usage(events: list[dict], backend: str, usage_json: dict | None = None) -> dict:
    if backend == "copilot":
        return _fold_copilot(events, usage_json)
    if backend == "cursor":
        return _fold_cursor(events)
    if backend == "antigravity":
        return _fold_antigravity(events)

    usage = _blank_usage()
    cost_usd = None
    denials = None
    models: list[str] = []
    seen_terminal = 0

    if backend == "codex":
        for event in events:
            if event.get("type") not in ("turn.completed", "turn.failed"):
                continue
            raw = event.get("usage") or {}
            seen_terminal += 1
            for counter, field in USAGE_FIELDS["codex"].items():
                _add(usage, counter, raw.get(field))
    elif backend == "claude":
        # Only the last result is authoritative; an earlier one is a repeat.
        for event in events:
            if event.get("type") != "result":
                continue
            seen_terminal += 1
            usage = _blank_usage()
            raw = event.get("usage") or {}
            for counter, field in USAGE_FIELDS["claude"].items():
                _add(usage, counter, raw.get(field))
            details = raw.get("output_tokens_details") or {}
            _add(usage, "reasoning", details.get("thinking_tokens"))
            cost = event.get("total_cost_usd")
            cost_usd = cost if isinstance(cost, (int, float)) else None
            # modelUsage names the models; its numbers duplicate `usage`.
            models = sorted(event.get("modelUsage") or {})
            denials = len(event.get("permission_denials") or [])

    # Unknown backends keep every counter unknown and denials unreported.

    return {"usage": usage, "cost_usd": cost_usd, "denials": denials,
            "models": models, "repeated": seen_terminal > 1,
            "credits": {key: None for key in CREDITS}}


def resolve_model(repo: Path, job_id: str, seen: set[str] | None = None) -> str:
    """A resumed job writes model=inherit; walk `parent=` to the origin."""
    seen = seen or set()
    if job_id in seen:
        return "inherit (unresolved)"
    seen.add(job_id)
    meta = read_meta(repo / ".handoff" / "jobs" / job_id)
    model = meta.get("model", "unknown")
    if model != "inherit":
        return model
    parent = meta.get("parent")
    if not parent or not (repo / ".handoff" / "jobs" / parent).is_dir():
        return "inherit (unresolved)"
    return resolve_model(repo, parent, seen)


def job_row(repo: Path, job: dict) -> dict:
    job_dir = repo / ".handoff" / "jobs" / job["job_id"]
    meta = read_meta(job_dir)
    usage_json = read_usage_json(job_dir) if job["backend"] == "copilot" else None
    folded = fold_usage(read_events(job_dir), job["backend"], usage_json)
    credits = folded.pop("credits")
    model = resolve_model(repo, job["job_id"])
    if job["backend"] == "cursor" and folded["models"]:
        model = folded["models"][-1]
    return {
        "job_id": job["job_id"],
        "label": meta.get("label", ""),
        "role": meta.get("role", ""),
        "backend": job["backend"],
        "model": model,
        "state": job_state(job_dir),
        **folded,
        **credits,
    }


DURATION = re.compile(r"^(\d+)min ([0-5]\d)sec$")
# RECEIPT_STAMP now lives in handoff_runtime; imported above so the name still
# resolves for callers that read it from here.
DEFAULT_PROJECTS = Path.home() / ".claude" / "projects"

# Where Codex keeps its rollouts. Read through a function, not a constant: a
# test or a caller sets CODEX_HOME after this module is imported.
CODEX_ROLLOUT_NAME = "rollout-*-{}.jsonl"
DRIVER_AGENTS = {"claude": "Claude Code", "codex": "Codex", "none": "not recorded"}


def codex_rollouts_root() -> Path:
    """`$CODEX_HOME/sessions`, else `~/.codex/sessions`."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


def driver_transcripts(driver: str, session_id: str) -> list[Path]:
    """The one file a driver's own meter is read from, or an empty list.

    `claude` is today's transcript under `DEFAULT_PROJECTS`. `codex` is the
    rollout named for the thread id, plain before compressed: only the first is
    ever read, so a plain and a `.jsonl.zst` copy of one rollout is counted
    once. `none` has no transcript to read.
    """
    if driver == "claude":
        # The session id is data, not a pattern: escape it before it reaches glob.
        pattern = str(DEFAULT_PROJECTS / "*" / (glob.escape(session_id) + ".jsonl"))
        return [Path(match) for match in sorted(glob.glob(pattern))]
    if driver == "codex":
        root = codex_rollouts_root()
        escaped = glob.escape(session_id)
        plain = sorted(glob.glob(str(root / "*" / "*" / "*" /
                                     CODEX_ROLLOUT_NAME.format(escaped))))
        if plain:
            return [Path(match) for match in plain]
        return [Path(match) for match in sorted(glob.glob(
            str(root / "*" / "*" / "*" / (CODEX_ROLLOUT_NAME.format(escaped) + ".zst"))))]
    return []


def _read_rollout(path: Path) -> tuple[str, bool]:
    """A rollout's text and whether it was read through `zstd`. `("", False)`
    when it is compressed and no `zstd` can read it."""
    if path.suffix != ".zst":
        return path.read_text(encoding="utf-8", errors="replace"), True
    if not shutil.which("zstd"):
        return "", False
    try:
        decoded = subprocess.run(["zstd", "-dc", str(path)], capture_output=True, check=False)
    except OSError:
        return "", False
    if decoded.returncode != 0:
        return "", False
    return decoded.stdout.decode("utf-8", errors="replace"), True


def codex_driver_row(session_id: str, interval) -> dict:
    """The Codex driver's own usage, summed from the rollout for its thread.

    `payload.usage` on a `token_usage_record` is that model call's own count, so
    the row sums the calls inside the interval. `thread_token_usage` and
    `turn_token_usage` in the same payload are cumulative and are never read.
    A line that is not JSON, and a record whose timestamp, usage or model has
    the wrong type, are unreadable: skipped and counted, so a damaged rollout
    still renders. A record with no model is valid. A row may carry its own
    `note`, which replaces DRIVER_NOTE[state].
    """
    blank = {"state": "unavailable", "usage": _blank_usage(),
             "models": [], "cost_usd": None, "note": DRIVER_NOTE["unavailable"]}
    matches = driver_transcripts("codex", session_id)
    if not matches:
        return blank
    path = matches[0]
    text, readable = _read_rollout(path)
    if not readable:
        note = ("transcript is compressed (.jsonl.zst) and zstd could not read it"
                if shutil.which("zstd") else
                "transcript is compressed (.jsonl.zst); install zstd to read it")
        return {**blank, "state": "compressed", "note": note}

    usage = _blank_usage()
    models: set[str] = set()
    counted = 0
    unreadable = 0
    # A last line with no newline is a write in progress, not a damaged line.
    # A compressed rollout is complete once `zstd` has decoded it, so its last
    # line is read whether or not the decompressed text ends in a newline.
    lines = text.split("\n")
    if text.endswith("\n") or path.suffix == ".zst":
        complete = lines
    else:
        complete = lines[:-1]
    for line in complete:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            unreadable += 1
            continue
        if not isinstance(event, dict) or event.get("type") != "token_usage_record":
            continue
        payload = event.get("payload")
        raw = payload.get("usage") if isinstance(payload, dict) else None
        model = payload.get("model") if isinstance(payload, dict) else None
        # A record whose usage is not an object, whose model is present but not
        # a string, or whose timestamp is not an offset-aware string is damage:
        # it is skipped and counted, never read as a valid zero.
        if not isinstance(raw, dict) or (model is not None and not isinstance(model, str)):
            unreadable += 1
            continue
        stamp = _parse_ts(event.get("timestamp"))
        if stamp is None or stamp.tzinfo is None:
            unreadable += 1
            continue
        # A counter that is present but not a number is damage too; an absent
        # one stays unknown, as everywhere else.
        if any(field in raw and (isinstance(raw[field], bool)
                                 or not isinstance(raw[field], (int, float)))
               for field in USAGE_FIELDS["codex"].values()):
            unreadable += 1
            continue
        if interval is not None and not (interval[0] <= stamp <= interval[1]):
            continue
        counted += 1
        for counter, field in USAGE_FIELDS["codex"].items():
            _add(usage, counter, raw.get(field))
        if model:
            models.add(model)

    if not counted:
        note = "transcript has no usage record in this run's interval"
        if unreadable:
            note += f"; {unreadable} unreadable line(s) skipped"
        return {**blank, "note": note}
    state = "measured" if interval else "unscoped"
    note = DRIVER_NOTE[state]
    if unreadable:
        note += f"; {unreadable} unreadable line(s) skipped, so the counts may be low"
    return {"state": state, "usage": usage, "models": sorted(models),
            "cost_usd": None, "note": note}


def parse_duration(value: str) -> int:
    match = DURATION.match(value.strip())
    if not match:
        raise ReceiptError(f"duration must look like '74min 05sec', got {value!r}")
    return int(match.group(1)) * 60 + int(match.group(2))


def run_interval(receipt_path: Path | None, duration: str):
    """A receipt saved by make-receipt.py is named for its generation time, so
    the stamp is the run's end and `duration` is its span. Any other input has
    no derivable end, and the driver row is reported unscoped instead."""
    if receipt_path is None:
        return None
    match = RECEIPT_STAMP.match(receipt_path.name)
    if not match:
        return None
    end = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return end - timedelta(seconds=parse_duration(duration)), end


def _parse_ts(value: str):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def driver_row(session_id: str, interval, projects_root: Path = DEFAULT_PROJECTS) -> dict:
    blank = {"state": "unavailable", "usage": _blank_usage(),
             "models": [], "cost_usd": None}
    # The session id is data, not a pattern: escape it before it reaches glob.
    pattern = str(projects_root / "*" / (glob.escape(session_id) + ".jsonl"))
    matches = sorted(glob.glob(pattern))
    if not matches:
        return blank

    usage = _blank_usage()
    models: set[str] = set()
    for line in Path(matches[0]).read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        message = event.get("message") or {}
        raw = message.get("usage")
        if not raw:
            continue
        if interval is not None:
            stamp = _parse_ts(event.get("timestamp", ""))
            if stamp is None or not (interval[0] <= stamp <= interval[1]):
                continue
        for counter, field in USAGE_FIELDS["claude"].items():
            _add(usage, counter, raw.get(field))
        details = raw.get("output_tokens_details") or {}
        _add(usage, "reasoning", details.get("thinking_tokens"))
        if message.get("model"):
            models.add(message["model"])

    return {"state": "measured" if interval else "unscoped",
            "usage": usage, "models": sorted(models), "cost_usd": None}


def _figure(rows: list[dict], with_cost: bool) -> dict:
    usage = {}
    for counter in COUNTERS:
        values = [r["usage"].get(counter) for r in rows]
        measured = [v for v in values if v is not None]
        usage[counter] = {
            "value": sum(measured) if measured else None,
            "complete": len(measured) == len(values) and bool(values),
            "measured": len(measured),
            "total": len(values),
        }
    costs = [r["cost_usd"] for r in rows if r["backend"] == "claude"]
    known = [c for c in costs if c is not None]
    return {
        "usage": usage,
        "cost_usd": sum(known) if (with_cost and known) else None,
        "cost_complete": bool(costs) and len(known) == len(costs),
        # A run with no claude-backed job has nothing to read, which is not the
        # same fact as a reading that was attempted and failed.
        "cost_applicable": bool(costs),
        "jobs": len(rows),
    }


def _credit_figure(rows: list[dict]) -> dict:
    """The copilot meter, in the same column shape as _figure's counters.

    Each row already holds its own per-invocation reading, so these sum across
    a parent and its fix round without double-counting the session.
    """
    copilot_rows = [r for r in rows if r["backend"] == "copilot"]
    figure = {"jobs": len(copilot_rows)}
    for key in CREDITS:
        values = [r.get(key) for r in copilot_rows]
        measured = [v for v in values if v is not None]
        figure[key] = {
            "value": sum(measured) if measured else None,
            "complete": len(measured) == len(values) and bool(values),
            "measured": len(measured),
            "total": len(values),
        }
    return figure


def summarize(rows: list[dict]) -> dict:
    """Token figures whose populations overlap by design: codex, cursor, and
    antigravity jobs are each in their own figure and again in the
    outside-driver one. They are never added together, and none is a saving.
    The copilot credit meter is a different kind of reading, in none of them.
    Cursor and Antigravity report no cost."""
    codex_rows = [r for r in rows if r["backend"] == "codex"]
    cursor_rows = [r for r in rows if r["backend"] == "cursor"]
    antigravity_rows = [r for r in rows if r["backend"] == "antigravity"]
    denials = [r["denials"] for r in rows if r["denials"] is not None]
    return {
        "codex_subscription": _figure(codex_rows, with_cost=False),
        "outside_driver": _figure(rows, with_cost=True),
        "copilot_credits": _credit_figure(rows),
        "cursor_meter": _figure(cursor_rows, with_cost=False),
        "antigravity_meter": _figure(antigravity_rows, with_cost=False),
        "denials": sum(denials) if denials else None,
    }


COUNTER_LABELS = {"input": "Input", "cache_read": "Cache read",
                  "cache_write": "Cache write", "output": "Output",
                  "reasoning": "Reasoning"}

DRIVER_NOTE = {
    "measured": "scoped to this run's interval",
    "unscoped": "unscoped: whole-session total, may include work outside this run",
    "unavailable": "transcript not found",
}


def md_cell(value) -> str:
    """Table cell text. None is an absent measurement, never a zero."""
    if value is None:
        return "unknown"
    if isinstance(value, int):
        return f"{value:,}"
    text = str(value).replace("|", "\\|").replace("\n", " ")
    return text or "-"


def _figure_cell(column: dict) -> str:
    if column["value"] is None:
        return "unknown"
    body = f"{column['value']:,}"
    if column["complete"]:
        return body
    return f"≥ {body} ({column['measured']} of {column['total']} jobs measured)"


def _figure_table(figure: dict) -> list[str]:
    return ["| " + " | ".join(COUNTER_LABELS[c] for c in COUNTERS) + " |",
            "|" + "---|" * len(COUNTERS),
            "| " + " | ".join(_figure_cell(figure["usage"][c]) for c in COUNTERS) + " |"]


def _job_count(count: int) -> str:
    return f"{count} job" if count == 1 else f"{count} jobs"


def _cost_sentence(figure: dict) -> str:
    """`unknown` claims a reading was attempted and failed. A run with no
    claude-backed job had nothing to read, and says so instead."""
    if not figure["cost_applicable"]:
        return ("There were no claude-backed jobs in this run, so there is no "
                "CLI-reported cost.")
    if figure["cost_usd"] is None:
        return "CLI-reported cost of the claude-backed jobs: unknown."
    partial = "" if figure["cost_complete"] else " (partial)"
    return (f"CLI-reported cost of the claude-backed jobs: "
            f"{repr(figure['cost_usd'])}{partial}.")


def _credit_sentence(figure: dict) -> str:
    """Premium requests and nano-AIU are AI credits. They are not a currency
    figure, and turning them into one would be a fabrication."""
    if not figure["jobs"]:
        return ("No job ran on the Copilot AI-credit meter, so no premium "
                "requests or nano-AIU were metered.")
    return (f"**Ran on the Copilot AI-credit meter** ({_job_count(figure['jobs'])}). "
            f"Premium requests: {_figure_cell(figure['premium_requests'])}; "
            f"nano-AIU: {_figure_cell(figure['nano_aiu'])}. These are AI credits, "
            "not a currency figure.")


def _relative_source(source: str, repo: Path | None) -> str:
    """Both outputs are committed artifacts, so no absolute path may reach them:
    a home directory in the Method list would outlive the run in the repository."""
    path = Path(source)
    if repo is not None:
        for base in (Path(repo), Path(repo).resolve()):
            for candidate in (path, path.resolve()):
                try:
                    return str(candidate.relative_to(base))
                except ValueError:
                    continue
    return path.name


def build_payload(receipt: dict, rows: list[dict], driver: dict,
                  interval, sources: list[str], repo: Path | None = None) -> dict:
    fields = receipt["fields"]
    driver_id = receipt_session(fields)
    return {
        "claude_session": fields.get("claude_session", "none"),
        "codex_session": fields.get("codex_session") or None,
        "duration": fields.get("duration", "unknown"),
        "interval": ([interval[0].isoformat(), interval[1].isoformat()]
                     if interval else None),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        # Enumerated export: no denial command strings, no prompt text.
        "jobs": [{"job_id": r["job_id"], "label": r["label"], "role": r["role"],
                  "backend": r["backend"], "model": r["model"], "state": r["state"],
                  "usage": r["usage"], "cost_usd": r["cost_usd"],
                  "denials": r["denials"], "repeated": r["repeated"],
                  "premium_requests": r["premium_requests"],
                  "nano_aiu": r["nano_aiu"]}
                 for r in rows],
        # The state word alone does not say what unscoped means; the note the
        # markdown prints travels with the payload so both outputs say it once.
        # A row may carry its own note, which replaces the state's text.
        "driver": {**driver, "agent": DRIVER_AGENTS[driver_id[0]],
                   "note": driver.get("note") or DRIVER_NOTE[driver["state"]]},
        "summary": summarize(rows),
        "sources": [_relative_source(source, repo) for source in sources],
        "counters": list(COUNTERS),
    }


def render_markdown(payload: dict) -> str:
    summary = payload["summary"]
    out = ["# Handoff Cost Receipt", ""]
    # The id that is set: a Codex receipt carries `claude_session: none`.
    out.append(f"- Session: `{payload.get('codex_session') or payload['claude_session']}`")
    out.append(f"- Run duration: {payload['duration']}")
    out.append("- Interval: " + (
        f"{payload['interval'][0]} to {payload['interval'][1]}"
        if payload["interval"] else "not derivable from this input"))
    out.append(f"- Generated: {payload['generated_at']}")
    out += ["", "## Summary", ""]

    codex, outside = summary["codex_subscription"], summary["outside_driver"]
    cursor = summary["cursor_meter"]
    antigravity = summary["antigravity_meter"]
    out += [f"**Ran on a Codex subscription** ({_job_count(codex['jobs'])}). "
            "No cost figure: the Codex CLI emits none.",
            "", *_figure_table(codex), ""]
    out += [_credit_sentence(summary["copilot_credits"]), ""]
    if cursor["jobs"]:
        out += [f"**Ran on the Cursor meter** ({_job_count(cursor['jobs'])}). "
                "Cursor reports tokens but no cost figure, so none is shown.",
                "", *_figure_table(cursor), ""]
    if antigravity["jobs"]:
        out += [f"**Ran on the Antigravity meter** ({_job_count(antigravity['jobs'])}). "
                "Antigravity reports tokens but no cost figure, so none is shown.",
                "", *_figure_table(antigravity), ""]
    # The outside figure comes last because it holds the codex, cursor, and
    # antigravity jobs again; the caveat right below it says so.
    out += [f"**Ran outside the driver session** ({_job_count(outside['jobs'])}). "
            f"{_cost_sentence(outside)}",
            "", *_figure_table(outside), "",
            "Codex, Cursor, and Antigravity jobs are counted in their own figure and again in the "
            "outside-driver figure. The figures are **not addends**, and no "
            "difference between them is a saving.",
            ""]
    if summary["denials"] is not None:
        out += ["Permission denials across claude-backed, copilot-backed, cursor-backed, "
                "and antigravity-backed jobs: "
                f"**{summary['denials']}**. "
                "A denied tool call does not move a job's exit code.", ""]

    out += ["## Delegated jobs", "",
            "| Job | Role | Backend | Model | State | "
            + " | ".join(COUNTER_LABELS[c] for c in COUNTERS)
            + " | Premium requests | Nano-AIU | CLI-reported cost |",
            "|---|---|---|---|---|" + "---|" * (len(COUNTERS) + 3)]
    for job in payload["jobs"]:
        counters = " | ".join(md_cell(job["usage"][c]) for c in COUNTERS)
        # Codex, Copilot, Cursor, and Antigravity report no currency figure, so
        # their cells are not unknown readings: there is nothing there to read.
        cost_cell = {"codex": "n/a - subscription",
                     "copilot": "n/a - AI credits",
                     "cursor": "n/a - no cost figure",
                     "antigravity": "n/a - no cost figure"}.get(job["backend"]) or (
            repr(job["cost_usd"]) if job["cost_usd"] is not None else "unknown")
        credits = " | ".join(
            "n/a" if job["backend"] != "copilot" else md_cell(job[key])
            for key in CREDITS)
        out.append(f"| `{md_cell(job['job_id'])}` | {md_cell(job['role'])} | "
                   f"{job['backend']} | {md_cell(job['model'])} | "
                   f"{job['state'].lower()} | {counters} | {credits} | {cost_cell} |")

    driver = payload["driver"]
    out += ["", "## Driver session", "",
            f"Driver: {driver.get('agent', 'not recorded')}.",
            f"State: {driver['state']} - {driver['note']}.",
            f"Models: {', '.join(driver['models']) or 'unknown'}. "
            "CLI-reported cost: unknown, the driver transcript carries no cost field.",
            "",
            "| " + " | ".join(COUNTER_LABELS[c] for c in COUNTERS) + " |",
            "|" + "---|" * len(COUNTERS),
            "| " + " | ".join(md_cell(driver["usage"][c]) for c in COUNTERS) + " |",
            "", "## Method", "",
            "Every number above was read from these files. Nothing is estimated, "
            "and no price table is applied.", ""]
    out += [f"- `{source}`" for source in payload["sources"]]
    return "\n".join(out) + "\n"


def resolve_receipt(repo: Path, selector: str | None) -> Path:
    # Both branches return a resolved path. The session page resolves its input
    # before naming anything, so a symlink `notes.md` pointing at
    # `receipt-<stamp>.md` has to give this command the stamp too, or the two
    # entry points would write different file names for one receipt.
    if selector and selector != "last":
        path = Path(selector)
        if not path.is_file():
            raise ReceiptError(f"no such receipt file: {selector}")
        return path.resolve()
    # Ordered by stamp, not mtime: the stamp is the receipt's own generation
    # time and survives a copy. Across session folders the same stamp can occur
    # twice, so ties go to the greater session id (owner_key).
    saved = saved_receipts(repo)
    if not saved:
        message = ("no saved receipt found under .handoff/sessions/. "
                   "Wrap up a run, or generate one with `make-receipt.py`.")
        note = legacy_layout_note(repo)
        raise ReceiptError(f"{message} {note}" if note else message)
    return saved[-1][1].resolve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("receipt", nargs="?", default=None,
                        help="Path to a receipt file, or 'last' (default).")
    parser.add_argument("--repo", type=Path, default=Path.cwd(),
                        help="Repository root (default: current directory).")
    parser.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE)
    parser.add_argument("--no-open", action="store_true",
                        help="Write the pages and print their paths instead of opening.")
    args = parser.parse_args(argv)

    try:
        receipt_path = resolve_receipt(args.repo, args.receipt)
        receipt = load_receipt(receipt_path.read_text(encoding="utf-8"), args.repo)
    except (ReceiptError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2

    # load_receipt() has already refused a receipt naming two sessions, so this
    # pair is one session or none. The folder it names is checked here, where the
    # output paths are built and before anything is read for the page or written.
    # An unsafe id or a symlink exits 2 with nothing written.
    session_driver, session = receipt_session(receipt["fields"])
    stem = run_stamp(receipt_path)
    # The receipt's own date names a folder only when its session has none yet;
    # an existing folder is found by session id, so this never opens a second one.
    date = run_date(receipt_path)
    try:
        md_path = session_path(args.repo, session, f"cost-receipt-{stem}.md", date=date)
        html_path = session_path(args.repo, session, f"cost-receipt-{stem}.html", date=date)
    except EvidencePathError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2

    rows = [job_row(args.repo, job) for job in receipt["jobs"]]
    interval = run_interval(receipt_path, receipt["fields"].get("duration", "0min 00sec"))
    if session_driver == "codex":
        driver = codex_driver_row(session, interval)
    elif session_driver == "claude":
        driver = driver_row(session, interval)
    else:
        driver = {"state": "unavailable", "usage": _blank_usage(),
                  "models": [], "cost_usd": None}

    sources = [str(receipt_path)] + [
        str(args.repo / ".handoff" / "jobs" / r["job_id"] / "log.jsonl") for r in rows]
    payload = build_payload(receipt, rows, driver, interval, sources, args.repo)

    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(render_markdown(payload), encoding="utf-8")
    html_path.write_text(
        inject(args.template.read_text(encoding="utf-8"), payload), encoding="utf-8")

    print(md_path)
    print(html_path)
    if not args.no_open:
        webbrowser.open(html_path.resolve().as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
