# Agent Handoff — session evidence, transcripts, and receipts

## Context

`docs/specs/design_agent-handoff.md` is the design of record for the four phases where a run is decided and done. This document covers what those phases leave on disk, and the three artifacts that read it back: the transcript of one delegated job, the Handoff Session Receipt for the whole run, and the cost receipt derived from both.

Why any of this is a design and not a rendering detail: the flow's headline claim is that delegated work executed on another meter and stayed out of the driver's context. A driver can assert that in one sentence at the end of a run, and a summary is exactly what an unverified claim looks like. Everything here exists so the claim can be checked against files nobody typed.

This document replaces two earlier ones: `design_transcript-viewer.md` (shipped 3.6.0) and `design_cost-receipt.md` (shipped 3.6.1). Each described half of one flow. Both predate the copilot, cursor, and antigravity backends and receipt schemas v7 and v8.

### Scope

Covered: the `.handoff/` evidence store, transcript rendering, session receipt generation and re-validation, cost receipt generation, and migrating a pre-3.11.0 repo (`/agent-handoff migrate`).

| Out of scope | Where it lives |
| --- | --- |
| Plan, split, delegate, monitor, review | `docs/specs/design_agent-handoff.md` |
| The job primitive itself (`submit`/`status`/`result`/`resume`/`cancel`/`cleanup`) | `scripts/delegate-job.sh` header comment |
| Identity configuration and the setup wizard | `docs/specs/design_agent-identities-and-config.md` |
| E2E verdicts | `assets/verdict-schema.json`, `references/e2e-acceptance.md` |
| The illustrative workload model and its ledger | `examples/showcase-cost-ledger.json` |

The prose contracts agents load are `references/delegation-flow.md`, Phase 0 and Phase 5; `references/session-receipt.md`, the receipt contract; and `references/session-evidence.md`, the transcript, cost-receipt, visualise and migrate commands. The same flow drawn for a human reader is `docs/user-guide/diagrams/evidence-flow.svg`.

### The rule all four flows obey

Every field in every artifact traces back to a file read during the run. Three corollaries, each with a script behind it:

- **Generated, never typed.** `make-receipt.py` refuses to print an invalid receipt, `validate-receipt.py` re-checks a written one, and neither renderer accepts a prose section a driver fills in by hand.
- **Measured, never repriced.** Tokens metered by one vendor are never converted into another vendor's list price. The `$64.195302` "avoided spend" figure in the retired v2.0.0 archive receipt is the specific move this rules out, and `CLAUDE.md` forbids it independently.
- **A gap is named, never zeroed.** `unknown`, `running`, `cancelled`, `failed`, `unscoped`, `unavailable`, `inherit (unresolved)` and `not recorded` are all real output values. A measured zero prints `0`, and the two facts stay distinguishable.

### Producers and readers

| Artifact | Written by | Read by | Contract |
| --- | --- | --- | --- |
| `.handoff/jobs/<jobId>/` | `delegate-job.sh`, while the job runs | monitor loop, all three renderers | `delegate-job.sh` header |
| `.handoff/session-start` | `make-receipt.py --start`, Phase 0 | `make-receipt.py` | one ISO stamp |
| `.handoff/goal.md` | driver and monitor loop through `goal-sync.py` | driver, a resumed session, Phase 5's `anomalies`, `make-receipt.py`, and the session page for a receipt that saved no goal | `references/goal-file-template.md` |
| `.handoff/rejected/<task-id>.patch` | driver, when the arbiter rejects a main-repo row | the user, a run reopening that row | none; `git apply` input |
| `.handoff/sessions/<date>_<session_id>/receipt-<stamp>.md` | `make-receipt.py`, at wrap up | `validate-receipt.py`, `render-cost-receipt.py`, `handoff-session-ui.py` | `assets/receipt-schema.json` |
| `.handoff/sessions/<date>_<session_id>/goal-<stamp>.md` | `make-receipt.py`, at wrap up, when `goal.md` names a job the receipt indexes | `handoff-session-ui.py` | `references/goal-file-template.md`; a byte copy |
| `.handoff/sessions/<date>_<session_id>/transcript-<jobId>.html` | `render-transcript.py`, `handoff-session-ui.py` | a human | none; it is a page |
| `.handoff/sessions/<date>_<session_id>/cost-receipt-<stamp>.{md,html}` | `render-cost-receipt.py` | a human, and the README showcase | none; it is a page |
| `.handoff/sessions/<date>_<session_id>/diagram/session-timeline-<stamp>.svg` | the driver, through a diagram skill | `handoff-session-ui.py` | `docs/specs/design_session-visualisation.md` |

---

## Flow 1 — Gather and persist session evidence

### Evidence accumulates during the run, not at the end

Nothing in Phase 5 collects anything the run did not already write. Each job's own directory is the unit:

