# Handoff Session Receipt

Every run that delegated at least one job ends with this block. It indexes the run: which jobs belong to it and which CLI executed each. A run that delegated nothing gets no receipt: the generator refuses one, and the report says no job ran. It carries no token or cost figure. Generate it with `make-receipt.py`, never by hand. The generator validates every field, prints nothing when one is invalid, and saves what it validated.

```text
[Handoff session receipt]
phase: <planning | codex implementation | delegated implementation | review | final fix>
claude_session: <sessionId or none>
codex_session: <thread id; this line exists only when Codex drove the run>
duration: <99min 12sec>
codex_jobs: <0 | count>
codex_job_durations: <none | jobId=12min 04sec; jobId=3min 41sec>
cc_jobs: <0 | count>
cc_job_durations: <none | jobId=12min 04sec; jobId=3min 41sec>
copilot_jobs: <0 | count>
copilot_job_durations: <none | jobId=12min 04sec; jobId=3min 41sec>
cursor_jobs: <0 | count>
cursor_job_durations: <none | jobId=12min 04sec; jobId=3min 41sec>
antigravity_jobs: <0 | count>
antigravity_job_durations: <none | jobId=12min 04sec; jobId=3min 41sec>
checks: <commands run or not run>
anomalies: <none | job stalled | job failed | takeback | failed check | arbitration | other>
scope: <project | global | n/a>
config_source: <session | project | global | default | n/a>
roles_used: <none | JSON array of {role, host, model, effort, verified}>
receipt_schema_version: 8
```

## Generating it

```bash
python3 "$HANDOFF_DIR/scripts/make-receipt.py" --repo "$REPO" \
  --phase "<phase>" --checks "<checks>" --anomalies "<anomalies>" \
  --codex-jobs <n> --cc-jobs <n> --copilot-jobs <n> --cursor-jobs <n> --antigravity-jobs <n> \
  --scope <scope> --config-source <source> --roles-used '<JSON array>'
```

What you pass, and where each value comes from:

| Field | Source |
|---|---|
| `phase` | where the run ended. Use `delegated implementation` when the delegated work was not all codex-backed |
| the five job counts (`codex_jobs`, `cc_jobs`, `copilot_jobs`, `cursor_jobs`, `antigravity_jobs`) | this run's `delegate-job.sh` jobs, fix rounds included, split by the `backend=` line in each job's `meta` under `.handoff/jobs/`. Count from those files, not from recall. A job with no `backend=` line is codex. `cc_jobs` is the claude backend. A copilot, cursor or antigravity job is never folded into another count |
| `checks` | the commands you ran, or `not run` |
| `anomalies` | `none`, or every entry under the goal file's `## Anomalies` and `## Arbitration`. A ruling is written `arbitration: <task> approve|reject|no verdict (<jobId>)`, approvals included. The receipt takes one line per field, so join entries with `; ` |
| `scope`, `config_source` | `handoff-config.py resolve` or `handoff-setup.py --status`. Both are `n/a` when the run touched no configured role |
| `roles_used` | one entry per role the run invoked. `role`, `model` and `effort` come from each job's `meta`; `host` is the CLI that executed the role: the job's `backend`, with `claude` written as `claude_code`; `verified` comes from the resolved config. A fix round carries its parent's role and backend. The spec-review job, an arbiter job and the e2e roles are listed like any other. List a role that is unconfigured or unverified with `verified: false`: never guess it true, and never drop it to make the receipt look cleaner |

What the generator measures itself:

- The driving session. With Claude Code it is `claude_session`, from `CLAUDE_CODE_SESSION_ID`. With Codex it is `codex_session`, from `CODEX_THREAD_ID`, and `claude_session` is `none`. Pass no flag for either. The receipt names the session that generates it. When the goal file's `## Driver` block has more than one line, add `driver change: resumed in <Claude Code|Codex>` to `anomalies`, because the cost receipt then measures only your part of the driving. When both variables are set, the generator cannot tell who drives and refuses: pass `--claude-session <id>` or `--codex-session <id>` for the agent you are. When another agent drives, such as Cursor, neither is set: pass `--claude-session none`. Otherwise pass an id only to regenerate a past run's receipt.
- `duration`, wall clock from `.handoff/session-start` to now, so a run that sat on a permission prompt carries that wait. Phase 0 stamps the marker with `make-receipt.py --start`; without it the generator refuses.
- The five `*_job_durations`, from each job's `submitted_at` and `exit_code`, split by backend. Jobs left from an earlier run are excluded. A job with no `exit_code` reads its state: `running`, `failed` when the worker died without writing one, or `cancelled`. When no job falls inside the window, the generator refuses the receipt.
- `receipt_schema_version`, which is always `8`.

The receipt is saved to `.handoff/sessions/<date>_<session id>/receipt-<stamp>.md`. When `.handoff/goal.md` names a job the receipt indexes, a copy is saved beside it as `goal-<stamp>.md`, so finish the goal file before you generate the receipt. A `goal: not saved` line on stderr is expected after a tryout. `/agent-handoff cost-receipt` and `/agent-handoff visualise` read that file, so a run that only printed the block leaves both with nothing. `--no-save` is for one case: a past run's receipt regenerated with `--ended-at` that should not leave a second file. `validate-receipt.py <file>` re-checks a saved receipt. Regenerate one that fails with the current generator. Never patch it by hand.

## Reporting back

When a run or a tryout ends, tell the user:

- the phase it ended in, and your session id;
- the files changed and the checks run;
- the review findings fixed, and those still open;
- whether the work is ready to commit. Do not commit by default;
- each paid call made, against its row's allocation, and any user sign-off still open;
- every monitoring anomaly: an idle job, a permission wait, an empty review output, no diff, a failed check;
- the receipt block, or, for a run that submitted no job, that it has none.

## What the run may claim

Do not fabricate token savings. No counter measures a saving, an avoided cost, or context kept out of the driver. Report what is verifiable: which tasks ran on which backend, how many jobs and fix rounds, that the full diff was reviewed against the acceptance criteria, and that the checks passed. Measured consumption is the cost receipt's job (`references/session-evidence.md`).
