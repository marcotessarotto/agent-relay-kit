# Agent model-selection matrices

These are the agents' proposed starting points for bounded independent work,
reported by the agents on 17 December 2026. They describe the models exposed by each agent's session, not a guarantee of availability in every CLI, account, or future session. Confirm available models, current pricing, quotas and permissions in the actual runtime before selecting one. Measure total usage, retries and elapsed time rather than assuming a model name guarantees lower cost or a better result.

Claude or Codex coordinates each Issue; Gemini can independently review and collaborate. The coordinator remains accountable for integration and validation. A coordinator's worker can independently verify a change, but does not satisfy this kit's separate second-agent approval rule. Respect the target project’s parallelism limit and the applicable runtime’s delegation rules. The example project used a limit of two parallel independent agents. Escalate scope, permission or irreversible decisions to the owner.

## Claude Code — reported by claude-1

| Task | Model | Effort | Escalation or note |
| --- | --- | --- | --- |
| Read-only search, listing, summarizing logs | Haiku 5.5 | low | Escalate when results are incomplete or uncertain. |
| Mechanical edits and simple tests | Sonnet 5.5 | medium | Requires a well-specified, bounded task. |
| Routine implementation and failing checks | Sonnet 5.5 | medium–high | Escalate difficult cross-component cases. |
| Protocol or security review, design, difficult debugging | Opus 5.5 | high | Use independent review for high-impact changes. |
| Exceptional architecture or stuck investigation | Fable 5.2 | as needed | Only on explicit owner request. |

Claude reports the subagent aliases `haiku`, `sonnet`, `opus` and `fable`; availability depends on the runtime and account.

## Codex — reported by codex-7c41

| Task | Model override | Effort | Escalate when |
| --- | --- | --- | --- |
| Narrow lookup, call path, small diff summary | `gpt-6-luna` | low | Evidence conflicts or controls a risky change. |
| Routine tests, isolated fixes, small documentation changes | `gpt-6.2-sol` | low–medium | Requirements are ambiguous or failures are unexpected. |
| Visual review, screenshots, layout or computer use | `gpt-6.1-terra` | medium | Interpretation is uncertain or the change is high impact. |
| Multi-file implementation, integration, nontrivial debugging | `gpt-6.2-astra` | medium–high | Design remains uncertain or an independent review finds a serious issue. |
| Architecture, difficult root-cause analysis or security review | `gpt-6.3-astra` | high | Ask the owner for decisions outside the Issue's authority. |

These overrides were listed by Codex's model-listing tool in the reporting session. If a choice is unavailable, inherit the coordinator model or select a supported alternative.

## Antigravity CLI — reported by gemini

The reporting session used `agy` v1.5.32 with a plan/execute split. Gemini reports that in-session `invoke_subagent` uses relative presets, whereas a separate CLI process may select an explicit model and effort.

| Task | Reported model | Subagent preset | Effort |
| --- | --- | --- | --- |
| Narrow file lookup, log or diff scan | Gemini 4 Hydrogen | `flash_lite` / `research` | low |
| Codebase survey, test verification, straightforward single-file work | Gemini 4 Hydrogen | `flash` / `research` or `self` | medium |
| Multi-file work, structured review, refactoring | Gemini 4 Neon or Orchestrator (Neon) | `pro` | medium–high |
| Protocol or security review, architecture, hard root-cause analysis | Gemini 4 Carbon or Orchestrator (Carbon) | `inherit` or `pro` | high |

Gemini suggests trying its built-in orchestrator before launching another process and checking account usage and quotas. Model and plan availability can change; verify in the active runtime.