| File | Written | What later reads it |
| --- | --- | --- |
| `prompt.md` | at submit | the transcript's first row |
| `run.sh` | at submit | audit: the command actually executed |
| `meta` | at submit, `key=value` | role, backend, model, effort, each value's source, `submitted_at`, `parent`, `mode`, and on an antigravity resume `resumed_session` |
| `log.jsonl` | streamed by the worker | transcript rows, usage folding, denial counts |
| `stderr.log` | streamed by the worker | the anomaly rule in Phase 3 |
| `pid`, `exit_code`, `cancelled` | at submit, at exit, on cancel | `job_state()` |
| `session_id` | extracted at the end (an antigravity id from `init`'s `conversation_id`), or assigned at submit on copilot | `resume` |
| `usage.json` | copilot only, at exit | the copilot token and credit columns |

`job_state()` lives once, in `scripts/handoff_runtime.py`, mirroring `delegate-job.sh`. Absence of `exit_code` is never `RUNNING` on its own: a worker that died without writing one is `FAILED`. Both renderers import that single implementation rather than re-deriving it.

### Two writes that are ordered, and one that is contended

Phase 0 stamps `.handoff/session-start` **before** any job is submitted. `make-receipt.py` counts only jobs whose `submitted_at` falls inside the session window, on the grounds that anything outside it belongs to another run. A marker stamped after the fact therefore drops the run's own early jobs, which used to produce a structurally valid receipt indexing fewer jobs than it counted; the declared `*_jobs` counts are now checked against the measured `*_job_durations` and a mismatch refuses to emit, because that receipt is the one input the cost renderer cannot work around. With no marker and no explicit `--started-at`, the tool refuses to emit rather than accept a remembered start time. `--ended-at` pins the far end of the window in place of the current clock, so a past run's receipt can be regenerated without its elapsed time growing to today.

`.handoff/goal.md` is written by both the driver and the Phase 3 monitor loop, so `goal-sync.py` reads and writes it under a `--expect-sha256` compare-and-set. A lost status update is a silent evidence loss, which is why this is not a plain file edit.

### The review record is kept in the goal file

Both review gates write their record into `.handoff/goal.md` through `goal-sync.py`. The `## Spec Review` block holds every spec round. Task statuses carry `rework-<n>`, `arbitration`, and `rejected`. The `## Arbitration` block holds one line per escalation whatever the verdict, naming the arbiter's jobId, or the refusal message when `submit` failed before a job existed. A rejection adds a handover to Notes and sets the row's diff aside, as a patch or a kept worktree. The file is rewritten per run, which is what lets the spec review's once-per-run marker reset without a cleanup step. It is also why the receipt keeps a copy of it (Flow 3).

The driver types those lines. What makes them checkable is the jobId: the arbiter's ruling is the last agent message in that job's `log.jsonl`, and `render-transcript.py` shows it. A driver that records `approve` against a job whose log says `reject` is caught only if someone opens the job; no script compares the two. That guard is weaker than the receipt's, and *Not doing* names the stronger one this design deferred.

A refused round leaves nothing behind. `resume` checks the cap before it creates a job directory, so every `-r<n>` directory on disk is a round that was allowed and started, and the receipt's job counts cannot include a round the cap stopped. A directory does not prove the review pass completed: it is created before launch, and the job's own state says how it ended.

### Phase 5 probes; it does not recall

Every receipt field has a source the driver reads at wrap-up:

- the driving session: `claude_session` from `CLAUDE_CODE_SESSION_ID`, which Claude Code sets in every Bash tool subprocess, or `codex_session` from `CODEX_THREAD_ID`, which Codex sets in every shell call (4.2.0). `make-receipt.py` reads both itself
- job counts and per-job durations: each job's `meta` (`backend=`, `submitted_at`) plus the mtime of its `exit_code`. A job with no `exit_code` reads the state `job_state` gives it, `running`, `failed` or `cancelled`, so a worker killed before it wrote one is never indexed as live (4.1.1)
- `duration`: the start marker to now, wall clock, including time blocked on a human approval
- `scope` and `config_source`: `handoff-config.py resolve`
- `roles_used`: each job's `meta` for role, model and effort; `handoff-config.py resolve` for `verified`
- `anomalies` and `checks`: what the run actually did, including a denial count that a zero exit code hides, and one `arbitration:` entry per line of the goal file's `## Arbitration` block, joined with the other anomalies on a single line

A role with `verified: false` is listed with the flag as it stands. Dropping it, or promoting it to look cleaner, is the failure mode the field exists to catch.

The probe ends in a file rather than a message. The receipt is on disk under `.handoff/sessions/<date>_<session_id>/` before the session ends, which is what lets the three readers in the next flows find the run at all.

### The session folder

Until v3.11.0 one run's evidence sat in four places: `receipts/`, `receipts/diagram/`, `cost-receipts/` and `transcripts/`. Reviewing a run meant joining them by stamp and jobId by hand. Everything a reader produces from one session now sits in one folder:

```
.handoff/sessions/<date>_<claude_session>/
  receipt-<stamp>.md
  goal-<stamp>.md                      when goal.md names a job the receipt indexes
  cost-receipt-<stamp>.md
  cost-receipt-<stamp>.html
  transcript-<jobId>.html
  diagram/
    session-timeline-<stamp>.svg
    session-timeline-<stamp>@2x.png      optional; nothing reads it
```

**The folder is the session; the stamp is the run.** One Claude Code session often holds several runs: in local data, 4 sessions held 2–3 receipts each. So file names keep the run stamp, and a name carrying only the session id would overwrite. The stamp has a second job: Flow 4 reads the run's end from `receipt-<stamp>.md`, so a receipt without one loses its driver interval.

**A folder's name is a date and a session id.** `20261008_1c9ced0c-a654-4734-a856-d98a6aa1f7de` is a session whose folder was created on 8 October, so a plain directory listing reads in date order and a session can be found by day. The date is UTC, like the stamps, and comes from the receipt's stamp when a receipt creates the folder. A folder created earlier, by a mid-run transcript, takes the day it was created.

**The session id is the key, and the date only sorts.** A folder keeps the date it was created with. One session in 40 in local data held receipts on two dates, and a date per receipt would split it into two folders. So every writer looks the session up first: a folder whose name carries that id wins, and only a session with no folder yet takes a new date. If two folders ever carry one id, the earlier name wins for writes, and readers still see the receipts in both. A name under `sessions/` that is neither `none` nor eight digits, an underscore and a session id is not a session folder, and readers skip it.

**`none` has no date.** A receipt with `none` goes to the one `sessions/none/` folder, where the stamps keep unrelated runs apart. `none` is not a session, so no single date describes it, and it sorts after every dated folder. Nothing reads a folder as a unit: the session page indexes one receipt's jobs, and goal association goes by jobId. So a shared `none` folder merges nothing.

**Transcripts go where their job's receipt is.** A job has no session of its own; a receipt claims it by listing it in a `*_job_durations` field. A transcript is filed under the session of the newest receipt that indexes its job. Newest means the greatest stamp, with ties going to the greater session id. Mid-run, before any receipt exists, it is filed under the current Claude Code or Codex session, and under `none` when neither variable is set or both are. That fallback is attribution at render time, not proof of the session that submitted the job: rendering an unindexed job from a later session files it under the later one. The session page and the standalone renderer call one function for this, and the page computes the path once per render. Two callers deriving the rule separately would eventually write a page where the other one looks for it.

**Old receipts still index.** Stored receipts span schemas 3 to 8. Finding a job's owner reads only the block's `*_job_durations` fields, with the same tolerant `extract_block` the validator uses. It requires neither v8 nor the job directories. Rendering a cost receipt from an old receipt is still refused, as Flow 4 says.

**A session id is a path segment, so it is checked where it becomes one.** The value is `none` or `[A-Za-z0-9][A-Za-z0-9._-]*`, in full. `validate()` checks it. But the cost reader and the session page never call `validate()`, and a transcript's fallback id comes from the environment rather than a receipt. So the check that matters lives in the one helper every writer goes through to build a session path. That helper checks the raw value, not a stripped copy. It also refuses a symlink anywhere from `.handoff/` down to the file it returns. Schema 8 does not move: every stored receipt already conforms.

**Nothing reads the old layout.** A dual read would keep two sources of truth about where a run's evidence lives, for as long as anyone kept an old folder. Instead, `scripts/migrate-sessions.py` moves an existing repo once. Where a reader finds nothing under `sessions/` and a legacy folder exists, its error names that command.

### Migrating an existing repo

`migrate-sessions.py --repo <repo>` prints a plan; `--apply` carries it out. It works out every destination before it moves anything, using both the legacy receipts and any already under `sessions/`. A session's new folder takes the date of its earliest receipt, and one that already exists keeps its name. So a run interrupted halfway and started again finishes the job rather than misfiling what is left. It never overwrites. It installs each file with a hard link that fails when the target exists, and only then removes the source. A dangling symlink at the target counts as a target. A receipt that cannot move, whatever the reason, keeps its cost receipts, diagrams and owned transcripts where they are. Filing them under `none` would misfile them for good, and an existing file at the destination is not evidence of where the rest belongs.

A legacy receipt reading `none` is the one case where the migration changes evidence rather than moving it. When `make-receipt.py` saved that receipt, it printed `saved: <absolute path>` on stderr, into the driver's own Claude Code transcript. The migration searches `~/.claude/projects/*/*.jsonl` for that exact line. It skips the session running the migration and counts distinct sessions. On exactly one, it rewrites the `claude_session` line to that session's id, checks that every other field of the block is unchanged, and files the receipt under it. It reports which transcript matched. On zero or several matches, the receipt goes to `sessions/none/` as it is. If a transcript cannot be read, the count cannot be trusted, so the receipt stays in `receipts/` and is reported. This keeps the receipt generated rather than typed: a script derives the value from a file the run wrote, and the stamp, duration and job index are untouched. Cost receipts rendered before the rewrite still say `none`, so the migration prints a re-render command for each. It finds them by reading the folders, so the list survives an interrupted run.

Files it does not recognise stay where they are and are listed, and so does any symlinked source. The legacy folders are removed only once they are empty.

From v3.11.1 the skill exposes the script as `/agent-handoff migrate [<repo>]`, so a user upgrading a repo does not need the script's path. The driver runs the plan first and shows its `summary:` line and every `rewrite`, `skip` and `leave` line. It then applies the plan without a second confirmation, because the sub-command is the request and the script never overwrites. On exit 0 it runs each printed `re-render:` command. On exit 1 it reports the files the script skipped or left behind and stops. It never moves or edits one of them by hand, because the script refused that file for a reason, and a hand-edited `claude_session` is a typed receipt field. Exit 2 means there is no `.handoff/` to migrate. The sub-command delegates nothing. The script and its output are unchanged, and the readers' legacy-layout errors still name the script, which works with or without Claude Code.

### Five telemetry shapes under one layout

All five backends produce the same job directory. What differs is the shape inside `log.jsonl`, and that difference is contained in the readers:

| Backend | Terminal record | Tokens | Cost or credits | Denials |
| --- | --- | --- | --- | --- |
| codex | `turn.completed` / `turn.failed`, `usage` | five counters, summed across turns | none emitted; the work runs on a subscription | not reported |
| claude | `type: result` | `usage`, plus `output_tokens_details.thinking_tokens` | `total_cost_usd`, `costBasis: list` | `permission_denials[]` |
| copilot | `type: result` in the log; `usage.json` beside it | `tokenDetails` and `modelMetrics` in `usage.json` | premium requests and nano-AIU: AI credits, no currency | typed `tool.execution_complete` with `error.code == "denied"` |
| cursor | last `type: result` with `usage`; `session_id` starts on line one | `inputTokens`, `outputTokens`, `cacheReadTokens`, `cacheWriteTokens`; no reasoning count | no cost figure or credits | completed `tool_call` with a typed `result.rejected` |
| antigravity | `event: result` with `status`, `error` and `denied_actions`; `init` carries `conversation_id` on line one | the sum of each `step_update`'s `usage`: input, output, cache read, and reasoning from `thinking_tokens`; no cache-write count | no cost figure or credits | `result.denied_actions`, and only there |

Copilot's file carries two meters with two different scopes. `tokenDetails` and `modelMetrics` are per invocation, so a parent job and its fix round add up. `totalPremiumRequestCost` and `totalNanoAiu` at the top level are cumulative for the whole Copilot session, so summing those across a resume double-counts the parent. The per-invocation figures under `modelMetrics` are the ones read. That held on 1.0.83. On 1.0.109 every counter in the file, `modelMetrics` included, is cumulative over a resumed session, so a copilot fix round's row repeats its parent's usage and the run's total counts it twice. 4.0.1 records this and does not correct it (`docs/specs/design_cli-backends.md`, *Follow-ups*). An absent `usage.json` is `unknown`; a file of zeros is a measured zero.

Cursor's `result.usage` is per invocation, so a parent and its fix round add up. The last `assistant` event supplies the agent message; `result.result` repeats the whole narration. `shellToolCall.args.command` supplies commands, and `system/init` supplies the display model name. A job without `result` has unknown usage.

Antigravity's `result.usage` and `result.duration_seconds` are cumulative over the whole conversation: in the resume probe, `result` reported 23,989 input tokens against 12,143 on its own steps, the parent's 11,846 plus the round's. So the cost reader sums the `usage` on this log's own `step_update` events, which is per invocation, and a parent and its fix round add up. The step sum equalled `result.usage` on every fresh run checked and the per-invocation delta on every resume. The last `agent_response` step supplies the agent message, the text chunks of one `step_index` joined in order, because `result.response` joins every agent message of the invocation. `run_command`'s `CommandLine` supplies commands, and `agy` logs no exit code for one, so a command carries no status. `init.model` echoes the selector Handoff passed, so the model comes from `meta`. A job without `result` has unknown usage and an unknown denial count, never zero.

### There is no per-event clock, and only two formats pretend otherwise

Codex `exec --json` emits no timestamp on any event; across 280 events in the original four sample jobs the complete key set was `type`, `thread_id`, `item`, `message`, `error`, `usage`. Claude and copilot events do carry one. So the transcript reads a per-event time where the format supplies it and falls back to sequence position where it does not, and the job-level window comes from `submitted_at` plus the `exit_code` mtime — the same evidence the receipt's durations use. Nothing infers a clock from a neighbouring event.

### The store is plaintext, local, and quotable

A job's `log.jsonl` holds whatever the worker read: the largest single event in the sample set was 110 KB of file contents. `.handoff/` is gitignored in this repo and in the target repos observed so far, but that is not a repo-wide guarantee — `handoff-setup.py` accepts `--exclude-choice self` and `track`, both of which leave `.handoff/` tracked. `render-transcript.py` therefore runs `git check-ignore -q` on its own output path and prints a one-line warning when the page is not ignored. Committing a transcript by accident is a real disclosure, and the warning is the cheapest thing that catches it.

What a resumed session inherits is this directory and nothing else: the final task statuses in `goal.md`, the job directories, the saved receipts, and the e2e verdicts. `/agent-handoff resume` reads those rather than re-deriving state from the repository. A row marked `rejected` is shown first, with its `## Arbitration` line, the handover in Notes, and its saved patch or kept worktree, and the resume never reopens it by itself: an arbiter rejection is final for the run, and what happens next is the user's call.

---

## Flow 2 — Session transcript

`/agent-handoff transcript [<pid|jobId|folder>]` renders one job's `log.jsonl` as a self-contained HTML page and opens it. The same page accepts a dropped `log.jsonl` with no generation step.

### Why `result` is not enough

`delegate-job.sh result` prints the last agent message, a command count, usage, and any denial count. That answers "what did it conclude". It does not answer "what did it do, and why did it conclude that", which is the question a driver has when a verdict looks wrong or a monitoring tick shows an anomaly. In the sample jobs the ratio was 16 agent messages to 111 command pairs, and `result` also ignored a `turn.failed` and a top-level `error` that were sitting in the log.

### One artifact, two entry points

`assets/transcript-viewer.html` is the whole viewer, around 55 KB: vendored `marked.min.js` v15.0.12 (MIT), the viewer's CSS and JS, an empty payload slot, and a dropzone. `scripts/render-transcript.py` resolves an identifier to a job directory, reads its state files, substitutes the payload, writes `.handoff/sessions/<date>_<session_id>/transcript-<jobId>.html` (the session is the job's owner, *The session folder*), and opens it; `--no-open` prints the path for headless use.

