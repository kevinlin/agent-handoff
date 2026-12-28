#!/usr/bin/env bash
set -euo pipefail

# delegate-job.sh — Claude-driven Handoff delegation primitive for every backend.
#
# It wraps `codex exec --json`, `claude --print --output-format stream-json`,
# `copilot -p --output-format json`, `cursor-agent -p --output-format stream-json`,
# and `agy -p --output-format stream-json`
# as background jobs with durable state under <repo>/.handoff/jobs/<jobId>/ so
# a Claude Code session (or a /loop tick) can submit work to a worker CLI, poll
# it, collect the result, and send follow-up fix rounds against the same worker
# session. The identity's configured backend decides which CLI runs the job.
# Cursor passes a checked model slug on submit and resume. Status and text
# result warn about a context in millions, and JSON result reports the size
# from init.model as context_window (null when unavailable or on other backends).
# A job that ran at a size in millions holds its slug in this repo for that build.
#
# Job directory layout:
#   prompt.md    the exact prompt sent to the worker CLI
#   run.sh       the command actually executed (audit trail)
#   log.jsonl    the worker's JSON event stream
#   stderr.log   worker stderr (tokens, warnings, auth errors)
#   pid          background worker pid
#   exit_code    written when the worker finishes
#   session_id   worker thread/session id, extracted from log.jsonl — or written
#                before launch: on copilot, assigned at submit; on a resume of any
#                backend but antigravity, copied from the parent job
#   meta         label, backend, model, effort, mode, permission mode, parent job,
#                timestamps; permission_posture is requested, permission_mode is
#                the effective backend mode, permission_posture_source records origin;
#                codex_version records the worker build on every backend;
#                on an antigravity resume, resumed_session is the conversation id it
#                asked for, which its own init id is compared with
#   usage.json   copilot only: final usage counters (--usage-output-file)
#   copilot-logs copilot only: the CLI's own --log-dir output

usage() {
  cat <<'USAGE'
delegate-job.sh — background delegation jobs for the Handoff flow, on the
codex, claude, copilot, cursor, and antigravity backends

Usage:
  delegate-job.sh submit --repo <path> --prompt-file <file>
                    [--label <name>] [--effort <level>] [--model <model>]
                    [--backend codex|claude|copilot|cursor|antigravity]
                    [--role deep_reasoner|fast_worker|arbiter|e2e_tester|operator]
                    [--worktree <branch>] [--base <commit-ish>]
                    [--read-only] [--dry-run]
  delegate-job.sh status  <jobId> --repo <path> [--wait] [--timeout <seconds>]
  delegate-job.sh result  <jobId> --repo <path> [--json]
  delegate-job.sh resume  <jobId> --repo <path> --prompt-file <file> [--read-only]
  delegate-job.sh cancel  <jobId> --repo <path>
  delegate-job.sh cleanup <jobId> --repo <path>
  delegate-job.sh list    --repo <path>

Defaults: --backend codex, --effort high (Handoff default for delegated
work), permission_mode=default: codex inherits the user's config, claude uses
dontAsk with Read Glob Grep Edit Write Bash, copilot keeps --allow-all-tools. Use --read-only for review/adversarial
jobs that must not touch the repo; it maps to `-s read-only` on codex,
`--permission-mode plan` on claude, and `--mode plan` on copilot, cursor, and antigravity.

On copilot, `--mode plan` and `--allow-all-tools` are never generated together.
Passing both was probed: plan mode still won on disk, but the worker emitted no
denial events, exited 0, and reported writes that had not happened. A read-only
copilot job therefore drops `--allow-all-tools` entirely.

A copilot job never carries `--share`, `--share-gist`,
`--worktree`, or `--enable-memory`, and always turns session sync off: 1.0.83's
help described session export to GitHub web and mobile as on by default, and a
delegated job's prompt and repository contents are not exportable material. The
flag is the one the installed CLI's own --help lists, read at submit and again
on every fix round:
`--sync-session=off`, or `--no-remote --no-remote-export` on a CLI older than
1.0.103, which retired `--no-remote`. A retired flag is a hard error before any
session, so a CLI whose help lists neither is refused, naming its version.
`--no-remote-export` and `--effort` still parse on 1.0.109 but are unlisted, so
they are not relied on; the effort flag is `--reasoning-effort`.

--role resolves backend, model, effort, and permission_mode from Handoff config, and the
identity's backend decides which CLI executes the job — always. --backend is
for role-less ad-hoc jobs only: passing one that contradicts a named role is
refused rather than silently overriding the config.

resume refuses a round past the review cap in Handoff config: [review]
spec_max_rounds for a chain whose first job is labelled spec-review,
implementation_max_rounds for any other. A round is a review pass; the first
job is round 1. Escalate to the arbiter instead.

Efforts are per CLI, never one shared enum: codex takes
minimal|low|medium|high|xhigh|max|ultra, claude takes low|medium|high|xhigh|max,
copilot takes none|minimal|low|medium|high|xhigh|max. Copilot's enum is the
CLI's superset — which efforts a given copilot model accepts is decided per
model by the API, and a rejected pair surfaces as Copilot's own error rather
than being silently downgraded.

`--model auto` is refused on a copilot, cursor, or antigravity job. An identity is a
deliberate backend + model + effort choice; `auto` hands the model choice back to the
vendor per request, so the job's record would name what the vendor picked rather
than what the repo configured.

Cursor takes one effort, `model`: Cursor carries effort inside the model slug
(claude-opus-5-5-high), so the slug is the whole choice. A role-less cursor job
that names no --effort gets `model`.

Every cursor job needs a plain slug from `cursor-agent models`. The bracket
form can select the 1M context (Max Mode). A fix round passes the parent's
recorded slug again because a resume without --model uses the CLI's saved
selection, which can also use 1M. If the parent lacks a usable slug, resubmit
with the full packet.

`result --json` includes context_window on every backend. It is the first
size token in Cursor's init model display name (such as 300K or 1M), or null
if absent or on another backend. Status and text result warn about sizes in
millions, even while the job is running. Submit (including --dry-run) and
resume then hold that slug in this repo until the identity names another slug
or the cursor build changes.

On cursor the permission posture changes nothing: default and allow-all both
run in Cursor's force mode (-f), because no narrower Cursor mode let a probed
worker run its own checks. Deny rules (global ones in ~/.cursor/cli-config.json,
project ones in .cursor/cli.json) are the only narrowing, and every writing
cursor job prints the bypass warning. A cursor job
never carries --worktree, --sandbox, --approve-mcps, --api-key,
--stream-partial-output, or --yolo.

The cursor backend's binary is `cursor-agent`, set with HANDOFF_CURSOR_BIN.
`cursor` on PATH is the Cursor IDE launcher and `agent` is too generic a name,
so neither is ever resolved.

Before a cursor submit or resume, `scripts/cursor-max-mode.py off` sets a saved
`maxMode: true` in Cursor's cli-config.json to false (and `maxModeAutoEnabled`
too when true), because a saved flag makes every headless run request Max Mode.
A reset prints one stderr line and records `cursor_max_mode_reset=<path>` in
meta. An unreadable or invalid file, or a relative CURSOR_CONFIG_DIR or
XDG_CONFIG_HOME, refuses the job. --dry-run prints `cursor_max_mode=on <path>`
or `off <path>` and writes nothing.

Antigravity takes one effort, `model`: an Antigravity model id carries its effort
(gemini-3.8-flash-low), so the id is the whole choice. A role-less antigravity job
that names no --effort gets `model`. It must name a --model: an empty
model and `auto` are refused, because a resume passes the model again and an
unpinned run would use whatever model the CLI has selected at that moment.

On antigravity the permission posture changes nothing: default and allow-all both
pass --dangerously-skip-permissions, because no narrower mode let a probed worker
run its own checks, and every writing antigravity job prints the bypass warning.
--read-only passes --mode plan and never the skip flag, since the two together
wrote files. Every antigravity job carries --print-timeout 0s, so a long job is
not cut short by a print timeout, and never carries --effort, --sandbox,
--mode auto, or --mode accept-edits.

The antigravity backend's binary is `agy`, set with HANDOFF_ANTIGRAVITY_BIN.
`antigravity` on PATH is the IDE launcher, so it is never resolved, and an IDE
launcher has been linked as `agy` before. Every way of resolving an agy binary
therefore applies the same identity check: its --help output, stdout and stderr
together, must list both --conversation and --dangerously-skip-permissions.
PATH discovery walks every match and takes the first that passes; HANDOFF_ANTIGRAVITY_BIN
is checked too; and a fix round re-checks the parent job's recorded binary.

An antigravity resume records the model it passed, never `inherit`, and the id it
asked for as resumed_session. Its session id is its own log's init id, so a resume
that agy could not find a conversation for is reported as context_lost rather than
continued on a conversation that no longer exists.

A copilot job's session id is assigned at submit rather than extracted at the
end: Copilot emits `sessionId` only in its terminal event, so a job that dies
mid-run would have no id to resume. `meta` records
`session_id_source=assigned`. An assigned id is a claim on a session, not proof
one exists — a job that failed before Copilot created a session cannot be
resumed, and `copilot --resume` says so on stderr.

--worktree runs the job in a dedicated Git worktree under
<repo>/.handoff/worktrees/<jobId>, cut from --base (default HEAD) resolved to
an immutable commit SHA. The worker commits on that branch; merging, pushing,
and removal stay with the driver. `cleanup <jobId>` removes the worktree and
refuses one holding uncommitted changes. --repo always names the main repo,
never a worktree.

Worker binary: set HANDOFF_CODEX_BIN, HANDOFF_CLAUDE_BIN, HANDOFF_COPILOT_BIN,
HANDOFF_CURSOR_BIN, or HANDOFF_ANTIGRAVITY_BIN to an executable path or
command name to override discovery. On macOS the ChatGPT/Codex app-bundled CLI is preferred when present
so app-only models use a compatible client; otherwise PATH is used.

`copilot` is also the binary name of AWS Copilot CLI, an unrelated ECS
deployment tool, so every way of resolving a copilot binary applies the same
`--version` identity check. PATH discovery walks every match and takes the first
reporting `GitHub Copilot CLI`; HANDOFF_COPILOT_BIN is checked too, since a
stale variable is the likeliest way to hold the wrong path; and a fix round
re-checks the parent job's recorded binary before reusing it. Discovery and the
variable fail closed naming what they found instead; a recorded path that no
longer identifies is dropped and discovery runs again.

permission_mode=allow-all selects the provider's native unrestricted mode:
claude bypassPermissions, codex --dangerously-bypass-approvals-and-sandbox,
copilot --allow-all-tools --allow-all-paths --allow-all-urls.
HANDOFF_CLAUDE_PERMISSION_MODE overrides claude's configured posture:
acceptEdits|auto|bypassPermissions|manual|dontAsk|plan. It is validated before
--read-only wins. Resume inherits posture and read_only; missing posture means
default. meta and --dry-run show permission_posture, permission_posture_source
(config:<layer>|env|read-only|parent|default), and effective permission_mode.

A background job never prompts: unapproved actions deny. Claude default changes
permission rules only, with no OS-level sandbox. Codex default inherits its
config without a sandbox flag. Copilot default retains path and URL checks.
permission_denied is advisory, not enforced; Codex denials are not counted.

Inside Codex's sandbox, submit, resume, cancel and cleanup refuse before reading
an argument, because a worker CLI started there inherits the sandbox and fails to
start or loses its session; rerun the same command with
sandbox_permissions=require_escalated. status, result and list keep working there,
and a signal the sandbox refuses still reads as alive, so a live job never shows
FAILED.

