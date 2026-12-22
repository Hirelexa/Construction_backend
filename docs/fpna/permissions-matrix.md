# RC4 permissions matrix

Default roles of a **new** organization (code: `app/modules/auth/permissions.py`). Existing organizations keep their roles; grants are written explicitly (the demo organization was granted as below, in the disposable database only). Administrator resolves to every key. A decision also needs the workflow's assigned level and is never allowed on one's own submission.

| key | Administrator | Project manager | Sales executive | Accounts | Member | Viewer | Marketing | Pre-Sales | Sales | Post-Sales CRM | Finance | Construction | Channel Partner | demo Viewer |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| fpna_access:organization | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_access:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_approval:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_audit:view | ● | ● |  |  |  |  |  |  |  |  |  |  |  | ● |
| fpna_bank:act | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_bank:match | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |  |
| fpna_bank:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_budget:act | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_budget:edit | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |  |
| fpna_budget:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_cash:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_close:act | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_close:prepare | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |  |
| fpna_close:reopen | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_close:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_dashboard:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_debt:act | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_debt:create | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |  |
| fpna_debt:record | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |  |
| fpna_debt:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_forecast:create | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |  |
| fpna_forecast:run | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |  |
| fpna_forecast:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_insight:review | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_insight:run | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_insight:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_reconcile:resolve | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_reconcile:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_report:export | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_revenue:act | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_revenue:edit | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |  |
| fpna_revenue:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |
| fpna_transfer:act | ● | ● |  |  |  |  |  |  |  |  |  |  |  |  |
| fpna_transfer:create | ● | ● |  | ● |  |  |  |  |  |  |  |  |  |  |
| fpna_transfer:view | ● | ● |  | ● |  |  |  |  |  |  |  |  |  | ● |

## Operations and the grant each needs

