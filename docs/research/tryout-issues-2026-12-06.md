# Tryout issue report: `/agent-handoff tryout` run from Cursor, 2026-12-06

## Status and provenance

Written 2026-12-06 from one `/agent-handoff tryout` run against the `voxel-marina-bay` project. The tryout itself passed on all four identities, but it needed a second attempt and exposed four issues in Handoff and a few smaller observations.

Follow-up, same day: issue 1's cause is now confirmed from Cursor 3.30.14's shell-tool code and a local reproduction. Five seconds after a call's shell exits, Cursor SIGKILLs the call's process group if a child still holds one of its pipes. See [plan_run-from-cursor.md](../specs/plan_run-from-cursor.md), which also covers the fixes for issues 2 to 4.

| Item | Value |
|---|---|
| Handoff | 4.1.0 (`SKILL.md` frontmatter). The installed skill is a symlink to this repo, so line numbers below are repo line numbers. |
| Driver host | Cursor IDE agent, not Claude Code (`CLAUDE_CODE_SESSION_ID` unset) |
| Workers | `codex-cli 0.174.0`, `cursor-agent 2026.12.04-3564be9`, `GitHub Copilot CLI 1.0.121` |
| Machine | macOS (Darwin 25.6.0, arm64) |
| Run window | 09:41:43Z to 09:46:42Z (receipt `duration: 4min 59sec`) |
| Config | project `.handoff/config.toml`: `fast_worker` cursor `claude-sonnet-5-5-xhigh`, `deep_reasoner` codex `gpt-6.2-sol` xhigh, `arbiter` copilot `claude-opus-5.5` xhigh, `operator` codex `gpt-6.2-sol` high |

Every claim carries its provenance:

- **[probed]** observed in this run, with the evidence quoted.
- **[code]** read from Handoff's own source at the line given.
- **[inferred]** concluded from probed facts, not tested directly.
- **[open]** not verified.

The evidence lives in the project's gitignored `.handoff/` (jobs under `.handoff/jobs/`, receipt at `.handoff/sessions/none/receipt-20261206T094642Z.md`). Key excerpts are quoted here because that folder is working state.

## Summary

| # | Issue | Proposed severity | Mechanism confirmed? |
|---|---|---|---|
| 1 | Worker jobs die when the call that submitted them returns | High on any host that reaps background processes | No, inferred |
| 2 | Receipt lists dead jobs as `running` | Medium | Yes, in code |
| 3 | Copilot `result` and the transcript viewer drop the final answer when the model emits no `phase` | High for the `arbiter` role | Yes, in code and in a real log |
| 4 | `make-receipt.py` fails outside Claude Code and the reference says to omit the flag that fixes it | Low | Yes |

Severity is the author's judgement, not a measured quantity.

## Tryout result, for context

First batch (killed, see issue 1): `…17-41-56-71454-tryout-fast`, `…17-41-56-71560-tryout-deep`, `…17-41-56-71597-tryout-arbiter`, `…17-41-57-71722-tryout-operator`. None wrote `exit_code`. They count as no result for any identity.

Second batch, all with `permission_denied: 0`:

| identity | backend | model | effort | elapsed | job | result |
|---|---|---|---|---|---|---|
| `fast_worker` | cursor | `claude-sonnet-5-5-xhigh` | model | 9.6 s | `…17-42-55-75378-tryout-fast-b` | PASS, with a caveat (O-1) |
| `deep_reasoner` | codex | `gpt-6.2-sol` | xhigh | 11.2 s | `…17-42-55-75466-tryout-deep-b` | PASS, position A |
| `arbiter` | copilot | `claude-opus-5.5` | xhigh | 11.7 s | `…17-42-55-75506-tryout-arbiter-b` | PASS, independent position A, agrees with `deep_reasoner` (O-2) |
| `operator` | codex | `gpt-6.2-sol` | high | 168.4 s | `…17-42-56-75910-tryout-operator-b` | PASS, `network: reachable` |

