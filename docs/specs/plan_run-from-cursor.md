# Plan: run Handoff with Cursor as the driver (4.1.1)

## Status

Planned and implemented 2026-12-06. Source: [tryout-issues-2026-12-06.md](../research/tryout-issues-2026-12-06.md), one `/agent-handoff tryout` driven from the Cursor IDE agent. Running from Cursor is an emergency path, for when Claude Code is unavailable or out of quota. It is not a supported driver. This plan fixes what blocked that run and nothing else.

## Root causes, confirmed

### 1. Jobs are killed 5 s after the submitting shell call ends

Cursor 3.30.14, `extensions/cursor-agent-exec/dist/main.js`, the agent's shell tool:

- Each call runs `zsh -c …` spawned with `detached: true`, so the call has its own process group. Its stdio is pipes on fds 1 to 5.
- On zsh's `exit` it starts a timer, `closeTimeout ?? 5e3`. If the pipes have not closed by then, it logs `Close event did not fire within 5000ms after exit. This may indicate a background process is holding file descriptors open.` and runs `process.kill(-pid, "SIGKILL")` on the whole group. The exception is `keepBackgroundJobs`, which the agent did not use here.
- `launch_job` (`delegate-job.sh:1168`) runs `nohup bash run.sh >/dev/null 2>&1 & disown`. That redirects fds 1 and 2 only. `run.sh` and the worker keep fds 3 to 5, and they stay in the call's process group. So the group is SIGKILLed. SIGKILL is why `run.sh` never wrote `exit_code`.
- Matches the tryout. The call printed `09:41:57Z`. The killed Copilot job's own process log runs to `09:42:00.766Z` and stops with no shutdown line, and the Cursor job's `log.jsonl` last changed at 09:42:00. The second batch survived because it ran as a background terminal (`block_until_ms: 0`) that stayed open until every job ended.
- Reproduced locally with a Node harness that copies these spawn options and the timer. It killed a real `submit` (fake codex, 15 s) 5.5 s after the call and left `FAILED`, no `exit_code`, pid dead. With the fix below, the pipes closed at 0.1 s, the job ran in its own process group and ended `DONE`, exit 0.
- The test suite missed it because Python's `subprocess.run` closes every fd above 2 in the child, so no test handed `submit` an inherited pipe.

### 2. The receipt reads dead jobs as `running`

`make-receipt.py` `job_durations()` writes `running` for any job with no `exit_code`. `job_state` (in `delegate-job.sh` and in `handoff_runtime.py`) calls the same job `FAILED` when its pid is dead, or `CANCELLED` when `cancelled` exists. Both receipt readers (`render-cost-receipt.py`, `handoff-session-ui.py`) trust the `running` token over the job state.

### 3. Copilot `result` and the transcript viewer drop a final answer that has no `phase`

`delegate-job.sh:1472` and `assets/transcript-viewer.html:505` accept `assistant.message` only when `phase == "final_answer"`. Copilot CLI 1.0.121 with `claude-opus-5.5` emits the answer with no `phase` key. The rule was probed on 1.0.83 with `mai-code-1.1-flash`. Setup's Copilot smoke check is not affected: it matches `HANDOFF_SMOKE_OK` anywhere in stdout (`handoff-setup.py:1864`).

### 4. The receipt reference says to omit `--claude-session`

`references/session-receipt.md:50` says to omit it. Outside Claude Code, `CLAUDE_CODE_SESSION_ID` is unset and the generator refuses. Its own message names `--claude-session none`, which worked.

## Tasks

1. **Launch the worker in its own session with no inherited descriptors.** In `launch_job`, replace `nohup … & disown` with a `python3` `subprocess.Popen` of `bash run.sh`, with stdio on `/dev/null`, `start_new_session=True`, and Popen's default `close_fds`. Print the pid into `pid`, as `$!` did. `resume` uses the same function. `cancel` walks the tree by parent pid, so it is unaffected.
   - verify: a new `CodexWorktreeTests` test submits with an inherited pipe. It asserts the pipe reaches EOF while the fake worker still runs, and that the job's process group differs from the caller's. The test fails on the old `launch_job`.
   - docs: `design_agent-handoff.md` line 194 says the worker is `nohup`ed.
2. **Receipt durations follow the job state.** With no `exit_code`, write `running` only when `handoff_runtime.job_state` says `RUNNING`. Otherwise write its state in lower case, `failed` or `cancelled`. Accept both tokens in `validate-receipt.py` `_JOB_ENTRY` and in the five `*_job_durations` patterns and descriptions of `assets/receipt-schema.json`. Receipt schema stays `8`: every stored receipt still validates.
   - verify: `test_receipt.py` cases for a dead job, a cancelled job and a live one. `validate-receipt.py` accepts the generated receipt.
   - docs: `references/session-receipt.md:52`, `design_agent-handoff-evidence.md` line 87.
3. **Copilot answer without a `phase`.** In `result` and in the viewer, an `assistant.message` is the answer when `phase == "final_answer"`, or when it has no `phase`, has text, and has no `toolRequests`. A message that has a `phase` with another value is still skipped.
   - verify: a `CopilotWorktreeTests` case with the tryout's event shape, plus a phase-less message that carries a tool request, which must not be picked. A matching case in `test_transcript_viewer.mjs`.
   - docs: `design_agent-handoff-evidence.md` line 196, and a dated note in `github-copilot-cli-specification.md` section 4.2.
4. **Receipt reference.** In `session-receipt.md`, when Claude Code is not the driver, pass `--claude-session none`.
5. **Release 4.1.1.** Bump `SKILL.md`, the README badge, the user guide header and `docs/skill-structure.svg`, and add a `CHANGELOG.md` entry.
   - verify: the unit suite, the viewer tests, `check-skill-repo.sh`, `run-test-prompts.py`, and the receipt roundtrip from `CLAUDE.md`.

## Not in scope

- A `status` hint for a job that died seconds after submit. Task 1 removes the cause.
- A "submit and wait in one call" rule in `delegation-flow.md`. Not needed after task 1.
- Tryout observations O-1 to O-5 (fenced JSON, arbiter length, codex approval config, operator token use, `submit --help`).
- Other Cursor shell paths. Its timeout and user-abort paths also kill the call's process group. Task 1 puts jobs outside that group, so those paths no longer reach them either.