Exit codes: status prints RUNNING/DONE/FAILED/CANCELLED; `status --wait`
returns non-zero on timeout or failure so callers can branch on it.
USAGE
}

JOBS_SUBDIR=".handoff/jobs"
PERMISSION_MODE=""
PERMISSION_POSTURE="default"
PERMISSION_POSTURE_SOURCE="default"
COPILOT_EGRESS=""
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

die() {
  echo "ERROR: $*" >&2
  exit 1
}

require_repo() {
  [ -n "${REPO:-}" ] || die "--repo is required"
  [ -d "$REPO" ] || die "repo not found: $REPO"
  REPO="$(cd "$REPO" && pwd)"
}

job_dir() {
  echo "$REPO/$JOBS_SUBDIR/$1"
}

require_job() {
  JOB="$(job_dir "$1")"
  [ -d "$JOB" ] || die "job not found: $1 (looked in $REPO/$JOBS_SUBDIR)"
}

now_utc() {
  date -u +%Y-%m-%dT%H:%M:%SZ
}

is_git_repo() {
  # `codex exec` refuses to run outside a trusted (git) directory unless
  # --skip-git-repo-check is passed. Detect via rev-parse rather than a
  # bare `-d "$1/.git"` check so worktrees/submodules (where .git is a
  # file, not a directory) are still recognized as git repos.
  git -C "$1" rev-parse --git-dir >/dev/null 2>&1
}

