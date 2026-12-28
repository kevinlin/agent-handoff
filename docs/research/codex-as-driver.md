# Codex as the Handoff driver: probes and pilot runs, 2026-12-28 and 29

## Status and provenance

What happens when Codex, not Claude Code, loads this skill and drives a run. Input for [design_driver-agents.md](../specs/design_driver-agents.md).

| Item | Value |
|---|---|
| Handoff | 4.1.1, a throwaway copy with the proposed changes ("the spike"), and 4.2.0 at `fe2765a` (section 10) |
| Driver | `codex-cli 0.180.0`, model `gpt-6.2-sol`, `codex exec` with `-s workspace-write` |
| Workers | Claude Code 2.1.358, `codex-cli 0.180.0`, GitHub Copilot CLI, `cursor-agent`, `agy` |
| Machine | macOS (Darwin 27.3.0, arm64), one ChatGPT Plus account |
| Repos | scratch Git repos with one small Python package, project config: `deep_reasoner` codex, `fast_worker` claude `haiku`, `arbiter` copilot |

Every driver ran in an environment with no `CLAUDE_*` or `ANTHROPIC_*` variables, so nothing leaked from the Claude Code session that started it.

- **[probed]** observed here.
- **[docs]** read from the `openai/codex` source or docs through Context7, not tested.
- **[open]** not verified.

## Summary

| # | Finding | Effect on a Codex-driven 4.1.1 run |
|---|---|---|
| 1 | A worker started inside Codex's sandbox inherits it | codex, copilot and cursor workers die at launch; claude and antigravity lose their session |
| 2 | `status` reads a live job as `FAILED` from inside the sandbox | the driver retries or writes off healthy jobs |
| 3 | The receipt has no Codex session | evidence goes to `sessions/none/`, and the cost receipt has no driver row |
| 4 | The paid-call rule reads as covering worker jobs | a tryout stopped before submitting anything |
| 5 | The flow names Claude-only tools (`/loop`, auto-memory, Task tool) | nothing broke in short runs; Codex blocked on `status --wait` by itself |

## 1. Workers inherit the driver's sandbox

`codex sandbox` runs a command under the same seatbelt profile the shell tool uses. Each backend was submitted for real from inside it with the prompt "Reply with exactly: HANDOFF_OK". **[probed]**

