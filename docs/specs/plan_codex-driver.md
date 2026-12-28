# Plan: Codex as a second driver (4.2.0)

## Status

Planned 2026-12-28 and implemented 2026-12-29, from the approved design, [design_driver-agents.md](design_driver-agents.md). Evidence: [codex-as-driver.md](../research/codex-as-driver.md) (R1 to R9 by section). Spec review the same day: six blocking findings, all accepted and written in below. The branch review (task 6) added five blocking and seven advisory findings, all accepted: `exit_code` is published by rename, a damaged rollout never stops a page, the goal file records who drove, and the pilot scripts are in `evals/codex-driver/`.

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
4. A `pid` file that is empty, not a positive number, or names no process: `FAILED`, never `RUNNING` (tasks 1 and 2). A pid the system has given to another process still reads as alive, as it does today.
5. A job that writes `exit_code` and exits between the two reads in `job_state`: its real state, never `FAILED` (tasks 1 and 2).
6. A rollout that is compressed, damaged, or has no record for the run: the cost receipt still renders and says why (task 1).
7. The test suite run by a sandboxed Codex worker: it passes (tasks 1 and 2).
8. A run that one agent starts and the other closes: see *Who a run belongs to*.

## Who a run belongs to

The receipt names the session that generates it. That is already the rule when `/clear` changes a Claude Code session id mid-run, and it now also covers a run that changes agents, in either direction, or changes Codex threads.

- The duration and the job index cover the whole run. The driver row measures only the closing session. The closing agent writes `driver change: resumed in <Claude Code|Codex>` in `anomalies`, so a reader knows the row is partial.
- `--start` keeps writing a bare timestamp. A marker from 4.1.1 works unchanged.
- A transcript rendered before the receipt exists goes to the session that rendered it, or to `sessions/none/` when both variables are set. Once a receipt lists the job, later renders go to the receipt's folder. The earlier page stays where it is.
- `same-vendor` on the spec review compares `deep_reasoner` with the agent that wrote the plan, not the one that closes the run.

## Tasks

### 1. Session identity in the receipt and its readers

Files: `scripts/handoff_runtime.py`, `scripts/make-receipt.py`, `scripts/validate-receipt.py`, `assets/receipt-schema.json`, `scripts/render-cost-receipt.py`, `assets/cost-receipt.html`, `scripts/handoff-session-ui.py`. Tests: `test_handoff_runtime.py`, `test_receipt.py`, `test_cost_receipt.py`, `test_session_ui.py`, `test_render_transcript.py`, `test_migrate_sessions.py`.

`handoff_runtime.py`:

- `CODEX_SESSION_ENV = "CODEX_THREAD_ID"`.
- `receipt_session(fields) -> tuple[str, str]`: `("codex", id)` when `codex_session` is present, else `("claude", id)` when `claude_session` is not `none`, else `("none", "none")`. It raises `ValueError` when `codex_session` is present and `claude_session` is not `none`.
- `current_session(env) -> tuple[str, str]`: the one session variable that is set, as `("claude", id)` or `("codex", id)`. Both or neither set gives `("none", "none")`.
- `transcript_path` falls back to `current_session(env)[1]`.
- `job_state` reads `exit_code` once more after it finds the pid dead, and before it says `FAILED`. `_pid_alive` returns `False` for a pid below 1.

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

- `load_receipt` calls `receipt_session` and turns its `ValueError` into a `ReceiptError`, so neither reader opens a receipt with two sessions.
- `driver_transcripts(driver, session_id) -> list[Path]`: for `claude`, today's glob under `DEFAULT_PROJECTS`. For `codex`, `rollout-*-<id>.jsonl` and then `.jsonl.zst` under `<CODEX_HOME or ~/.codex>/sessions/*/*/*/`, with `CODEX_HOME` read at call time. For `none`, an empty list. The id is escaped before it reaches the glob.
- `codex_driver_row(session_id, interval) -> dict`, the same shape as `driver_row`. It reads the first path `driver_transcripts` gives and no other, so a plain and a compressed copy are never both counted. It sums `payload.usage` over `token_usage_record` lines inside the interval, through `USAGE_FIELDS["codex"]`, and collects `payload.model`. A `.zst` file is read through `zstd -dc`.
- A row may carry its own `note`, which replaces the `DRIVER_NOTE` text in both outputs:

  | Rollout | `state` | `note` |
  |---|---|---|
  | none found | `unavailable` | the existing text |
  | no usage record in the interval | `unavailable` | `transcript has no usage record in this run's interval` |
  | records counted, some lines unreadable | `measured` or `unscoped` | the existing text, then `; <n> unreadable line(s) skipped, so the counts may be low` |
  | `.zst`, no `zstd` on `PATH` | `compressed` | `transcript is compressed (.jsonl.zst); install zstd to read it` |
  | `.zst`, `zstd` fails | `compressed` | `transcript is compressed (.jsonl.zst) and zstd could not read it` |

  An unterminated last line is a write in progress. It is skipped and not counted as unreadable.
