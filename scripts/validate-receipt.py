#!/usr/bin/env python3
"""Validate a Handoff Session Receipt.

Accepts either the text block format emitted at the end of a Handoff run:

    [Handoff session receipt]
    phase: final fix
    claude_session: <id or none>
    ...

The field semantics are documented in assets/receipt-schema.json.

A Codex-driven run writes `claude_session: none` and `codex_session: <thread id>`
on the next line. `codex_session` is optional, must match the session grammar
and must not be `none`, and requires `claude_session: none`; a receipt names at
most one session.

Usage:
    python3 scripts/validate-receipt.py <file-with-receipt-block>
    ... | python3 scripts/validate-receipt.py -

The file may be a markdown document; the first [Handoff session receipt]
block is extracted. Exit 0 when valid, 1 with FAIL lines otherwise.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from handoff_runtime import SESSION_ID  # noqa: E402

RECEIPT_HEADER = "[Handoff session receipt]"

PHASES = {"planning", "codex implementation", "delegated implementation", "review", "final fix"}
SCOPES = {"project", "global", "n/a"}
CONFIG_SOURCES = {"session", "project", "global", "default", "n/a"}
# The CLI that executed a role, not the runtime that loaded SKILL.md.
ROLE_HOSTS = {"claude_code", "codex", "copilot", "cursor", "antigravity"}
# e2e_specifier and e2e_verifier were retired in 4.0.0 and stay valid here, so a
# receipt written before then still validates.
ROLES = {
    "deep_reasoner", "fast_worker", "arbiter", "e2e_tester", "operator",
    "e2e_specifier", "e2e_verifier",
}
# Only make-receipt.py writes these, so the shape is exact: "74min 05sec".
_DURATION = r"\d+min [0-5]\dsec"
_JOB_ENTRY = rf"[^=;]+=(?:{_DURATION}|running|failed|cancelled)"
DURATION = re.compile(_DURATION)
JOB_DURATIONS = re.compile(rf"none|{_JOB_ENTRY}(?:; {_JOB_ENTRY})*")

REQUIRED_FIELDS = [
    "phase",
    "claude_session",
    "duration",
    "checks",
    "anomalies",
    "codex_jobs",
    "codex_job_durations",
    "cc_jobs",
    "cc_job_durations",
    "copilot_jobs",
    "copilot_job_durations",
    "cursor_jobs",
    "cursor_job_durations",
    "antigravity_jobs",
    "antigravity_job_durations",
    "scope",
    "config_source",
    "roles_used",
    "receipt_schema_version",
]

# Optional: written only by a Codex-driven run, which then carries
# `claude_session: none`. Its own grammar, without the literal `none`: a
# receipt either names a Codex thread or has no codex_session line at all.
OPTIONAL_FIELDS = ("codex_session",)


def extract_block(text: str) -> dict[str, str] | None:
    start = text.find(RECEIPT_HEADER)
    if start < 0:
        return None
    fields: dict[str, str] = {}
    for line in text[start + len(RECEIPT_HEADER):].splitlines():
        line = line.strip()
        if not line:
            if fields:
                break
            continue
        match = re.match(r"^([a-z_]+):\s*(.+)$", line)
        if not match:
            break
        fields[match.group(1)] = match.group(2).strip()
    return fields


def parse_roles_used(value: object) -> list[dict]:
    if value == "none":
        return []
    parsed = value
    if isinstance(value, str):
        parsed = json.loads(value)  # may raise json.JSONDecodeError
    if not isinstance(parsed, list):
        raise ValueError("roles_used must be 'none' or a JSON array")
    for entry in parsed:
        if not isinstance(entry, dict):
            raise ValueError("roles_used entries must be objects")
        missing = {"role", "host", "model", "effort", "verified"} - set(entry)
        if missing:
            raise ValueError(f"roles_used entry missing fields: {sorted(missing)}")
        if entry["role"] not in ROLES:
            raise ValueError(f"roles_used entry has unknown role: {entry['role']!r}")
        if entry["host"] not in ROLE_HOSTS:
            raise ValueError(f"roles_used entry has unknown host: {entry['host']!r}")
        if not isinstance(entry["model"], str) or not entry["model"].strip():
            raise ValueError("roles_used entry model must be a non-empty string")
        if not isinstance(entry["effort"], str) or not entry["effort"].strip():
            raise ValueError("roles_used entry effort must be a non-empty string")
        if not isinstance(entry["verified"], bool):
            raise ValueError("roles_used entry verified must be a boolean")
    return parsed


def validate(fields: dict[str, object]) -> list[str]:
    failures: list[str] = []

    for field in REQUIRED_FIELDS:
        if field not in fields or fields[field] in ("", None):
            failures.append(f"missing field: {field}")
    unknown = set(fields) - set(REQUIRED_FIELDS) - set(OPTIONAL_FIELDS)
    if unknown:
        failures.append(f"unknown fields: {', '.join(sorted(str(f) for f in unknown))}")
    if failures:
        return failures

    def as_text(field: str) -> str:
        return str(fields[field]).strip()

    if as_text("phase") not in PHASES:
        failures.append(f"phase must be one of {sorted(PHASES)}, got {as_text('phase')!r}")

    if not DURATION.fullmatch(as_text("duration")):
        failures.append(f"duration must look like '74min 05sec', got {as_text('duration')!r}")

    for count_field in ("codex_jobs", "cc_jobs", "copilot_jobs", "cursor_jobs", "antigravity_jobs"):
        if not re.fullmatch(r"\d+", as_text(count_field)):
            failures.append(f"{count_field} must be an integer, got {as_text(count_field)!r}")

    for durations_field in ("codex_job_durations", "cc_job_durations",
                            "copilot_job_durations", "cursor_job_durations",
                            "antigravity_job_durations"):
        if not JOB_DURATIONS.fullmatch(as_text(durations_field)):
            failures.append(
                f"{durations_field} must be 'none' or 'jobId=74min 05sec' entries joined by '; ', "
                f"got {as_text(durations_field)!r}"
            )

    if as_text("scope") not in SCOPES:
        failures.append(f"scope must be one of {sorted(SCOPES)}, got {as_text('scope')!r}")
    if as_text("config_source") not in CONFIG_SOURCES:
        failures.append(
            f"config_source must be one of {sorted(CONFIG_SOURCES)}, got {as_text('config_source')!r}"
        )
    try:
        parse_roles_used(fields["roles_used"])
    except (ValueError, json.JSONDecodeError) as error:
        failures.append(f"roles_used is invalid: {error}")

    version_text = as_text("receipt_schema_version")
    if version_text != "8":
        failures.append(f"receipt_schema_version must be 8, got {version_text!r}")

    placeholders = set()
    for placeholder_field in ("phase", "claude_session", "checks", "anomalies"):
        value = as_text(placeholder_field)
        if value.startswith("<") and value.endswith(">"):
            placeholders.add(placeholder_field)
            failures.append(f"{placeholder_field} still contains a template placeholder: {value}")

    # The session id is part of the receipt's session folder name, so it has to
    # be one ordinary path segment. A placeholder is already reported above.
    session = as_text("claude_session")
    if "claude_session" not in placeholders and session != "none" and not SESSION_ID.fullmatch(session):
        failures.append(
            f"claude_session must be 'none' or an id matching {SESSION_ID.pattern}, got {session!r}"
        )

    # At most one session field holds an id, and the Codex one requires
    # `claude_session: none` beside it: every reader follows whichever it names.
    if "codex_session" in fields:
        codex = as_text("codex_session")
        # `none` is not an id here: a receipt with no Codex session omits the line.
        if codex == "none" or not SESSION_ID.fullmatch(codex):
            failures.append(
                f"codex_session must be an id matching {SESSION_ID.pattern} and not 'none', "
                f"got {codex!r}"
            )
        if session != "none":
            failures.append(
                f"codex_session requires 'claude_session: none', got claude_session {session!r}; "
                "a receipt names at most one session"
            )

    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a Handoff Session Receipt.")
    parser.add_argument("path", help="File containing a receipt block, or - for stdin.")
    args = parser.parse_args()

    text = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8")
    extracted = extract_block(text)
    if extracted is None:
        print(f"FAIL no '{RECEIPT_HEADER}' block found in input")
        return 1

    failures = validate(dict(extracted))
    if failures:
        for failure in failures:
            print(f"FAIL {failure}")
        return 1

    print("PASS Handoff session receipt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
