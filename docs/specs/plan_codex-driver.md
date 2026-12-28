# Plan: Codex as a second driver (4.2.0)

## Status

Planned 2026-12-28 from the approved design, [design_driver-agents.md](design_driver-agents.md). Evidence: [codex-as-driver.md](../research/codex-as-driver.md) (R1 to R9 by section).

**Goal:** Codex can load the skill and drive a whole run with the same jobs, gates and receipt as Claude Code. A Claude-driven run behaves as it does on 4.1.1.

**Approach:** the scripts handle what a script can detect (the sandbox, liveness, the session id). Two short driver files hold what differs in tools. The flow stays one file.

## Constraints on every task

- Receipt schema stays `8` and config schema stays `2`. Every stored v8 receipt still validates and still opens in the cost receipt and the session page.
- `CODEX_SANDBOX` is the only variable that marks a sandboxed shell. `CODEX_SANDBOX_NETWORK_DISABLED=1` stays set in an escalated shell (R2) and must never cause a refusal.
- The Codex thread id comes from `CODEX_THREAD_ID`.
- No new dependency. The Python scripts run on the standard library, and `zstd` is used only when it is on `PATH`.
- No existing test is deleted or loosened.
- `SKILL.md` body at most 900 words, description at most 1,024 characters.
- The new tagline, exactly: `Claude Code or Codex decides, a worker CLI executes — every handoff leaves a receipt.`

## Inputs that would hurt if missed

Each line has a test in the task named.

1. An escalated shell on Codex's default network-off config: `submit` must go through (task 2).
2. Both session variables set: no receipt is written, and the message names both flags (task 1).
3. A stored v8 receipt with no `codex_session`: it opens as before (task 1).
4. An empty or stale `pid` file: `FAILED`, never `RUNNING` (task 2).
5. A rollout that is compressed with no `zstd`, or has a damaged line: the cost receipt still renders and says why (task 1).
6. The test suite run by a sandboxed Codex worker: it passes (tasks 1 and 2).

## Tasks

### 1. Session identity in the receipt and its readers

Files: `scripts/handoff_runtime.py`, `scripts/make-receipt.py`, `scripts/validate-receipt.py`, `assets/receipt-schema.json`, `scripts/render-cost-receipt.py`, `assets/cost-receipt.html`, `scripts/handoff-session-ui.py`. Tests: `test_handoff_runtime.py`, `test_receipt.py`, `test_cost_receipt.py`, `test_session_ui.py`, `test_render_transcript.py`, `test_migrate_sessions.py`.

`handoff_runtime.py`:

- `CODEX_SESSION_ENV = "CODEX_THREAD_ID"`.
- `receipt_session(fields) -> tuple[str, str]`: `("codex", id)` when `codex_session` is present, else `("claude", id)` when `claude_session` is not `none`, else `("none", "none")`.
- `current_session(env) -> tuple[str, str]`: the one session variable that is set, as `("claude", id)` or `("codex", id)`. Both or neither set gives `("none", "none")`.
- `transcript_path` falls back to `current_session(env)[1]`.

`make-receipt.py` gets `--codex-session ID` and `resolve_session(claude_flag, codex_flag, env)`, which returns `((driver, id), None)` or `(None, failure)`:

| `--claude-session` | `--codex-session` | Claude var | Codex var | Result |
|---|---|---|---|---|
| omitted | omitted | set | unset | claude |
| omitted | omitted | unset | set | codex |
| omitted | omitted | set | set | refuse: name both ids and both flags |
| omitted | omitted | unset | unset | refuse, as today |
| an id | omitted | any | any | claude, that id |
| `none` | omitted | unset | unset | none |
| `none` | omitted | either set | | refuse: omit the flag |
| omitted | an id | any | any | codex, that id |
| omitted | `none` | any | any | refuse: give an id |
| given | given | any | any | refuse: at most one |

A Codex run's receipt has `claude_session: none` and, on the next line, `codex_session: <id>`. Any other receipt has no `codex_session` line.

