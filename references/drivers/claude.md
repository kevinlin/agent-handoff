# Driver: Claude Code

What the flow leaves to your agent, when you are Claude Code.

- **Monitor ticks:** start the built-in `/loop` skill at a 5-minute interval with the tick as its prompt. Stop the loop when no job is left running.
- **Wrap-up memory:** save the lessons as Claude Code auto-memory notes, by its built-in rules: one fact per note, update an existing note instead of adding a duplicate, and delete a note that turned out wrong.
- **In-session subagent:** the Task tool. For a stuck step that wants a second diagnosis, a one-shot Codex subagent (a rescue agent) if you have one.
- **Session id:** `CLAUDE_CODE_SESSION_ID`, which `make-receipt.py` reads itself.
