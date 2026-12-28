# Driver: Codex

What the flow leaves to your agent, when you are Codex.

## Run the job runner outside your sandbox

- `delegate-job.sh submit`, `resume`, `cancel` and `cleanup` need `sandbox_permissions: "require_escalated"`. A worker CLI inherits your sandbox. Inside it the CLI cannot start, or cannot save the session a fix round resumes. The script refuses when you forget, and nothing has been created: run the same command again with escalation.
- These need it too: `handoff-setup.py`, `handoff-setup-ui.py` and `handoff-session-ui.py`, which start CLIs, write under `.git/` or open a local port; a Git command that writes, such as the `merge` of a worktree row, because `.git/` is read-only in the sandbox; and `handoff-config.py set` on the global config, which is outside the repo.
- The rest runs inside the sandbox: `delegate-job.sh status`, `result` and `list`, `goal-sync.py`, `make-receipt.py`, `handoff-config.py resolve`, and the transcript and cost-receipt renderers with `--no-open`.
- **One runner command per call, with literal paths.** An approval rule matches only a plain command, never one with a variable, a redirection, a substitution or `&&`. Where another file shows `$HANDOFF_DIR`, `$REPO` or `$prompt`, put the real path in its place. Write the packet file in an earlier call.
- The user may want to approve the runner once instead of at each job. Suggest the `prefix_rule` `["bash", "<absolute path>/scripts/delegate-job.sh"]`, and say what it permits: starting any configured worker outside the sandbox without asking, `allow-all` identities included. Never write the rule yourself.
- If escalation is refused or not available, stop and tell the user which command needs it. Do not run a worker in the sandbox, and do not do a delegated row yourself instead.

## Wait on jobs

You have no scheduler, so keep the turn open while a job runs:

```bash
bash <absolute path>/scripts/delegate-job.sh status <jobId> --repo <repo> --wait --timeout 300
```

The job id comes first. The command returns when that job ends, or exits 2 after five minutes with the job still running. Poll the call with the longest yield you can. Each time it returns, run one monitor tick over every running job, then wait again. A tick can come early, because another job ended. So count quiet time and not ticks: the "two consecutive ticks" of the anomaly rule means no new event in a job's log for ten minutes. Do not end the turn while a job is running. If the user interrupts, the jobs carry on, and `$agent-handoff resume` picks the run up.

## The rest

- **Commands:** the user types `$agent-handoff <command>`. Where a file says `/agent-handoff <command>`, say it to the user with `$`.
- **Wrap-up memory:** Codex builds its memories from the session. Put the lessons in your final report, and write no memory file.
- **In-session subagent:** your own subagent tool. Setup generates `handoff-*` agents for Claude Code only, so skip that step of the list.
- **Session id:** `CODEX_THREAD_ID`, which `make-receipt.py` reads itself.
