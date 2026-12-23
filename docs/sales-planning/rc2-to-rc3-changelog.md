# RC2 to RC3 changelog

RC2 is unchanged: the file `Bonsai_Sales_Payments_Cashflow_OpenAPI_rc2.json` is kept byte for byte (see
`manifest.json` for its sha256) and all **68** RC2 operations are served as designed. RC3 only **adds**
operations and one file purpose. `openapi_rc3.json` holds exactly the operations that are not in RC2
(supplement 1 from the first pass plus the gap operations below); `openapi.json` is the full runtime
export. `tests/test_planning_contract.py` fails if either file stops describing what is served.

## Behaviour of existing RC2 operations (no schema change)

| Operation | Change | Why |
|---|---|---|
| `previewImport`, `confirmImport` (`kind=marketing`) | now served. Layout: assumption rows (`assumption`, `value`) then a channel block (`channel`, `share`, `cpl`, `paid`); bindings name the heading text or a column letter. Creates one **draft** marketing plan for the sales plan that covers `first_month`; spends nothing | gap 1 |
| `previewImport`, `confirmImport` (`kind=receivables`) | now served. Fields `invoice_number`, `next_on` (required), `promise_on`, `owner_email`, `reason`, `amount_due`. Each accepted row opens one collection follow-up (the same record `createFollowup` makes); rows for paid invoices, unknown invoices, an invoice that already has a live follow-up or an `amount_due` that differs from what the invoice is owed are refused in the preview. No payment is created | gap 2 |
| `actSalesPlan`, `actMarketingPlan` (`revise`) | `reason` is now mandatory (422 without it). RC2 already allows the field; it was optional | gap 10 |
| notification and action links written by the server | now the frontend's own routes (`/crm/finance/payments?tab=refunds`, `/crm/milestones?tab=billing`, `/crm/action-center`, `/crm/sales/planning/{plan_id}` ...) with `focus={record_id}` where a record is meant | gap 6 |
| `uploadPlanningFile` | unchanged (`import_xlsx`, `payment_proof`, `settlement_evidence`). Dispute documents use the new operation below | gap 3 |

## New operations (RC3)

| operationId | Method and path | Permission | Gap |
|---|---|---|---|
| `getLatestForecast` | GET `/cashflow-forecasts/latest?scenario_id=` | `forecast:view` | 5 |
| `listRefundLinks` | GET `/refund-links?refund_id&booking_id&payment_id` | `refunds:view` | 4 |
| `uploadDisputeDocument` | POST `/collection-followups/{followup_id}/documents` (multipart `file`) | `collections:action` | 3 |
| `listDisputeDocuments` | GET `/collection-followups/{followup_id}/documents` | `collections:view` | 3 |
| `getPlanAllocations` / `setPlanAllocations` | GET / PUT `/sales-plans/{plan_id}/allocations` | `sales_planning:view` / `:edit` | 8 |
| `getPlanExclusions` / `setPlanExclusions` | GET / PUT `/sales-plans/{plan_id}/inventory-exclusions` | `sales_planning:view` / `:edit` | 9 |
| `listPlanRevisions` | GET `/sales-plans/{plan_id}/revisions` | `sales_planning:view` | 10 |

Supplement 1 operations (certificates, billing adjustments, cash reconciliation, planning lookups and
permission catalogue) are part of `openapi_rc3.json` too: `listCertificates`, `createCertificate`,
`previewCertificate`, `getCertificate`, `actCertificate`, `certificateImpact`, `listAdjustments`,
`actAdjustment`, `cashReconciliation`, `lookupPlanningUsers`, `planningPermissionCatalogue` (gap 7 and the
earlier frontend gaps).

## Rules of the new operations

* Every write takes `Idempotency-Key`; `PUT` allocations/exclusions and the sales-plan actions also take
  `expected_version` (409 `stale_version` when the plan moved).
* Allocations and exclusions belong to a **draft or returned** plan. A change takes the plan's next
  version, returns it to `draft` and drops any approval request, exactly as editing lines does.
  Allocations may never exceed the plan's units or value for that month, per kind (`salesperson`,
  `channel_partner`); a party must belong to the organization.
* Exclusion reasons: `owner_reserved`, `litigation`, `design_hold`, `management_hold`, `handed_over`,
  `not_for_sale`, `other` (a note is required for `other`). A line that names an excluded flat is a blocking
  `unit_excluded` conflict, and a flat already planned by a line cannot be excluded.
* Dispute documents are PDF, PNG or JPEG, sniffed by content, stored privately and scanned. They download
  through the existing `downloadPlanningFile` (needs `collections:view`) only once the scan says clean.
  They are evidence, never a receipt.
* `listPlanRevisions` returns the audit trail of the plan and of every revision of the same baseline, in
  time order, with the actor, the reason and (where the version was kept) units, sales value and the change
  against the previous version of that plan.
* Refund links expose the customer (`buyer_name`), booking, flat and original receipt of each refund
  request. RC2's `Refund` is unchanged.

## Database

Migration `0122a` (additive; it was `0122` until another team's migration took that number): `sales_plan_allocations`, `sales_plan_exclusions` (both with row-level
security) and the `dispute_evidence` value of the file-purpose check. Rollback: `alembic downgrade 0121`
(dispute files are removed first; allocation and exclusion rows are dropped).
