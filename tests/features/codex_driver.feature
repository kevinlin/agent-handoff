# Acceptance gate for Codex as a second Handoff driver (4.2.0).
#
# Written from docs/specs/plan_codex-driver.md alone, before the code exists, so
# that it judges the code instead of describing it. Every value below is a
# literal from that plan: the refusal message, the note texts, the flag table,
# the receipt field order, the installer paths. One method in
# tests/test_codex_driver_e2e.py executes each scenario, named for its id.
#
# The scripts are always run from the outside, as a user would run them, in a
# throwaway HOME, CODEX_HOME and Git repository, against fake worker CLIs. No
# scenario starts a real worker, and none reads the real ~/.codex, ~/.claude,
# ~/.agents or this repository's .handoff/.

Feature: Codex as a second Handoff driver
  A Codex-driven run must start its jobs where they can run, report their state
  truthfully, and leave a receipt that names the Codex session. A Claude-driven
  run must behave as it did on 4.1.1, and every stored receipt must keep
  opening.

  Background:
    Given a throwaway HOME, CODEX_HOME and Git repository
    And the environment carries no CODEX_SANDBOX, CODEX_SANDBOX_NETWORK_DISABLED, CLAUDE_CODE_SESSION_ID or CODEX_THREAD_ID
    And the worker CLIs are fakes that answer --version and write a short JSONL log

  @CDX-01
  Scenario: CDX-01 submit is refused inside the Codex sandbox
    Given CODEX_SANDBOX is "seatbelt"
    When the user runs "delegate-job.sh submit --repo <repo> --prompt-file <file>"
    Then the command exits 1
    And the message says "submit cannot run inside the Codex sandbox: a worker CLI would inherit it and fail to start or lose its session. Run the same command again with sandbox_permissions=require_escalated. No job was created or changed."
    And no job directory was created
    And the repository tree is byte-for-byte what it was

  @CDX-02
  Scenario: CDX-02 resume, cancel and cleanup are refused inside the Codex sandbox
    Given a settled job that owns a Git worktree
    And a running job that has not written exit_code
    And CODEX_SANDBOX is "seatbelt"
    When the user runs "resume", "cancel" and "cleanup" on those jobs
    Then each command exits 1 and names itself in the same refusal message
    And the running job has no "cancelled" marker and does not read CANCELLED
    And the worktree is still on disk and still registered with Git
    And no job directory was created

  @CDX-03
  Scenario: CDX-03 submit goes through in an escalated shell where only the network variable is set
    Given CODEX_SANDBOX is unset
    And CODEX_SANDBOX_NETWORK_DISABLED is "1"
    When the user submits a job
    Then the command exits 0 and prints a job id
    And the job directory records backend=codex
    And the fake worker ran and the job reads DONE

  @CDX-04
  Scenario: CDX-04 status, result and list keep working inside the sandbox
    Given a settled job whose directory holds no cached session_id
    And that directory is read-only (mode 0555), as a sandboxed caller often finds it
    And CODEX_SANDBOX is "seatbelt"
    When the user runs "status" and "result" while it is read-only, and "list" after
    Then each exits 0
    And status prints "state: DONE"
    And result still prints "session_id: thread-1" and the agent message "ok"
    And no cached session_id was written
    And list prints the job id and DONE

  @CDX-05
  Scenario: CDX-05 a live job reads RUNNING from a caller that may not signal it
    Given a job whose pid file names pid 1, which answers EPERM to a normal user
    And a submitted job that is still running
    And CODEX_SANDBOX is "seatbelt"
    When the user runs "status" on both
    Then both read "state: RUNNING"
    And the running job reads DONE after it finishes

  @CDX-06
  Scenario: CDX-06 a finished job is never read as FAILED
    Given a job that writes exit_code 0 and whose process ends
    When the user polls "status" until the job settles
    Then every reading is DONE, never FAILED
    And a receipt over the job's window measures its duration, not "failed"
    # The exact race (an exit_code that appears while the pid is being probed)
    # is a unit test in test_handoff_runtime.py, not something this gate can time.

  @CDX-07
  Scenario: CDX-07 a pid that is empty, zero, not a number or an ended process reads FAILED
    Given four jobs whose pid files hold "", "0", "x" and the pid of a process that has ended
    And none of them has written exit_code
    When the user runs "status" and "list"
    Then every one of them reads FAILED, never RUNNING

  @CDX-08
  Scenario: CDX-08 a Codex run's receipt names its thread and its own folder
    Given a delegated job inside the run's window
    And CODEX_THREAD_ID is "0199c0de-7a11-7b2e-9f6a-2b1c3d4e5f60"
    When the user runs "make-receipt.py --phase review --checks ..." with no session flag
    Then the receipt block reads "claude_session: none" and, on the next line, "codex_session: 0199c0de-7a11-7b2e-9f6a-2b1c3d4e5f60"
    And it carries no other session field
    And validate-receipt.py passes it
    And it is saved under .handoff/sessions/<YYYYMMDD>_<thread id>/receipt-<stamp>.md

  @CDX-09
  Scenario: CDX-09 a Claude run's receipt carries no codex_session line
    Given a delegated job inside the run's window
    When the user runs "make-receipt.py --claude-session abc123"
    Then the receipt block reads "claude_session: abc123"
    And it has no "codex_session" line
    And it is saved under .handoff/sessions/<YYYYMMDD>_abc123/

  @CDX-10
  Scenario: CDX-10 both session variables set refuses and names both flags
    Given CLAUDE_CODE_SESSION_ID is "claude-session-1"
    And CODEX_THREAD_ID is "codex-thread-1"
    When the user runs "make-receipt.py" with no session flag
    Then the command exits 1
    And the message names "claude-session-1", "codex-thread-1", "--claude-session" and "--codex-session"
    And no receipt block is printed
    And nothing is written under .handoff/sessions/

  @CDX-11
  Scenario: CDX-11 the cost receipt measures a Codex driver from its rollout
    Given a Codex receipt for thread "0199c0de-7a11-7b2e-9f6a-2b1c3d4e5f60" with a 30min 00sec run ending 2026-09-08T15:50:01Z
    And a rollout under CODEX_HOME whose token_usage_record lines hold two records inside the interval, one outside it, and a cumulative thread_token_usage beside each usage
    And one event_msg line with a token_count payload inside the interval
    When the user renders the cost receipt
    Then the driver row is "measured" and scoped to the interval
    And its counters are exactly input 150, cache read 80, cache write 2, output 15, reasoning 5
    And nothing outside the interval is counted
    And neither the cumulative thread_token_usage nor the token_count line is read
    And both outputs name the session and the agent "Codex"
    And a rollout whose only records fall outside the interval reads "unavailable" with the note "transcript has no usage record in this run's interval"

  @CDX-12
  Scenario: CDX-12 a compressed rollout without zstd still renders and says why
    Given the same receipt and a rollout that exists only as rollout-<time>-<thread>.jsonl.zst
    And a PATH with no zstd on it
    When the user renders the cost receipt
    Then the command exits 0 and the receipt still lists the job
    And the driver row reads "compressed" with the note "transcript is compressed (.jsonl.zst); install zstd to read it"

  @CDX-13
  Scenario: CDX-13 the session page of a Codex run names that session over HTTP
    Given a Codex receipt, its job and its rollout
    When the user starts "handoff-session-ui.py --no-open --allow-missing-diagram" and reads the page with urllib
    Then the page answers 200 and its own payload carries "codex_session" equal to the thread id
    And that payload names the driver agent "Codex"
    And the cost tab answers 200 and names the session
    And the pages this run wrote are in the Codex thread's folder

  @CDX-14
  Scenario: CDX-14 a receipt with two sessions is refused by the validator and both readers
    Given a receipt block with claude_session: abc123 and codex_session: def456
    When the user validates it and renders it with both readers
    Then validate-receipt.py exits 1
    And the cost receipt exits non-zero and prints ERROR
    And the session page exits 2 and prints ERROR
    And neither reader writes a page

  @CDX-15
  Scenario: CDX-15 a stored 4.1.1 receipt still opens in both readers
    Given a stored v8 receipt from 4.1.1 with claude_session and no codex_session
    When the user renders it with the cost receipt and opens the session page
    Then the cost receipt exits 0 and names the session
    And the session page answers 200 and names the same session

  @CDX-16
  Scenario: CDX-16 install.sh --codex installs to the Codex skills folder and --status names both
    Given a temporary HOME
    When the user runs "install.sh --codex --dry-run"
    Then it exits 0, names $HOME/.agents/skills/agent-handoff and writes nothing
    When the user runs "install.sh --codex"
    Then it exits 0, writes the skill under $HOME/.agents/skills/agent-handoff, and closes with "Done. In Codex, try: $agent-handoff config"
    When the user runs "install.sh"
    Then it installs under $HOME/.claude/skills/agent-handoff as it does today
    When the user runs "install.sh --status"
    Then it prints one line for each location and both read CURRENT

  @CDX-17
  Scenario: CDX-17 a run that starts under Claude Code and closes under Codex
    Given only CLAUDE_CODE_SESSION_ID is "claude-start-1"
    When the user runs "make-receipt.py --start"
    Then the marker holds a bare timestamp, as a 4.1.1 marker does
    When one job is submitted in that part, and the start is backdated one second before it
    And only CODEX_THREAD_ID is "0199c0de-7a11-7b2e-9f6a-2b1c3d4e5f60" when a second job is submitted
    When the receipt is generated with no session flag and --anomalies "driver change: resumed in Codex"
    Then the block reads "claude_session: none" and "codex_session: 0199c0de-7a11-7b2e-9f6a-2b1c3d4e5f60"
    And codex_jobs is 2 and both job ids are listed with a measured duration
    And the duration is measured from the original start, not from the agent change
    And it is saved under .handoff/sessions/<YYYYMMDD>_<thread id>/
    And nothing is saved under a Claude session's folder