`validate-receipt.py` and the JSON schema accept `codex_session` as an optional field. It must fully match `SESSION_ID`, must not be `none`, and requires `claude_session: none`.

`render-cost-receipt.py`:

- `driver_transcripts(driver, session_id) -> list[Path]`: for `claude`, today's glob under `DEFAULT_PROJECTS`. For `codex`, `rollout-*-<id>.jsonl` and then `.jsonl.zst` under `<CODEX_HOME or ~/.codex>/sessions/*/*/*/`, with `CODEX_HOME` read at call time. For `none`, an empty list. The id is escaped before it reaches the glob.
- `codex_driver_row(session_id, interval) -> dict`, the same shape as `driver_row`. It sums `payload.usage` over `token_usage_record` lines inside the interval, through `USAGE_FIELDS["codex"]`, and collects `payload.model`. A line that is not JSON is skipped. States: `measured`, `unscoped`, `unavailable`, and the new `compressed`.
- A `.zst` file is read through `zstd -dc`. With no `zstd` on `PATH`, or a failed decompression, the state is `compressed`, and its note says: `transcript is compressed (.jsonl.zst) and could not be read; install zstd`.
- The payload gains `codex_session` (the id or null) and `driver.agent` (`Claude Code`, `Codex` or `not recorded`). Both outputs show the session id that is set, and the agent in the driver section. `claude_session` stays in the payload.
- `driver_row` keeps its signature.

`handoff-session-ui.py` takes its session id from `receipt_session` in the three places that read `claude_session`, and its cost inputs from `cost.driver_transcripts`.

Tests, each written to fail first: every row of the table above; the validator with a good id, `none`, an unsafe id, and both fields set; a Codex row against a fixture rollout with records inside and outside the interval and one damaged line; `CODEX_HOME` honoured; a `.zst` rollout with a fake `zstd` on `PATH` and with none; a Codex receipt end to end through the cost receipt and the session page; a stored v8 receipt with no `codex_session` through both. Every test environment these files build drops `CODEX_THREAD_ID` and `CODEX_SESSION_ID`.

### 2. The job runner under a Codex sandbox, and the installer

Files: `scripts/delegate-job.sh`, `install.sh`, `.github/workflows/checks.yml`. Tests: `test_delegate_role.py`, new `test_install.py`, and the environments in `test_handoff_setup.py` and `test_handoff_setup_ui.py`.

- `submit`, `resume`, `cancel` and `cleanup` exit 1 when `CODEX_SANDBOX` is non-empty. The check runs at dispatch, before any argument is read, so nothing is created or changed. The message: `<command> cannot run inside the Codex sandbox: a worker CLI would inherit it and fail to start or lose its session. Run the same command again with sandbox_permissions=require_escalated. No job was created or changed.`
- `status`, `result` and `list` do not check it.
- `job_state` uses a new `pid_alive <pid>`: `kill -0` first, and when that fails, `_pid_alive` from `handoff_runtime.py`, which already reads EPERM as alive. An empty or non-numeric pid is dead.
- The header usage text says both things in one short paragraph.
- `install.sh --codex` installs to `$HOME/.agents/skills/agent-handoff`. It combines with `--dry-run`. `--status` prints one line for each of the two locations. The closing hint for `--codex` is `Done. In Codex, try: $agent-handoff config`. Without the flag the installer does what it does today.
- `checks.yml` adds `bash install.sh --codex --dry-run`.

Tests, each written to fail first: the four refusals, each checked for no new job directory, no `cancelled` marker and an untouched worktree; `status`, `result` and `list` with `CODEX_SANDBOX` set; `submit` with only `CODEX_SANDBOX_NETWORK_DISABLED=1`; a job with pid `1` and no `exit_code` reads `RUNNING` (pid 1 answers EPERM to a normal user); an empty pid file and a dead pid read `FAILED`; the installer into a temporary `HOME` for both targets, `--dry-run` writing nothing, and `--status` naming both. Every test environment drops `CODEX_SANDBOX` and `CODEX_SANDBOX_NETWORK_DISABLED`.

