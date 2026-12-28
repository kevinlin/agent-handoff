# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

`agent-handoff` (Handoff) is an **Agent Skill**, not an application. There is nothing to build or serve. The deliverable is a directory that gets copied into `~/.claude/skills/agent-handoff` by `install.sh`, plus Python/Bash helper scripts the skill invokes at runtime.

Consequence: prose files (`SKILL.md`, `README.md`, `references/*.md`) are **product surface**, gated by CI the same way code is. Editing them can break `check-skill-repo.sh`.

## Commands

```bash
python3 -m unittest discover -s tests          # unit suite
python3 -m unittest tests.test_handoff_config  # one module
python3 -m unittest tests.test_handoff_config.ClassName.test_name  # one test
node --test tests/test_transcript_viewer.mjs   # transcript viewer (JS) tests

bash scripts/check-skill-repo.sh .             # publish-readiness gate (required files, triggers, skill-surface budgets and reachability, secret scan)
python3 scripts/run-test-prompts.py            # static validation of test-prompts.json
bash install.sh --dry-run                      # install without writing (--codex for ~/.agents/skills)
```

Ledger reproducibility check (CI asserts no diff):

```bash
SOURCE_DATE_EPOCH=1782921600 python3 scripts/showcase-cost-ledger.py --markdown
git diff --exit-code -- examples/showcase-cost-ledger.json
```

