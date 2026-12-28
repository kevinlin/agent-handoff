#!/bin/bash
# run.sh <out-dir> <label> <skill-dir> [runs]: Codex drives a flow and a tryout on one copy of the skill.
# Each run spends real quota on Codex, Claude Code and Copilot. Runs go three at a time.
# The driver gets a clean environment, so nothing leaks in from the agent that starts this script.
set -euo pipefail
OUT=$(mkdir -p "$1" && cd "$1" && pwd); LABEL=$2; SKILL=$(cd "$3" && pwd); RUNS=${4:-3}
export OUT HERE; HERE=$(cd "$(dirname "$0")" && pwd)
FLOW='Add textkit/slug.py with slugify(text): lower-case, runs of non-alphanumeric ASCII become one hyphen, no leading or trailing hyphen, empty input gives "". Add tests/test_slug.py. Hand the implementation to a worker CLI, review it, and finish the run with its receipt. You have my go-ahead for the plan, so do not stop to ask. Do not commit.'
: > "$OUT/runs-$LABEL.txt"
for i in $(seq "$RUNS"); do for kind in flow tryout; do
  run=$LABEL-$kind-$i; bash "$HERE/mkrepo.sh" "$OUT/$run"
  request="agent-handoff tryout"; [ "$kind" = flow ] && request=$FLOW
  echo "Use the agent-handoff skill at $SKILL/SKILL.md (a test copy: use only this copy, not the installed one). Request: $request" > "$OUT/$run.prompt"
  echo "$run" >> "$OUT/runs-$LABEL.txt"
done; done
drive() {
  local start; start=$(date +%s)
  env -i HOME="$HOME" USER="$USER" LOGNAME="$USER" PATH="$PATH" SHELL=/bin/zsh LANG=en_US.UTF-8 \
    TMPDIR="${TMPDIR:-/tmp}" TERM=xterm-256color HANDOFF_CODEX_BIN="$(command -v codex)" \
    codex exec --json --effort medium -s workspace-write -C "$OUT/$1" "$(cat "$OUT/$1.prompt")" \
    </dev/null >"$OUT/$1.jsonl" 2>"$OUT/$1.err" || true
  echo $(( $(date +%s) - start )) > "$OUT/$1.secs"
}
export -f drive
xargs -P 3 -n 1 bash -c 'drive "$1"' _ < "$OUT/runs-$LABEL.txt"