All log parsing lives in the page's JavaScript. A dropped file has no Python beside it, so any parsing done in Python would need a second implementation in another language to keep the drop path working. Python only finds the job and injects `log_text` unparsed, so both entry points run the same normalizer.

### Normalization: one ordered list, correlated by id

Every row keeps the **source position** of the line that first produced it, and the list renders in that order. Correlation replaces a row's content in place rather than appending:

- codex `item.*` events correlate on `item.id`, folding 111 `started`/`completed` pairs into 111 rows and rendering an in-flight job whose last item has a start and no completion. Events with no item id — `thread.started`, `turn.*`, the top-level `error` — each keep their own position.
- claude content blocks are separate rows inside their event, joined on `tool_use_id`. A `tool_result` arrives inside a `user` event; joining fills in the row's output and keeps the call's name and input. A result never replaces a call.
- copilot folds `tool.execution_start` and `tool.execution_complete` on `toolCallId`, and drops `ephemeral: true` deltas: one small job produced 82 of them.
- cursor folds `tool_call` `started` and `completed` on `call_id`; typed `rejected` results mark denials. `thinking` events are skipped.
- antigravity folds `step_update` events on `step_index`: an `agent_response` step's `text_delta` chunks join into one agent row, and a `tool` step becomes one tool row that its `DONE` or `ERROR` state completes. A `user_input` step carries no text and is dropped.