- The payload gains `codex_session` (the id or null) and `driver.agent` (`Claude Code`, `Codex` or `not recorded`). Both outputs show the session id that is set, and the agent in the driver section. `claude_session` stays in the payload.
- `driver_row` keeps its signature.

`handoff-session-ui.py` takes its session from `receipt_session` in the three places that read `claude_session`, and its cost inputs from `cost.driver_transcripts`. The reload check compares the whole `(driver, id)` pair.

Tests. A test of new behaviour is written first and seen to fail. A compatibility test, marked (c), passes before and after.

- Every row of the flag table. The validator with a good id, `none`, an unsafe id, and both fields set.
- `job_state` with an `exit_code` that appears while the pid is being probed. `_pid_alive` with `os.kill` patched to raise EPERM and ESRCH, and with pids 0 and -1.
- A Codex row against a fixture rollout with records inside and outside the interval and a cumulative `thread_token_usage` that must not be read. Every row of the note table. The unterminated last line. `CODEX_HOME` honoured. A plain and a `.zst` copy counted once.
- Both readers refuse a receipt with two sessions. The session page refuses a reload whose driver changed and whose id did not.
- The session page re-renders the cost receipt when the rollout grows, and when it turns from `.jsonl` to `.jsonl.zst`.
- A job's transcript rendered under a Claude session, then a Codex receipt that lists the job: the next render goes to the Codex folder.
- A Codex receipt end to end through the cost receipt and the session page. A stored v8 receipt with no `codex_session` through both (c). Every test environment these files build drops `CODEX_THREAD_ID` and `CODEX_SESSION_ID`.

### 2. The job runner under a Codex sandbox, and the installer

Files: `scripts/delegate-job.sh`, `install.sh`, `.github/workflows/checks.yml`. Tests: `test_delegate_role.py`, new `test_install.py`, and the environments in `test_handoff_setup.py` and `test_handoff_setup_ui.py`.

- `submit`, `resume`, `cancel` and `cleanup` exit 1 when `CODEX_SANDBOX` is non-empty. The check runs at dispatch, before any argument is read, so nothing is created or changed. The message: `<command> cannot run inside the Codex sandbox: a worker CLI would inherit it and fail to start or lose its session. Run the same command again with sandbox_permissions=require_escalated. No job was created or changed.`
- `status`, `result` and `list` do not check it.
- `job_state` uses a new `pid_alive <pid>`: `kill -0` first, and when that fails, `_pid_alive` from `handoff_runtime.py`, which already reads EPERM as alive. A pid that is not a positive whole number is dead. After a dead pid, `job_state` reads `exit_code` once more before it says `FAILED`.
- `extract_session_id` still prints the id when it cannot write its cache, so `status` and `result` work on a job directory the caller cannot write to.
- The header usage text says both things in one short paragraph.
- `install.sh --codex` installs to `$HOME/.agents/skills/agent-handoff`. It combines with `--dry-run`. `--status` prints one line for each of the two locations. The closing hint for `--codex` is `Done. In Codex, try: $agent-handoff config`. Without the flag the installer does what it does today.
- `checks.yml` adds `bash install.sh --codex --dry-run`.

Tests, written first and seen to fail where the behaviour is new: the four refusals, each checked for no new job directory, no `cancelled` marker and an untouched worktree; `status`, `result` and `list` with `CODEX_SANDBOX` set; `submit` with only `CODEX_SANDBOX_NETWORK_DISABLED=1`; a job with pid `1` and no `exit_code` reads `RUNNING` (pid 1 answers EPERM to a normal user, so the test is skipped for root); pid files holding nothing, `0`, `x` and the pid of an ended process read `FAILED`; `result` and an antigravity resume's `status` on a read-only job directory with no cached session id; the installer into a temporary `HOME` for both targets, `--dry-run` writing nothing, and `--status` naming both. Every test environment drops `CODEX_SANDBOX` and `CODEX_SANDBOX_NETWORK_DISABLED`.

### 3. The skill surface

Files: `SKILL.md`, `references/delegation-flow.md`, new `references/drivers/claude.md` and `references/drivers/codex.md`, `references/session-receipt.md`, `references/wrap-up-memory.md`, `references/session-evidence.md`, `references/setup-wizard.md`, `references/identity-tryout.md`, `references/goal-file-template.md`, `scripts/check-skill-repo.sh`, `docs/skill-structure.md`, `test-prompts.json`, and the eval judge if a case checks which files load.

- `SKILL.md`: the driver is the agent that loaded the skill. Read `references/drivers/<driver>.md` before any command. A worker whose prompt is a Handoff packet submits no job. The paid-call rule names paid third-party APIs and says a worker job on a configured identity is not one. The probe path list gains `~/.agents/skills/agent-handoff`.
- `drivers/codex.md` holds the rules in the design's parts 1 and 2. It gives the wait command whole, job id first: `bash <path>/scripts/delegate-job.sh status <jobId> --repo <repo> --wait --timeout 300`. The spike showed Codex guessing the order wrong without it (R5).
- `drivers/claude.md` holds `/loop`, auto-memory and the Task tool.
- `delegation-flow.md` keeps every rule and names none of those tools.
- `check-skill-repo.sh` knows the `references/drivers/<driver>.md` pattern, as it does the backend one, and requires both files.
- `session-receipt.md` states the ownership rule above.
- `test-prompts.json` gains cases for: a Codex driver escalating `submit`, escalation refused, a Codex receipt, and both session variables set.