Elapsed is `submitted_at` to the `exit_code` file's mtime. The `deep_reasoner` and `arbiter` packets were byte-identical (`cmp`) and contained no term naming the other identity. The project config's `verified_at` for these four identities moved to `2026-12-06T09:46:21Z`. `e2e_tester` was not exercised and keeps `09:31:09Z`. `git status` in the project was clean afterwards.

---

## Issue 1: worker jobs die when the call that submitted them returns

### Symptom

All four jobs of the first batch ended `FAILED` with no `exit_code`, almost immediately after submit.

### Evidence

- **[probed]** `delegate-job.sh submit` was called four times in one shell call. The call's last line printed `09:41:57Z` and it returned.
- **[probed]** The first poll, at 09:42:08Z, found all four jobs `FAILED`. (The three jobs I waited on reported `done at 09:42:08Z` because that is when I polled. `--wait` returned at once because they were already `FAILED`. That timestamp is not the time of death.)
- **[probed]** Each job's last log write is within about a second of the submit call returning:
  - `tryout-fast`: `log.jsonl` is 537 bytes, an `init` event and the `user` event only.
  - `tryout-deep` and `tryout-operator`: `log.jsonl` ends at `turn.started`. Their last `stderr.log` timestamps are `09:41:58.334Z` and `09:41:58.424Z`.
  - `tryout-arbiter`: `log.jsonl` and `stderr.log` are both 0 bytes, but `session_id` and `copilot-logs/` exist.
- **[probed]** The recorded pids (`71559`, `71596`, `71721`, `71903`) were not alive, there was no `exit_code` in any job directory, and `ps` showed no leftover `codex exec`, `cursor-agent -p` or `copilot -p` process.
- **[probed]** `run.sh` ends with `echo $? >"$JOB/exit_code"`, so a missing `exit_code` means `run.sh` itself was killed, not only the CLI inside it.
- **[probed]** The second batch was submitted by a script that stayed alive and ran `status --wait` for every job. All four finished normally, and the three short ones had written `exit_code` within 9.6 to 11.7 s. The operator job's pid was still alive 26 seconds after it started (`ps` `etime 00:26`), well past the point where the first batch had died.
- **[code]** `launch_job` (`scripts/delegate-job.sh:1168-1173`) detaches the worker with `nohup bash "$job/run.sh" … & … disown`. That survives a hangup but does not put the worker in its own session or process group.

### Cause

**[inferred]** The Cursor shell tool terminates the processes a call started when the call ends, and `nohup … & disown` does not protect against that. This fits every fact above. It was not tested directly: a check that starts a `nohup sleep` in one call and looks for it in the next, against a copy started in a new session, was not run.

### Impact

- **[inferred]** On a host that behaves this way, every delegated job is lost, and the loss is silent: `job_state` (`delegate-job.sh:571-583`) reports plain `FAILED`, with the code comment `# Worker died without writing exit_code (crash, reboot).` (line 580)
- **[inferred]** The Phase 3 anomaly rule then applies to a job that never had a chance to fail: cancel, read `stderr.log`, resubmit with a corrected prompt or take the task back. For the codex jobs, `stderr.log` holds only startup warnings. The corrected prompt would fix nothing.

### Workaround used

Submit and wait in one shell call, kept open until every job has an `exit_code`.

### Suggested directions (not decided, not tested)

1. Start the worker in its own session in `launch_job`. macOS has no `setsid` binary here (**[probed]** `command -v setsid` printed nothing), so this needs a small wrapper, for example `python3` with `os.setsid()` then `exec`. This does nothing against a host that kills by process tree, job object or cgroup.
2. Document the host requirement: for a host that reaps background processes, submit and `status --wait` in the same call. This belongs near the Phase 2 submit instructions in `references/delegation-flow.md`.
3. Make `status` say so. A job that is dead, has no `exit_code` and died within seconds of submit could print a distinct state with a hint, so it is not handled as a worker failure.

### To confirm the cause

Spawn one `nohup sleep` and one `start_new_session=True` sleep in a single call, return, and check both pids in the next call.

---