resolve_worker_bin() {
  # Finds the CLI for one backend. CODEX_BIN, CODEX_BIN_SOURCE, and CODEX_VERSION
  # hold whichever backend's binary this finds; the names date from when codex
  # was the only backend. They are written to meta as codex_bin, codex_bin_source,
  # and codex_version. resume reads codex_bin from every parent job, old ones
  # included, so the names stay.
  local backend="$1" env_var configured candidate="" bin_name="$1"
  case "$backend" in
    claude) env_var="HANDOFF_CLAUDE_BIN" ;;
    copilot) env_var="HANDOFF_COPILOT_BIN" ;;
    cursor) env_var="HANDOFF_CURSOR_BIN" ;;
    # Never `antigravity`: that is the IDE launcher. The CLI is `agy`.
    antigravity) env_var="HANDOFF_ANTIGRAVITY_BIN"; bin_name="agy" ;;
    *) env_var="HANDOFF_CODEX_BIN" ;;
  esac
  configured="${!env_var:-}"

  CODEX_BIN_SOURCE="path"
  if [ -n "$configured" ]; then
    CODEX_BIN_SOURCE="env"
    if [[ "$configured" == */* ]]; then
      candidate="$configured"
    else
      candidate="$(command -v "$configured" 2>/dev/null || true)"
    fi
    [ -n "$candidate" ] && [ -x "$candidate" ] || die "$env_var is not executable: $configured"
    # The override runs through the same identity check as PATH discovery. It
    # is the likeliest way to hold a stale or mistyped path, and an unchecked
    # one launches AWS Copilot CLI with GitHub Copilot flags: the job dies with
    # a confusing error and a near-empty log instead of failing legibly here.
    # Only copilot and antigravity need this: codex, claude, and cursor have no
    # name collision (cursor resolves `cursor-agent`, never the `cursor` IDE).
    if [ "$backend" = "copilot" ] && ! is_github_copilot_bin "$candidate"; then
      die "$env_var does not point at GitHub Copilot CLI: $candidate reports '$("$candidate" --version 2>/dev/null | head -1 || true)' (AWS Copilot CLI shares the binary name); point $env_var at the GitHub Copilot CLI, or unset it to discover one on PATH"
    fi
    # agy collides too, though not by name alone: an IDE launcher has been linked
    # as agy, and --version prints a bare number (VERSION) that tells nothing.
    if [ "$backend" = "antigravity" ] && ! is_antigravity_bin "$candidate"; then
      die "$env_var does not point at Antigravity CLI: $candidate does not list both --conversation and --dangerously-skip-permissions in --help (an Antigravity IDE launcher can share the binary name); point $env_var at the agy CLI, or unset it to discover one on PATH"
    fi
  elif [ "$backend" = "codex" ] && [ "$(uname -s)" = "Darwin" ]; then
    # App-bundle probe is codex-only: app-only models need a compatible client.
    for candidate in "/Applications/ChatGPT.app/Contents/Resources/codex" "/Applications/Codex.app/Contents/Resources/codex"; do
      if [ -x "$candidate" ]; then
        CODEX_BIN_SOURCE="app"
        break
      fi
      candidate=""
    done
  fi

  if [ -z "$candidate" ] && [ "$backend" = "copilot" ]; then
    candidate="$(discover_copilot_bin)" || die "$candidate"
    CODEX_BIN_SOURCE="path"
  fi
  if [ -z "$candidate" ] && [ "$backend" = "antigravity" ]; then
    candidate="$(discover_antigravity_bin)" || die "$candidate"
    CODEX_BIN_SOURCE="path"
  fi

  # The cursor backend's agent is `cursor-agent`; `cursor` on PATH is the IDE.
  [ "$backend" = "cursor" ] && bin_name="cursor-agent"
  if [ -z "$candidate" ]; then
    candidate="$(command -v "$bin_name" 2>/dev/null || true)"
    CODEX_BIN_SOURCE="path"
  fi
  [ -n "$candidate" ] && [ -x "$candidate" ] || die "$bin_name CLI not found; install it or set $env_var"

  CODEX_BIN="$candidate"
  CODEX_VERSION="$("$CODEX_BIN" --version 2>/dev/null | head -1 || true)"
  CODEX_VERSION="${CODEX_VERSION:-unknown}"
}

is_github_copilot_bin() {
  # `copilot` is also the binary name of AWS Copilot CLI, an unrelated ECS
  # deployment tool, and PATH order decides which one wins. The two are
  # distinguishable only by --version output: "GitHub Copilot CLI 1.0.83."
  # against "copilot version: v1.34.1". Every place that resolves a copilot
  # binary — submit, resume, and anything reusing a recorded path — goes
  # through this one check, so they cannot disagree about which install is the
  # real one.
  case "$("$1" --version 2>/dev/null | head -1 || true)" in
    *"GitHub Copilot CLI"*) return 0 ;;
    *) return 1 ;;
  esac
}

discover_copilot_bin() {
  # Prints the first PATH match that identifies as GitHub Copilot CLI. On
  # failure prints an actionable message and returns 1, so the caller can die
  # with it.
  local match first="" first_version=""
  while IFS= read -r match; do
    [ -n "$match" ] && [ -x "$match" ] || continue
    if is_github_copilot_bin "$match"; then
      printf '%s\n' "$match"
      return 0
    fi
    if [ -z "$first" ]; then
      first="$match"
      first_version="$("$match" --version 2>/dev/null | head -1 || true)"
    fi
  done < <(type -a -p copilot 2>/dev/null || true)
  if [ -n "$first" ]; then
    printf '%s\n' "the 'copilot' on PATH is not GitHub Copilot CLI: $first reports '${first_version:-no --version output}' (AWS Copilot CLI shares the binary name); set HANDOFF_COPILOT_BIN to the GitHub Copilot CLI path"
  else
    printf '%s\n' "copilot CLI not found; install GitHub Copilot CLI or set HANDOFF_COPILOT_BIN"
  fi
  return 1
}

cli_help_text() {
  # Prints one CLI's `--help`, stdout and stderr together, and returns 1 when the
  # call fails or times out. Two identity checks read help (agy's, and copilot's
  # egress flag), and they must fail the same way. python3 holds the 10 second
  # limit because macOS ships no `timeout`; stdin is /dev/null; output goes to a
  # file, not a pipe, so a launcher that hangs and leaves children behind cannot
  # keep the call open after the kill. A non-zero exit counts as a failure.
  python3 - "$1" <<'PY_HELP'
import subprocess, sys, tempfile

with tempfile.TemporaryFile() as out:
    try:
        done = subprocess.run([sys.argv[1], "--help"], stdin=subprocess.DEVNULL,
                              stdout=out, stderr=subprocess.STDOUT, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        sys.exit(1)
    out.seek(0)
    text = out.read().decode("utf-8", "replace")
if done.returncode != 0:
    sys.exit(1)
sys.stdout.buffer.write(text.encode("utf-8"))
PY_HELP
}

is_antigravity_bin() {
  # An IDE launcher has been linked as `agy` before (Homebrew), and agy --version
  # prints only a bare number (VERSION), so neither name nor version identifies
  # the CLI. What identifies it is the protocol Handoff depends on: its --help
  # lists both --conversation and --dangerously-skip-permissions. The CLI prints
  # that help on stderr (HELP), which cli_help_text reads along with stdout. A
  # candidate whose help fails or times out is refused.
  local help
  help="$(cli_help_text "$1")" || return 1
  [[ "$help" == *"--conversation"* && "$help" == *"--dangerously-skip-permissions"* ]]
}

copilot_egress_flags() {
  # Prints the flags that turn Copilot's session sync off, as the binary's own
  # --help lists them; returns 1 when help lists neither spelling or cannot be
  # read. 1.0.103 retired --no-remote, and a retired flag is a hard error before
  # any session, so the spelling cannot be fixed in advance. --sync-session is
  # checked first: 1.0.109 lists it and none of the old four. 1.0.98 and 1.0.83
  # list --no-remote-export. --no-remote-export still parses on 1.0.109 but is
  # unlisted, so it is not relied on there.
  local help
  help="$(cli_help_text "$1")" || return 1
  if [[ "$help" == *"--sync-session"* ]]; then
    printf '%s\n' "--sync-session=off"
  elif [[ "$help" == *"--no-remote-export"* ]]; then
    printf '%s\n' "--no-remote --no-remote-export"
  else
    return 1
  fi
}

resolve_copilot_egress() {
  # Settles COPILOT_EGRESS for the binary resolve_worker_bin or resume's reuse
  # check settled on. Empty on every other backend. Runs before the job
  # directory is written, so a refusal leaves nothing behind.
  COPILOT_EGRESS=""
  [ "$BACKEND" = "copilot" ] || return 0
  COPILOT_EGRESS="$(copilot_egress_flags "$CODEX_BIN")" \
    || die "$CODEX_BIN ('$CODEX_VERSION') lists neither --sync-session nor --no-remote-export in --help, or its --help failed or timed out, so Handoff cannot turn Copilot session sync off; run 'copilot update', or point HANDOFF_COPILOT_BIN at a GitHub Copilot CLI that lists one"
}

discover_antigravity_bin() {
  # Prints the first PATH match that identifies as Antigravity CLI. On failure
  # prints an actionable message and returns 1, so the caller can die with it.
  # Walking every match matters: the IDE launcher can sit earlier on PATH.
  local match first=""
  while IFS= read -r match; do
    [ -n "$match" ] && [ -x "$match" ] || continue
    if is_antigravity_bin "$match"; then
      printf '%s\n' "$match"
      return 0
    fi
    [ -n "$first" ] || first="$match"
  done < <(type -a -p agy 2>/dev/null || true)
  if [ -n "$first" ]; then
    printf '%s\n' "the 'agy' on PATH is not Antigravity CLI: $first does not list both --conversation and --dangerously-skip-permissions in --help (an Antigravity IDE launcher can share the binary name); set HANDOFF_ANTIGRAVITY_BIN to the agy CLI path"
  else
    printf '%s\n' "agy CLI not found; install Antigravity CLI or set HANDOFF_ANTIGRAVITY_BIN"
  fi
  return 1
}

validate_effort() {
  # Efforts are per CLI, never one shared enum.
  case "$1" in
    claude) case "$2" in low|medium|high|xhigh|max) ;; *) die "invalid --effort for claude: $2" ;; esac ;;
    # Copilot's enum is the CLI's superset; which values a given model accepts
    # is decided per model by the API, and that rejection surfaces as Copilot's
    # own error rather than being silently downgraded here.
    copilot) case "$2" in none|minimal|low|medium|high|xhigh|max) ;; *) die "invalid --effort for copilot: $2" ;; esac ;;
    cursor) [ "$2" = "model" ] || die "invalid --effort for cursor: $2 (Cursor carries effort in the model id; name the variant in --model and use --effort model)" ;;
    # agy has an --effort flag, but it cannot be a routing field: a model id plus
    # any --effort is refused before a session, and Claude models refuse it
    # outright (MCONFLICT, MCLAUDE). So the id carries the effort, as on cursor.
    antigravity) [ "$2" = "model" ] || die "invalid --effort for antigravity: $2 (Antigravity carries effort in the model id; name the variant in --model and use --effort model, with 'handoff-config.py set --role <identity> --backend antigravity --model <model> --effort model')" ;;
    *) case "$2" in minimal|low|medium|high|xhigh|max|ultra) ;; *) die "invalid --effort: $2" ;; esac ;;
  esac
}

resolve_claude_permission_mode() {
  local read_only="$1" posture="$2"
  PERMISSION_MODE="dontAsk"
  [ "$posture" = "allow-all" ] && PERMISSION_MODE="bypassPermissions"
  # Validate the legacy override before read-only wins, including on resume.
  if [ -n "${HANDOFF_CLAUDE_PERMISSION_MODE:-}" ]; then
    PERMISSION_MODE="$HANDOFF_CLAUDE_PERMISSION_MODE"
    PERMISSION_POSTURE_SOURCE="env"
  fi
  case "$PERMISSION_MODE" in
    acceptEdits|auto|bypassPermissions|manual|dontAsk|plan) ;;
    *) die "invalid HANDOFF_CLAUDE_PERMISSION_MODE: $PERMISSION_MODE (accepts acceptEdits|auto|bypassPermissions|manual|dontAsk|plan)" ;;
  esac
  [ "$read_only" = "true" ] && PERMISSION_MODE="plan"
  return 0
}

resolve_copilot_permission_mode() {
  PERMISSION_MODE="allow-all-tools"
  [ "$2" = "allow-all" ] && PERMISSION_MODE="allow-all"
  [ "$1" = "true" ] && PERMISSION_MODE="plan"
  return 0
}

resolve_cursor_permission_mode() {
  # Both postures map to Cursor's force mode: probed, no narrower mode let a
  # worker run its checks. Read-only is plan mode and never force.
  PERMISSION_MODE="force"
  [ "$1" = "true" ] && PERMISSION_MODE="plan"
  return 0
}

resolve_antigravity_permission_mode() {
  # Both postures map to --dangerously-skip-permissions: print mode never prompts
  # and denies what needs approval, and no narrower mode let a probed worker run
  # its own checks (P0, P1, P4). Read-only is plan mode and never the skip flag:
  # plan with the skip flag wrote files (RO2, RO2R).
  PERMISSION_MODE="skip-permissions"
  [ "$1" = "true" ] && PERMISSION_MODE="plan"
  return 0
}

resolve_codex_permission_mode() {
  PERMISSION_MODE=""
  [ "$2" = "allow-all" ] && PERMISSION_MODE="allow-all"
  [ "$1" = "true" ] && PERMISSION_MODE="read-only"
  return 0
}

resolve_permission_mode() {
  case "$PERMISSION_POSTURE" in
    default|allow-all) ;;
    *) die "invalid permission_posture: $PERMISSION_POSTURE" ;;
  esac
  "resolve_${BACKEND}_permission_mode" "$READ_ONLY" "$PERMISSION_POSTURE"
  [ "$READ_ONLY" = "true" ] && PERMISSION_POSTURE_SOURCE="read-only"
  return 0
}

warn_permission_bypass() {
  case "$BACKEND:$PERMISSION_MODE" in
    claude:bypassPermissions|copilot:allow-all-tools|copilot:allow-all|codex:allow-all|cursor:force|antigravity:skip-permissions) ;;
    *) return 0 ;;
  esac
  echo "WARN $1: $BACKEND worker running with permission checks bypassed." >&2
  echo "     A background job has no approval surface; verify its work on disk." >&2
  if [ "$BACKEND" = "cursor" ]; then
    echo "     Cursor has no narrower posture: add deny rules in .cursor/cli.json, or use --read-only for a job that must not write." >&2
  elif [ "$BACKEND" = "antigravity" ]; then
    echo "     Antigravity has no narrower posture Handoff can set; use --read-only for a job that must not write." >&2
  elif [ "$BACKEND" = "claude" ] && [ "${HANDOFF_CLAUDE_PERMISSION_MODE:-}" = "bypassPermissions" ]; then
    echo "     Set HANDOFF_CLAUDE_PERMISSION_MODE=dontAsk or unset the override." >&2
  elif [ -n "${PARENT_ID:-}" ]; then
    echo "     Resume with --read-only, or submit a new job with permission_mode=default." >&2
  elif [ -n "${ROLE:-}" ]; then
    echo "     Set identity $ROLE permission_mode=default; use --read-only to prohibit writes." >&2
  else
    echo "     Submit with --read-only for a job that must not touch the repo." >&2
  fi
}

make_job_id() {
  local label="$1"
  printf 'job-%s-%s-%s\n' "$(date +%Y-%m-%dT%H-%M-%S)" "$$" "${label:-task}"
}

kill_tree() {
  local pid="$1"
  local child
  local children
  if command -v pgrep >/dev/null 2>&1; then
    children="$(pgrep -P "$pid" 2>/dev/null || true)"
  else
    children="$(ps -o pid= -P "$pid" 2>/dev/null || true)"
  fi
  for child in $children; do
    kill_tree "$child"
  done
  kill "$pid" 2>/dev/null || true
}

meta_value() {
  # Prints the value of one `key=value` line from a job's meta file.
  sed -n "s/^$1=//p" "${2:-$JOB}/meta"
}

pid_alive() {
  # A pid that is not a positive whole number is dead before any signal is
  # sent: `kill -0 0` signals the caller's own process group and succeeds.
  local pid="$1"
  case "$pid" in
    ''|*[!0-9]*) return 1 ;;
  esac
  [ "$pid" -gt 0 ] || return 1
  kill -0 "$pid" 2>/dev/null && return 0
  # Inside Codex's sandbox a signal to a process outside it fails with EPERM,
  # which is alive, not dead. The Python twin already reads it that way, and it
  # runs only here, so a normal status call costs no extra process.
  python3 - "$SCRIPT_DIR" "$pid" <<'PY_PID'
import sys
sys.path.insert(0, sys.argv[1])
from handoff_runtime import _pid_alive
sys.exit(0 if _pid_alive(int(sys.argv[2])) else 1)
PY_PID
}

job_state() {
  # Prints RUNNING | DONE | FAILED | CANCELLED for $JOB.
  if [ -f "$JOB/cancelled" ]; then
    echo "CANCELLED"
  elif [ -f "$JOB/exit_code" ]; then
    if [ "$(cat "$JOB/exit_code")" = "0" ]; then echo "DONE"; else echo "FAILED"; fi
  elif [ -f "$JOB/pid" ] && pid_alive "$(cat "$JOB/pid")"; then
    echo "RUNNING"
  elif [ -f "$JOB/exit_code" ]; then
    # Read again: a worker that wrote its code and exited between the reads
    # above is finished, not dead without a code.
    if [ "$(cat "$JOB/exit_code")" = "0" ]; then echo "DONE"; else echo "FAILED"; fi
  else
    # Worker died without writing exit_code (crash, reboot).
    echo "FAILED"
  fi
}

extract_session_id() {
  # Best-effort session/thread id from the JSONL stream; caches into session_id.
  # The backend is passed in, never read from the global BACKEND; every caller
  # reads it from the job's meta first.
  local backend="${1:-}"
  # A cache holding only whitespace is absent. An early read that finds no id
  # yet prints an empty line, the cache keeps that newline, and a bare -s test
  # would then return the empty value for good, whatever the log says afterwards.
  if [ -s "$JOB/session_id" ] && grep -q '[^[:space:]]' "$JOB/session_id"; then
    cat "$JOB/session_id"
    return 0
  fi
  # The cache write is best-effort: on a job directory the caller cannot write,
  # a refused write would turn a good read into a failure, and status and result
  # would break on it. The id always reaches stdout either way.
  python3 - "$JOB/log.jsonl" "$backend" "$JOB/session_id" <<'PY'
import json, sys
sid = ""
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if sys.argv[2] == "antigravity":
                # Only the top-level id of an init event. A pre-session result
                # carries an empty id nested under result, and a resumed round
                # must report its own conversation, not the one it asked for:
                # agy answers an id it cannot find with a new conversation
                # (RUNKNOWN), and only init names the one it really ran on.
                found = event.get("conversation_id") if isinstance(event, dict) and event.get("event") == "init" else ""
                if isinstance(found, str) and found:
                    sid = found
                    break
                continue
            # sessionId is Copilot's spelling, and it arrives only on the
            # terminal event. A Handoff-submitted copilot job has the cache
            # populated at submit already; this covers one submitted by hand.
            for key in ("thread_id", "session_id", "sessionId"):
                found = event.get(key) or (event.get("thread") or {}).get("id")
                if found:
                    sid = found
            if sid:
                break
except FileNotFoundError:
    pass
print(sid)
try:
    with open(sys.argv[3], "w", encoding="utf-8") as cache:
        cache.write(sid + "\n")
except OSError:
    pass
PY
}

is_cursor_model_slug() {
  local LC_ALL=C
  [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]
}

# Cursor only. Runs scripts/cursor-max-mode.py: a saved `maxMode: true` makes
# every headless run request Max Mode, and Cursor never turns it off. Sets
# CURSOR_MAX_MODE_OUT to the helper's `<verb> <path>` line, and
# CURSOR_MAX_MODE_RESET to the path when a real run rewrote the file.
run_cursor_max_mode() {
  local OUT
  CURSOR_MAX_MODE_OUT=""
  CURSOR_MAX_MODE_RESET=""
  if [ "${1:-}" = "--dry-run" ]; then
    OUT="$(python3 "$SCRIPT_DIR/cursor-max-mode.py" off --dry-run 2>&1)" || die "$OUT"
  else
    OUT="$(python3 "$SCRIPT_DIR/cursor-max-mode.py" off 2>&1)" || die "$OUT"
    if [ "${OUT%% *}" = "reset" ]; then
      CURSOR_MAX_MODE_RESET="${OUT#* }"
      echo "cursor: turned Cursor's saved Max Mode off in $CURSOR_MAX_MODE_RESET" >&2
    fi
  fi
  CURSOR_MAX_MODE_OUT="$OUT"
}

cmd_submit() {
  local PROMPT_FILE="" LABEL="task" EFFORT="high" MODEL="" ROLE="" READ_ONLY="false" DRY_RUN="false"
  local WORKTREE_BRANCH="" WORKTREE_BASE="" BASE_COMMIT=""
  local EFFORT_EXPLICIT="false" MODEL_EXPLICIT="false" BACKEND_EXPLICIT="false"
  local EFFORT_SOURCE="default" MODEL_SOURCE="default" BACKEND_SOURCE="default"
  BACKEND="codex"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --repo) REPO="${2:-}"; shift 2 ;;
      --prompt-file) PROMPT_FILE="${2:-}"; shift 2 ;;
      --label) LABEL="${2:-}"; shift 2 ;;
      --effort) EFFORT="${2:-}"; EFFORT_EXPLICIT="true"; shift 2 ;;
      --model) MODEL="${2:-}"; MODEL_EXPLICIT="true"; shift 2 ;;
      --role) ROLE="${2:-}"; shift 2 ;;
      --backend) BACKEND="${2:-}"; BACKEND_EXPLICIT="true"; shift 2 ;;
      --worktree) WORKTREE_BRANCH="${2:-}"; shift 2 ;;
      --base) WORKTREE_BASE="${2:-}"; shift 2 ;;
      --read-only) READ_ONLY="true"; shift ;;
      --dry-run) DRY_RUN="true"; shift ;;
      *) die "unknown submit argument: $1" ;;
    esac
  done
  require_repo
  [ -n "$PROMPT_FILE" ] && [ -f "$PROMPT_FILE" ] || die "--prompt-file is required and must exist"
  case "$ROLE" in
    ""|deep_reasoner|fast_worker|arbiter|e2e_tester|operator) ;;
    e2e_specifier|e2e_verifier) die "--role $ROLE was retired in 4.0.0; use --role e2e_tester (run /agent-handoff config to migrate the config)" ;;
    *) die "invalid --role: $ROLE" ;;
  esac
  case "$BACKEND" in codex|claude|copilot|cursor|antigravity) ;; *) die "invalid --backend: $BACKEND" ;; esac

  if [ -n "$WORKTREE_BRANCH" ]; then
    is_git_repo "$REPO" || die "--worktree requires --repo to be a git repository"
    # Pin to an immutable SHA: a branch name can advance between cutting the
    # worktree and reading the verdict, and then the verdict names a commit
    # nobody tested.
    BASE_COMMIT="$(git -C "$REPO" rev-parse --verify "${WORKTREE_BASE:-HEAD}^{commit}" 2>/dev/null)" \
      || die "--base is not a valid commit: ${WORKTREE_BASE:-HEAD}"
  fi

  if [ -n "$ROLE" ]; then
    local IDENTITY="$ROLE" FIELDS CONFIG_SOURCE ROLE_BACKEND ROLE_MODEL ROLE_EFFORT
    if ! FIELDS="$(python3 "$SCRIPT_DIR/handoff-config.py" --repo "$REPO" resolve \
        source "$IDENTITY.backend" "$IDENTITY.model" "$IDENTITY.effort" "$IDENTITY.permission_mode")"; then
      die "failed to resolve Handoff identity '$ROLE'; run 'python3 scripts/handoff-config.py init' and then 'set --role $ROLE --backend <codex|claude|copilot|cursor|antigravity> --model <model> --effort <effort>'"
    fi
    { IFS= read -r CONFIG_SOURCE; IFS= read -r ROLE_BACKEND; IFS= read -r ROLE_MODEL
      IFS= read -r ROLE_EFFORT; IFS= read -r PERMISSION_POSTURE; } <<<"$FIELDS"
    if [ -z "$ROLE_BACKEND" ] || [ -z "$ROLE_MODEL" ] || [ -z "$ROLE_EFFORT" ]; then
      die "Handoff identity '$ROLE' is missing backend, model, or effort; run 'python3 scripts/handoff-config.py init' and then 'set --role $ROLE --backend <codex|claude|copilot|cursor|antigravity> --model <model> --effort <effort>'"
    fi
    # The configured backend decides which CLI runs the job — always. An
    # explicit --backend that contradicts the config is refused rather than
    # silently moving the work onto another vendor and meter.
    if [ "$BACKEND_EXPLICIT" = "true" ] && [ "$BACKEND" != "$ROLE_BACKEND" ]; then
      die "--backend $BACKEND contradicts identity $ROLE, configured as backend=$ROLE_BACKEND; change the config with 'handoff-config.py set --role $ROLE --backend $BACKEND' instead of overriding it per job"
    fi
    BACKEND="$ROLE_BACKEND"
    BACKEND_SOURCE="config:$CONFIG_SOURCE"
    PERMISSION_POSTURE_SOURCE="config:$CONFIG_SOURCE"
    if [ "$MODEL_EXPLICIT" = "false" ]; then
      MODEL="$ROLE_MODEL"
      MODEL_SOURCE="config:$CONFIG_SOURCE"
    fi
    if [ "$EFFORT_EXPLICIT" = "false" ]; then
      EFFORT="$ROLE_EFFORT"
      EFFORT_SOURCE="config:$CONFIG_SOURCE"
    fi
  fi
  [ "$MODEL_EXPLICIT" = "false" ] || MODEL_SOURCE="explicit"
  [ "$EFFORT_EXPLICIT" = "false" ] || EFFORT_SOURCE="explicit"
  # Cursor and antigravity have one effort value. A role-less job that named none
  # gets it rather than the codex-shaped default.
  if { [ "$BACKEND" = "cursor" ] || [ "$BACKEND" = "antigravity" ]; } && [ "$EFFORT_EXPLICIT" = "false" ] && [ -z "$ROLE" ]; then EFFORT="model"; fi
  if [ "$BACKEND_EXPLICIT" = "true" ] && [ -z "$ROLE" ]; then BACKEND_SOURCE="explicit"; fi
  # An identity is a deliberate backend + model + effort choice, and `auto`
  # hands the model choice back to the vendor per request — which would make
  # this job's record name what the vendor picked, not what the repo configured.
  if [ "$MODEL" = "auto" ] && { [ "$BACKEND" = "copilot" ] || [ "$BACKEND" = "cursor" ] || [ "$BACKEND" = "antigravity" ]; }; then
    local ARTICLE="a"
    [ "$BACKEND" = "antigravity" ] && ARTICLE="an"
    die "model 'auto' is refused on $ARTICLE $BACKEND job: name a concrete model instead, with 'handoff-config.py set --role ${ROLE:-<identity>} --backend $BACKEND --model <model>'"
  fi
  # Even a role-less antigravity job must name a model: without --model, agy
  # runs whatever model is selected at that moment and init does not name it
  # (MDEFAULT, RMODEL). A resume has to pass the same model again because agy
  # carries none over (decision 4).
  if [ "$BACKEND" = "antigravity" ] && [ -z "$MODEL" ]; then
    die "model is empty on an antigravity job: name a catalogue model instead, with 'handoff-config.py set --role ${ROLE:-<identity>} --backend antigravity --model <model>'"
  fi
  if [ "$BACKEND" = "cursor" ]; then
    # Either the saved selection or a bracket selector can send a job to 1M.
    local CURSOR_MODEL_FIX="name a slug from 'cursor-agent models' with 'handoff-config.py set --role ${ROLE:-<identity>} --backend cursor --model <slug>'"
    [ -n "$MODEL" ] || die "model is empty on a cursor job: without --model, Cursor uses its saved selection, which can use the 1M context (Max Mode); $CURSOR_MODEL_FIX"
    is_cursor_model_slug "$MODEL" || die "cursor model must be a single line containing a plain slug: the bracket form can select Cursor's 1M context (Max Mode); $CURSOR_MODEL_FIX"
  fi
  [[ "$MODEL" != *$'\n'* && "$MODEL" != *$'\r'* ]] || die "model must be a single line"
  validate_effort "$BACKEND" "$EFFORT"
  resolve_worker_bin "$BACKEND"
  resolve_permission_mode
  # Before the dry-run return and before the job directory: a CLI that offers no
  # sync opt-out is refused here, and --dry-run refuses it too.
  resolve_copilot_egress
  if [ "$BACKEND" = "cursor" ]; then
    require_cursor_slug_not_held "$MODEL"
  fi

  LABEL="$(echo "$LABEL" | tr -cs 'A-Za-z0-9_-' '-' | sed 's/^-//;s/-$//')"
  if [ "$DRY_RUN" = "true" ]; then
    local SKIP_GIT_REPO_CHECK="" CURSOR_MAX_MODE=""
    if [ "$BACKEND" = "cursor" ]; then
      run_cursor_max_mode --dry-run
      CURSOR_MAX_MODE="$CURSOR_MAX_MODE_OUT"
    fi
    [ "$BACKEND" = "codex" ] && { is_git_repo "$REPO" || SKIP_GIT_REPO_CHECK="--skip-git-repo-check"; }
    printf 'role=%s\nbackend=%s\nbackend_source=%s\nmodel=%s\neffort=%s\nmodel_source=%s\neffort_source=%s\ncodex_bin=%s\ncodex_bin_source=%s\ncodex_version=%s\nskip_git_repo_check=%s\npermission_mode=%s\npermission_posture=%s\npermission_posture_source=%s\ncopilot_egress=%s\ncursor_max_mode=%s\n' \
      "${ROLE:-none}" "$BACKEND" "$BACKEND_SOURCE" "${MODEL:-default}" "$EFFORT" "$MODEL_SOURCE" "$EFFORT_SOURCE" \
      "$CODEX_BIN" "$CODEX_BIN_SOURCE" "$CODEX_VERSION" "$SKIP_GIT_REPO_CHECK" "$PERMISSION_MODE" "$PERMISSION_POSTURE" "$PERMISSION_POSTURE_SOURCE" \
      "$COPILOT_EGRESS" "$CURSOR_MAX_MODE"
    return 0
  fi
  local JOB_ID
  JOB_ID="$(make_job_id "$LABEL")"
  JOB="$(job_dir "$JOB_ID")"
  [ -e "$JOB" ] && die "job dir already exists: $JOB"
  # After every other refusal and before the job directory exists, so a refused
  # job never rewrites Cursor's config.
  [ "$BACKEND" != "cursor" ] || run_cursor_max_mode
  mkdir -p "$JOB"
  cp "$PROMPT_FILE" "$JOB/prompt.md"

  # Copilot emits `sessionId` only in its terminal event, so a job that dies
  # mid-run would have no id to resume from. --session-id sets the UUID for a
  # new session, so assign it here and persist it before launch; a crashed
  # copilot job then has the same resume parity the other four backends get for
  # free.
  if [ "$BACKEND" = "copilot" ]; then
    NEW_SESSION_ID="$(python3 - <<'PY_UUID'
import uuid
print(uuid.uuid4())
PY_UUID
)" \
      || die "failed to generate a session id for the copilot job"
    printf '%s' "$NEW_SESSION_ID" >"$JOB/session_id"
  fi

  WORKDIR="$REPO"
  if [ -n "$WORKTREE_BRANCH" ]; then
    WORKDIR="$REPO/.handoff/worktrees/$JOB_ID"
    mkdir -p "$REPO/.handoff/worktrees"
    git -C "$REPO" worktree add --quiet -b "$WORKTREE_BRANCH" "$WORKDIR" "$BASE_COMMIT" \
      || die "git worktree add failed for branch: $WORKTREE_BRANCH"
  fi

  {
    printf 'label=%s\neffort=%s\nmodel=%s\nrole=%s\nbackend=%s\nbackend_source=%s\nmodel_source=%s\neffort_source=%s\ncodex_bin=%s\ncodex_bin_source=%s\ncodex_version=%s\nread_only=%s\npermission_mode=%s\npermission_posture=%s\npermission_posture_source=%s\nsubmitted_at=%s\nmode=fresh\n' \
      "$LABEL" "$EFFORT" "${MODEL:-default}" "${ROLE:-none}" "$BACKEND" "$BACKEND_SOURCE" "$MODEL_SOURCE" "$EFFORT_SOURCE" \
      "$CODEX_BIN" "$CODEX_BIN_SOURCE" "$CODEX_VERSION" "$READ_ONLY" "$PERMISSION_MODE" "$PERMISSION_POSTURE" "$PERMISSION_POSTURE_SOURCE" "$(now_utc)"
  } >"$JOB/meta"

  if [ -n "$NEW_SESSION_ID" ]; then
    printf 'session_id_source=assigned\n' >>"$JOB/meta"
  fi
  if [ -n "$CURSOR_MAX_MODE_RESET" ]; then
    printf 'cursor_max_mode_reset=%s\n' "$CURSOR_MAX_MODE_RESET" >>"$JOB/meta"
  fi

  if [ -n "$WORKTREE_BRANCH" ]; then
    printf 'worktree=%s\nbranch=%s\nbase_commit=%s\n' \
      "$WORKDIR" "$WORKTREE_BRANCH" "$BASE_COMMIT" >>"$JOB/meta"
  fi

  write_run_script "$JOB" "$EFFORT" "$MODEL" "$READ_ONLY" ""
  warn_permission_bypass "$JOB_ID"
  launch_job "$JOB"
  echo "$JOB_ID"
}

cmd_resume() {
  local PARENT_ID="$1"; shift
  local PROMPT_FILE="" READ_ONLY="false"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --repo) REPO="${2:-}"; shift 2 ;;
      --prompt-file) PROMPT_FILE="${2:-}"; shift 2 ;;
      --read-only) READ_ONLY="true"; shift ;;
      *) die "unknown resume argument: $1" ;;
    esac
  done
  require_repo
  require_job "$PARENT_ID"
  [ -n "$PROMPT_FILE" ] && [ -f "$PROMPT_FILE" ] || die "--prompt-file is required and must exist"
  [ "$(job_state)" = "RUNNING" ] && die "parent job still running; wait or cancel first"

  local PARENT_JOB="$JOB"
  # The review cap counts real resume ancestry. The -r<n> suffix is label text
  # a fresh job can carry too, so walk parent= back to the chain's first job,
  # failing closed on anything that would make the count wrong.
  local ROOT_JOB="$PARENT_JOB" ROUND=2 ANCESTOR SEEN=" $PARENT_ID "
  while :; do
    [ -f "$ROOT_JOB/meta" ] || die "cannot count review rounds: $(basename "$ROOT_JOB") has no meta"
    ANCESTOR="$(meta_value parent "$ROOT_JOB")"
    if [ -z "$ANCESTOR" ]; then
      [ "$(meta_value mode "$ROOT_JOB")" != "resume" ] \
        || die "cannot count review rounds: $(basename "$ROOT_JOB") is a resume with no parent"
      break
    fi
    case "$SEEN" in *" $ANCESTOR "*) die "cannot count review rounds: the parent chain loops at $ANCESTOR" ;; esac
    SEEN="$SEEN$ANCESTOR "
    ROOT_JOB="$(job_dir "$ANCESTOR")"
    [ -d "$ROOT_JOB" ] || die "cannot count review rounds: ancestor job $ANCESTOR is missing"
    ROUND=$((ROUND + 1))
  done
  local ROOT_ID GATE="implementation" CAP
  ROOT_ID="$(basename "$ROOT_JOB")"
  if [ "$(meta_value label "$ROOT_JOB")" = "spec-review" ]; then
    GATE="spec"
  fi
  if ! CAP="$(python3 "$SCRIPT_DIR/handoff-config.py" --repo "$REPO" resolve "review.${GATE}_max_rounds")"; then
    die "failed to resolve the review caps from Handoff config; run 'python3 scripts/handoff-config.py validate'"
  fi
  if [ "$ROUND" -gt "$CAP" ]; then
    die "review cap reached: $ROOT_ID has had $CAP review passes ($GATE gate, [review] ${GATE}_max_rounds = $CAP); escalate to the arbiter instead of resuming (references/arbitration.md)"
  fi
  if [ "$READ_ONLY" != "true" ]; then
    READ_ONLY="$(meta_value read_only "$PARENT_JOB")"
    READ_ONLY="${READ_ONLY:-false}"
  fi
  PERMISSION_POSTURE="$(meta_value permission_posture "$PARENT_JOB")"
  PERMISSION_POSTURE_SOURCE="parent"
  if [ -z "$PERMISSION_POSTURE" ]; then
    PERMISSION_POSTURE="default"
    PERMISSION_POSTURE_SOURCE="default"
  fi
  # A fix round resumes on the parent job's backend, never on a re-decided one.
  # Jobs written before backend dispatch carry no `backend=` line; they are
  # codex by construction.
  BACKEND="$(meta_value backend "$PARENT_JOB")"
  BACKEND="${BACKEND:-codex}"
  local PARENT_ROLE
  PARENT_ROLE="$(meta_value role "$PARENT_JOB")"
  # Every backend's resume takes cwd from the shell. `codex exec resume` and
  # `copilot --resume` take no -C, a cursor resume takes no --workspace, and
  # `claude` and `agy` have no cwd flag. Without this a fix round would land in
  # the main repo instead of the parent's worktree.
  local PARENT_WORKDIR
  PARENT_WORKDIR="$(meta_value worktree "$PARENT_JOB")"
  if [ -n "$PARENT_WORKDIR" ]; then
    [ -d "$PARENT_WORKDIR" ] || die "parent job worktree is missing: $PARENT_WORKDIR"
  else
    PARENT_WORKDIR="$REPO"
  fi
  local SESSION_ID
  SESSION_ID="$(extract_session_id "$BACKEND")"
  [ -n "$SESSION_ID" ] || die "no session id found in $PARENT_JOB/log.jsonl; cannot resume"

  local EFFORT
  EFFORT="$(meta_value effort "$PARENT_JOB")"
  validate_effort "$BACKEND" "${EFFORT:-high}"
  # Codex, Claude, and Copilot carry the model in the resumed session, so the
  # round records `inherit` and passes none. Cursor and agy instead use the
  # CLI selection on an unpinned resume (CTXRESUME, RMODEL), so the round
  # passes and records the parent's actual model. A resume of a resume can
  # then read the model from its own parent without walking the chain.
  local ROUND_MODEL="" META_MODEL="inherit"
  if [ "$BACKEND" = "cursor" ] || [ "$BACKEND" = "antigravity" ]; then
    ROUND_MODEL="$(meta_value model "$PARENT_JOB")"
    if [ "$BACKEND" = "cursor" ]; then
      # Older rounds recorded inherit and older submits accepted bracket selectors.
      local CURSOR_RESUME_ERROR="parent job $PARENT_ID did not record a usable plain Cursor slug. Resuming without --model runs Cursor's saved selection, which can use the 1M context (Max Mode), and a bracket selector can select it directly; resubmit with the full packet on a configured slug"
      case "$ROUND_MODEL" in
        ""|inherit|default|auto) die "$CURSOR_RESUME_ERROR" ;;
      esac
      is_cursor_model_slug "$ROUND_MODEL" || die "$CURSOR_RESUME_ERROR"
    else
      case "$ROUND_MODEL" in
        ""|inherit|default) die "parent job $PARENT_ID recorded no model, so agy would run whatever model the CLI has selected; resubmit with the full packet on a configured model (handoff-config.py set --role <identity> --backend antigravity --model <model>)" ;;
      esac
    fi
    META_MODEL="$ROUND_MODEL"
  fi
  CODEX_BIN="$(meta_value codex_bin "$PARENT_JOB")"
  # The recorded path is reused only if it still identifies as the same tool.
  # On copilot that is not a formality: `copilot` is also AWS Copilot CLI's
  # binary name, so a path that was GitHub Copilot CLI at submit can be a
  # different program by the fix round.
  # agy gets the same check, for the same reason: a recorded path can be an IDE
  # launcher by the fix round.
  if [ -n "$CODEX_BIN" ] && [ -x "$CODEX_BIN" ] \
     && { [ "$BACKEND" != "copilot" ] || is_github_copilot_bin "$CODEX_BIN"; } \
     && { [ "$BACKEND" != "antigravity" ] || is_antigravity_bin "$CODEX_BIN"; }; then
    CODEX_BIN_SOURCE="parent"
    CODEX_VERSION="$("$CODEX_BIN" --version 2>/dev/null | head -1 || true)"
    CODEX_VERSION="${CODEX_VERSION:-unknown}"
  else
    resolve_worker_bin "$BACKEND"
  fi
  resolve_permission_mode
  # Re-detected on every round, not read from the parent's run.sh: the CLI can
  # update between rounds, and a flag the new build retired is a hard error.
  resolve_copilot_egress
  if [ "$BACKEND" = "cursor" ]; then
    require_cursor_slug_not_held "$ROUND_MODEL"
  fi
  local JOB_ID="${ROOT_ID}-r${ROUND}"
  JOB="$(job_dir "$JOB_ID")"
  [ -e "$JOB" ] && die "job dir already exists: $JOB"
  [ "$BACKEND" != "cursor" ] || run_cursor_max_mode
  mkdir -p "$JOB"
  cp "$PROMPT_FILE" "$JOB/prompt.md"
  # Not on agy: given an id it cannot find, it warns, exits 0, and runs under a
  # NEW id (RUNKNOWN), and a round whose model has left the catalogue fails
  # before init (MUNKNOWN). A pre-written cache would give both a session id
  # that is the parent one, and extract_session_id returns the cache first. The
  # id it asked for goes in meta as resumed_session instead, and the round
  # session id is whatever its own log init names.
  if [ "$BACKEND" != "antigravity" ]; then
    printf '%s' "$SESSION_ID" >"$JOB/session_id"
  fi

  {
    printf 'label=resume\neffort=%s\nmodel=%s\nrole=%s\nbackend=%s\nbackend_source=parent\ncodex_bin=%s\ncodex_bin_source=%s\ncodex_version=%s\nread_only=%s\npermission_mode=%s\npermission_posture=%s\npermission_posture_source=%s\nsubmitted_at=%s\nmode=resume\nparent=%s\n' \
      "${EFFORT:-high}" "$META_MODEL" "${PARENT_ROLE:-none}" "$BACKEND" \
      "$CODEX_BIN" "$CODEX_BIN_SOURCE" "$CODEX_VERSION" "$READ_ONLY" "$PERMISSION_MODE" "$PERMISSION_POSTURE" "$PERMISSION_POSTURE_SOURCE" "$(now_utc)" "$PARENT_ID"
  } >"$JOB/meta"

  if [ "$BACKEND" = "antigravity" ]; then
    printf 'resumed_session=%s\n' "$SESSION_ID" >>"$JOB/meta"
  fi
  if [ -n "$CURSOR_MAX_MODE_RESET" ]; then
    printf 'cursor_max_mode_reset=%s\n' "$CURSOR_MAX_MODE_RESET" >>"$JOB/meta"
  fi

  if [ "$PARENT_WORKDIR" != "$REPO" ]; then
    printf 'worktree=%s\n' "$PARENT_WORKDIR" >>"$JOB/meta"
  fi

  WORKDIR="$PARENT_WORKDIR"
  write_run_script "$JOB" "${EFFORT:-high}" "$ROUND_MODEL" "$READ_ONLY" "$SESSION_ID"
  warn_permission_bypass "$JOB_ID"
  launch_job "$JOB"
  echo "$JOB_ID"
}

write_run_script() {
  local job="$1" effort="$2" model="$3" read_only="$4" session_id="$5"
  {
    echo '#!/usr/bin/env bash'
    echo 'set -uo pipefail'
    printf 'JOB=%q\n' "$job"
    printf 'WORKDIR=%q\n' "$WORKDIR"
    printf 'CODEX_BIN=%q\n' "$CODEX_BIN"
    # Values from config and worker logs must remain data in the generated shell.
    printf 'MODEL=%q\nSESSION_ID=%q\n' "$model" "$session_id"
    echo 'PROMPT="$(cat "$JOB/prompt.md")"'
    # </dev/null: a long prompt can make a worker CLI also wait on stdin for
    # more input ("Reading additional input from stdin..."); the background
    # job's stdin is never closed on its own, so without this the job hangs
    # forever with no further JSONL events.
    if [ "$BACKEND" = "claude" ]; then
      write_claude_exec_line "$effort" "$model" "$session_id"
    elif [ "$BACKEND" = "copilot" ]; then
      write_copilot_exec_line "$effort" "$model" "$read_only" "$session_id"
    elif [ "$BACKEND" = "cursor" ]; then
      write_cursor_exec_line "$read_only" "$session_id"
    elif [ "$BACKEND" = "antigravity" ]; then
      write_antigravity_exec_line "$model" "$read_only" "$session_id"
    elif [ -n "$session_id" ]; then
      # `codex exec resume` accepts no -C/-s flags: cwd comes from the shell,
      # sandbox and effort go through -c config overrides.
      local args="--json -c 'model_reasoning_effort=\"$effort\"'"
      [ "$read_only" = "true" ] && args="$args -c 'sandbox_mode=\"read-only\"'"
      [ "$PERMISSION_MODE" = "allow-all" ] && args="$args --dangerously-bypass-approvals-and-sandbox"
      echo 'cd "$WORKDIR"'
      printf '"$CODEX_BIN" exec resume %q "$PROMPT" %s >"$JOB/log.jsonl" 2>"$JOB/stderr.log" </dev/null\n' "$session_id" "$args"
    else
      local args="--json -C \"\$WORKDIR\" -c 'model_reasoning_effort=\"$effort\"'"
      # Non-git --repo targets need --skip-git-repo-check or codex exec
      # refuses to run ("Not inside a trusted directory").
      is_git_repo "$WORKDIR" || args="$args --skip-git-repo-check"
      [ -n "$model" ] && args="$args -m \"\$MODEL\""
      [ "$read_only" = "true" ] && args="$args -s read-only"
      [ "$PERMISSION_MODE" = "allow-all" ] && args="$args --dangerously-bypass-approvals-and-sandbox"
      printf '"$CODEX_BIN" exec "$PROMPT" %s >"$JOB/log.jsonl" 2>"$JOB/stderr.log" </dev/null\n' "$args"
    fi
    echo 'code=$?'
    # Publish in one rename: `>"$JOB/exit_code"` creates the file empty and fills
    # it after, and a reader in that gap finds it, reads nothing, and calls a
    # healthy job FAILED. The temporary name sits in the job directory, so the
    # rename stays on one filesystem and is atomic.
    echo 'printf "%s\n" "$code" >"$JOB/exit_code.tmp" && mv "$JOB/exit_code.tmp" "$JOB/exit_code"'
  } >"$job/run.sh"
  chmod +x "$job/run.sh"
}

write_claude_exec_line() {
  local effort="$1" model="$2" session_id="$3"
  # Credential boundary: a nested Claude Code host injects provider URLs and
  # credentials that would override the user's normal first-party CLI login.
  # Mirrors handoff_runtime.clean_claude_env(). Bash prefix expansion is exact
  # and needs no subprocess; a sed alternation over `env` fails silently on
  # BSD sed, which has no `\|` in a basic regular expression.
  echo 'for name in ${!ANTHROPIC_@} ${!CLAUDE_CODE_@}; do unset "$name"; done'
  echo 'export CLAUDECODE=""'
  # `claude` takes its cwd from the shell; it has no -C.
  echo 'cd "$WORKDIR"'
  # PERMISSION_MODE comes from resolve_claude_permission_mode, which validates
  # it. --permission-prompts none stays: under bypassPermissions nothing prompts
  # so it is inert, and under a dialled-down mode it keeps the job from hanging
  # on a prompt nobody is there to answer.
  local args="--print --output-format stream-json --verbose --permission-prompts none --permission-mode $PERMISSION_MODE --effort $effort"
  [ "$PERMISSION_MODE" = "dontAsk" ] && args="$args --allowed-tools Read Glob Grep Edit Write Bash"
  if [ -n "$session_id" ]; then
    args="$args --resume \"\$SESSION_ID\""
  elif [ -n "$model" ]; then
    args="$args --model \"\$MODEL\""
  fi
  printf '"$CODEX_BIN" %s -- "$PROMPT" >"$JOB/log.jsonl" 2>"$JOB/stderr.log" </dev/null\n' "$args"
}

write_copilot_exec_line() {
  local effort="$1" model="$2" read_only="$3" session_id="$4"
  # Egress defaults are overridden explicitly. 1.0.83's help described session
  # export to GitHub web and mobile as on by default, and a delegated job carries
  # the prompt and the repository contents. The opt-out is COPILOT_EGRESS, the spelling the
  # installed CLI's --help lists (resolve_copilot_egress): 1.0.103 retired
  # --no-remote, and a retired flag is a hard error before any session.
  # --no-remote-export and --effort still parse on 1.0.109 but are unlisted
  # there, so neither is relied on; the effort flag is --reasoning-effort.
  # --share, --share-gist,
  # --worktree, and --enable-memory are never passed: Handoff owns the worktree
  # protocol, pinned to an immutable base SHA.
  local args="--output-format json --reasoning-effort $effort --no-ask-user"
  args="$args $COPILOT_EGRESS --no-auto-update"
  # --mode plan and --allow-all-tools are mutually exclusive here, and that is a
  # correctness requirement rather than a preference. Probed together, plan mode
  # still won on disk, but the worker attempted only its read, emitted ZERO
  # denial events, exited 0, and its final answer claimed two writes that never
  # happened. Nothing in the event stream marks that failure, so the monitor has
  # nothing to catch and the exclusivity is the only defence.
  if [ "$read_only" = "true" ]; then
    args="$args --mode plan"
  else
    args="$args --allow-all-tools"
    [ "$PERMISSION_MODE" = "allow-all" ] && args="$args --allow-all-paths --allow-all-urls"
  fi
  # Job evidence lives with the rest of the job state. cmd_cleanup keeps the job
  # directory, so this co-locates the logs without making them disposable.
  args="$args --usage-output-file \"\$JOB/usage.json\" --log-dir \"\$JOB/copilot-logs\""
  if [ -n "$session_id" ]; then
    # `copilot --resume` takes cwd from the shell and the session already
    # carries its model, same shape as the codex resume path.
    echo 'cd "$WORKDIR"'
    args="$args --resume \"\$SESSION_ID\""
  else
    args="-C \"\$WORKDIR\" $args --session-id $NEW_SESSION_ID"
    [ -n "$model" ] && args="$args --model \"\$MODEL\""
  fi
  echo 'mkdir -p "$JOB/copilot-logs"'
  printf '"$CODEX_BIN" -p "$PROMPT" %s >"$JOB/log.jsonl" 2>"$JOB/stderr.log" </dev/null\n' "$args"
}

write_cursor_exec_line() {
  local read_only="$1" session_id="$2"
  # --trust always: a fresh worktree is a workspace Cursor has never seen.
  # Handoff owns the worktree protocol, so Cursor's own worktree flag is never
  # passed, and neither are its sandbox, MCP-approval, API-key, or
  # partial-output flags. No env scrubbing: Cursor reads none of the
  # ANTHROPIC_* or CLAUDE_CODE_* variables.
  local args="--output-format stream-json --trust"
  if [ -n "$session_id" ]; then
    # A resumed session carries its workspace; cwd comes from the cd.
    args="$args --resume \"\$SESSION_ID\""
  else
    args="$args --workspace \"\$WORKDIR\""
  fi
  # Without an explicit model, Cursor uses the CLI's saved selection.
  args="$args --model \"\$MODEL\""
  if [ "$read_only" = "true" ]; then
    args="$args --mode plan"
  else
    args="$args --force"  # risk-ok: Cursor CLI flag name
  fi
  echo 'cd "$WORKDIR"'
  printf '"$CODEX_BIN" -p "$PROMPT" %s >"$JOB/log.jsonl" 2>"$JOB/stderr.log" </dev/null\n' "$args"
}

write_antigravity_exec_line() {
  local model="$1" read_only="$2" session_id="$3"
  # agy takes its working directory from the shell and has no workspace flag
  # (P0, WORKTREE), so the cd carries it; init.cwd records where it landed.
  # Never passed: --effort (the model id carries it), --sandbox, --mode auto,
  # --mode accept-edits, -c/--continue, -i, --project, --new-project, --add-dir,
  # --agent, --remote-control, --input-format, --json-schema, --log-file. No env
  # scrubbing either: bogus ANTHROPIC_* and CLAUDE_CODE_* values had no effect (ENV).
  local args="--output-format stream-json"
  # A resume passes --conversation, and also the model and the posture again:
  # neither carries over from the parent (RKILL, RMODEL, MODERESUME).
  [ -n "$session_id" ] && args="$args --conversation \"\$SESSION_ID\""
  # --print-timeout 0s on every line: help says unlimited and the docs page says
  # five minutes, and a timed-out run exits 0 with status SUCCESS and partial
  # output (TIMEOUTR), so an unpinned default could truncate a job silently (DRV_PT0).
  args="$args --model \"\$MODEL\" --print-timeout 0s"
  if [ "$read_only" = "true" ]; then
    args="$args --mode plan"
  else
    args="$args --dangerously-skip-permissions"
  fi
  echo 'cd "$WORKDIR"'
  printf '"$CODEX_BIN" -p "$PROMPT" %s >"$JOB/log.jsonl" 2>"$JOB/stderr.log" </dev/null\n' "$args"
}

launch_job() {
  local job="$1"
  # Own session, no inherited descriptors: Cursor's shell tool SIGKILLs a call's
  # process group when a child still holds one of the call's pipes 5 s after it
  # ends, which nohup does not escape. macOS has no setsid binary; Popen closes
  # every fd above 2 by default.
  python3 -c 'import subprocess, sys
print(subprocess.Popen(["bash", sys.argv[1]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, start_new_session=True).pid)' "$job/run.sh" >"$job/pid"
}

# Keep apostrophes out of Python blocks captured with $(cat ...), comments
# included: bash 3.2 (macOS) mis-parses them in nested quoted heredocs.
CURSOR_CONTEXT_PY="$(cat <<'PY'
import re

def cursor_init_window(event):
    # The init display name is the only event that reports the window. An
    # empty string marks an init without a size, so callers still stop looking.
    if not isinstance(event, dict) or event.get("type") != "system" or event.get("subtype") != "init":
        return None
    model = event.get("model")
    tokens = model.split() if isinstance(model, str) else ()
    return next((token for token in tokens if re.fullmatch(r"\d+(\.\d+)?[KM]", token)), "")

def cursor_context_warning(size):
    if size and size.endswith("M"):
        return (f"context_window: {size} (Cursor Max Mode: cancel the job if it is running; "
                "submit and resume now refuse this slug on this cursor build)")
    return ""
PY
)"

require_cursor_slug_not_held() {
  local model="$1" scan hit
  # The same slug can behave differently after an update. Check this build's
  # prior jobs, streaming a matching log only until its init event.
  scan="$CURSOR_CONTEXT_PY"$'\n'"$(cat <<'PY'
import json, sys
from pathlib import Path

jobs, model, build = sys.argv[1:]
for meta_path in Path(jobs).glob("*/meta"):
    try:
        with meta_path.open(encoding="utf-8") as meta_file:
            meta = dict(line.rstrip("\n").split("=", 1) for line in meta_file if "=" in line)
        if (meta.get("backend"), meta.get("model"), meta.get("codex_version")) != ("cursor", model, build):
            continue
        with meta_path.with_name("log.jsonl").open(encoding="utf-8", errors="replace") as log:
            for line in log:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                size = cursor_init_window(event)
                if size is not None:
                    if size.endswith("M"):
                        print(f"{meta_path.parent.name} ran at {size}")
                        sys.exit(0)
                    break
    except FileNotFoundError:
        continue
PY
)"
  hit="$(python3 -c "$scan" "$REPO/$JOBS_SUBDIR" "$model" "$CODEX_VERSION")" \
    || die "could not check the Max Mode hold for Cursor slug '$model' on build $CODEX_VERSION"
  if [ -n "$hit" ]; then
    die "Cursor slug '$model' is held on build $CODEX_VERSION: job $hit. The hold clears when the identity names another slug (handoff-config.py set) or the cursor build changes"
  fi
}

