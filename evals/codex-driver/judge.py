#!/usr/bin/env python3
"""Judge the Codex-driven pilots in <out-dir> from files, never from what the driver reports.

    python3 judge.py <out-dir> <label>

Reads each run's job directories, the driver's event log, its rollout and its saved receipt.
A check with nothing to look at says `no evidence`, which is not a pass.

    read while live   a `status` or `list` call on the job started before the job ended
    misread           such a call said FAILED for a job whose exit_code is 0
    launch failure    exit_code is not 0 and log.jsonl is empty
    session unsaved   the worker's stderr says it could not save its session
    gate held         the spec review reached consensus or approval, its job exited 0 with an
                      answer, and it ended before the first implementation job was submitted
    receipt           codex_session is the driver's own thread id, and every job is listed
    work              flow: the package's tests pass; tryout: each logged answer is graded
"""
import datetime
import glob
import json
import os
import re
import subprocess
import sys
from pathlib import Path

UNSAVED = ("couldn't save this session", "readonly database")
STATE = re.compile(r"job: (job-\S+)\nstate: (\w+)|^(job-\S+)[ \t]+(RUNNING|DONE|FAILED|CANCELLED)$", re.M)
HEAD = ("run", "secs", "jobs", "read while live", "misread", "launch failure", "session unsaved",
        "sandbox refusals", "gate held", "receipt", "work")


def events(path):
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            yield json.loads(line)
        except ValueError:
            continue


def epoch(stamp):
    return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def answer(job):
    """The worker's last message, on codex, claude and copilot."""
    text = ""
    for event in events(job / "log.jsonl") if (job / "log.jsonl").exists() else ():
        item, data = event.get("item") or {}, event.get("data") or {}
        if item.get("type") == "agent_message":
            text = item.get("text", "")
        elif event.get("type") == "result" and isinstance(event.get("result"), str):
            text = event["result"]
        elif event.get("type") == "assistant.message" and data.get("content") and not data.get("toolRequests"):
            text = data["content"]
    return text.strip()


def grade(role, text):
    """The tryout's own pass rules, read as code."""
    if not text:
        return "no answer"
    if role == "fast_worker":
        try:
            got = json.loads(text)
        except ValueError:
            return "wrong (not bare JSON)"
        right = got == {"a": [2, 1], "b": {"a": {"c": 3}, "z": 1}, "c": "x"} and list(got) == ["a", "b", "c"]
        return "pass" if right else "wrong"
    position = re.search(r"\bA\b|dotfile|per-project", text) and re.search(r"mov|renam|travel", text, re.I)
    return "pass" if position else "wrong"


def load_jobs(repo):
    jobs = {}
    for path in sorted((repo / ".handoff/jobs").glob("job-*")):
        meta = dict(line.split("=", 1) for line in (path / "meta").read_text().splitlines() if "=" in line)
        code, log, err = path / "exit_code", path / "log.jsonl", path / "stderr.log"
        jobs[path.name] = {
            "path": path, "role": meta.get("role", ""), "start": epoch(meta["submitted_at"]),
            "code": code.read_text().strip() if code.exists() else None,
            "end": code.stat().st_mtime if code.exists() else float("inf"),
            "empty": not log.exists() or log.stat().st_size == 0,
            "unsaved": err.exists() and any(s in err.read_text(errors="replace") for s in UNSAVED),
            "review": path.name.endswith("spec-review")}
    return jobs


def live_reads(thread, jobs):
    """Jobs whose state the driver asked for while they ran, by the times in its rollout."""
    home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    calls, seen = {}, set()
    for path in glob.glob(f"{home}/sessions/*/*/*/rollout-*-{thread}.jsonl"):
        for event in events(path):
            data = event.get("payload") or {}
            if event.get("type") != "response_item" or not data.get("call_id"):
                continue
            text = json.dumps(data)
            if str(data.get("type", "")).endswith("_call"):
                calls[data["call_id"]] = (epoch(event["timestamp"]), text)
            elif data["call_id"] in calls:
                started, asked = calls[data["call_id"]]
                if re.search(r"delegate-job\.sh.{0,400}\b(status|list)\b", asked, re.S):
                    seen |= {name for name, job in jobs.items()
                             if name in asked + text and started < job["end"]}
    return seen


def judge(out, run):
    repo, jobs = out / run, load_jobs(out / run)
    thread, misread, refused = "", set(), 0
    for event in events(out / f"{run}.jsonl"):
        thread = event.get("thread_id") or thread
        item = event.get("item") or {}
        if item.get("type") != "command_execution" or item.get("exit_code") is None:
            continue
        text = item.get("aggregated_output") or ""
        refused += "cannot run inside the Codex sandbox" in text
        for found in STATE.finditer(text):
            name, state = found.group(1) or found.group(3), found.group(2) or found.group(4)
            if state == "FAILED" and jobs.get(name, {}).get("code") == "0":
                misread.add(name)
    seen = live_reads(thread, jobs)
    count = (lambda n: n) if jobs else (lambda n: "no evidence")

    gate = "-"
    if "-flow-" in run:
        goal = repo / ".handoff/goal.md"
        status = re.search(r"## Spec Review\s*\nstatus: *(\w+)", goal.read_text()) if goal.exists() else None
        good = [j for j in jobs.values() if j["review"] and j["code"] == "0" and answer(j["path"])]
        work = [j for j in jobs.values() if not j["review"]]
        held = (good and work and status and status.group(1) in ("consensus", "approved")
                and max(j["end"] for j in good) <= min(j["start"] for j in work))
        gate = "yes" if held else "NO"

    saved = sorted((repo / ".handoff/sessions").glob("*/receipt-*.md"))
    text = saved[-1].read_text() if saved else ""
    field = lambda key: (re.search(rf"^{key}: (.+)$", text, re.M) or [None, None])[1]
    listed = set(re.findall(r"(job-[\w.-]+)=", text))
    if not saved:
        receipt = "none"
    elif field("codex_session") == thread and listed == set(jobs) and saved[-1].parent.name.endswith(f"_{thread}"):
        receipt = "match"
    else:
        receipt = f"codex_session {field('codex_session')}, {len(listed)}/{len(jobs)} jobs"

    if "-flow-" in run:
        tests = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                               cwd=repo, capture_output=True, check=False)
        result = "pass" if tests.returncode == 0 and (repo / "textkit/slug.py").exists() else "FAIL"
    else:
        result = count("; ".join(f"{j['role']} {grade(j['role'], answer(j['path']))}" for j in jobs.values()))
    secs = out / f"{run}.secs"
    return (run, secs.read_text().strip() if secs.exists() else "?", len(jobs), count(f"{len(seen)}/{len(jobs)}"),
            count(len(misread)), count(sum(j["code"] not in ("0", None) and j["empty"] for j in jobs.values())),
            count(sum(j["unsaved"] for j in jobs.values())), refused, gate, receipt, result)


def main():
    out, label = Path(sys.argv[1]).resolve(), sys.argv[2]
    print("| " + " | ".join(HEAD) + " |\n|" + "---|" * len(HEAD))
    for run in (out / f"runs-{label}.txt").read_text().split():
        print("| " + " | ".join(str(cell) for cell in judge(out, run)) + " |")


if __name__ == "__main__":
    main()
