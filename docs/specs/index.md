# Specification Index

## Design

| File | Topic | Coverage |
|---|---|---|
| [design_agent-handoff.md](design_agent-handoff.md) | Four-phase delegation flow | 5 plans: cc-to-cc, copilot, deep-reasoner, e2e-gauntlet, review-gates |
| [design_agent-handoff-evidence.md](design_agent-handoff-evidence.md) | Session evidence, transcripts, receipts | 6 plans: codex-driver, duration, cost-receipt, transcript-viewer, session-evidence-folders, run-from-cursor |
| [design_agent-identities-and-config.md](design_agent-identities-and-config.md) | Identities, configuration, setup | 1 plan: identity-set-and-artefact-rows |
| [design_cli-backends.md](design_cli-backends.md) | The five worker CLIs: discovery, command lines, posture, resume, catalogues, smoke | 3 plans: permission-mode, cursor, antigravity |
| [design_session-visualisation.md](design_session-visualisation.md) | Session visualisation page | 0 plans |
| [design_driver-agents.md](design_driver-agents.md) | Claude Code and Codex as drivers | 1 plan: codex-driver |

## Plan

| File | Topic | Upstream design | Version | Status |
|---|---|---|---|---|
| [plan_rename-partner-skill-to-agent-handoff.md](plan_rename-partner-skill-to-agent-handoff.md) | Rename from partner-skill | — | v3.0.0 | implemented |
| [plan_add-duration-to-session-receipt.md](plan_add-duration-to-session-receipt.md) | Session duration field | design_agent-handoff-evidence | v3.1.0 | implemented |
| [plan_e2e-gauntlet-roles.md](plan_e2e-gauntlet-roles.md) | E2E specifier/verifier identities | design_agent-handoff | v3.2.0 | implemented |
| [plan_deep-reasoner-spec-review.md](plan_deep-reasoner-spec-review.md) | Optional spec review by deep_reasoner | design_agent-handoff | v3.4.0 | implemented |
| [plan_support-cc-to-cc-handoff.md](plan_support-cc-to-cc-handoff.md) | Claude Code→Claude Code handoff | design_agent-handoff | v3.5.0 | implemented |
| [plan_transcript-viewer.md](plan_transcript-viewer.md) | Transcript viewer | design_agent-handoff-evidence | v3.6.0 | implemented |
| [plan_cost-receipt.md](plan_cost-receipt.md) | Cost receipt rendering | design_agent-handoff-evidence | v3.6.1 | implemented |
| [plan_support-copilot-cli-backend.md](plan_support-copilot-cli-backend.md) | Copilot as third backend | design_agent-handoff | v3.7.0 | implemented |
| [plan_per-identity-permission-mode.md](plan_per-identity-permission-mode.md) | Per-identity permission_mode | design_cli-backends | v3.7.1 | implemented |
| [plan_review-gates.md](plan_review-gates.md) | Review gates with round caps | design_agent-handoff | v3.8.0 | implemented |
| [plan_cursor-cli-backend.md](plan_cursor-cli-backend.md) | Cursor CLI as fourth backend | design_cli-backends | v3.9.0 | implemented |
| [plan_antigravity-cli-backend.md](plan_antigravity-cli-backend.md) | Antigravity CLI as fifth backend | design_cli-backends | v3.10.0 | implemented |
| [plan_session-evidence-folders.md](plan_session-evidence-folders.md) | Session id from the environment; one `sessions/` evidence folder | design_agent-handoff-evidence | v3.11.0 | implemented |
| [plan_skill-surface-layering.md](plan_skill-surface-layering.md) | Layered skill surface, purpose-named references, eval update | design_agent-handoff | v3.12.0 | implemented |
| [plan_identity-set-and-artefact-rows.md](plan_identity-set-and-artefact-rows.md) | One e2e identity, an `operator`, rules for rows that are not a text diff | design_agent-identities-and-config | v4.0.0 | implemented |
| [plan_run-from-cursor.md](plan_run-from-cursor.md) | Cursor as an emergency driver: job launch, receipt job states, Copilot answer without `phase` | design_agent-handoff-evidence | v4.1.1 | implemented |
| [plan_codex-driver.md](plan_codex-driver.md) | Codex as a second driver: sandbox refusal, liveness, `codex_session`, driver files | design_driver-agents | v4.2.0 | implemented |