## Issue 2: the receipt lists dead jobs as `running`

### Symptom

The generated receipt shows the four killed jobs as `running`, even though `status` reports them `FAILED`:

```text
codex_job_durations: job-2026-12-06T17-41-56-71560-tryout-deep=running; job-2026-12-06T17-41-57-71722-tryout-operator=running; job-2026-12-06T17-42-55-75466-tryout-deep-b=0min 11sec; job-2026-12-06T17-42-56-75910-tryout-operator-b=2min 48sec
copilot_job_durations: job-2026-12-06T17-41-56-71597-tryout-arbiter=running; job-2026-12-06T17-42-55-75506-tryout-arbiter-b=0min 11sec
cursor_job_durations: job-2026-12-06T17-41-56-71454-tryout-fast=running; job-2026-12-06T17-42-55-75378-tryout-fast-b=0min 09sec
```

### Evidence

- **[code]** `scripts/make-receipt.py:126-130` decides `running` by `exit_code.is_file()` alone. It never reads the `pid` file.
- **[code]** `delegate-job.sh:571-583` (`job_state`) treats a dead pid with no `exit_code` as `FAILED`. The two scripts disagree on the same job.
- **[code]** The documented meaning is "one still running reads `running`" (`references/session-receipt.md:52`). `running` is the only non-duration token the validator accepts: `validate-receipt.py:49` and five patterns in `assets/receipt-schema.json` (lines 67, 77, 87, 97, 107).
- **[probed]** The receipt passes `validate-receipt.py`.

### Impact

The receipt is the run's index. A job that crashed, was killed or lost to a reboot reads as live forever. Anyone reading durations cannot tell a long job from a dead one.

### Suggested direction

Have `make-receipt.py` apply the same liveness test as `job_state` and print a second token for a dead job without `exit_code`. That means changing the validator regex, the five schema patterns and the reference sentence together. The receipt must not be hand-edited.

---

## Issue 3: Copilot `result` and the transcript viewer drop the final answer when the model emits no `phase`

### Symptom

The arbiter job exited 0 and answered correctly, but:

```text
$ delegate-job.sh result job-2026-12-06T17-42-55-75506-tryout-arbiter-b
…
permission_denied: 0
--- agent message ---
(no agent_message found — check stderr.log)
```

`stderr.log` is 0 bytes, so the hint points at the wrong file. The answer is in `log.jsonl`.

### Evidence

- **[probed]** `log.jsonl` holds 35 ephemeral `assistant.message_delta` events and exactly one `assistant.message`. Its `data` keys are `messageId`, `originatingMessageId`, `model` (`claude-opus-5.5`), `providerId` (`copilot`), `content`, `toolRequests` (`[]`), `outputTokens`, `interactionId`, `requestId`, `rte`, `apiCallId`, `turnId`. There is no `phase`. The content starts `**Pick A, the per-project dotfile.**`.
- **[code]** `delegate-job.sh:1469-1472` keeps an `assistant.message` only when `data.get("phase") == "final_answer"`. The comment above it says a tool-calling turn also carries `assistant.message` with empty content, "so select on the phase, not on text".
- **[code]** The same rule is in `assets/transcript-viewer.html:505` (`if (data.phase === 'final_answer')`) and the documented mapping in `docs/specs/design_agent-handoff-evidence.md:196`.
- **[code]** The rule comes from `docs/research/github-copilot-cli-specification.md` section 4.2 (lines 222-230). That spec was probed on **Copilot CLI 1.0.83** on 2026-09-09 with model `mai-code-1.1-flash`. The spec warns that "a reading here is true of its round, not of the version." The test fixture `tests/fixtures/transcript/copilot-basic.jsonl:15` also carries `phase: "final_answer"`. The only phase-less `assistant.message` in the tests (`tests/test_delegate_role.py:1176`) has empty content, so no test I found covers a phase-less message with an answer in it.
- **[probed]** This is one sample: one Claude model on CLI 1.0.121. Which other models or CLI versions omit `phase` is **[open]**. The only other Copilot job in the project's evidence is the killed first-batch arbiter, which has an empty log.