# Reads a job log once and prints the last event type, the denial count,
# whether that count is known, and the Cursor context warning, one per line.
# Held as a string so it can run inside a command substitution.
STATUS_SCAN_PY="$CURSOR_CONTEXT_PY"$'\n'"$(cat <<'SCAN'
import json, sys

path, backend = sys.argv[1], sys.argv[2]
last, denied, result_seen = "", 0, False
context_window = None
with open(path, encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if backend == "antigravity":
            # The discriminator is event, not type. Denials are the denied_actions
            # list of the terminal result and nowhere else: the same refused write
            # ended as a DONE tool step with no error in P0. Every shape is checked,
            # so an unexpected one is skipped and nothing is counted from it.
            kind = event.get("event") if isinstance(event, dict) else None
            if not isinstance(kind, str) or not kind:
                continue
            step = event.get("step_update")
            step_type = step.get("step_type") if isinstance(step, dict) else None
            if kind == "step_update" and isinstance(step_type, str) and step_type:
                last = "step_update:" + step_type
            else:
                last = kind
            payload = event.get("result")
            if kind == "result" and isinstance(payload, dict):
                result_seen = True
                actions = payload.get("denied_actions")
                denied = len(actions) if isinstance(actions, list) else 0
            continue
        etype = event.get("type", "")
        # The cursor reasoning stream, hundreds of events a job, would bury the
        # event that says where the worker is.
        if backend == "cursor" and etype == "thinking":
            continue
        if etype:
            last = etype
        if backend == "copilot":
            # Typed, not pattern-matched: tool.execution_complete carries the
            # rule that caused the refusal under data.error.
            error = (event.get("data") or {}).get("error") or {}
            if etype == "tool.execution_complete" and error.get("code") == "denied":
                denied += 1
        elif backend == "cursor":
            if context_window is None:
                context_window = cursor_init_window(event)
            # Typed: a refused call completes with a `rejected` result object.
            call = event.get("tool_call")
            if etype == "tool_call" and event.get("subtype") == "completed" and isinstance(call, dict):
                if any(isinstance(body, dict) and isinstance(body.get("result"), dict)
                       and "rejected" in body["result"] for body in call.values()):
                    denied += 1
        elif event.get("subtype") == "permission_denied":
            denied += 1
print(last)
print(denied)
# Antigravity reports denials only when a run ends, so before a result event the
# count is unknown rather than zero. Every other backend reports as it goes.
print("unknown" if backend == "antigravity" and not result_seen else "known")
print(cursor_context_warning(context_window))
SCAN
)"

