# Permission matrix

Default roles of a **new** organization (code: `app/modules/auth/permissions.py`). Existing roles are
never changed automatically: use `uv run python -m app.cli grant-planning-roles` (dry run by default,
see `README.md`). Administrator resolves to every key in code. `!` marks a sensitive key, never granted by
a mapping without `--allow-sensitive`.

| key | Administrator | Project manager | Sales executive | Accounts | Member | Viewer | Marketing | Pre-Sales | Sales | Post-Sales CRM | Finance | Construction | Channel Partner |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| billing:action | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| billing:approve ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| billing:issue ! | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| billing:submit ! | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| billing_rules:create | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| billing_rules:edit | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| billing_rules:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| certification:adjust ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| certification:certify ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| certification:revoke ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| certification:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| collections:action | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| collections:assign | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| collections:create | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| collections:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| forecast:calculate | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| forecast:create | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| forecast:edit | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| forecast:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| loans:action | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| loans:create | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| loans:request ! | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| loans:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| marketing_planning:action | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| marketing_planning:approve ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| marketing_planning:create | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| marketing_planning:edit | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| marketing_planning:submit | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| marketing_planning:view | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| payment_evidence:action | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| payment_evidence:confirm ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| payment_evidence:create | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| payment_evidence:verify ! | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| payment_evidence:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| planning:audit | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| planning:configure ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| planning:download | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| planning:export | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| planning:import | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| planning:resolve | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| planning:review | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| planning:upload | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| planning:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| refunds:action ! | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| refunds:approve ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| refunds:create | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| refunds:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| sales_planning:action | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| sales_planning:activate ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| sales_planning:approve ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| sales_planning:create | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| sales_planning:edit | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| sales_planning:submit | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| sales_planning:view | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