| Normalized kind | codex `exec --json` | claude `stream-json` | copilot JSON | cursor `stream-json` | antigravity `stream-json` |
| --- | --- | --- | --- | --- | --- |
| `user` | — | — | `user.message` | `user` text blocks | — (`user_input` carries no text) |
| `agent` | `agent_message` | `assistant` text blocks | `assistant.message` with `phase: final_answer`, or with no `phase`, text and no `toolRequests` | `assistant` text blocks | `agent_response` steps, chunks joined |
| `reasoning` | `reasoning` | `thinking` blocks | — | — (`thinking` skipped) | — |
| `command` | `command_execution` | `tool_use` on a shell tool | `tool.execution_start` for `bash`/`shell` | `shellToolCall` started | a `tool` step with a `CommandLine` parameter |
| `tool` | — | any other `tool_use` | any other tool call | other `tool_call` kinds | any other `tool` step |
| `file_change` | `file_change` | a *successful* edit or write tool | a *successful* `create`/`edit`/`str_replace`/`write` | a successful `editToolCall` | a successful `tool` step with a `TargetFile` parameter |
| `mcp` | `mcp_tool_call` | `mcp__*` tool names | — | — | — |
| `web_search` | `action.queries` where present, else the truncated `query` | — | — | — | — |
| `error` | `error` items and the top-level `error` | `is_error` on a result | `session.error`, a failed call, `error.code == "denied"` | failed edit; unmatched completion (other failed calls retain their tool kind) | failed edit (other failed calls retain their tool kind) |
| `lifecycle` | `thread.started`, `turn.*` | `system` init, `result` | `assistant.turn_start`/`turn_end`, `result` | `system/init`, `result` | `init`, `command_result`, `system_message`, `error_message`, `result` |

Two rules in that table earned their place. A file-change row from claude, copilot, cursor, or antigravity is **provisional** until its result arrives: a failed Edit or a refused write is demoted to an error row, because a refused write rendering as a completed file change is the viewer lying about the repository. Copilot's denial is read from the typed `error.code`, cursor's from `result.rejected`, and antigravity's from `result.denied_actions`, never pattern-matched out of a message string. Antigravity's tool-step states cannot stand in for it: the same refused write ended as a `DONE` step with no error in one probe and as an `ERROR` step in another, and both times it was listed in `denied_actions`.

### The backend is declared, or inferred from a type unique to one format

Copilot's terminal event is `type: "result"`, the same type name claude and cursor `stream-json` use with different payloads. So the branch is chosen by the declared `meta.backend` on a generated page, and on a dropped log by scanning for a type only one format emits (`assistant.turn_start` or `tool.execution_start` for copilot, an `item.` prefix for codex, `tool_call` or `thinking` for cursor, a top-level `event` key holding a string for antigravity, because claude's partial-message `stream_event` also has an `event` key but holds an object there). Shared types do not seed the guess, and a test asserts that one `result` line parses differently under each declared backend. A metadata-free cursor log containing only shared types cannot be identified and reaches the shared parser. No antigravity event name collides with another backend's, because it discriminates on `event` and the others on `type`.

### The prompt row

`log.jsonl` does not carry the job's prompt on codex or claude, so the payload carries `prompt_text` from `prompt.md` and the page renders it as the first row. A copilot log carries the prompt itself as `user.message`, so the injected prompt is suppressed when it duplicates one already in the stream. An antigravity `user_input` step carries no text, so the page drops it and keeps the injected prompt. Exactly one prompt row, whichever backend ran.

### Nothing is dropped, and nothing disappears without a mark

An event or block matching no rule renders as a labelled row with its JSON collapsed inside. Expanded detail for a *recognized* row also shows its full source object, so a field the mapping table does not name stays reachable. An interior line that fails to parse renders as a visible `unparsed line N` row carrying its raw text. Only a trailing unparseable line is treated as an in-flight partial write and rendered as a muted "log continues" marker, because the worker appends while the page may be reading. A transcript that quietly discards evidence is worse than no transcript.

### The header is a snapshot

The header carries what the job's own files know: label, role, backend, model, effort, `read_only`, the job window, state from `job_state()`, and usage from the terminal event. `generated_at` renders alongside them, so a page of a job that was still running is not mistaken for its final state. A resumed job carries `model=inherit`, and one written before v3.5.0 has no `backend` or `role` line either; those render as "inherited from parent" and "not recorded", never as a blank or a guess, and the parent job id links out where its directory exists.

### Escaping and the markdown boundary

Every string in a log is untrusted. The live vectors are event-handler attributes that fire on insertion (`onerror`, `onload`) and `javascript:` URLs; a `<script>` element inserted through `innerHTML` does not execute. So the boundary is not "keep script tags out", it is "never build markup from log content".

- Markdown is applied to agent and reasoning text only. Commands, shell output, tool results, MCP payloads, file paths, header values, thread ids, unknown type names, row labels and `unparsed line N` bodies all reach the DOM through `textContent`.
- Overriding a `marked` renderer inherits its escaping duties. Three overrides, against the pinned v15 token-object signatures: `html({text})` returns its text escaped, so raw HTML in a message displays as visible text and prose that legitimately mentions `Vec<T>` survives; `link({href, title, tokens})` and `image(...)` reject any scheme outside `http:`, `https:`, `mailto:` and `#`, rendering the rejected URL as plain text, and attribute-escape the surviving `href` and `title` themselves. `link` receives tokens rather than rendered text, so the override calls `this.parser.parseInline(tokens)` or the link's contents vanish.
- The payload slot is a separate boundary. `handoff_runtime.inject()` writes JSON into `<script id="handoff-payload">` with every `<` rewritten as its six-character JSON unicode escape (backslash-u-0-0-3-c), so no closing-script sequence in captured output can end the element early. That protects the element boundary only and says nothing about DOM insertion, which the two rules above govern.

`marked.min.js` was scanned against this repo's three gates before it was vendored: no CJK, no secret-pattern hits, no high-risk command text. DOMPurify was rejected as 22 KB of a second vendored blob solving what three overrides solve.

### Identifier resolution refuses rather than guesses

The argument is optional. Resolution stops at the first match: a path or existing directory; the reserved selector `last` or an omitted argument, meaning the newest job by `submitted_at` with ties broken on mtime then name; an exact directory name; an all-digit argument matched against `pid` files; a suffix or substring match on the directory name.

`last` is checked before label matching, so a job whose label is literally `last` cannot intercept it and stays reachable by its full name. Two collision rules make the silent-wrong-job cases visible: an all-digit argument matching both a pid and a label is reported as ambiguous rather than resolved by step order, and a suffix match returns **every** matching round, so `<label>` and its `-r2` resume are both printed rather than one being picked and the other hidden. Any step yielding more than one candidate lists them and exits 2.

---

## Flow 3 — Session receipt

### It indexes the run; it does not summarize it

The Handoff Session Receipt (`assets/receipt-schema.json`, schema v8) records phase, session id, wall-clock duration, checks, anomalies, five job counts with five matching duration lists, config scope and source, and `roles_used`. Those fields settle *which* jobs belong to the run and *what* executed them. No token or cost figure appears in the receipt at all. That omission is deliberate, and Flow 4 is what fills it.

### One count per backend, read from the job's own meta

The five pairs are `codex_jobs` / `codex_job_durations`, `cc_jobs` / `cc_job_durations`, `copilot_jobs` / `copilot_job_durations`, `cursor_jobs` / `cursor_job_durations`, and `antigravity_jobs` / `antigravity_job_durations`, with durations keyed by jobId and fix rounds included. `make-receipt.py` partitions the job directories by each `meta`'s `backend=` line: a directory with no such line predates backend dispatch and is codex by construction, and so is one naming a backend this version does not know. A copilot, cursor, or antigravity job is never folded into another count, and `roles_used[].host` accepts `antigravity`. `--antigravity-jobs` defaults to `0`. In `roles_used`, `host` is the CLI that executed the role, unrelated to the runtime that loaded `SKILL.md`.

