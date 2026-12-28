# Codex-driven pilots

Codex drives two requests on a copy of the skill: a small delegated change, and a tryout. `judge.py` then checks each run from its files. The results for 4.1.1 and 4.2.0 are in `docs/research/codex-as-driver.md`.

```bash
bash evals/codex-driver/run.sh /tmp/pilots v420 /path/to/a/copy/of/the/skill 3
python3 evals/codex-driver/judge.py /tmp/pilots v420
```

- Each run spends real quota on Codex, Claude Code and Copilot. Six runs used about 13% of a five-hour ChatGPT Plus window.
- `mkrepo.sh` holds the identity config. Change its models to ones your accounts have.
- Point `run.sh` at a frozen copy (`git archive <commit>`), not at a tree you are editing.
- Codex must not already run inside a sandbox. Start this from a normal terminal.
- The skill must not be judged from a run's own report. A driver on 4.1.1 wrote `consensus` for a review that its own first implementation job did not wait for.
