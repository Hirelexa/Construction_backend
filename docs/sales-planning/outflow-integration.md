# Cash flow outflows: what is read from the ERP and how

The forecast adds outflows from records that **already exist** in the ERP. Nothing is copied, duplicated or
written: each adapter reads the owning module's tables (`app/modules/forecast/outflows.py`).

```
Opening cash balance (reconciled bank balance, then cleared movements)
+ expected cash inflows
- expected cash outflows
= projected closing cash balance
```
`getOutflowSummary.measures.reconciles` states that the identity holds for the periods served, and
`measures` keeps **actual** (cleared), **committed** (certified, approved, scheduled, overdue and claimed
amounts) and **projected** (planned) outflows apart.

## Stages of an outflow (`category` of an entry)
| category | meaning |
|---|---|
| `planned` | an estimate with no commitment: approved marketing budget, salary-structure payroll, loan interest |
| `committed` | claimed or incurred but not yet checked: a submitted or manpower-verified contractor bill, labour worked and not yet invoiced, retention held |
| `certified` | verified by site records (contractor bill `records_verified`) |
| `approved` | approved payable (contractor bill `approved`, approved pay run, approved refund) |
| `scheduled` | a payment already queued (`contractor_payments` status `initiated`) |
| `overdue` | an unpaid amount whose date has passed; it is expected now |
| `actual` | cash that has cleared (processed contractor payment, paid pay run, recorded expense, settled refund, marketing spend) |

Each rupee is counted once, at the furthest stage it has reached. A contractor bill of 300,000 with 50,000
paid and 100,000 queued is 50,000 `actual`, 100,000 `scheduled` and 150,000 `approved`, not 300,000 three times.

## Sources
| ERP record | Module | Treated as | Notes |
|---|---|---|---|
| Contractor bills (`contractor_invoices`) and payments | HRMS contractor billing | stage by bill status and payment status | project through the work order; a rejected bill is ignored; retention is `committed` and undated |
| Unbilled labour (`labour_cost_entries`) | HRMS | `committed` | a muster roll that is in a non-rejected bill is not counted again |
| Wage registers | HRMS | **not counted** | the contractor's own payroll, covered by their bill (stated in the feed's reason) |
| Pay runs and payslips (`hrms_pay_runs`) | HRMS payroll | `actual` / `approved` / `planned` | organization level: an employee's net pay is split equally over the projects the employee is assigned to; unassigned pay is reported, not forecast |
| Salary structures | HRMS payroll | `planned` | months with no pay run only: basic + allowances, no overtime or employer charges |
| Project expenses and marketing spend | finance, marketing | `actual` | an expense that has the reference and amount of a contractor payment is the same cash and is counted once; a settled refund already entered as a refund expense is counted once |
| Approved marketing plans | marketing | `planned` | the month's approved budget less spend already entered for that month |
| Customer refunds | finance | `approved` / `actual` | |
| Loans (`investments` kind `loan`) | finance | `planned` | monthly simple interest on the principal; principal repayment has no schedule in the ERP |

## What the ERP does not have (reported, never read as zero)
`procurement` (purchase orders), `supplier_payment_schedules`, `vendor_invoices` (other than contractor
bills), `other_liabilities` (statutory fees, land consideration and legal obligations have no amounts or paid
status) and `loan_repayments`. Each is a feed with status `missing` and the dependency named; the forecast's
`completeness` is then `incomplete`. `partial` feeds (work orders with no contract value, payroll with
unassigned employees or estimated months, contractor bills with no payment terms) make it `partial`. Only a
forecast with no missing and no partial outflow feed is `complete`.

## Settings
`GET/PATCH /forecast-settings` (RC3.1): `contractor_payment_days` (days from the end of a bill's period to
payment; unset means unpaid bills stay **undated** and are reported as unscheduled) and
`restricted_cash_percent`. These were previously read from a configuration key the table does not allow, so
they could not be set; they now have a home and are audited and versioned.

## Recalculation
Records of other modules raise no event. The scheduled worker (`app.cli run-forecasts`, every minute) compares each
project's latest forecast with a fingerprint of everything it reads (bookings, receipts, invoices, expenses,
spend, contractor bills and payments, labour, pay runs, salary structures, assignments, marketing plans, loans,
refunds, forecast settings and planning audit) and queues one fresh run when it changed. Equal requests share one
job; a failed job retries with back-off (3 attempts) and a lost worker's job is requeued. `listForecastRuns` is the
history, and each published run writes a `forecast_job` audit row (`published`, with completeness).