### Validated before it is written

`make-receipt.py` builds the fields, runs `validate-receipt.py`'s validation on them, and prints nothing when any check fails, so nothing invalid reaches disk. What passes is written to `.handoff/sessions/<date>_<claude_session>/receipt-<YYYYMMDDTHHMMSSZ>.md`, stamped from the same `now` the receipt measures to. Validation is that one pass, before the write; `validate-receipt.py` re-reads a written receipt on demand and in CI. One check lives here rather than in the validator, because it is about serialization rather than about a field: a value carrying a newline is refused, since the receipt is one line per field and such a value splits the block where `extract_block()` stops reading, losing every field after it. Printing a truncated receipt made that visible to whoever ran the command; saving one by default would leave it on disk for the cost receipt and the session page. Until v3.8.1 this section claimed the generator re-read its own output. It never did. The claim is dropped rather than implemented: re-reading a file the same process serialized a line earlier checks the filesystem, not the receipt. `receipt_schema_version` must be exactly `8`; a v7 receipt fails, and that failure is the signal to regenerate rather than hand-patch.

### The save is the default, because the readers were already promised it

Writing the receipt used to be a `--save` flag, and neither of the two files the driver loads at runtime named it. Phase 5 of the flow document (`references/delegation-flow.md` since v3.12.0) said "emit", which puts the receipt on stdout and nowhere else. Two commands read that directory for their default input, `/agent-handoff cost-receipt` and `/agent-handoff visualise`, and `/agent-handoff tryout` closes by writing one there. The README already described the receipt as written at wrap up. Saved receipts do exist in this repo, because a driver that read `make-receipt.py --help` or this document found the flag. That is the problem stated precisely: whether a run left its receipt on disk depended on the driver noticing something the runtime prose never mentioned. Downstream, the only thing that catches the miss is `render-cost-receipt.py`'s "no saved receipt found" error, and it fires long after the run it needed is over.

From v3.8.1 the write is the default and `--no-save` is the opt-out, kept for the two cases that want the block alone: the CI roundtrip that pipes into `validate-receipt.py`, and a past run's receipt regenerated with `--ended-at` that should not deposit a second file. A same-stamp write still overwrites, which is why regeneration is the case that has an opt-out at all.

The guard moves from prose into the script, the direction the rest of this document argues for. What stays prompt-shaped is one step earlier: nothing makes the driver reach Phase 5 and run the generator. The flag is no longer a way to lose the evidence; skipping wrap up still is.

### A run that delegated nothing gets no receipt

The receipt indexes jobs. A run with none in its window has five counts of `0` and five lists of `none`. All that is left is a wall-clock duration and the fields the driver typed: phase, checks, anomalies and roles. That is a summary under a receipt header. It also hands the cost receipt and the session page a run with nothing on it to read. From v4.0.3 `make-receipt.py` refuses it.

The test is measured. After `job_durations()` scans the window, a total of zero across all five backends is added to the same failure list as the field checks. The generator then prints nothing, writes nothing and exits 1, with or without `--no-save`. The declared `--*-jobs` counts do not decide it, because they must already equal the measured ones. A `running` job counts. No flag skips the refusal.

Two kinds of run reach it. A run that submitted nothing has no receipt, and the report says so. A run that did submit jobs and is still refused has a wrong window or a missing `meta`. The driver checks the marker and the job directories against the goal file's jobIds. It regenerates with `--started-at` when they support a corrected window, and otherwise reports that the receipt failed and names the missing evidence. The refusal message gives the window remedy; Phase 5 of the flow adds the missing `meta`.

A job is a directory under `.handoff/jobs/`. Setup's smoke check runs outside the job runner: either a dry-run `submit`, which writes no directory, or a direct call to the CLI. So setup no longer stamps `.handoff/session-start` or closes with a receipt. The stamp existed only for that receipt, and running setup in the middle of a run reset that run's start. A tryout submits one job per core identity, so it keeps its receipt unless every `submit` was refused before a job existed. The spec review and an arbiter job count, so a plan the arbiter rejects before Phase 2 still gets its `planning` receipt.

The validator and schema 8 do not change. A zero-job block is well-formed; the generator just stops writing one. A stored zero-job receipt still validates, and the cost receipt and the session page still read it. With no receipt named, both readers take the newest saved one. After a run that delegated nothing, that receipt belongs to an earlier run, and `references/session-evidence.md` tells the driver to say so.

### The run's goal is kept with its receipt

The receipt indexes which jobs ran and on what. It says nothing about why: the plan, the split, the review dispositions, the rulings and the notes all live in `.handoff/goal.md`. That file is rewritten for each run. Until v4.1.0 the session page read the working-tree copy, and showed it only when its jobIds matched the receipt. So an older receipt lost its goal when the next run started. In one session in local data, one folder held receipts from two runs, and the working tree's goal already described a third run. The first run's goal was gone. The second run's goal survived only because the user copied it by hand.

From v4.1.0 `make-receipt.py` saves the run's goal file beside the receipt, as `goal-<stamp>.md` with the receipt's own stamp. One session can hold several runs. A single `goal.md` in the folder would be overwritten by the next run and shown under the wrong receipt.

The copy is filed only with a run the goal names. A tryout writes no goal file, and a past run's receipt regenerated with `--ended-at` runs after the goal has moved on. Copying unconditionally would attach another run's goal to either of them. So the generator copies `goal.md` only when it names a job the receipt indexes. It reads only the fields where the flow writes this run's job ids:

- the Tasks table's `jobId` column, read by token, because drivers annotate the cell (`job-… (af87197, merged efa24ae)`);
- the id after `round <n>: ` on each `## Spec Review` line;
- the third ` · ` field of each `## Arbitration` line.

A reason, a ruling's explanation or a Note can cite an earlier run's job, so none of them counts. The Spec Review and Arbitration fields let a `planning` receipt keep its goal. When the arbiter rejects a plan before Phase 2, no task has a jobId, and the goal file is the only record of why.

The guard and the copy read the same bytes. `goal.md` is read once and checked, and those bytes are written to a temporary file and renamed into place. A `goal-sync.py` write between the check and the copy therefore cannot change what is copied. The copy is written before the receipt. If it fails, the generator exits 1 and saves no receipt, so a retry writes both. A same-stamp retry overwrites both. A regenerated receipt whose goal no longer matches leaves an older same-stamp copy in place. The reader re-applies the rule, so that copy is shown only if it still names a job this receipt indexes.

`--no-save` writes neither file. The copy is not a receipt field, so schema 8 and the validator do not change. When nothing is copied, the generator prints one `goal: not saved (…)` line with the reason. That line does not start with `saved:`, because the migration searches transcripts for that prefix to recover a receipt's session.

### The session id is read, not recalled

`claude_session` used to be typed by the driver. The runtime prose said "`claude_session` is the current session" and gave the driver no way to learn it. Drivers that recorded it correctly had copied it out of the scratchpad path in their system prompt. Drivers without that path passed `--claude-session none`. In local data that was 7 receipts of 53, every one from a run Claude Code drove. Each lost its driver row in the cost receipt, and under the session folder each would have lost its folder too.

Claude Code sets `CLAUDE_CODE_SESSION_ID` in every Bash tool subprocess, so from v3.11.0 the generator reads the id itself and the prose tells the driver to leave the flag out:

