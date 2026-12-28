# Codex driver acceptance gate

`codex_driver.feature` holds the Gherkin gate for Codex as a second Handoff
driver (4.2.0), and `tests/test_codex_driver_e2e.py` executes it: one test
method per scenario, named for its id (`CDX-01` … `CDX-17`).

```bash
python3 -m unittest tests.test_codex_driver_e2e
```

Every scenario runs the real scripts as subprocesses in a throwaway `HOME`,
`CODEX_HOME` and Git repository, against fake worker CLIs. Nothing touches the
real `~/.codex`, `~/.claude`, `~/.agents` or this repository's `.handoff/`, and
no real worker starts.

Two parts cannot be checked by a script. Check them by hand, once, on a machine
with Codex installed and signed in, and record what you saw.

## 1. The approval prompt in an interactive Codex session

The gate proves the refusal and the escalation advice from the outside. It
cannot prove that Codex shows a person that prompt, because that is Codex's own
behaviour. The prompt in the interactive TUI was never captured (research doc,
section 7), so the first interactive run is the first time anyone sees it.

1. Install the skill where Codex reads it: `bash install.sh --codex`.
2. Start `codex` in a scratch Git repo with one small task, and type
   `$agent-handoff` followed by the flow command.
3. Watch for the escalation request when the driver submits its first job.
   Expected: Codex asks before running the command, and the prompt names
   `bash <path>/scripts/delegate-job.sh submit …` with
   `sandbox_permissions=require_escalated`.
4. Approve it once. Expected: the job starts and finishes, and `status` reports
   `DONE` with an `exit_code` of `0`.
5. Refuse it once, on a second run. Expected: the driver stops and names the
   command, as `references/drivers/codex.md` requires. It must not do the
   delegated row itself, and no job directory appears.
6. Record: which approval text Codex printed, whether the refusal path kept the
   run honest, and the Codex version.

A standing approval rule for `bash <path>/scripts/delegate-job.sh` is the
user's to write, never the driver's. If you add one, note that it also covers
`allow-all` identities, so every configured worker can then start outside the
sandbox without asking.

## 2. The session page in a browser

The gate reads the page over HTTP with `urllib` and checks its payload. A
person should confirm it is readable, and that the cost tab opens.

1. Close a Codex-driven run so a receipt exists under
   `.handoff/sessions/<date>_<thread id>/`.
2. Run the page outside the sandbox, since it binds a loopback port:

   ```bash
   python3 scripts/handoff-session-ui.py --repo <repo> --allow-missing-diagram
   ```

3. Open the printed URL. Expected: Session facts shows `codex_session` with the
   Codex thread id, the job table lists every job the receipt indexes, and no job reads `failed` that finished with exit code `0`.
4. Open the cost receipt tab. Expected: the driver section names **Codex**, and
   the driver row reads
   `measured` (or `compressed` with its note, if the rollout is `.jsonl.zst`
   and `zstd` is not on `PATH`), and the counters match the rollout's
   `token_usage_record` lines inside the run's interval.
5. Record: a screenshot or the printed URL, and any note the page showed.
