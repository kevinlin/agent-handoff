<div align="center">

# Agent Handoff

> Claude Code or Codex decides, a worker CLI executes — every handoff leaves a receipt.

[![Agent Skills](https://img.shields.io/badge/Agent%20Skills-agent--handoff-blueviolet)](SKILL.md)
[![Version: 4.2.0](https://img.shields.io/badge/version-4.2.0-ef6f4f)](CHANGELOG.md)
[![GitHub stars](https://img.shields.io/github/stars/kevinlin/agent-handoff?style=flat-square&color=f5c542)](https://github.com/kevinlin/agent-handoff/stargazers)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Claude Code or Codex plans, splits, and signs off. A worker CLI does the work as a background job — Codex on its own subscription, Claude Code, GitHub Copilot on its AI credits, Cursor on its meter, or Antigravity on its meter. The driver's quota and context window go further, and the driver still reads every diff before it accepts it.**

[Install](#install) · [Showcase](#showcase) · [Use It](#use-it) · [How The Flow Runs](#how-the-flow-runs) · [Driving from Codex](#driving-from-codex) · [User Guide](docs/user-guide/agent-handoff.html) · [Cost Pressure Model](#cost-pressure-model) · [What It Solves](#what-it-solves) · [Safety](#safety) · [Verify](#verify)

<a href="assets/promo.mp4">
<img src="assets/promo.gif" alt="Agent Handoff in 30 seconds: one driver session carrying every task on one meter; the logo; a goal file split into rows that become background jobs on Codex and Claude Code; the driver reading a whole diff against acceptance criteria, with one fix round; the session receipt; the install command" width="860" />
</a>

<sub><strong>Agent Handoff in 30 seconds.</strong> <a href="assets/promo.mp4">Watch the full-resolution MP4</a>. The tasks, diff and receipt shown are illustrative.</sub>

</div>

---

## Install

One-line install with `npx`:

```bash
npx skills@1.5.21 add kevinlin/agent-handoff -g
```

That installs it for the agents the installer finds. To name them, add `-a claude-code`, `-a codex`, or both.

Or ask your agent to install from GitHub:

```text
Please install Agent Handoff: https://github.com/kevinlin/agent-handoff
```

Manual local install:

```bash
git clone https://github.com/kevinlin/agent-handoff.git
cd agent-handoff
bash install.sh           # Claude Code: ~/.claude/skills/agent-handoff
bash install.sh --codex   # Codex: ~/.agents/skills/agent-handoff
```

In Codex, type `$agent-handoff` wherever this page says `/agent-handoff`. See [Driving from Codex](#driving-from-codex).

Before first real use, say `/agent-handoff config`. Handoff opens a local page bound only to `127.0.0.1`. On it you pick a balanced, quality, or cost preset and set each identity's CLI, model, and effort. The beginner flow does not ask about project scope, local Git exclusion, or post-install checks; it sets safe defaults for them. The page shows the exact diff before you confirm. Codex models and per-model efforts come from the local CLI `model/list`; Claude aliases and efforts come from `claude --help`. Copilot models come from the account entitlement catalogue. Cursor models come from `cursor-agent models` when the page opens; the Cursor model slug carries effort, so effort is always `model`. Smoke checks the configured Cursor slug before a read-only Cursor run. Antigravity models come from `agy --output-format json models` when the page opens; an Antigravity model id carries its effort, so effort is always `model`. Smoke checks the configured id against that list before one real `agy` run.

<div align="center">
<p><strong>Configuration demo: switch operating mode, CLI, model, and reasoning effort</strong></p>
<a href="assets/config-switch-demo.mp4">
<img src="assets/config-switch-demo.gif" alt="Handoff configuration page demo switching operating mode and each identity's CLI, model, and reasoning effort" width="720" />
</a>
<p><a href="assets/config-switch-demo.mp4">Open the full-resolution MP4</a> — one pass through the page: work mode, each identity's CLI, model, effort and permission, the optional E2E add-on, then the exact diff.</p>
</div>

## Showcase

**A whole run, replayed on one page (v3.7.2)**

<div align="center">
<img src="assets/session-visualise-demo.gif" alt="Walkthrough of the Handoff session page: the run's timeline with hotspots shown, the failed flake-fix job's transcript, the measured cost receipt, the receipt facts, and the denials and anomalies tab" width="720" />
<p><sub>Recorded from <code>/agent-handoff visualise</code> on a real receipt: the run that added Copilot as a third backend, 283 minutes, nine delegated jobs.</sub></p>
</div>

The overview draws the run as a timeline, one lane per job. **Show hotspots** outlines each clickable region so you can check it sits on its bar. Clicking the red flake-fix lane opens that job's transcript. It was the one job that failed, cut off by a Claude session limit mid-edit, and the driver verified its partial change itself. The Cost receipt tab is the same page `/agent-handoff cost-receipt` writes: token counters from each job's log, plus the CLI's own cost for the Claude-backed jobs. Session facts and Denials and anomalies come straight from the receipt and the job state files.

Nothing checks the timeline's labels; they were written when the diagram was generated. Every other tab is read from files on disk.

## Use It

```text
Agent handoff: plan and split this request. Send the mechanical parts to Codex as
background jobs, watch them, then read the complete diff yourself before
accepting. End with a Handoff Session Receipt.
```

Short version:

```text
Hand the mechanical parts off to Codex in the background, then full-review.
```

First run, set it up:

```text
/agent-handoff config
```

Or open it directly from the repository:

```bash
bash install.sh --config --repo /path/to/project
```

Review a finished run on one page:

```text
/agent-handoff visualise
/agent-handoff visualise .handoff/sessions/<date>_<session_id>/receipt-20260909T151548Z.md
Show me the session timeline of the last run.
```

With no receipt named, it opens the newest one under `.handoff/sessions/`. To start the viewer yourself, print its URL, and stop it with Ctrl-C:

```bash
python3 ~/.claude/skills/agent-handoff/scripts/handoff-session-ui.py --repo /path/to/project --no-open
```

## How The Flow Runs

<div align="center">
<a href="docs/user-guide/diagrams/handoff-lifecycle.svg">
<img src="docs/user-guide/diagrams/handoff-lifecycle.svg" alt="Agent Handoff as five phase columns over three lanes. In plan and split, the driver (Claude Code or Codex) writes goal.md, attacks its own split at the adversarial gate, and sends the plan to deep_reasoner for a read-only spec review before it reaches you. In delegate, a packet and a role become one background job per row on codex, claude, copilot, cursor, or antigravity, and bad routing is refused before any job exists. Monitor reads each job's state off disk and handles anomalies. Full review checks the whole diff against goal.md and sends a failing one back as a resume fix round. The spec review and the fix rounds both go to the arbiter at their cap. Wrap up writes the receipt, and a strip below lists what every packet carries." width="900" />
</a>
</div>

The driver, Claude Code or Codex, runs five steps. It plans the work and splits it into one row per identity, then attacks its own split: a row that fails the gate is fixed before anything leaves the driver. `deep_reasoner` reads the plan before you do. Each surviving row goes to a worker CLI as a background job with its own jobId. The backend (Codex, Claude Code, Copilot, Cursor, or Antigravity) comes from the identity's config, and the job looks the same on all five. The driver checks the job's status on disk instead of holding its history in context. When the job finishes, the driver reads the whole diff against `.handoff/goal.md`. A diff that fails goes back to the same worker session as a fix round, within the review cap (three passes by default); if findings are still open after the last pass, the arbiter rules on the dispute. A diff that passes goes to wrap up, which writes the session receipt.

The [user guide](docs/user-guide/agent-handoff.html) walks through the whole thing in five parts, each with its own diagrams under [`docs/user-guide/diagrams/`](docs/user-guide/diagrams/):

| Guide section | Covers | Diagrams |
|---|---|---|
| [Identities and setup](docs/user-guide/agent-handoff.html#identities) | The five identities, how one resolves into a CLI and a meter, and what the setup page writes | [identities](docs/user-guide/diagrams/identities.svg), [setup](docs/user-guide/diagrams/setup-flow.svg) |
| [The handoff mechanism](docs/user-guide/agent-handoff.html#handoff) | Plan, split, delegate, monitor, anomalies, resume | [plan and split](docs/user-guide/diagrams/plan-split.svg), [delegation](docs/user-guide/diagrams/delegate-paths.svg), [packets](docs/user-guide/diagrams/handoff-packet-anatomy.svg), [the evidence ladder](docs/user-guide/diagrams/context-ladder.svg), [the monitor loop](docs/user-guide/diagrams/monitor-loop.svg), [a job's life](docs/user-guide/diagrams/job-lifecycle.svg) |
| [The two review gates](docs/user-guide/agent-handoff.html#review) | Spec review, implementation review, round limits, arbitration | [review gates](docs/user-guide/diagrams/review-gates.svg), [acceptance tests](docs/user-guide/diagrams/e2e-gate.svg) |
| [Feedback loop and drift control](docs/user-guide/agent-handoff.html#drift) | Why every gate judges against the same written goal, and where that is enforced | [the goal-drift loop](docs/user-guide/diagrams/feedback-loop.svg) |
| [Evidence](docs/user-guide/agent-handoff.html#evidence) | What a run writes, the receipt, and the three ways to read a finished run back | [evidence](docs/user-guide/diagrams/evidence-flow.svg), [the session page](docs/user-guide/diagrams/session-page.svg) |

The prose those diagrams illustrate is [`references/delegation-flow.md`](references/delegation-flow.md).

[`docs/skill-structure.md`](docs/skill-structure.md) is the map of what the skill loads into context, and when.

## Driving from Codex

From v4.2.0 Codex can drive a run too. The flow, the gates, the config and the receipt are the same. Three things differ:

- **Jobs start outside Codex's sandbox.** A worker CLI inherits the sandbox it starts in, and inside it most of them cannot start. So Codex asks you to approve each command that starts, resumes or cancels a job. The job runner refuses one that runs inside the sandbox and says how to run it again.
- **Codex keeps its turn open while jobs run.** It has no scheduler like Claude Code's `/loop`. If you interrupt it, the jobs carry on, and `$agent-handoff resume` picks the run up.
- **The receipt records `codex_session`,** the Codex thread id. The cost receipt then counts the driver's tokens from the Codex transcript.

To approve the job runner once instead of at each job, add a rule to `~/.codex/rules/default.rules`, with the path of your install:

```python
prefix_rule(pattern=["bash", "/Users/you/.agents/skills/agent-handoff/scripts/delegate-job.sh"], decision="allow")
```

Know what it permits. With this rule Codex can start any configured worker outside its sandbox without asking you, and that includes an identity set to `allow-all`. Handoff never writes the rule.

This was tested with `codex exec` on macOS. The approval prompt in the interactive CLI, the desktop app, the IDE extension and Linux were not. Codex Cloud cannot drive a run, because the worker CLIs are on your machine.

## Cost Pressure Model

This section describes a run that Claude Code drives. When Codex drives, a Codex-backed job stays on the driver's own subscription. It still keeps the execution history out of the driver's context. To move work off that meter, give `fast_worker` another backend in the config.


Handoff saves Claude quota by keeping mechanical work off the Claude meter. Walking a batch migration file by file, writing boilerplate tests, and running a wide read-only scan all cost Claude tokens without needing Claude's judgment. Move them to the Codex subscription, and Claude still makes the planning and review calls.

The numbers below come from a showcase workload model. They are not API billing telemetry, and without reliable token logs Handoff does not invent token-savings figures. The table is generated by `scripts/showcase-cost-ledger.py`; the source ledger is `examples/showcase-cost-ledger.json`.

| Without Handoff | With Handoff |
|---|---|
| Mechanical edits bill the Claude API meter | Mechanical edits land on whichever backend the identity names — the Codex subscription by default |
| Execution history fills the driver's context | It stays in the job directory; the driver reads a result |
| "I delegated it" is just a claim | Every task has a jobId, with the real backend/model/effort in its meta |
| Token savings stay hand-wavy | The receipt says `codex_jobs`, `cc_jobs`, `copilot_jobs`, `cursor_jobs`, `antigravity_jobs`, and `roles_used` |

Three operating modes:

| Mode | Codex carries | Claude Code carries | Claude pressure | Best for |
|---|---:|---:|---:|---|
| Codex-only | 100% implementation and checks | 0% | 0.0x, but no independent sign-off | Low-risk tasks you can verify yourself |
| Handoff | ~70% implementation, checks, fixes | ~30% planning, splitting, full review | 0.3x | Many tasks, heavy mechanical volume, Claude API cost matters |
| Pure Claude Code | 0% | 100% full workflow | 1.0x, including mechanical edits | Tiny tasks or when the user explicitly wants Claude to do everything |

Receipt example:

```text
[Handoff session receipt]
phase: final fix
claude_session: 9836fe7e-4aca-47a6-83b5-69086b8db275
duration: 74min 12sec
codex_jobs: 2
codex_job_durations: job-t1=18min 12sec; job-t1-r2=6min 05sec
cc_jobs: 1
cc_job_durations: job-t2=9min 30sec
copilot_jobs: 1
copilot_job_durations: job-t3=4min 47sec
cursor_jobs: 0
cursor_job_durations: none
antigravity_jobs: 0
antigravity_job_durations: none
checks: bash scripts/check-skill-repo.sh .; jq schema check; git diff --check
anomalies: none
scope: project
config_source: project
roles_used: [{"role":"fast_worker","host":"codex","model":"gpt-fast","effort":"high","verified":true}]
receipt_schema_version: 8
```

When exact token telemetry is unavailable, Handoff reports verifiable behavior: which work ran on which backend, how many jobs and fix rounds, that the full diff was read against the acceptance criteria, and that the checks passed.

## What It Solves

You may already switch between Codex and Claude Code by hand. In practice that workflow breaks down:

- Claude Code is valuable for planning, judgment, and sign-off, but expensive for every mechanical edit.
- Codex is strong at implementation, long-context fixes, and batch migrations, but lacks an independent reviewer.
- "Delegate it to Codex" is usually just a claim: no job state, no record of the real model and effort, and nobody comes back to read the diff against the acceptance criteria.
- Users hear "I delegated it" but cannot see where the saving came from or whether quality slipped.

Handoff turns this into a protocol:

```text
Driver (Claude Code or Codex):
  plan -> split (adversarial gate) -> delegate -> monitor loop -> full review -> receipt

Worker CLI (background jobs, on the identity's configured backend):
  implement -> report -> bounded fix rounds on the same session
```

One channel carries delegated work: the Handoff background job (`delegate-job.sh --role <identity>`, with durable state, loop monitoring, and resume rework). It runs on whichever CLI the identity's `backend` names — Codex, Claude Code, GitHub Copilot, Cursor, or Antigravity — and everything about the job is identical on all five. In-process subagents are the two escape hatches, for a stuck-step assist or work no identity fits. Quality-critical steps stay in the driving session even though it is the expensive seat.

Routing is never re-decided per run. To move a task to another vendor, change the config, where the change is visible. The driver cannot quietly swap a row to a cheaper identity: `delegate-job.sh` refuses a per-job `--backend` that contradicts the identity's configuration.

Every split passes an adversarial gate first, answering three questions in writing: does this task really not need the expensive tier, will the integration cost of the boundary eat the saving, and does each row's identity match its actual stakes. A row that fails any of them gets its identity corrected, merged into a neighbour, or kept in Claude's hands.

Each role's model and effort live in one place, `.handoff/config.toml` (project or global). They are never copied into prompts or docs.

## Trigger Prompts

```text
agent handoff
Agent handoff: help me plan this task.
Hand the mechanical parts off to Codex in the background, then full-review.
Hand part of this refactor to Codex — check whether the split holds up first.
The Codex jobs finished; sign them off and give me the receipt.
/agent-handoff resume the last task from .handoff/ state.
/agent-handoff config
/agent-handoff tryout
/agent-handoff transcript
Show me the transcript of that Codex job.
Run the full handoff protocol and deliver a PR.
This conclusion is contested — have the arbiter blind-solve it before we decide.
```

## What It Delivers

### The workflow

- The driver, Claude Code or Codex, plans, splits, integrates, and signs off. The worker implements, runs checks, and reworks.
- Split gate: every row answers three questions in writing before it moves to a cheaper identity. A row that fails gets another identity or stays with Claude.
- Full review: the driver reads the whole diff against the acceptance criteria in `.handoff/goal.md`. A task gets three review passes by default (`implementation_max_rounds`); if findings are still open after the last one, the arbiter rules, and a rejection stops that task for you to pick up.
- Blind arbitration: on a contested call, `deep_reasoner` and `arbiter` answer without seeing each other's work. The driver rules, and the receipt records it.
- Plan review (every run): `deep_reasoner` reads the plan, read-only, before it reaches you. A blocking finding the driver declines goes to the arbiter once `spec_max_rounds` (default 1) runs out.
- Full protocol (opt-in, [`references/pr-delivery.md`](references/pr-delivery.md)): runs unattended from plan to a merge-ready, preview-verified PR. Merge, production, tags, force-push, deletion, destructive migrations, and external publishing each still need your explicit go-ahead.

### Jobs

- `scripts/delegate-job.sh` runs each task as a background job on Codex (`codex exec`), Claude Code (`claude --print`), Copilot (`copilot -p`), Cursor (`cursor-agent -p`), or Antigravity (`agy -p`). The job shape and lifecycle are the same on all five: submit, status, resume, cancel. State lives in `<repo>/.handoff/jobs/`.
- `scripts/goal-sync.py` guards `.handoff/goal.md` with a sha256 check, so the monitor loop and the driver can't overwrite each other.

### Evidence after the run

| Output | How to get it | What it shows |
|---|---|---|
| Session Receipt (schema v8) | Written at wrap-up of a run that delegated at least one job; `scripts/validate-receipt.py` checks it | Wall-clock `duration`; `codex_jobs`, `cc_jobs`, `copilot_jobs`, `cursor_jobs`, `antigravity_jobs` with per-job durations; checks; anomalies; `roles_used` with the backend, model, and effort that actually ran |
| Session page | `/agent-handoff visualise [<receipt-file>]` | The whole run on one loopback page: a clickable timeline, the run's goal file, each job's transcript, the cost receipt, session facts, denials and anomalies. The timeline's prose is hand-written and unchecked; every other tab is read from disk. [Release notes](docs/releases/v3.7.2.md) |
| Job transcript | `/agent-handoff transcript` | One job's `log.jsonl` as a readable HTML page, in any of the five backends' event formats. Drop a `log.jsonl` on the page to render a job from another repo |
| Cost receipt | `/agent-handoff cost-receipt` | Measured numbers only. Codex jobs: token counters (the CLI emits no cost). Claude jobs: the CLI's own `total_cost_usd`. Copilot jobs: token counters, premium requests, and nano-AIU, which are AI credits, not money. Cursor jobs: token counters, with no cost figure. Antigravity jobs: token counters, with no cost figure. No saving is computed. [Example](assets/v3.6.1-conversation-cost-receipt.png) |

From v3.11.0 one session's receipt, cost receipt, transcripts and timeline diagram sit in one folder, and from v4.1.0 each run's goal file is saved there too, `.handoff/sessions/<date>_<session_id>/`, so a plain listing sorts by day. The receipt's session is read from the environment when the receipt is generated: `claude_session` from `CLAUDE_CODE_SESSION_ID`, or `codex_session` from `CODEX_THREAD_ID` when Codex drives. Nothing reads the old `receipts/`, `cost-receipts/` and `transcripts/` folders any more. To move an existing repo, run `/agent-handoff migrate` in it: the driver shows the plan, then applies it. Outside Claude Code, run the script once without `--apply` to see its plan, then again with it:

```bash
python3 ~/.claude/skills/agent-handoff/scripts/migrate-sessions.py --repo <repo>
python3 ~/.claude/skills/agent-handoff/scripts/migrate-sessions.py --repo <repo> --apply
```

### Configuration

Five identities, each a `backend + model + effort` triple set on its own. `backend` picks the CLI that runs that identity's jobs.

| identity | carries | |
|---|---|---|
| `deep_reasoner` | architecture, ambiguous requirements, root-cause diagnosis, review of every plan | core |
| `fast_worker` | mechanical, spec-complete implementation and checks | core |
| `arbiter` | blind second solve for contested calls; rules when a review gate runs out of rounds | core |
| `e2e_tester` | writes the acceptance gate (Gherkin scenarios plus repo-native tests), then in a second job runs it and returns a validated PASS/FAIL/BLOCKED verdict | optional |
| `operator` | work whose result comes from running tools and is not a text diff: a long build, a headless render, a media or model API call | optional |

Setup writes `e2e_tester` only with `--with-e2e` (see [`references/e2e-acceptance.md`](references/e2e-acceptance.md)) and `operator` only with `--with-operator`, and it keeps an optional identity the config already has. All values live in `.handoff/config.toml`, project or global, and nowhere else.

**Upgrading from 3.x.** v4.0.0 replaces `e2e_specifier` and `e2e_verifier` with the one identity `e2e_tester`. An existing config keeps working: the core identities load as before, the two old sections are ignored, and each command prints a notice that names them. Run `/agent-handoff config` to migrate. The wizard fills `e2e_tester` from the old specifier, shows the diff, backs the file up, and `handoff-setup.py --rollback` restores it. For a global config, run `handoff-setup.py --scope global --preview`, then `--apply`. A job submitted with `--role e2e_specifier` or `--role e2e_verifier` is refused, and a fix round already in flight on one still resumes.

- `/agent-handoff config` opens the setup wizard: balanced, quality, or cost presets, editable per identity. It shows the exact diff before writing. Codex and Claude models come from their CLIs, Copilot models from account entitlements, Cursor models from `cursor-agent models`, and Antigravity models from `agy --output-format json models`. Cursor and Antigravity effort is fixed at `model`. After install it smoke-tests each configured backend.
- Rows that are not a text diff ([`references/artefact-rows.md`](references/artefact-rows.md)): a Rust release build, a Blender render, a clip assembled with ffmpeg, a voice track from a paid API. The worker leaves evidence files (a probe of each output, exit statuses, a contact sheet) and the driver reviews those in place of a diff. What no model can judge, such as how a voice-over sounds, waits for your sign-off.
- Skill change gate ([`references/skill-change-gate.md`](references/skill-change-gate.md)): change the workflow one dimension at a time, and keep a change only when repo evidence improves.

## Safety

- Each identity sets `permission_mode` to `default` or `allow-all`. See [the backend design](docs/specs/design_cli-backends.md#permission-posture) for the full mappings and research deviations.
  - Under `default`, Claude runs in `dontAsk` mode with the tools `Read Glob Grep Edit Write Bash`. Codex inherits your own config with no sandbox flags. Copilot runs with `--allow-all-tools` and keeps its path and URL checks. Cursor runs in its force mode under both postures; user or project deny rules in `.cursor/cli.json` are the only narrowing. Every writing Cursor job prints a bypass warning. Antigravity runs with `--dangerously-skip-permissions` under both postures, so the posture field changes nothing there and Handoff knows of no rule that narrows it. Every writing Antigravity job prints a bypass warning. Handoff writes nothing under `~/.gemini/`.
  - Under `allow-all`, each provider uses its own unrestricted mode. The five CLIs do not share one security posture.
  - Read-only overrides both the configured posture and the Claude environment override, though the environment value is still validated first. It drops Claude's worker allowlist and Copilot's allow-all flags; Cursor and Antigravity use `--mode plan`. On Antigravity, read-only rests on plan mode in print mode, and an allow rule in your `agy` settings might let a write through (not probed), so check the tree after a read-only Antigravity job.
  - A resumed job inherits its parent's posture and read-only setting. If the parent has no recorded posture, the resume uses `default`, never `allow-all`. Warnings follow the mode that actually runs.
  - No OS-level sandbox is added for Claude under `default`. Codex denials are not counted, and `permission_denied` is advisory, so verify edits and check results on disk.
- When Codex drives, only the commands that start or stop a worker run outside its sandbox, and each needs your approval or a rule you wrote. A worker job then has the permissions of its own CLI, not those of the Codex sandbox. See [Driving from Codex](#driving-from-codex).
- Delegating is not handing over control: architecture, the split decision, cross-task integration, security- and correctness-critical paths, and final acceptance all stay with the driving session.
- Never accept a diff you have not read, or an output whose evidence you have not opened, and never mark a task done because a worker said it finished.
- A worker makes no paid API call until you have agreed to a cap, which the goal file records. Each paid row gets its own allocation, and the worker logs every call before and after it is made. A worker inherits the driving session's environment, API keys included; a Claude worker runs without the `ANTHROPIC_*` and `CLAUDE_CODE_*` variables.
- Do not change repo visibility, tag releases, publish to registries, or announce externally without explicit permission.
- Do not use `git reset --hard` as the default rollback path. Prefer reviewable diffs or reverts.
- Git does not track `.handoff/config.toml` by default. Setup adds it to `.git/info/exclude` and leaves your `.gitignore` alone.
- No backend invents a model name. A failed model detection or a rejected model stops with an error you have to resolve. A Cursor model rejected at launch leaves a failed job and Cursor's message in `stderr.log`. An Antigravity model rejected at launch leaves a failed job, with `agy`'s message and its list of available models in `stderr.log`.
- The managed routing block, a persistent routing section Handoff can write into CLAUDE.md, is off by default. If its markers are corrupted in any of the five known ways, Handoff refuses to edit it and explains why.
- The full protocol (Plan→Goal→PR→Verification) follows the same rules. Merge, production, tags, force-push, deletion, destructive migration, and external publish each need their own explicit instruction, and an earlier "continue" does not count.

## Verify

```bash
bash scripts/check-skill-repo.sh .
python3 -m unittest discover tests
jq -r '.[].id' test-prompts.json
SOURCE_DATE_EPOCH=1782921600 python3 scripts/showcase-cost-ledger.py
```

These checks also run automatically on every push and pull request via GitHub Actions (`.github/workflows/checks.yml`).

## License

MIT

---

<div align="center">

<sub>Forked from **[LearnPrompt/partner-skill](https://github.com/LearnPrompt/partner-skill)** — MIT.</sub>

<sub>Acknowledgment: the done_when / anti-Goodhart / imperative-authorization vocabulary in `references/pr-delivery.md` draws on [loop-engineering](https://github.com/LearnPrompt/loop-engineering)'s goal-forging.md and guardrails.md (vocabulary and invariants only — not its YAML format or ceremony).</sub>

</div>