| `--claude-session` | `CLAUDE_CODE_SESSION_ID` | Recorded |
| --- | --- | --- |
| omitted | set | the env value |
| omitted | unset | refused: pass an id, or `none` for a run no Claude Code session drove |
| `none` | set | refused: this shell is inside a Claude Code session, so omit the flag |
| `none` | unset | `none` |
| an id | either | the id |

The third row is the bug's own shape, refused rather than corrected, because a driver that still types `none` is following prose that has since changed. The last row is what lets a past run's receipt be regenerated with `--ended-at` from a different session. Regenerating a receipt for a run no Claude Code session drove, from inside one, means unsetting the variable for that one command. The refusal says so.

From v4.2.0 a Codex run follows the same rule through `CODEX_THREAD_ID` and `--codex-session`. Its receipt carries `claude_session: none` and an extra line, `codex_session: <thread id>`. The field is optional, so the schema stays 8 and every stored receipt still opens. At most one of the two holds an id: the validator, the cost reader and the session page all refuse a receipt with both. When both variables are set, one agent was started from the other's shell and nothing in the environment says which one drives, so the generator refuses and asks for the flag.

The receipt names the session that generates it. A run that one agent starts and the other closes is filed under the closing one, as a run spanning `/clear` already is. Its driver row covers only that session, and the closing agent notes `driver change: resumed in <agent>` in `anomalies`.

### Arbitration rides in `anomalies`

An escalation ruling reaches the receipt as `arbitration: <task> approve|reject (<jobId>)` in the free-text `anomalies` field. Approvals are recorded too, because an approval that overruled the driver is the ruling a reader most needs to find. A dedicated field would need a new schema version, a breaking change for `validate-receipt.py`, `make-receipt.py`, the cost reader's version check, the session page, and every example, to carry a fact the receipt already indexes: the arbiter job is in its backend's job count, its duration list, and `roles_used`. The evidence for the ruling is that job's log; the receipt line only points at it.

All rulings share one line with the other anomalies, joined with `; `. `make-receipt.py` writes `--anomalies` into the block verbatim, and a second line would read back as an unknown field and fail validation.

---

## Flow 4 — Cost receipt generation

`/agent-handoff cost-receipt [<receipt-file>]` reads a written session receipt plus the job state it indexes, and writes a markdown and an HTML cost receipt into that receipt's session folder, as `cost-receipt-<stamp>.{md,html}`. With no receipt named it reads the newest under `.handoff/sessions/`: the greatest stamp, ties going to the greater session id. Both this command and the session page resolve the input path, following symlinks, before naming anything from it, so the two never disagree on an output name.

### The premise that changed

The consumption question used to have two bad answers: the workload model in the since-retired showcase cost model doc, which was explicitly illustrative, and the hand-written `examples/v2.0.*-conversation-cost-receipt.md`, whose central figure was a counterfactual obtained by repricing observed Codex tokens at another vendor's list rates. Delegated jobs now retain real usage telemetry, so the question can be answered by measurement. Both archives keep their schema-v2 banner and one pointer line to the current example; restating them under the current schema would mean inventing a receipt block `validate-receipt.py` is built to reject.

### One Python parser, two outputs

The transcript puts all parsing in JavaScript so a dropped log needs no second parser. That reasoning does not carry here: a markdown output requires the parsing to exist in Python regardless, so duplicating it in JavaScript would be two implementations of the same arithmetic. One parser feeds both renderers, and the HTML page inserts every value with `textContent`.

### A session id locates a transcript; it does not bound a measurement

The receipt carries `duration` but no absolute timestamp, and a Claude Code session can hold work from before and after one run. So:

- A receipt saved by `make-receipt.py` is named for its own generation time, which is the run's end. The interval is `[stamp − duration, stamp]`, and driver-transcript entries are filtered by their ISO `timestamp`.
- Any other input has no derivable end. The driver row is reported `unscoped` and labelled in both outputs as a whole-session total that may include work outside this run.

That is what makes the driver row trustworthy at all: two runs sharing one session produce two different rows, and re-rendering an old receipt after the session grew reproduces the row it produced the first time. The transcript itself is found by one glob over `~/.claude/projects/*/<session>.jsonl`, with the session id passed through `glob.escape` as a literal. Deriving Claude Code's directory slug from the repo path would encode an undocumented rule this repo cannot test.

A Codex session's transcript is its rollout, `$CODEX_HOME/sessions/<yyyy>/<mm>/<dd>/rollout-<time>-<thread id>.jsonl`. The driver row sums the `usage` of each `token_usage_record` in the interval. The cumulative totals in the same records are never read. On one measured run the sum equalled the CLI's own total exactly. Codex compresses older rollouts to `.jsonl.zst`, which the standard library cannot read before Python 3.14, so the reader calls `zstd` when it is installed and otherwise says the transcript is compressed. An unreadable line is skipped and counted in the row's note.

### The reader is fail-closed

The input is written by a generator, and the reader still treats it as untrusted text. Reused from the validator: field presence, the duration grammar, integer counts, the job-durations grammar, and the schema version. Added, because `extract_block` takes the first header it finds and lets a later duplicate field overwrite an earlier one:

- exactly one `[Handoff session receipt]` header in the file, and no duplicate field keys inside the block
- each jobId a single safe path segment resolving inside `<repo>/.handoff/jobs/`, checked before any file is opened; the validator's own jobId grammar admits `/` and `..`
- no duplicate jobIds, within a list or across the three
- each count equal to the number of entries in its duration list
- each jobId's `meta` naming the backend it is listed under; a mismatch is an error, never a silent reclassification
- every indexed job directory present, and named when it is not

There is no fallback scan of `.handoff/jobs/`: two sources of truth about run membership would eventually disagree. A `jobId=running` entry is valid input and contributes a row with no usage. Any failure names itself, exits 2, and writes nothing. One consequence: `examples/session-receipt.md` carries placeholder jobIds that exist nowhere on disk, so it is not usable as input, which is the rule working.

### Counters are reported, never combined

Each backend's counters go into the five shared columns: input, cache read, cache write, output, reasoning. No column is derived by adding others. Whether codex's `cached_input_tokens` is a subset of its `input_tokens` is not established by any observed log, and a "total tokens" figure would bake that guess into every row. Claude's counters are disjoint in observed data (`input_tokens: 160` beside `cache_read_input_tokens: 8222548`), a second reason the backends sit side by side rather than summed.

- `usage` supplies every token figure and `total_cost_usd` supplies the cost. `modelUsage` is read only for model names; adding its per-model entries on top of the aggregate would double every number.
- Codex usage is summed across turns, over `turn.completed` and `turn.failed` alike.
- For claude, only the last `result` is authoritative; an earlier one is a repeat, taken once and flagged in the row.
- For cursor, only the last `result.usage` in an invocation is read. Its four camelCase counters map to input, output, cache read, and cache write; reasoning stays unknown. The job row uses the `system/init` display model when present, otherwise the configured slug.
- For antigravity, only the `usage` on this log's own `step_update` events is read and summed, never `result.usage`, which is cumulative over the conversation. Input, output, and cache read are known, reasoning comes from `thinking_tokens`, and cache writes stay unknown because `agy` reports none. Denials are the length of `result.denied_actions`. The job row's model is the slug in `meta`.
- A resumed job writes `model=inherit`, so its model is resolved by walking `parent=` to the originating job, and reads `inherit (unresolved)` when that walk fails rather than naming a guessed model.

### Degraded states are named

