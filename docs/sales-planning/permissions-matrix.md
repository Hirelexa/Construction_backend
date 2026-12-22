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
| fpna_access:organization | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_access:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_approval:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_audit:view | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_bank:act ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_bank:match | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_bank:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_budget:act ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_budget:edit | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_budget:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_cash:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_close:act ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_close:prepare | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_close:reopen ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_close:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_dashboard:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_debt:act ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_debt:create | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_debt:record ! | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_debt:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_forecast:create | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_forecast:run | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_forecast:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_insight:review | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_insight:run | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_insight:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_reconcile:resolve ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_reconcile:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_report:export ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_revenue:act ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_revenue:edit | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_revenue:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_transfer:act ! | ● | ● |  |  |  |  |  |  |  |  |  |  |  |
| fpna_transfer:create | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
| fpna_transfer:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |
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