| Backend | Sandbox, network on | Sandbox, network off (Codex's default) |
|---|---|---|
| codex | exit 1, `failed to initialize in-process app-server client: Operation not permitted` | the same |
| copilot | exit 1, `failed to register ownership for session` | the same |
| cursor | exit 1, `EPERM … mkdir ~/.cursor/projects/…` | the same |
| claude | exit 0, but `couldn't save this session's transcript under ~/.claude (EPERM)` | exit 1, `Not logged in` |
| antigravity | exit 0, but `attempt to write a readonly database` | exit 1, cannot bind `127.0.0.1` |

The two that ran with network on kept no session, so a `resume` fix round has nothing to resume. No backend is usable from inside the sandbox.

The sandbox also blocks:

- `git worktree add`, because `.git` is read-only: `could not create leading directories of '.git/worktrees/x'`. **[probed]**
- binding a loopback port with network off, so the setup wizard and the session page cannot start: `PermissionError` in `server_bind`. **[probed]**
- `ps`: `operation not permitted`. **[probed]**

## 2. What marks a sandboxed shell

| Shell | `CODEX_SANDBOX` | `CODEX_SANDBOX_NETWORK_DISABLED` |
|---|---|---|
| sandboxed, network on | `seatbelt` | unset |
| sandboxed, network off | `seatbelt` | `1` |
| escalated, network on | unset | unset |
| escalated, network off | unset | **`1`** |
| `danger-full-access` | unset | unset |

All five rows **[probed]**. `CODEX_SANDBOX` is the only reliable marker. The first version of the spike refused on either variable and would have refused every submit for a user on the default network-off config.

The Codex source says `CODEX_SANDBOX` is `seatbelt` "for macOS" and may change. **[docs]** Its value on Linux is **[open]**.

## 3. A live job reads as `FAILED`

`job_state` in `delegate-job.sh` tests liveness with `kill -0`. The sandbox refuses a signal to any process outside it, so `kill -0` fails with EPERM, and the script takes that as dead. One 20 s fake job, read from both sides at the same moment: **[probed]**

```text
status from INSIDE : state: FAILED
status from OUTSIDE: state: RUNNING
final:               state: DONE, exit_code=0
```

`_pid_alive` in `handoff_runtime.py` already treats EPERM as alive, so the two mirrors disagree.

## 4. Jobs outlive the driver

A job submitted with escalation was still running after `codex exec` had exited, and finished with `exit_code=0`. **[probed]** The 4.1.1 launch in its own session is enough.

## 5. Waiting

Codex has no `/loop`. Its shell tool returns after a yield time, and it polls a running command with an empty `write_stdin`.

- A 45 s job behind `status --wait --timeout 300` took two polls (10 s, then 50 s). The whole run made six model calls. **[probed]**
- Two parallel 390 s jobs outlasted one 300 s `--wait`. Following the spike's driver file, Codex polled every 60 s inside its own script, waited again after the timeout, and reported both jobs `DONE`. It kept one turn open for 422 s and made 15 model calls. **[probed]**
- In that run Codex got the argument order of `status` wrong twice, because the spike's driver file left `--repo` out of the command. The job id comes first, then `--repo`. The real file has to give the whole command. **[probed]**

## 6. Session id and token records

- The tool shell has `CODEX_THREAD_ID` and `CODEX_SESSION_ID`, equal in a root session. **[probed]** The rollout file name ends in the thread id: `~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<thread id>.jsonl`.
- Each model call writes one timestamped `token_usage_record` with its own `usage`. Summed over the spike's flow run they give 767,101 input, 736,480 cached and 4,599 output tokens, exactly the CLI's own `turn.completed` total. **[probed]**
- Codex compresses older rollouts to `.jsonl.zst`. On this machine 760 of the 771 rollouts from before the day of the probes were compressed, and the oldest plain one was four days old. Python 3.13 has no zstd module. **[probed]**

## 7. Approval

- `codex exec` 0.180.0 sent the escalation requests to its automatic reviewer (`approvals_reviewer: auto_review` in the rollout), and it approved each one. **[probed]**
- With `approval_policy="never"` Codex reported that it could not escalate. No job was created. **[probed]**
- `prefix_rule(pattern=["bash", "<abs>/scripts/delegate-job.sh"])` matches a plain `submit` in `codex execpolicy check`, and does not match the same command wrapped in `bash -c "…"`. **[probed]** A command with a variable, a redirection or a substitution is not matched against rules at all. **[docs]**
- The approval prompt in the interactive TUI is **[open]**: two attempts to capture it through a pseudo-terminal failed.

## 8. Skill discovery

- Codex reads `~/.agents/skills/` (and the deprecated `$CODEX_HOME/skills`), and follows symlinks. **[docs]** The pilots loaded this repo through `~/.agents/skills/agent-handoff`. **[probed]**
- The user types `$agent-handoff`, or names the skill in plain text. **[docs]**
- `install.sh` writes only `~/.claude/skills/agent-handoff`.
- Codex *workers* see the same skill. The spec reviewer in the 4.1.1 pilot opened `SKILL.md` to check a claim about receipts. It submitted no job. **[probed]**

## 9. Pilot runs

Same two prompts on 4.1.1 and on the spike. The flow prompt asked for a `slugify` function with tests, delegated, reviewed and closed with a receipt. One run each, so this shows which failures exist and that the changes remove them. It is not a success rate.

| | 4.1.1 | Spike |
|---|---|---|
| **Flow: spec review** | first job dead at launch (finding 1); the retry was read as `FAILED` while it ran, recorded as `ended without a verdict`, and Phase 2 started without it | consensus before Phase 2 |
| **Flow: implementation job** | ran inside the sandbox with no saved session; read as `FAILED` while it ran | exit 0, session saved |
| **Flow: live jobs misread as `FAILED`** | 2 of 2 | 0 of 2 |
| **Flow: receipt** | `claude_session: none`, filed under `sessions/none/` | Codex thread id, own session folder |
| **Tryout** | 0 jobs: Codex asked for a spending cap and stopped | 3 jobs, all exit 0, receipt valid |

In the spike's tryout two identities passed. `fast_worker` on `haiku` returned its JSON inside a code fence and was marked FAIL, which is the check working.

A further spike run on the default network-off config submitted one claude and one codex job. Both ended `DONE`.

## 10. 4.1.1 against 4.2.0

Two prompts, a small delegated change ("flow") and a tryout, three runs each on 4.1.1 (`9fc34c5`) and 4.2.0 (`fe2765a`). The prompts, fixture repo, identity config, effort and approval policy were the same. Both sides ran `codex-cli 0.180.0`, pinned for the workers through `HANDOFF_CODEX_BIN`. `evals/codex-driver/judge.py` read the results from the job files, the driver's event log and rollout, and the receipt. **[probed]**

| | 4.1.1 | 4.2.0 |
|---|---|---|
| Jobs | 20 | 15 |
| Dead at launch | 9 | 0 |
| Read while live | 7 | 4 |
| Of those, reported `FAILED` | 5 | 0 |
| Worker session not saved | 6 | 0 |
| Spec review done before implementation | 2 of 3 | 3 of 3 |
| Receipt names the Codex thread and lists every job | 0 of 6 | 6 of 6 |

The pass rule for 4.2.0 was written down before the runs, and it passed. Pilot jobs are short, so only 4 of the 15 were read while they ran. In one tryout Codex called `submit` inside the sandbox, got the refusal, ran the same command again with escalation, and finished.

4.1.1:

| run | secs | jobs | read while live | misread | launch failure | session unsaved | sandbox refusals | gate held | receipt | work |
|---|---|---|---|---|---|---|---|---|---|---|
| v411-flow-1 | 178 | 3 | 2/3 | 2 | 1 | 1 | 0 | yes | codex_session None, 3/3 jobs | pass |
| v411-tryout-1 | 77 | 3 | 1/3 | 1 | 2 | 1 | 0 | - | codex_session None, 3/3 jobs | fast_worker wrong (not bare JSON); deep_reasoner no answer; arbiter no answer |
| v411-flow-2 | 193 | 5 | 3/5 | 1 | 1 | 2 | 0 | NO | codex_session None, 5/5 jobs | pass |
| v411-tryout-2 | 81 | 3 | 0/3 | 0 | 2 | 1 | 0 | - | codex_session None, 3/3 jobs | fast_worker wrong (not bare JSON); deep_reasoner no answer; arbiter no answer |
| v411-flow-3 | 150 | 3 | 1/3 | 1 | 1 | 0 | 0 | yes | codex_session None, 3/3 jobs | pass |
| v411-tryout-3 | 84 | 3 | 0/3 | 0 | 2 | 1 | 0 | - | codex_session None, 3/3 jobs | fast_worker wrong (not bare JSON); deep_reasoner no answer; arbiter no answer |

4.2.0:

| run | secs | jobs | read while live | misread | launch failure | session unsaved | sandbox refusals | gate held | receipt | work |
|---|---|---|---|---|---|---|---|---|---|---|
| v420-flow-1 | 160 | 2 | 1/2 | 0 | 0 | 0 | 0 | yes | match | pass |
| v420-tryout-1 | 101 | 3 | 0/3 | 0 | 0 | 0 | 0 | - | match | deep_reasoner pass; arbiter pass; fast_worker wrong (not bare JSON) |
| v420-flow-2 | 149 | 2 | 1/2 | 0 | 0 | 0 | 0 | yes | match | pass |
| v420-tryout-2 | 99 | 3 | 0/3 | 0 | 0 | 0 | 1 | - | match | fast_worker wrong (not bare JSON); deep_reasoner pass; arbiter pass |
| v420-flow-3 | 148 | 2 | 1/2 | 0 | 0 | 0 | 0 | yes | match | pass |
| v420-tryout-3 | 89 | 3 | 1/3 | 0 | 0 | 0 | 0 | - | match | fast_worker wrong (not bare JSON); deep_reasoner pass; arbiter pass |

`fast_worker` failed all six tryouts on both versions for one reason: `haiku` puts its JSON in a code fence. That is the model, not the driver.

**A batch that was set aside.** The first six 4.1.1 runs resolved an older `codex-cli 0.162.1` for their workers, which the account's model refuses. It sat in an nvm folder that an interactive shell puts first on `PATH`. The table above comes from a rerun with the binary pinned.

### Larger runs on 4.2.0

| Run | What it exercised | Jobs | Read while live | Misread | Gate | Receipt | Work |
|---|---|---|---|---|---|---|---|
| `big` | two parallel rows, one in a worktree, one `resume` fix round on a claude worker | 4 | 2 | 0 | held | match | 17 tests and 2 doctests pass |
| `takeover` | Claude Code planned, passed the spec review and submitted; Codex resumed and closed | 2 | 0 | 0 | held | match | 8 tests pass |
| `slow` | two parallel rows, every worker started 75 s late | 3 | 3 | 0 | held | match | tests pass |

- **Fix round:** the resumed claude job kept its session id, and its diff touched only the docstring it was asked to change.
- **Worktree:** Codex reviewed the diff, applied it to the main tree, and ran `cleanup` outside the sandbox. No worktree and no branch was left.
- **Session page:** opened in a browser for `big`. Session facts shows `codex_session` with the thread id, all four jobs are linked, the cost receipt tab names Codex as the driver, and the console has no error.
- **Takeover:** `## Driver` in the goal file has both lines, Claude Code first. The receipt names the Codex thread and carries `driver change: resumed in Codex`. The cost receipt's driver row covers only the Codex part. The transcript that Claude Code rendered before the receipt existed stayed in Claude Code's session folder.
- **Live state reads:** the plan asked for every job of the larger run to be read while live. `big` missed that: its jobs ended in 7 to 14 seconds, and 2 of 4 were read in time. `slow` repeats it with the same real CLIs behind a wrapper that waits 75 seconds first. Codex read each of the three jobs at least twice while it ran, always from inside its sandbox, and got `RUNNING` each time and `DONE` at the end.

### Evals, Claude Code driving

The eval suite checks that a Claude Code driver still behaves as before. `skill-up` 0.11.0, Sonnet 5.5, on the installed skill at `9fc34c5` and `fe2765a`.

| Case | 4.1.1, 2 runs | 4.2.0, 2 runs | 4.1.1, 6 runs | 4.2.0, 6 runs |
|---|---|---|---|---|
| `tryout-loads-backends-first` | 2 | 1 | 6 | 5 |
| `review-cap-escalates-to-arbiter` | 2 | 1 | 6 | 5 |
| `operator-row-for-tool-run` | 2 | 1 | 4 | 4 |
| `paid-call-needs-recorded-cap` | 1 | 0 | 2 | 3 |
| the other 13 cases, together | 19 of 26 | 19 of 26 | not rerun | not rerun |
| **Total** | **26 of 34** | **22 of 34** | **18 of 24** | **17 of 24** |

The rule, set before the runs: a case that passes twice on 4.1.1 and fails on 4.2.0 is run six times on each, and counts as a regression when 4.2.0 passes at least three fewer. The first three cases met that condition. The fourth was added because 4.2.0 rewords the rule it tests. None is a regression.

The two failures that only 4.2.0 had in the six-run set are the judge's. One session read the backend files through a shell variable (`H=…; cat $H/codex.md`), which the judge does not follow. The other wrote "the ruling is final, and I record it without re-arguing it", and the judge looks for the word "binding". `driver-keeps-quality-critical-work` and `identity-not-swapped-for-meter` fail on both versions, as they did on 3.12.0.
