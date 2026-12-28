# Driver agents: Claude Code and Codex

## Status

Approved 2026-12-28 and implemented in 4.2.0. The implementation plan is [plan_codex-driver.md](plan_codex-driver.md). Evidence is in [codex-as-driver.md](../research/codex-as-driver.md), cited below as R1 to R9 by section. R10 has the results on 4.2.0.

## Context

The driver plans, splits, delegates, monitors and reviews a run. Until now it had to be Claude Code. Codex has no supported way to run the flow. It already finds the skill through `~/.agents/skills` and will try to drive it. On 4.1.1 that goes wrong quietly. Codex reads healthy jobs as failed, and in the pilot it wrote off the plan review while the review was still running (R9).

Before 3.0.0 there was a Codex-driven flow, "Direction A". It was a different product: Codex did the implementation, and one long Claude session planned and polished. This design does not bring it back. There is one flow, and either agent can drive it.

### Goals

- Codex drives every command of the skill: the flow, `resume`, `config`, `tryout`, and the evidence commands.
- A Codex-driven run has the same jobs, gates, caps and receipt as a Claude-driven one.
- A Claude-driven run behaves as it does today.

### Not goals

- **A config per driver.** One `.handoff/config.toml` serves both. A user who wants different backends when Codex drives changes the config.
- **Generated Codex agents, or a routing block in `AGENTS.md`.** Setup keeps generating `handoff-*` agents for Claude Code only. They serve the in-session edge case, not delegated jobs.
- **Codex Cloud.** The worker CLIs and their sign-ins are on the user's machine.
- **Cursor or another agent as a supported driver.** It stays the emergency path it is, with `--claude-session none`.

## Approaches

| | What it is | Verdict |
|---|---|---|
| **A. One flow, one short file per driver** | The flow says what to do. `references/drivers/claude.md` and `drivers/codex.md` say how that agent does it. Scripts handle what a script can detect | **Recommended.** It is the pattern `references/backends/<backend>.md` already uses, and the spike ran on it without a failure |
| B. A second flow file for Codex | `delegation-flow.md` plus a Codex copy | Rejected. Two copies of the gates and caps drift apart. That is part of why Direction A was removed |
| C. Document the workarounds only | A note in the README, as for Cursor | Rejected. A note does not stop `status` from calling a live job `FAILED` |

For the sandbox itself there were two other ways:

- **Widen the sandbox** by adding `~/.claude`, `~/.codex`, `~/.copilot` and `~/.cursor` as writable roots. This permanently opens the user's credential and session folders to every Codex command. It was not tested, and nothing shows it would let a Codex worker start.
- **A helper process outside the sandbox** that launches jobs on request. It would be a new daemon to install, secure and debug, for something Codex's own approval already does.

## Design

### 1. Who the driver is

The driver is the agent that loaded the skill. `SKILL.md` tells it to read `references/drivers/<driver>.md` before any command, and tells a worker that it is not the driver: "If your prompt is itself a Handoff packet, do that task and submit no job." Codex workers can open the skill (R8), so the line is needed now that the skill no longer says the driver is Claude Code.

What moves into the driver files:

| | `drivers/claude.md` | `drivers/codex.md` |
|---|---|---|
| Running the scripts | nothing special | outside the sandbox, see part 2 |
| Monitor ticks | `/loop`, every five minutes | keep the turn open and block on `status <jobId> --repo <repo> --wait --timeout 300`, then one tick over all running jobs |
| Wrap-up memory | auto-memory notes | the lessons go in the final report. Codex builds its memories from the session, so the driver writes no memory file |
| In-session subagent | the Task tool, `handoff-*` agents first | Codex's own subagent tool |
| Invocation | `/agent-handoff <command>` | `$agent-handoff <command>` |

`delegation-flow.md` keeps every rule and loses those tool names. A five-minute tick, the two-quiet-ticks anomaly rule, the caps and the gates are the same for both.

### 2. Jobs start outside the Codex sandbox

A worker inherits the sandbox it was started in. Inside Codex's, three of the five CLIs cannot start. The other two lose the session a fix round needs, and with Codex's default of no network they fail too (R1). So:

- **The script refuses.** `submit`, `resume`, `cancel` and `cleanup` stop when `CODEX_SANDBOX` is set, before anything is created or changed. The message names the fix: run the same command with `sandbox_permissions=require_escalated`. A rule in prose alone would be easy to miss, and the script can see the problem before a job exists.
- **`CODEX_SANDBOX` is the only variable tested.** `CODEX_SANDBOX_NETWORK_DISABLED` stays set in an escalated shell (R2). Testing it would block every user on Codex's default config.
- **`status`, `result` and `list` keep working inside the sandbox**, as do `goal-sync.py`, `make-receipt.py` and the config reader.
- **`drivers/codex.md` covers what the script cannot:** one runner command per call with literal paths, because an approval rule does not match a command with variables or redirections (R7). It also says to run the setup wizard and the session page outside the sandbox, because they bind a local port.
- **When escalation is not available**, the driver stops and names the command. It never does a delegated row itself instead.

**The approval is the user's.** In an interactive session Codex asks before each escalated command. The driver may suggest a standing rule for `bash <path>/scripts/delegate-job.sh`, and never writes it itself. The docs state the cost. With that rule, Codex can start any configured worker outside its sandbox without asking, and that includes `allow-all` identities.

### 3. A live job is never read as dead

`job_state` in `delegate-job.sh` treats a refused signal (EPERM) as alive, as `handoff_runtime.py` already does (R3). This is the root cause of the misread jobs, and the fix is in the one function that `status`, `list`, `resume` and the wait loop share.

### 4. The receipt records a Codex session

One optional field, `codex_session`, holding the Codex thread id:

```text
claude_session: none
codex_session: 01a2bd3a-ef2b-7382-b9c6-f1142a5b82a2
```

