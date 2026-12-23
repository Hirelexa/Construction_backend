# AI insights: architecture for an optional approved model

Status: design only. Nothing here calls an external service, and no credentials are configured.

## Today
Insights (`app/modules/fpna/svc_insight.py`) are produced by six deterministic rules (`generated_by = rules`,
`model_version = rules-1`). Every insight cites evidence records and recommends at most one action
that goes through the normal maker-checker path. All money is computed by `calc.py`; nothing else does arithmetic.

## Seam
`generated_by` already distinguishes the producer. A provider is a class with one method,
`explain(evidence: Evidence) -> list[Draft]`, called by `InsightMixin` after the rules ran.
The rules result is always stored first, so the model is an addition, never a prerequisite.

## Controls (all required before a provider may be enabled)
| Concern | Rule |
|---|---|
| Approval | Off by default. Turned on per organization by a setting that an `fpna_setup:manage` holder changes through the approval flow; the provider, model id and version are named in the setting and in every insight (`model_version`). |
| Grounding | The prompt contains only evidence rows the caller can already read (project scope, `fpna_insight:run`). Each claim in the answer must cite an evidence id; claims without one are dropped. |
| Numbers | The model never produces a figure that is stored. Any amount in its text is checked against the deterministic result for the cited evidence (exact decimal match); a mismatch discards the draft. |
| Privacy | Only aggregates leave the system: totals per department, category and month. No names, lender or customer identities, bank references, document text or ids other than opaque evidence ids. A redaction function is unit-tested with a deny list; the payload hash is audited. Organization scope data is never mixed across organizations. |
| Cost | Per organization monthly token and request ceilings, a per-request token cap and a timeout. Counters live in the database; exceeding one yields `rules` output and an audit entry, not an error. |
| Fallback | Timeout, refusal, schema failure, budget exhaustion or provider outage give the rules insights unchanged. The API response is identical in shape. |
| Output | Schema-validated into the existing insight contract (`Rc4Insight`); free text is length-limited and escaped; it can never carry an executable action, only the existing `recommended_action` kinds, which still need a person to convert and approve. |
| Audit | Every call writes a `fpna_insight` audit row: provider, model, version, prompt hash, tokens, outcome. Prompts and answers are kept for the retention period only. |
| Secrets | Credentials come only from environment configuration (`app/core/config.py`), never from the database or the repository. |

## Not done
No provider class, setting, counters or redaction code exist yet. Enabling one needs a product decision on the
vendor, a data-processing review and the settings migration.