cmd_status() {
  local JOB_ID="$1"; shift
  local WAIT="false" TIMEOUT=1800
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --repo) REPO="${2:-}"; shift 2 ;;
      --wait) WAIT="true"; shift ;;
      --timeout) TIMEOUT="${2:-}"; shift 2 ;;
      *) die "unknown status argument: $1" ;;
    esac
  done
  require_repo
  require_job "$JOB_ID"

  local state elapsed=0
  state="$(job_state)"
  if [ "$WAIT" = "true" ]; then
    while [ "$state" = "RUNNING" ] && [ "$elapsed" -lt "$TIMEOUT" ]; do
      sleep 10
      elapsed=$((elapsed + 10))
      state="$(job_state)"
    done
  fi

  BACKEND="$(meta_value backend)"
  BACKEND="${BACKEND:-codex}"
  # One parsed pass over the log for the last event type, the Cursor context
  # window, and the denial count. Counting denials by grep would miss valid JSON
  # with whitespace after a colon and would match an unrelated `code` field; the
  # denial shapes also differ per backend, which a pattern cannot tell apart.
  local last_event="" denied=0 scan="" denial_known="known" third="" context_warning=""
  # Initialised outside the log guard: a terminal antigravity job with an empty
  # or missing log has no result event either, so its count is unknown too.
  [ "$BACKEND" != "antigravity" ] || denial_known="unknown"
  if [ -s "$JOB/log.jsonl" ]; then
    scan="$(python3 -c "$STATUS_SCAN_PY" "$JOB/log.jsonl" "$BACKEND" 2>/dev/null || true)"
    last_event="$(printf '%s\n' "$scan" | sed -n 1p)"
    denied="$(printf '%s\n' "$scan" | sed -n 2p)"
    third="$(printf '%s\n' "$scan" | sed -n 3p)"
    [ -z "$third" ] || denial_known="$third"
    context_warning="$(printf '%s\n' "$scan" | sed -n 4p)"
  fi
  echo "job: $JOB_ID"
  echo "state: $state"
  echo "last_event: ${last_event:-none}"
  echo "log: $JOB/log.jsonl"
  # Reported only when non-zero: status is polled in a loop, so a clean job
  # stays quiet. A blocked check does not move the exit code, so this is the
  # only signal the monitor gets that the worker could not verify its work.
  [ "${denied:-0}" -gt 0 ] && echo "permission_denied: $denied (worker blocked; its self-report is not evidence)"
  # A finished antigravity job with no result event cannot say what it was denied.
  # A running one prints nothing, as a clean job does, because status is polled.
  if [ "$denial_known" = "unknown" ] && [ "$state" != "RUNNING" ]; then
    echo "permission_denied: unknown (no result event; agy reports denials only when a run ends)"
  fi
  [ -z "$context_warning" ] || printf '%s\n' "$context_warning"
  if [ "$BACKEND" = "antigravity" ]; then
    local asked observed
    asked="$(meta_value resumed_session)"
    # Measured only when the log names a session: a resume rejected before init
    # has no observed id, so nothing was lost that anyone can show.
    if [ -n "$asked" ]; then
      observed="$(extract_session_id "$BACKEND")"
      [ -z "$observed" ] || [ "$observed" = "$asked" ] \
        || echo "context_lost: true (round ran without its parent's context; resubmit with the full packet)"
    fi
  fi
  if [ "$state" = "RUNNING" ] && [ "$WAIT" = "true" ]; then
    echo "note: timed out after ${TIMEOUT}s while still running"
    return 2
  fi
  [ "$state" = "DONE" ] || [ "$state" = "RUNNING" ]
}