### Impact

- **[inferred]** The arbitration protocol reads the verdict as "the first line of the output" (`references/arbitration.md:22`) and treats anything else as an anomaly: resubmit once, then record `no verdict` (`arbitration.md:30`). If `result` prints the placeholder, a configured arbiter on Copilot with Claude Opus 5.5 would end in `no verdict` on every dispute, unless the driver reads `log.jsonl` by hand. Arbitration was not run, so this chain is untested.
- **[inferred]** `/agent-handoff transcript` for such a job would show no final agent row, by the viewer's rule. The viewer was not run on this log.
- **[open]** The `arbiter` identity was marked `verified` at `09:31:09Z`, before this tryout, on the same backend and model. How setup's smoke test extracts the reply was not examined.

### Suggested direction

Keep the `phase` preference when present. When a log has `assistant.message` events but none with a `phase`, take the last one with non-empty `content` and empty `toolRequests`. Apply the same fallback in the viewer, add a fixture of this event (a Claude model without `phase`), and re-probe which Copilot models emit `phase`, dating the result as the spec asks. Whether the fallback holds on multi-turn tool-using logs from Claude models is **[open]**.

---

## Issue 4: `make-receipt.py` fails outside Claude Code and the reference says to omit the flag that fixes it

### Symptom

```text
FAIL no Claude Code session id: CLAUDE_CODE_SESSION_ID is not set in this shell. Pass --claude-session <id>, or --claude-session none for a run no Claude Code session drove.
```

### Evidence

- **[probed]** The generator's own message names the fix, and `--claude-session none` worked. The receipt was saved under `.handoff/sessions/none/` and passed `validate-receipt.py`.
- **[code]** `references/session-receipt.md:50` says: "`claude_session`, from `CLAUDE_CODE_SESSION_ID`, which Claude Code sets in every Bash subprocess. Omit `--claude-session`." That is wrong for a tryout driven from any other host. The receipt template allows `claude_session: <sessionId or none>`.

### Suggested direction

One sentence in `session-receipt.md`: when the driver is not Claude Code, pass `--claude-session none`.

---

## Observations (not defects)

- **O-1: `fast_worker` output was fenced.** The JSON was correct (keys sorted at every level, `[2,1]` kept in order) but returned inside a `json` code fence. The tryout pass criterion is "exactly the correctly sorted, valid JSON and nothing else". The row was passed because there was no prose around it. A strict reading fails it, so the reference should say whether a fence is tolerated or the packet should forbid one.
- **O-2: the arbiter exceeded the length cap.** The packet allowed "at most three sentences of reasoning". The arbiter wrote five. The arbiter row's criterion is an independent position, so it passed.
- **O-3: `deep_reasoner` on `default` posture runs under an approval-asking Codex config.** Both `deep_reasoner` jobs (killed and completed) printed on stderr that the thread "is configured to ask a human for approval" and that `codex exec` "immediately rejects approval requests it receives" **[probed]**. `references/backends/codex.md` says `default` inherits the user's Codex config and that denials are not counted on codex. **[inferred]** A `deep_reasoner` job that needs an approval would be refused with `permission_denied` at 0. The tryout task needed no approval.
- **O-4: the operator job loaded three skill files and used far more input than the others.** **[probed]** Its log shows `cat` of three Superpowers skill files under the user's `~/.codex/plugins` before the task started, and its usage was 253,111 input tokens (220,032 cached) over 8 commands, against 30,308 input tokens for the `deep_reasoner` job. Why those files were read was not examined.
- **O-5: `delegate-job.sh submit --help` errors.** It prints `ERROR: unknown submit argument: --help`. Only the top-level `--help` prints usage.

## Not done

- No Handoff source file was changed. The skill is unchanged and nothing was committed.
- The mechanism test for issue 1 was not run.
- Arbitration, the transcript viewer and setup's smoke test were not run against the Opus 5.5 log, so the downstream effects in issue 3 are inferences.