| Situation | Renders |
| --- | --- |
| job still running, cancelled, or failed | `running`, `cancelled`, `failed`, with whatever usage the log did record |
| log truncated, unparseable, or carrying no terminal usage record | `unknown` |
| one counter absent from an otherwise valid record | `unknown` for that cell only |
| copilot job with no `usage.json` | `unknown` tokens and credits; denials still counted from the log |
| cursor job with no `result` | `unknown` usage; typed denials still counted from the log |
| antigravity job with no `result` | `unknown` usage and an `unknown` denial count; `result --json` gives `null`, never zero |
| antigravity cache writes | `unknown` for that cell only; `agy` reports none |
| driver transcript not found | `unavailable` |
| driver interval not derivable | `unscoped` |
| codex, copilot, cursor, or antigravity cost column | `n/a - subscription`, `n/a - AI credits`, or `n/a - no cost figure`; there is nothing there to read |

A partial total is never presented as a total: when any row in a column is unmeasured, the column reads `≥ <subtotal> (n of m jobs measured)`. A run with no claude-backed job says so, rather than reporting `unknown`, because `unknown` claims a reading was attempted and failed.

### The summary, and the three claims it must not make

Three claims are unsupportable by these measurements, and are recorded here so they do not reappear:

- **Not context savings.** Delegated token counts do not measure context the driver avoided. They cannot show what execution history the driver later read, and cumulative processing tokens are not context-window occupancy.
- **Not billed spend.** `modelUsage.costBasis` reads `list`. The figure is what the CLI reported, and is labelled *CLI-reported cost* in the table, the summary, and the example.
- **Not a saving.** A claude-backed delegated job bills the same vendor as the driver, so no difference between any two figures here is a saving, and none is computed.

What the summary reports instead is one figure per meter, then a total whose population overlaps them by design. In page order:

- **Ran on a Codex subscription** — token counters for codex-backed jobs, no cost figure, because the CLI emits none.
- **Ran on the Copilot AI-credit meter** — premium requests and nano-AIU for copilot-backed jobs, stated as AI credits and never as currency.
- **Ran on the Cursor meter** — token counters for cursor-backed jobs and no cost figure. Shown only when a cursor job ran.
- **Ran on the Antigravity meter** — token counters for antigravity-backed jobs, reasoning included, and no cost figure, because `agy` reports tokens but no cost. Shown only when an antigravity job ran.
- **Ran outside the driver session** — token counters for all delegated jobs on any backend, plus the summed CLI-reported cost of the claude-backed ones.

The outside-driver figure comes last because it counts the codex, cursor, and antigravity jobs a second time. On the HTML page it is also the only summary card that sets its counters in the large serif face. A partial total keeps its `≥` there, with the measured-job count underneath. The per-meter cards use plain monospace. The caveat directly below it names that overlap and says the figures are not addends; tests assert that no line equals their sum. A further line reports permission denials across claude-backed, copilot-backed, cursor-backed, and antigravity-backed jobs, because a denied tool call does not move a job's exit code: a job can report success on checks it was refused.

### The export boundary is enumerated

What crosses into the outputs is listed, not implied: jobId, label, role, backend, model, state, the five counters, CLI cost, premium requests, nano-AIU, and the denial *count*. Denial command strings are read to count them and reach neither output. No prompt text and no captured command output crosses at all. Source paths are relativized against the repo, and anything outside it keeps only its basename, so no home directory survives into a committed artifact. That boundary is narrower than the transcript's, and it is what makes `examples/v3.6.1-conversation-cost-receipt.{md,html}` safe to publish.

Both pages sit on one `light-dark()` token set. The cost receipt carries the v2.0.1 receipt's editorial language (serif masthead, cobalt figures, coral caveat rule, uppercase mono labels) on those tokens, so it reads in both themes and is still one design system rather than two.

---

## Where this fails closed, and where it does not

| Guard | Enforced by | What fails without it |
| --- | --- | --- |
| No receipt without a measured start | `make-receipt.py` refuses; no default start | a remembered duration |
| No invalid receipt reaches disk | `make-receipt.py` validates before printing | format drift and optimistic fields |
| A written receipt still matches the schema | `validate-receipt.py`, also in CI | a receipt nobody re-read |
| A job is counted under the backend that ran it | `meta` `backend=`, checked again by the cost reader | a copilot job folded into another count |
| No antigravity log is read by another backend's parser, and none of theirs by antigravity's | an explicit antigravity branch in each of the five parsers, chosen by `meta.backend` or, in the viewer, by a string `event` key | a denied action counted as zero, or a log that reads as `unknown` rows |
| A jobId cannot escape the jobs directory | path-segment check before any open | a receipt reading arbitrary files |
| Counts and duration lists agree | cost reader cross-check | a receipt describing more than it indexes |
| The run's receipt reaches disk | `make-receipt.py` writes unless `--no-save` | a run whose cost receipt and session page have no input |
| A receipt indexes at least one job | `make-receipt.py` refuses when no job was submitted inside the window | a receipt carrying only a duration and typed fields |
| A run's goal survives the next run, and is filed only with the run it names | `make-receipt.py` copies `goal.md` before the receipt, only when a recorded job-id field names a job the receipt indexes; the session page applies the same rule to the copy and to the working tree | a later run's goal shown under an earlier receipt, or an earlier receipt with no goal at all |
| A receipt names the session that closed the run | `make-receipt.py` reads `CLAUDE_CODE_SESSION_ID` or `CODEX_THREAD_ID`, refuses `none` while either is set, and refuses to choose when both are | a run filed under `none`, with no driver row, or under the wrong agent |
| One session has one folder | every writer looks the folder up by session id before it names a new one | a session split across two dated folders when it runs past midnight |
| A session id cannot leave `.handoff/sessions/` | one path helper, used by every writer, checks the raw id's grammar and refuses a symlinked component | a receipt or an environment value choosing where a page is written |
| Two entry points agree on every output path | one owner function for transcripts, computed once per render; both cost entry points resolve their input first | a page written where the other reader never looks |
| A migration never destroys evidence | the plan is computed before any move; each file goes in with a hard link that fails on an existing target, and its source is removed only after that | an overwritten receipt, or files misfiled after an interrupted run |
| A rewritten legacy session id is the generator's | only on exactly one session whose transcript holds the generator's `saved:` line; every other field must read back unchanged | a recovered id that is really a guess |
| A review round past its cap | `resume` refuses before the job directory exists | an argument with no end, and `-r<n>` directories for rounds past the configured bound |
| One log line cannot blank a transcript | per-line parse with a visible `unparsed line N` row | evidence dropped without a mark |
| Log content never becomes markup | `textContent` everywhere but agent prose, three renderer overrides, scheme allowlist | an active handler from captured output |
| Captured output cannot end the payload element | `inject()` escaping `<` | a page broken by its own evidence |
| An ambiguous selector resolves to nothing | `render-transcript.py` exits 2 with candidates | the silent wrong job |
| A page is not committed by accident | `git check-ignore` warning | a transcript of shell output in Git history |
| No price table exists | absence, plus a test asserting no savings language | a repriced token presented as a saving |

Asserted by prose rather than by a script: that the driver reaches Phase 5 and runs the generator at all, that it probes evidence there instead of recalling it, that anomalies and denial counts are recorded, that every escalation ruling reaches both `## Arbitration` and the receipt, and that the report does not narrate a saving. `test-prompts.json` records the intended contract but validates prompt-file structure only — `run-test-prompts.py` does not exercise model behaviour. The reporting rules are enforced where they can be: in `tests/test_cost_receipt.py`, against generated output.

## Risks and known limits