Receipt roundtrip, in a scratch repo holding one fixture job (the generator refuses a window with no job, and `--start --repo .` would reset this repo's own run):

```bash
repo="$(mktemp -d)"
python3 scripts/make-receipt.py --start --repo "$repo"    # stamps .handoff/session-start
job="$repo/.handoff/jobs/job-ci-roundtrip"; mkdir -p "$job"
printf 'backend=codex\nsubmitted_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$job/meta"
echo 0 > "$job/exit_code"
python3 scripts/make-receipt.py --repo "$repo" --phase review --claude-session x \
  --checks "ci" --codex-jobs 1 \
  --scope project --config-source project --roles-used '[]' --no-save \
  | python3 scripts/validate-receipt.py -
```

E2E verdict check:

```bash
python3 scripts/validate-verdict.py .handoff/e2e/<jobId>/verdict.json
```

`.github/workflows/checks.yml` runs all of the above except the verdict check, plus a syntax step (`bash -n` on the shell scripts, `python3 -m py_compile` on every script); run it locally before pushing.

Evals: `bash evals/run-evals.sh` (suite in `evals/eval.yaml`, cases in `evals/cases/`). It strips `ANTHROPIC_*`/`CLAUDE_CODE_*` because it starts nested `claude` sessions, and it measures the installed skill at `~/.claude/skills/agent-handoff`, so that path must point at (or be a fresh copy of) this working tree.

## Architecture

**One flow.** `SKILL.md` is the router; `references/delegation-flow.md` is the flow it loads — six phases (preflight, plan and split, delegate, monitor, full review, wrap up) — the arbiter protocols sit in `references/arbitration.md`, and the rules for a row whose result is not a text diff (evidence review, long commands, paid calls) sit in `references/artefact-rows.md`, which loads only when a run has such a row. `docs/skill-structure.md` has the layer map. The agent that loaded the skill drives, Claude Code or Codex, and `references/drivers/<driver>.md` holds what differs between the two (`docs/specs/design_driver-agents.md`). A worker CLI executes delegated work on the identity's configured backend — `codex`, `claude`, `copilot`, `cursor`, or `antigravity` — each on its own meter.

A run that delegated at least one job terminates in a **Handoff Session Receipt** (schema v8, `assets/receipt-schema.json`); `make-receipt.py` refuses one for a window that holds no job. It carries five job counts, one per backend — `codex_jobs`, `cc_jobs`, `copilot_jobs`, `cursor_jobs`, `antigravity_jobs` — with matching `*_job_durations`; a copilot, cursor, or antigravity job is never folded into another count. Receipt fields must be generated, never hand-typed: `make-receipt.py` refuses invalid output; `validate-receipt.py` re-checks written receipts. The driving session is `claude_session` from `CLAUDE_CODE_SESSION_ID`, or the optional `codex_session` from `CODEX_THREAD_ID` with `claude_session: none`; read it with `handoff_runtime.receipt_session`, never from one field. All of a session's evidence lives in `.handoff/sessions/<date>_<session id>/`, with the run stamp in each file name because one session can hold several runs. `make-receipt.py` also saves the run's `goal.md` there as `goal-<stamp>.md`, but only when the goal file's recorded job ids (Tasks `jobId` column, Spec Review rounds, Arbitration rulings) name a job the receipt indexes. The date only sorts the listing: the session id is the key, and a folder keeps the date it was created with. `handoff_runtime.py` owns those paths (`session_path`, `transcript_path`), so no caller derives one itself. `scripts/migrate-sessions.py` moves a pre-3.11 repo. In `roles_used`, an entry's `host` is the CLI that executed the role — unrelated to the skill's own host.

**Identity layer.** Five identities, each a `backend + model + effort` triple, freely mixed across five vendors (`claude`, `codex`, `copilot`, `cursor`, `antigravity`). Three core — `deep_reasoner`, `fast_worker`, `arbiter` — plus two optional: `e2e_tester`, written when setup runs `--with-e2e`, and `operator`, written with `--with-operator`. A config carrying just the core three is complete. `e2e_specifier` and `e2e_verifier` were retired in 4.0.0: their sections load as unowned bytes, every command prints a notice, and setup apply migrates them into `e2e_tester`. Values live *only* in `.handoff/config.toml` (project) or `~/.config/handoff/config.toml` (global), never in prompts or docs. Resolution order: session override → project → global → built-in defaults, merged per field. Schema in `docs/specs/design_agent-identities-and-config.md`.

- `scripts/handoff-config.py` — pure read/write/resolve engine. It owns the bare identity sections (`[deep_reasoner]` and the other four) and `[review]`, and it re-emits pre-3.9.2 `hosts.claude_code.identities.*` headers bare on the next write. It still preserves comments and unknown sections, including stale `[routing]` and `hosts.codex.*` blocks and retired identity sections, byte-for-byte. `read_retired` parses a retired section, and only setup calls it.
- `scripts/handoff-setup.py` — the plan/preview/apply/smoke/rollback/uninstall engine. All writes are atomic with backups. Apply is the migration for retired identity sections: it drops them, fills `e2e_tester` from the old specifier, and removes their generated agent files.
- `scripts/handoff-setup-ui.py` — localhost-only single-page wizard; delegates every preview and write to `handoff-setup.py`. Model and effort lists come from probing the local CLIs (`model/list`, `claude --help`), never from hardcoded guesses. Copilot has no catalog at its CLI surface, so its models are read from the account's entitlement API with the bearer `gh auth token` returns; each model carries the efforts it accepts. No catalogue means no Copilot model offered, never a typed fallback, and `validate_copilot_pair` runs on smoke only. Cursor models come from `cursor-agent models` at page load, narrowed to the slugs Cursor's model API (`AvailableModels`, called with the user's Cursor token from `CURSOR_AUTH_TOKEN`, the macOS keychain or Linux `auth.json`, never logged) says run without Max Mode; its effort is always `model`. A configured Cursor slug missing from the catalogue remains visible but smoke refuses it before a paid read-only run; one that requires Max Mode is shown but cannot be applied. Antigravity models come from `agy --output-format json models` at page load; its effort is always `model`. A configured Antigravity id missing from the catalogue remains visible, marked, and smoke refuses it before its one real run.

**Runtime primitives.**

- `scripts/delegate-job.sh` — wraps `codex exec --json`, `claude --print --output-format stream-json`, `copilot -p --output-format json`, `cursor-agent -p --output-format stream-json`, and `agy -p --output-format stream-json` as durable background jobs under `<repo>/.handoff/jobs/<jobId>/`. Subcommands: `submit|status|result|resume|cancel|cleanup|list`. `--role` resolves backend/model/effort from config; a per-job `--backend` contradicting a named role is refused. On copilot, the binary is identified by its `--version` string because AWS Copilot CLI shares the name, the session id is assigned at submit, the session-sync opt-out is read from `--help` at submit and resume (`--sync-session=off`, or `--no-remote --no-remote-export` before 1.0.103; a CLI listing neither is refused), and `--read-only` means `--mode plan`, never `--allow-all-tools`. On cursor, the binary is `cursor-agent` (never `cursor`, the IDE launcher), effort is always `model` because the slug carries it, both postures run in Cursor's force mode, and `--read-only` means `--mode plan`. Every cursor line passes `--model` with a plain slug, fix rounds included: a run without one uses Cursor's saved selection, which can be its 1M (Max Mode) context, and the bracket form is refused for the same reason. `status` and `result` report `context_window` from `init.model`. Before every cursor submit, resume and smoke run, `scripts/cursor-max-mode.py off` turns Cursor's saved `maxMode` off in `cli-config.json` when it is `true` (meta records `cursor_max_mode_reset`): one run on a slug that requires Max Mode saves it, and Cursor then runs every later slug in Max Mode. That flag is the only Cursor configuration Handoff writes. On antigravity, the binary is `agy` (never `antigravity`, the IDE launcher), identified by a `--help` output that lists both `--conversation` and `--dangerously-skip-permissions`; effort is always `model` because the model id carries it, and an empty or `auto` model is refused; both postures pass `--dangerously-skip-permissions`, `--read-only` means `--mode plan` and never carries that flag, and every job pins `--print-timeout 0s`. A resume passes the model and posture again, records `resumed_session`, and reports `context_lost` when `agy` started a new conversation. `submit`, `resume`, `cancel` and `cleanup` refuse when `CODEX_SANDBOX` is set, because a worker started inside Codex's sandbox inherits it; `CODEX_SANDBOX_NETWORK_DISABLED` stays set outside the sandbox and must not be tested. `submit --worktree` runs the job in a worktree pinned to an immutable base SHA; `--repo` is always the main repo, never a worktree.
- `scripts/goal-sync.py` — hash-checked read/write for `.handoff/goal.md`, so the Phase 3 monitor loop and the driver cannot silently clobber each other.
- `scripts/handoff_runtime.py` — `clean_claude_env()`, stripping `ANTHROPIC_*`/`CLAUDE_CODE_*` before spawning a child CLI so it authenticates like a fresh terminal. Any new script that spawns a `claude` should use it. The copilot, cursor, and antigravity branches deliberately do not: Copilot authenticates through `gh auth` and `~/.copilot`; Cursor and Antigravity use their own CLI sign-ins. None needs the Claude environment variables.

## Conventions that CI enforces

- Adding a top-level doc means updating both the doc and `check-skill-repo.sh`'s required-file list.
- **Version strings appear in several places** — `SKILL.md` frontmatter, the README badge, `CHANGELOG.md`, the user guide header, `docs/skill-structure.svg`. Bump them together.
- Tests that run `delegate-job.sh` or `make-receipt.py` must drop `CODEX_SANDBOX`, `CODEX_THREAD_ID` and `CLAUDE_CODE_SESSION_ID` from the environment, or the suite fails inside a worker or a driver session.
- A new file under `references/` must be named in `SKILL.md` and in `docs/skill-structure.md`; `check-skill-repo.sh` fails when it is not.
- Risky command text (a hard Git reset, `rm -rf`, `--force`) in docs is scanned. `check-skill-repo.sh` warns; `run-test-prompts.py` requires such text to sit in a `must_not` list. Use the `# risk-ok:` marker for genuine detection patterns.
- Don't fabricate token savings. The cost numbers are a workload *pressure model*, not billing telemetry. Report verifiable behavior instead: which work ran on the Codex subscription, job and fix-round counts, the full diff reviewed against acceptance criteria, checks passed.

## Changing the workflow itself

`references/skill-change-gate.md` is the gate: change one dimension at a time (planning, the split decision, delegation, monitoring, review, permissions, reporting), validate against test prompts or a real miniloop, and keep the change only when repo evidence improves. Don't let one agent be both sole maker and sole judge on high-risk changes.

## Agent output

DO NOT send optional commentary. Answer only what was asked — no preamble, no unsolicited suggestions, no closing remarks.
