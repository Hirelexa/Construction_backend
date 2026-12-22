# RC3 to RC3.1 changelog (cash flow outflows)

RC2 (68 operations) and RC3 (20 operations, `openapi_rc3.json`, frozen) are unchanged. RC3.1 is published
separately as `openapi_rc3_1.json` and only **adds** operations. Migration `0123` is additive.

| operationId | Method and path | Permission | Purpose |
|---|---|---|---|
| `getOutflowSummary` | GET `/projects/{id}/cashflow-forecasts/{forecast_id}/outflows` | `forecast:view` | per source and per stage (`planned` ... `actual`), unscheduled and outside-range amounts, completeness, missing dependencies, the opening + inflow - outflow = closing check and the shortage |
| `listOutflowEntries` | GET `.../cashflow-forecasts/{forecast_id}/outflow-entries?source_type&source_id&category&basis` | `forecast:view` | source-level drill-down with `category` |
| `listForecastRuns` | GET `/projects/{id}/cashflow-forecast-runs?scenario_id` | `forecast:view` | every calculation, newest first: when, completeness, totals |
| `getConsolidatedForecast` | GET `/cashflow-consolidated?scenario_kind=baseline` | `forecast:view` | latest forecast of each project added up period by period; an unknown figure makes the sum unknown; projects with no forecast or another grain are listed |
| `getForecastSettings` / `updateForecastSettings` | GET / PATCH `/projects/{id}/forecast-settings` | `forecast:view` / `forecast:edit` | contractor payment days and restricted cash share (`expected_version`, `Idempotency-Key`) |

## Behaviour of RC2 operations (no schema change)
* `getForecast` and `listForecastEntries` now also include outflows from the ERP (contractor bills, labour, payroll,
  marketing budget, loan interest). RC2's `Entry.stage` already had `contractor`, `payroll`, `marketing`, `financing_out`.
* `Forecast.source_status` lists the new feeds (`contractor_bills`, `contractor_work_orders`, `site_labour`,
  `wage_registers`, `payroll`, `marketing_budget`, `loan_interest`, `loan_repayments`, `procurement`,
  `supplier_payment_schedules`, `vendor_invoices`, `other_liabilities`). The old placeholders `purchase_orders`,
  `running_account_bills`, `vendor_payments` are replaced by the specific ones above.
* A forecast with a missing outflow feed keeps its warning exceptions (`<source>_missing`); nothing is read as zero.

## Database
`0123`: `forecast_entries.category` (check on the seven values), table `forecast_settings` (row level security).
Rollback: `alembic downgrade 0122`.