- **The shipped example is checked for existence only.** `check-skill-repo.sh` asserts that `examples/v3.6.1-conversation-cost-receipt.{md,html}` are present. The 3.6.1 design intended a further test tying the example's totals to its source job logs, and that test does not exist, so the example can drift from the logs it reports while CI stays green. The ledger precedent is the cheapest fix: regenerate in CI and diff.
- **Claude Code's transcript layout is not a published contract.** The glob avoids the slug rule but still assumes the location, the `message.usage` shape, and the `timestamp` field the interval filter depends on. When it moves, the driver row degrades to `unavailable` and the delegated half is unaffected.
- **Antigravity's cumulative `result.usage` invites the wrong read.** Reading it instead of the step sum would double-count a fix round's parent with no visible symptom; a resume fixture whose `result.usage` is cumulative pins the distinction. The step sum matched `result.usage` on every fresh run and equalled the per-invocation delta on every resume probed, on one `agy` build, one account, and one machine.
- **Copilot's `usage.json` shape is likewise unpublished**, and it holds two meters at two scopes. Reading the session-cumulative pair instead of the per-invocation one would double-count a fix round with no visible symptom. One test pins the distinction.
- **Codex multi-turn additivity is assumed.** Every job observed so far has one turn. A two-turn fixture asserts the behaviour this design chose; it does not prove the CLI emits cumulative rather than incremental counts. A real multi-turn job is the check, and a human has to produce one.
- **Fixture tests prove arithmetic, not telemetry.** The suites read synthetic logs. Whether real CLI output still carries these fields is only observable by running a real job.
- **The transcript inlines a whole log.** Observed logs ran 72–656 KB, comfortable in one page. No cap exists, so a much larger log is an untested size.
- **The Codex rollout is not a published contract.** The row depends on the file name, `token_usage_record`, and its per-call `usage`, seen on codex-cli 0.174 and 0.180. Usage by Codex subagents sits in their own rollouts and is not counted.
- **`CLAUDE_CODE_SESSION_ID` follows `/clear`.** The id changes on `/clear`. A run spanning one records the later id and is filed under it. Its duration and job index still cover the whole run, but the driver row reads only the later session's transcript, while still labelled scoped to the run. Driver usage before the `/clear` is missing from it. `--continue`, or `--resume` without an explicit id, may also carry the startup id rather than the resumed one. Transcripts rendered before the `/clear` stay in the earlier folder.
- **Recovery rests on an unpublished layout.** The migration's `none` recovery assumes Claude Code still keeps transcripts at `~/.claude/projects/*/<session>.jsonl` with tool output stored as text. When either changes, recovery finds nothing and files the receipt under `none`: a named gap, not a guess.
- **The measurement invites the claim it refuses to make.** A page showing a CLI-reported figure beside several hundred thousand subscription tokens makes a reader want the difference. The overlapping populations, the stated non-addend rule, and the refusal to price the driver or codex are the mitigations, and the positive two-figure assertions are what keep them from eroding into one blended number.

## Not doing

- **Stamping timestamps into `log.jsonl` as it is written.** A line-stamper in `delegate-job.sh` would give real per-event local time on every backend and survive the drop path. It also modifies a runtime primitive every job depends on, and only new jobs would benefit. Deferred; this is the way to get per-event timing if it ever becomes the point.
- **Reading Codex rollout files for timestamps.** `~/.codex/sessions/.../rollout-*.jsonl` carries ISO timestamps and joins on the session id the job already stores. It is codex-only, same-machine-only, a third format to parse, and it breaks the drop path, where the dragged file carries no timestamps at any price.
- **Diff bodies for file changes.** `file_change` events carry paths and kind, no content. A diff would make the page depend on repo state instead of the log.
- **A nested view of subagent threads.** `parent_tool_use_id` is retained and labelled; a tree UI on top of it is speculative until a real log needs one.
- **Search, export, or a two-pane outline in the viewer.** Browser find covers search at this page size.
- **A price table, or any cost figure for the driver, codex, copilot, cursor, or antigravity.** A repriced token is the fabrication the repo rules out, and a checked-in rate card would go stale silently.
- **A receipt schema change for consumption.** The cost receipt reads receipts; it does not extend them. No edits to `make-receipt.py`, `validate-receipt.py`, or `delegate-job.sh` were needed to add it.
- **Aggregation across runs.** One receipt in, one cost receipt out.
- **A `references/*.md` flow document of its own for any of the evidence commands.** Each is one command with one optional argument. Since v3.12.0 `SKILL.md` is a router, so the four evidence commands (transcript, cost-receipt, visualise, migrate) share one file, `references/session-evidence.md`; no command has a flow document of its own.
- **Moving `jobs/`, `goal.md`, `session-start`, `rejected/` or `e2e/` into a session folder.** A job directory is a runtime primitive's state, and it is written before any session folder could name it. The other four are working state for the repo or the run. No reader produces them. `goal.md` stays where it is, and `resume` and `goal-sync.py` still work on it. What goes into the session folder is a copy, taken when the receipt is written.
- **Backfilling goal copies for old receipts.** The working-tree goal an old receipt had is gone, and the one there now describes another run.
- **Reading the legacy layout at runtime.** See *The session folder*; the migration is the bridge.
- **A validated arbitration verdict.** A `verdict.json` per ruling with its own validator, read into a receipt field, would prove mechanically that the recorded ruling is the arbiter's. Deferred until a recorded ruling is caught disagreeing with its job log; until then the jobId is the check.

## Verification

```bash
python3 -m unittest discover -s tests
node --test tests/test_transcript_viewer.mjs
bash scripts/check-skill-repo.sh .
python3 scripts/run-test-prompts.py
```

Receipt roundtrip, and the cost receipt end to end in the order that measures something — the start marker has to be stamped before the jobs run:

```bash
python3 scripts/make-receipt.py --start --repo .
# ... run at least one codex-backed and one claude-backed job ...
python3 scripts/make-receipt.py --repo . --phase review \
  --checks ci --codex-jobs 1 --cc-jobs 1 --copilot-jobs 0 \
  --scope project --config-source project --roles-used '[]'   # claude_session from CLAUDE_CODE_SESSION_ID
python3 scripts/render-cost-receipt.py --repo . --no-open
python3 scripts/render-transcript.py --repo . --no-open
```

`--codex-jobs` and its siblings supply counts, not a selection, so inspect the generated receipt for the expected jobIds in its duration fields before using it as input.

The JavaScript half of the transcript needs its own observable checks, which `tests/test_transcript_viewer.mjs` runs in Node against the fixtures in `tests/fixtures/transcript/`: pair folding, distinct positions for id-less events, an in-flight last item, a truncated trailing line reported as partial, an interior malformed line kept visible, a mixed claude event carrying text plus tool_use plus an unrecognized block, a failed edit rendering as an error, one prompt row per backend, and a `result` line parsing differently under each declared backend. The security checks assert the resulting DOM against a hostile fixture: no element with an `on*` attribute, no `href` or `src` outside the allowed schemes, and the hostile payloads present as visible text. A fixture that only proves "no alert fired" gives false confidence, since an inert `<script>` proves nothing.

Manual checks no automated check covers: open a generated transcript for a job with a very large command output and confirm it stays folded; drop a second log onto a page that already carries one and confirm the previous job's header is cleared rather than merged; open the cost receipt in both themes and confirm the tables scroll inside their own container rather than pushing the page sideways, and that every number matches the files named in the method note.

## Changing any of this

`references/skill-change-gate.md` is the gate. The dimensions here are: what evidence is written, how it is read back, what the transcript renders, what the receipt indexes, and what the cost receipt is allowed to claim. Change one at a time, validate against the fixtures and one real run, and keep the change only when the repo evidence improves. The reporting rules in Flow 4 are the ones most likely to erode under pressure to produce a single impressive number, so a change there needs a test that fails when the rule is broken, not a paragraph promising to hold it.