cmd_result() {
  local JOB_ID="$1"; shift
  local AS_JSON="false"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --repo) REPO="${2:-}"; shift 2 ;;
      --json) AS_JSON="true"; shift ;;
      *) die "unknown result argument: $1" ;;
    esac
  done
  require_repo
  require_job "$JOB_ID"

  BACKEND="$(meta_value backend)"
  BACKEND="${BACKEND:-codex}"
  # The printed id, not the cache: the cache write is best-effort, so on a job
  # directory the caller cannot write, the file holds nothing and the id exists
  # only in this output.
  local SESSION_ID
  SESSION_ID="$(extract_session_id "$BACKEND")" || true

  # stderr.log and the id the round asked for are inputs of the antigravity branch
  # only: a print timeout leaves nothing but a stderr line, and a lost session is
  # the log init id differing from resumed_session. Both are empty elsewhere.
  {
    printf '%s\n' "$CURSOR_CONTEXT_PY"
    cat <<'PY'
import json, sys

# The backend is an input, never sniffed from the event shape: Copilot's
# terminal event is `type: "result"`, the same type name Claude's stream-json
# uses with a completely different payload. Cursor shares system, assistant,
# user, and result type names with Claude, so the parser needs the backend.
log_path, session_id, as_json = sys.argv[1], sys.argv[2], sys.argv[3] == "true"
backend = sys.argv[4]
stderr_path, resumed_session = sys.argv[5], sys.argv[6]
messages, commands, reasoning, usage, denied = [], [], [], {}, []
errors = []
copilot_tools = {}
# Antigravity state. Denials and usage are known only once a result event exists,
# so None means unknown, never zero.
agent_steps, step_usage, final_result, init_id = {}, {}, None, ""
denied_known, context_lost = True, None
context_window = None
try:
    with open(log_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if backend == "antigravity":
                # The discriminator is event, not type, and every shape is checked
                # so an unexpected one is skipped and nothing is counted from it.
                kind = event.get("event") if isinstance(event, dict) else None
                payload = event.get(kind) if isinstance(kind, str) else None
                if kind == "init" and not init_id and isinstance(event.get("conversation_id"), str):
                    init_id = event["conversation_id"]
                elif kind == "step_update" and isinstance(payload, dict):
                    index, step_type = payload.get("step_index"), payload.get("step_type")
                    if step_type == "agent_response" and isinstance(index, int) and not isinstance(index, bool):
                        # Deltas fold by step_index, in log order. The answer is the
                        # last such step, never result.response, which joins every
                        # agent message of the invocation (P3).
                        delta = payload.get("text_delta")
                        agent_steps.setdefault(index, []).append(delta if isinstance(delta, str) else "")
                    elif step_type == "tool" and payload.get("tool_name") == "run_command" \
                            and payload.get("state") == "ACTIVE":
                        # agy logs no exit code for a command (EXIT7), so none is shown.
                        info = payload.get("tool_info")
                        parameters = info.get("parameters") if isinstance(info, dict) else None
                        command = parameters.get("CommandLine") if isinstance(parameters, dict) else None
                        if isinstance(command, str) and command:
                            commands.append(command)
                    # This log's own steps, never result.usage: that one is cumulative
                    # over the whole conversation (RSAME: 23989 against a step sum of 12143).
                    counters = payload.get("usage")
                    if isinstance(counters, dict):
                        for name, count in counters.items():
                            if isinstance(count, (int, float)) and not isinstance(count, bool):
                                step_usage[name] = step_usage.get(name, 0) + count
                elif kind == "result" and isinstance(payload, dict):
                    final_result = payload
                continue
            etype = event.get("type", "")
            if backend == "copilot":
                # Streaming noise: one small job produced 82 ephemeral deltas.
                if event.get("ephemeral"):
                    continue
                data = event.get("data") or {}
                if etype == "assistant.message":
                    # A tool-calling turn also carries assistant.message with
                    # empty content, so select on the phase, not on text. Claude
                    # models on 1.0.121 send no phase: there the answer is a
                    # message with text and no tool request.
                    phase = data.get("phase")
                    if data.get("content") and (phase == "final_answer" or (
                            phase is None and not data.get("toolRequests"))):
                        messages.append(data["content"])
                elif etype == "tool.execution_start":
                    copilot_tools[data.get("toolCallId")] = data.get("toolName") or ""
                    # `arguments` is an object for bash and sql, but 1.0.109's
                    # apply_patch sends raw patch text, a plain string.
                    arguments = data.get("arguments")
                    command = arguments.get("command") if isinstance(arguments, dict) else None
                    if command:
                        commands.append(command)
                elif etype == "tool.execution_complete":
                    if (data.get("error") or {}).get("code") == "denied":
                        # Typed rather than pattern-matched, and named from the
                        # matching start event.
                        denied.append(copilot_tools.get(data.get("toolCallId")) or "unknown")
                elif etype == "session.error":
                    errors.append({
                        "error_type": data.get("errorType") or "",
                        "message": data.get("message") or "",
                        "status_code": data.get("statusCode"),
                    })
                elif etype == "result":
                    # Copilot's terminal event is flat, not nested under data.
                    usage = event.get("usage") or usage
                continue
            if backend == "cursor":
                if context_window is None:
                    context_window = cursor_init_window(event)
                if etype == "thinking":
                    continue
                if etype == "assistant":
                    # One event per message. Cursor's result.result runs every
                    # message together, so the answer is the last event's text,
                    # taken literally: an empty last message is still the last.
                    blocks = (event.get("message") or {}).get("content") or []
                    messages.append("".join(
                        block.get("text") or "" for block in blocks
                        if isinstance(block, dict) and block.get("type") == "text"))
                elif etype == "tool_call":
                    # The tool kind is the one key under tool_call holding an object.
                    call = event.get("tool_call")
                    kind, body = next(((k, v) for k, v in (call.items() if isinstance(call, dict) else ())
                                       if isinstance(v, dict)), ("", {}))
                    result = body.get("result")
                    if event.get("subtype") == "started" and kind == "shellToolCall":
                        command = (body.get("args") or {}).get("command")
                        if command:
                            commands.append(command)
                    elif event.get("subtype") == "completed" and isinstance(result, dict) \
                            and "rejected" in result:
                        denied.append(kind)
                elif etype == "result":
                    # The last result's usage, never an earlier one's.
                    usage = event.get("usage") or {}
                continue
            if etype == "system" and event.get("subtype") == "permission_denied":
                # A denied tool call still leaves exit 0 behind, so without this
                # the driver reads a blocked acceptance check as a passed one.
                denied.append(event.get("tool_name") or "unknown")
                continue
            item = event.get("item") or {}
            itype = item.get("type") or item.get("item_type") or ""
            if etype == "item.completed":
                text = item.get("text") or item.get("content") or ""
                if itype == "agent_message" and text:
                    messages.append(text)
                elif itype == "reasoning" and text:
                    reasoning.append(text)
                elif itype == "command_execution":
                    commands.append(item.get("command", ""))
            elif etype == "turn.completed":
                usage = event.get("usage") or {}
            elif etype == "assistant":
                # Claude stream-json: content blocks on the assistant message.
                for block in (event.get("message") or {}).get("content") or []:
                    if block.get("type") == "text" and block.get("text"):
                        messages.append(block["text"])
                    elif block.get("type") == "tool_use":
                        arguments = block.get("input") or {}
                        commands.append(arguments.get("command") or block.get("name", ""))
            elif etype == "result":
                # Claude stream-json terminal event.
                if event.get("result"):
                    messages.append(event["result"])
                usage = event.get("usage") or usage
except FileNotFoundError:
    print("ERROR: no log.jsonl for this job", file=sys.stderr)
    sys.exit(1)

# The id the caller read out of the log, never the cache file: the cache write is
# best-effort, so on a job directory the caller cannot write it holds nothing.
session_id = sys.argv[2].strip()

if backend == "antigravity":
    if agent_steps:
        # The last step to appear, its deltas joined literally: an empty last
        # message is still the last.
        messages.append("".join(agent_steps[list(agent_steps)[-1]]))
    if final_result is not None:
        usage = {name: step_usage.get(name, 0) for name in (
            "input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")}
        actions = final_result.get("denied_actions")
        for action in actions if isinstance(actions, list) else []:
            name = action.get("display_name") if isinstance(action, dict) else None
            denied.append(name if isinstance(name, str) and name else "unknown")
        if final_result.get("status") == "ERROR":
            error = final_result.get("error")
            errors.append({
                "status_code": None,
                "error_type": "result_error",
                "message": error if isinstance(error, str) else ("" if error is None else json.dumps(error)),
            })
    else:
        denied_known = False
    try:
        with open(stderr_path, encoding="utf-8", errors="replace") as fh:
            timeout_line = next((text.rstrip("\r\n") for text in fh if "print timeout after" in text), None)
    except FileNotFoundError:
        timeout_line = None
    if timeout_line is not None:
        # A timed-out run exits 0 with status SUCCESS and partial output (TIMEOUTR);
        # this stderr line is the only trace, so the job must not read as clean.
        errors.append({"status_code": None, "error_type": "print_timeout", "message": timeout_line})
    # Measured only when the log names a session. A resume rejected before init
    # has no observed id, so nothing is reported either way.
    if resumed_session and init_id:
        context_lost = init_id != resumed_session

if as_json:
    print(json.dumps({
        "session_id": session_id,
        "agent_message": messages[-1] if messages else "",
        "commands": [c for c in commands if c],
        "permission_denied": len(denied) if denied_known else None,
        "denied_tools": sorted(set(denied)),
        "usage": usage,
        # Copilot's API failures can arrive with an empty stderr, so a JSON
        # consumer has nowhere else to see them. Present on every backend so the
        # payload shape does not vary by vendor.
        "errors": errors,
        # Measured only on an antigravity resume; null wherever it is not.
        "context_lost": context_lost,
        "context_window": context_window or None,
    }, ensure_ascii=False))
else:
    print(f"session_id: {session_id or 'unknown'}")
    if usage:
        print(f"usage: {json.dumps(usage)}")
    if commands:
        print(f"commands_run: {len(commands)}")
    for error in errors:
        status = error["status_code"]
        print(f"session_error: {error['error_type'] or 'unknown'}"
              + (f" (status {status})" if status is not None else "")
              + f": {error['message']}")
    # Always printed, including the zero: the driver needs positive evidence
    # that nothing was blocked, not merely the absence of a warning.
    if not denied_known:
        print("permission_denied: unknown (no result event; agy reports denials only when a run ends)")
    else:
        print(f"permission_denied: {len(denied)}"
              + (f" ({', '.join(sorted(set(denied)))})" if denied else ""))
    if context_lost:
        print("context_lost: true (round ran without its parent's context; resubmit with the full packet)")
    warning = cursor_context_warning(context_window)
    if warning:
        print(warning)
    if denied:
        print("WARNING: the worker was blocked from actions it attempted, so it could not")
        print("verify its own work. Treat this job as failed whatever its exit code says,")
        print("and re-run the blocked checks yourself before accepting the diff.")
    print("--- agent message ---")
    print(messages[-1] if messages else "(no agent_message found — check stderr.log)")
PY
  } | python3 - "$JOB/log.jsonl" "$SESSION_ID" "$AS_JSON" "$BACKEND" "$JOB/stderr.log" "$(meta_value resumed_session)"
}