### 3. The skill surface

Files: `SKILL.md`, `references/delegation-flow.md`, new `references/drivers/claude.md` and `references/drivers/codex.md`, `references/session-receipt.md`, `references/wrap-up-memory.md`, `references/session-evidence.md`, `references/setup-wizard.md`, `references/identity-tryout.md`, `references/goal-file-template.md`, `scripts/check-skill-repo.sh`, `docs/skill-structure.md`, `test-prompts.json`, and the eval judge if a case checks which files load.

- `SKILL.md`: the driver is the agent that loaded the skill. Read `references/drivers/<driver>.md` before any command. A worker whose prompt is a Handoff packet submits no job. The paid-call rule names paid third-party APIs and says a worker job on a configured identity is not one. The probe path list gains `~/.agents/skills/agent-handoff`.
- `drivers/codex.md` holds the rules in the design's parts 1 and 2. It gives the wait command whole, job id first: `bash <path>/scripts/delegate-job.sh status <jobId> --repo <repo> --wait --timeout 300`. The spike showed Codex guessing the order wrong without it (R5).
- `drivers/claude.md` holds `/loop`, auto-memory and the Task tool.
- `delegation-flow.md` keeps every rule and names none of those tools.
- `check-skill-repo.sh` knows the `references/drivers/<driver>.md` pattern, as it does the backend one, and requires both files.
- `test-prompts.json` gains cases for: a Codex driver escalating `submit`, escalation refused, a Codex receipt, and both session variables set.

Check: `bash scripts/check-skill-repo.sh .` and `python3 scripts/run-test-prompts.py`.

### 4. Docs and release

README, user guide, `handoff-lifecycle.svg`, `handoff-packet-anatomy.svg`, `skill-structure.svg`, `PRODUCT.md`, `DESIGN.md`, `CLAUDE.md`, the three design docs that name the driver, `docs/specs/index.md`, `CHANGELOG.md`, `examples/session-receipt.md` if it names the driver, and version `4.2.0` in all five places. The README says what a standing approval rule permits, that a Codex-backed job on a Codex driver stays on the driver's own meter, and that the showcase ledger models a Claude driver.

Check: the gate, no dead links, and the three diagrams opened and looked at.

### 5. Independent review of the branch diff

A read-only `deep_reasoner` job reads the whole diff against the design and this plan. It reports findings and changes nothing.

### 6. Verification and evidence

1. Every step of `checks.yml`.
2. The unit suite again with `CODEX_SANDBOX=seatbelt`, `CODEX_SANDBOX_NETWORK_DISABLED=1` and `CODEX_THREAD_ID=x` exported.
3. The two pilot prompts, three runs each on 4.1.1 and 4.2.0, driven by `codex exec`. A script counts, for each run: live jobs a `status` call reported as `FAILED` that later wrote `exit_code` 0, jobs that died at launch, whether the first implementation job was submitted after the spec review ended, and the receipt's session fields. Pass for 4.2.0: no misread job, no launch death and a `codex_session` in all six runs. The spec review ends first in all three flow runs.
4. One larger Codex-driven run on 4.2.0: two parallel rows, a real `resume` fix round on a claude worker, one worktree row, then the cost receipt and the session page from that run.
5. The eval suite on 4.1.1 and 4.2.0, two iterations per case, with a comparison table. A case that passes both times on 4.1.1 and fails on 4.2.0 is rerun six times on each before it counts.
6. The results go into the research doc as R10.

## Order

Tasks 1 and 2 touch no common file and run at the same time, each in its own worktree. Task 3 waits for the 4.1.1 eval baseline, because the installed skill is a symlink to this tree. Then 4, 5 and 6.

## Not in scope

- A script guard against a worker submitting jobs. No worker has done it. `SKILL.md` gets the one line.
- An eval suite on the Codex engine. The judge reads Claude Code's tool trace.
- Folding a Codex driver's subagent threads into the driver row.
- Refusing a sandboxed `submit` on Linux, where the marker is not known to exist.