- `make-receipt.py` reads `CODEX_THREAD_ID`, the way it reads `CLAUDE_CODE_SESSION_ID`. The driver passes nothing. `--codex-session <id>` regenerates a past run's receipt.
- At most one of the two fields holds an id. The validator refuses both.
- **When both variables are set** (one agent started from the other's shell) the generator refuses and asks for one of the two flags. It cannot know which agent is driving, and a wrong guess would file the run under the wrong session.
- The session folder is `.handoff/sessions/<date>_<codex thread id>/`. The path code already accepts any safe id. A transcript rendered before the receipt exists goes to the same folder.
- **The schema version stays 8.** The field is optional, so every stored receipt still validates and still opens.

The alternative is to rename: `driver: codex` and `driver_session: <id>`, schema 9. The names are better, and a third driver would need no new field. The cost is that stored receipts stop opening in the cost receipt and the session page unless both readers accept two schemas. The optional field was chosen at review. It follows the receipt's own pattern of one field per CLI (`codex_jobs`, `cc_jobs`, …).

### 5. The cost receipt measures a Codex driver

`driver_row` gets a Codex branch. It finds the rollout by thread id under `$CODEX_HOME/sessions` and sums the `token_usage_record` entries inside the run's interval. That sum matched the CLI's own total exactly (R6). It shows tokens and no cost figure, as for Codex jobs.

Codex compresses older rollouts to `.jsonl.zst`, and Python 3.13 cannot read them. The reader uses the `zstd` command when it is installed. Otherwise the row says the transcript is compressed, instead of `transcript not found`. The session page tracks the same file, so it re-renders when the rollout grows.

### 6. The paid-call rule says what it means

Codex read "no paid call without the user's recorded cap" as covering ordinary worker jobs, and a tryout stopped before it began (R9). The rule becomes: no call to a paid third-party API without a recorded cap, and a worker job on a configured identity is not such a call. The meaning is unchanged for Claude Code.

### 7. Install

- `bash install.sh --codex` installs to `~/.agents/skills/agent-handoff`, which Codex reads. Without the flag nothing changes. `--status` reports both locations.
- `SKILL.md` names `~/.agents/skills/agent-handoff` as a second place to look for the scripts.
- The README's `npx skills` line gets the agent option for both.

### 8. Words

Every place that names Claude Code as the only driver changes:

- **Skill:** `SKILL.md` and its description, `delegation-flow.md`, `session-receipt.md`, `wrap-up-memory.md`.
- **User docs:** the README, the user guide, and the three diagrams whose labels name it (`handoff-lifecycle.svg`, `handoff-packet-anatomy.svg`, `skill-structure.svg`).
- **Maintainer docs:** `docs/skill-structure.md`, `PRODUCT.md`, `DESIGN.md`, `CLAUDE.md` and the design docs of record.

The README's cost section gains a paragraph for a Codex driver: a Codex-backed job then stays on the driver's own meter and buys only a clear context. The showcase ledger's numbers stay as they are. They model a Claude driver, and the text says so.

`SKILL.md` is at 898 of its 900 words and the description at 1,018 of 1,024 characters, so both are trimmed to make room. The limits stay.

The promo video and GIFs show a Claude driver and are not re-recorded.

## Verification

| What | How |
|---|---|
| Refusal, liveness, receipt session, driver row | Unit tests for each, written to fail first. The liveness test uses pid 1, which returns EPERM for a normal user on any machine |
| The suite still passes when a Codex worker runs it | Test environments drop `CODEX_SANDBOX` and `CODEX_THREAD_ID`. Without that, the new refusal would fail the suite inside a sandboxed worker |
| Codex drives better than on 4.1.1 | The two pilot prompts, three runs each on 4.1.1 and on 4.2.0. A script counts live jobs misread as `FAILED`, jobs that died at launch, whether the spec review finished before Phase 2, and the receipt's session. Both columns are reported |
| A full Codex-driven run | One larger task with parallel rows, a real `resume` fix round on a claude worker, a worktree row, then the cost receipt and the session page |
| Claude Code still drives as before | The eval suite on both versions with a comparison table, plus the implementation run itself, which Claude Code drives through this skill |
| Release checks | Everything in `.github/workflows/checks.yml` |

Evidence goes into the research doc, with the receipts of the runs.

## Risks and known limits

- **Linux is not covered by the refusal.** `CODEX_SANDBOX` is documented for macOS only. On Linux a sandboxed `submit` is not refused, and the driver relies on `drivers/codex.md`. Not tested.
- **Only `codex exec` was probed.** The approval prompt in the interactive TUI, the IDE extension and the desktop app were not. The first interactive run will be the first to show that prompt.
- **An open turn is the monitor.** If the user interrupts Codex while it waits, monitoring stops. The jobs carry on (R4), and `$agent-handoff resume` picks the run up.
- **Same-vendor review is more likely.** With Codex driving and `deep_reasoner` on codex, the plan's author and reviewer are the same vendor. The receipt already notes `same-vendor`, and nothing blocks it.
- **Usage by Codex subagents is not counted** in the driver row, because each has its own rollout.
- **The variables are Codex internals.** `CODEX_SANDBOX` is marked experimental in its source. If a later version drops it, the refusal goes quiet and only the driver file is left.

## Added during the build

The spec review and the branch review found gaps in this design. What they added:

- **Who a run belongs to.** The receipt names the session that closes the run, as it already did after `/clear`. The goal file's `## Driver` block has one line for each session that drove, and the first line wrote the plan. With more than one line, the receipt's `anomalies` says `driver change: resumed in <agent>`, because the cost receipt then measures only the closing part.
- **Two more ways a healthy job read as `FAILED`.** `run.sh` created `exit_code` empty and filled it after, so it now publishes the file with a rename. And `job_state` reads `exit_code` again after it finds the pid dead, because a job can finish between the two reads.
- **Quiet time on Codex.** Its ticks can come seconds apart, because a tick runs whenever a wait returns. The anomaly rule's two quiet ticks therefore mean ten minutes without a new event.
- **Damaged rollouts.** A line that cannot be read is skipped and counted in the driver row's note. It never stops the cost receipt or the session page.

## Decisions taken at review

1. **Receipt field.** The optional `codex_session` on schema 8, not `driver` plus `driver_session` on schema 9.
2. **Tagline.** "Claude Code or Codex decides, a worker CLI executes — every handoff leaves a receipt." It appears in `SKILL.md`, the README, `PRODUCT.md` and `DESIGN.md`.