cmd_cancel() {
  local JOB_ID="$1"; shift
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --repo) REPO="${2:-}"; shift 2 ;;
      *) die "unknown cancel argument: $1" ;;
    esac
  done
  require_repo
  require_job "$JOB_ID"
  if [ -f "$JOB/pid" ]; then
    kill_tree "$(cat "$JOB/pid")"
  fi
  touch "$JOB/cancelled"
  remove_worktree || echo "worktree kept for inspection: $JOB_ID"
  echo "cancelled: $JOB_ID"
}

# Returns rather than dies so cmd_cancel can report a kept worktree and still
# finish; $JOB and $REPO are already resolved by both callers.
remove_worktree() {
  local WT
  WT="$(meta_value worktree)"
  if [ -z "$WT" ] || [ ! -d "$WT" ]; then
    echo "no worktree: $JOB_ID"
    return 0
  fi
  if [ -n "$(git -C "$WT" status --porcelain 2>/dev/null)" ]; then
    echo "worktree has uncommitted changes: $WT" >&2
    return 1
  fi
  git -C "$REPO" worktree remove "$WT" || { echo "git worktree remove failed: $WT" >&2; return 1; }
  echo "removed worktree: $WT"
}

cmd_cleanup() {
  local JOB_ID="$1"; shift
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --repo) REPO="${2:-}"; shift 2 ;;
      *) die "unknown cleanup argument: $1" ;;
    esac
  done
  require_repo
  require_job "$JOB_ID"
  remove_worktree
}