| operationId | method path | minimum grant | screens |
|---|---|---|---|
| rc4CreateAdjustment | POST /adjustments | fpna_transfer:create | 07, 08, 19 |
| rc4ListAdjustments | GET /adjustments | fpna_transfer:view | 07, 08, 09 |
| rc4PreviewAdjustment | POST /adjustments/preview | fpna_transfer:create | 07, 08, 19 |
| rc4GetAdjustment | GET /adjustments/{id} | fpna_transfer:view | 07, 08, 20 |
| rc4ActAdjustment | POST /adjustments/{id}/actions | fpna_transfer:act | 07, 08, 20 |
| rc4ListAllocations | GET /allocations | fpna_budget:view | 03, 04 |
| rc4ListApprovals | GET /approvals | fpna_approval:view | 20 |
| rc4ListAudit | GET /audit | fpna_audit:view | 09, 20, 22 |
| rc4ListBankRows | GET /bank-rows | fpna_bank:view | 15 |
| rc4ListBudgets | GET /budgets | fpna_budget:view | 02, 03, 04 |
| rc4CreateBudget | POST /budgets | fpna_budget:edit | 02, 03, 04 |
| rc4PreviewBudget | POST /budgets/preview | fpna_budget:edit | 02, 03, 04, 05 |
| rc4GetBudget | GET /budgets/{id} | fpna_budget:view | 02, 05, 09 |
| rc4ActBudget | POST /budgets/{id}/actions | fpna_budget:act | 02, 20 |
| rc4ReviseBudget | POST /budgets/{id}/revisions | fpna_budget:edit | 09 |
| rc4ListVersions | GET /budgets/{id}/versions | fpna_budget:view | 09 |
| rc4ListCash | GET /cash | fpna_cash:view | 11, 12, 15 |
| rc4GetCash | GET /cash/{id} | fpna_cash:view | 11, 12, 15 |
| rc4ListChecks | GET /checks | fpna_reconcile:view | 15, 16, 17, 22, 21 |
| rc4ListClosures | GET /closures | fpna_close:view | 21 |
| rc4PrepareClose | POST /closures | fpna_close:prepare | 21 |
| rc4GetClosure | GET /closures/{id} | fpna_close:view | 21, 20 |
| rc4ActClosure | POST /closures/{id}/actions | fpna_close:act | 21, 20 |
| rc4RequestReopen | POST /closures/{id}/reopen-requests | fpna_close:reopen | 21 |
| rc4GetContext | GET /context | fpna_access:view | 01 |
| rc4GetDebtEvent | GET /debt-events/{id} | fpna_debt:view | 14, 20 |
| rc4ActDebtEvent | POST /debt-events/{id}/actions | fpna_debt:act | 13, 14, 20 |
| rc4ListExceptions | GET /exceptions | fpna_reconcile:view | 15, 16, 17, 21 |
| rc4ActException | POST /exceptions/{id}/actions | fpna_reconcile:resolve | 15, 16, 17, 21 |
| rc4CreateExport | POST /exports | fpna_report:export | 22 |
| rc4ListFacilities | GET /facilities | fpna_debt:view | 13 |
| rc4CreateFacility | POST /facilities | fpna_debt:create | 13 |
| rc4SimulateDebt | POST /facilities/simulate | fpna_debt:view | 14 |
| rc4GetFacility | GET /facilities/{id} | fpna_debt:view | 13, 14 |
| rc4ActFacility | POST /facilities/{id}/actions | fpna_debt:act | 13, 20 |
| rc4CreateDebtEvent | POST /facilities/{id}/events | fpna_debt:record | 13, 14 |
| rc4ListDebtEvents | GET /facilities/{id}/events | fpna_debt:view | 13, 14 |
| rc4GetSchedule | GET /facilities/{id}/schedule | fpna_debt:view | 14 |
| rc4ListForecasts | GET /forecasts | fpna_forecast:view | 17, 18 |
| rc4RunForecast | POST /forecasts/run | fpna_forecast:run | 17, 18 |
| rc4GetForecast | GET /forecasts/{id} | fpna_forecast:view | 17, 18 |
| rc4ListEntries | GET /forecasts/{id}/entries | fpna_forecast:view | 17, 18 |
| rc4ListInsights | GET /insights | fpna_insight:view | 01, 19 |
| rc4Analyse | POST /insights/analyse | fpna_insight:run | 19 |
| rc4GetInsight | GET /insights/{id} | fpna_insight:view | 19 |
| rc4ReviewInsight | POST /insights/{id}/review | fpna_insight:review | 19 |
| rc4GetJob | GET /jobs/{id} | fpna_forecast:view | 17, 18 |
| rc4ListLookups | GET /lookups | fpna_access:view | 02, 03, 04, 05, 13 |
| rc4ProposeMatch | POST /matches | fpna_bank:match | 15 |
| rc4ListMatches | GET /matches | fpna_bank:view | 15 |
| rc4GetMatch | GET /matches/{id} | fpna_bank:view | 15, 20 |
| rc4ActMatch | POST /matches/{id}/actions | fpna_bank:act | 15, 20 |
| rc4GetOverview | GET /overview | fpna_dashboard:view | 01 |
| rc4ListRevenue | GET /revenue | fpna_revenue:view | 10 |
| rc4CreateRevenuePlan | POST /revenue-plans | fpna_revenue:edit | 10 |
| rc4ListRevenuePlans | GET /revenue-plans | fpna_revenue:view | 10 |
| rc4GetRevenuePlan | GET /revenue-plans/{id} | fpna_revenue:view | 10, 20 |
| rc4ActRevenuePlan | POST /revenue-plans/{id}/actions | fpna_revenue:act | 10, 20 |
| rc4CreateScenario | POST /scenarios | fpna_forecast:create | 18 |
| rc4ListScenarios | GET /scenarios | fpna_forecast:view | 18 |
| rc4ListUtilization | GET /utilization | fpna_budget:view | 03, 04, 05, 06, 07, 08 |

`fpna_access:organization` is the explicit organization-wide grant: an organization scope (consolidated views, organization forecasts and exports) without it is refused with `scope_denied`.