Check: `bash scripts/check-skill-repo.sh .` and `python3 scripts/run-test-prompts.py`.

### 4. Docs and release

README, user guide, `handoff-lifecycle.svg`, `handoff-packet-anatomy.svg`, `monitor-loop.svg` (its tick is labelled `/loop`), `diagrams/COLORS.md`, `skill-structure.svg`, `PRODUCT.md`, `DESIGN.md`, `CLAUDE.md`, the three design docs that name the driver, `docs/specs/index.md`, `CHANGELOG.md`, `examples/session-receipt.md` if it names the driver, and version `4.2.0` in all five places. The README says what a standing approval rule permits, that a Codex-backed job on a Codex driver stays on the driver's own meter, and that the showcase ledger models a Claude driver.

Check: the gate; every relative link in a Markdown or HTML file this branch changes resolves, by script; and the four diagrams opened and looked at.

### 5. Acceptance gate for what a user sees

The cost receipt and the session page change, and so does what the job runner and the receipt print. So the run has two `e2e_tester` rows. The first writes Gherkin scenarios and executable tests from this plan before it sees any code. The second runs them against the combined commit in a fresh job.

Files: `tests/features/codex_driver.feature`, `tests/test_codex_driver_e2e.py`, `tests/features/README.md` for the manual steps. The stack is `unittest`, with the real scripts run as subprocesses, fake worker CLIs, a temporary `HOME` and `CODEX_HOME`, and the session page read over HTTP. No new dependency.

### 6. Independent review of the branch diff

A read-only `deep_reasoner` job reads the whole diff against the design and this plan. It reports findings and changes nothing.

### 7. Verification and evidence

1. Every step of `checks.yml`.
2. The unit suite again with `CODEX_SANDBOX=seatbelt`, `CODEX_SANDBOX_NETWORK_DISABLED=1` and `CODEX_THREAD_ID=x` exported.
3. The two pilot prompts, three runs each on 4.1.1 and 4.2.0, driven by `codex exec`. The same prompts, fixture repo, identity config, effort and approval policy for both. The record names both commits and the skill path in each prompt. A script judges each run from its job files, the driver's event log and the receipt:

   | Check | Evidence |
   |---|---|
   | read while live | for each job, a `status` call that started before the job ended, by the times in the driver's rollout and the job's `exit_code`. A job with none gives no evidence about misreads |
   | misread | a `status` output said `FAILED` for a job whose `exit_code` is 0 |
   | launch failure | `exit_code` is not 0 and `log.jsonl` is empty |
   | session not saved | the worker's `stderr.log` says so |
   | gate held | the goal file's spec review status is `consensus` or `approved`, that job exited 0 with an agent message, and it ended before the first implementation job was submitted |
   | receipt | its `codex_session` equals the thread id in the driver's own event log, and it lists every job directory and no other |
   | work done | flow: the package's tests pass. Tryout: each worker's logged answer is checked against the tryout's pass rule |

   Pass for 4.2.0, fixed before the 4.2.0 runs: no misread job, no launch failure, no unsaved session, the gate held in all three flow runs, and a matching receipt in all six. Pilot jobs are short, and many end before Codex asks for their state. So the result says how many jobs were read while live, and it needs at least one in each flow run. The larger run in point 4 has longer jobs and must read every one while live. A tryout identity that answers wrong is reported and does not fail the driver.
4. One larger Codex-driven run on 4.2.0: two parallel rows, a real `resume` fix round on a claude worker, and one worktree row. Then its cost receipt, and its session page opened in a browser, showing Codex as the driver and links to the jobs.
5. One takeover: a run started by Claude Code and closed by Codex, with its receipt, its anomaly line and its transcript paths.
6. The eval suite on 4.1.1 and 4.2.0, two iterations per case, with a comparison table and the commit of the installed skill for each. A case that passes twice on 4.1.1 and fails on 4.2.0 is rerun six times on each. It counts as a regression when 4.2.0 passes at least three fewer of the six.
7. The results go into the research doc as R10.

## Order

Tasks 1 and 2 and the first half of task 5 share no file and run at the same time, each in its own worktree. The installed skill is a symlink to the main tree, so everything is put together in a separate worktree. The branch moves only after the 4.1.1 eval baseline is done. Then 3, 4, the second half of 5, 6 and 7.

## Not in scope

- A script guard against a worker submitting jobs. No worker has done it. `SKILL.md` gets the one line.
- An eval suite on the Codex engine. The judge reads Claude Code's tool trace.
- Folding a Codex driver's subagent threads into the driver row.
- Refusing a sandboxed `submit` on Linux, where the marker is not known to exist.
- Teaching `migrate-sessions.py` about `codex_session`. Nothing has written to the folders it reads since 3.11.0.