cmd_list() {
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --repo) REPO="${2:-}"; shift 2 ;;
      *) die "unknown list argument: $1" ;;
    esac
  done
  require_repo
  local base="$REPO/$JOBS_SUBDIR"
  [ -d "$base" ] || { echo "(no jobs)"; return 0; }
  local found="false"
  for dir in "$base"/job-*; do
    [ -d "$dir" ] || continue
    found="true"
    JOB="$dir"
    printf '%-40s %s\n' "$(basename "$dir")" "$(job_state)"
  done
  [ "$found" = "true" ] || echo "(no jobs)"
}

[ "$#" -ge 1 ] || { usage; exit 2; }
COMMAND="$1"; shift
REPO="${REPO:-}"
# Set by run_cursor_max_mode; the path of Cursor's config when a run reset it.
CURSOR_MAX_MODE_RESET=""
CURSOR_MAX_MODE_OUT=""
# Working directory for the worker process: the repo, or a job's worktree.
WORKDIR="$REPO"
# Which CLI runs the job; submit and resume set it from config or parent meta.
BACKEND="codex"
# Set only for a fresh copilot job, whose session id is assigned at submit.
NEW_SESSION_ID=""

case "$COMMAND" in
  submit|resume|cancel|cleanup)
    # Before any argument is read, so nothing is created or changed. A worker
    # CLI started inside Codex's sandbox inherits it: three of the five cannot
    # start there, and the other two lose the session a fix round needs.
    # CODEX_SANDBOX_NETWORK_DISABLED is deliberately not tested: it stays set
    # in an escalated shell, so testing it would refuse every submit for a user
    # on Codex's default network-off config.
    [ -z "${CODEX_SANDBOX:-}" ] || die "$COMMAND cannot run inside the Codex sandbox: a worker CLI would inherit it and fail to start or lose its session. Run the same command again with sandbox_permissions=require_escalated. No job was created or changed."
    ;;
esac

case "$COMMAND" in
  submit) cmd_submit "$@" ;;
  status|result|resume|cancel|cleanup)
    [ "$#" -ge 1 ] || die "$COMMAND requires a jobId"
    JOB_ID_ARG="$1"; shift
    "cmd_$COMMAND" "$JOB_ID_ARG" "$@"
    ;;
  list) cmd_list "$@" ;;
  -h|--help|help) usage ;;
  *) usage; die "unknown command: $COMMAND" ;;
esac
