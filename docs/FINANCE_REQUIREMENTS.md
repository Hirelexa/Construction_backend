# Finance: requirements

Status: backend built (the migration, the read side, the writes, the reports and the reconciliation). The frontend
Finance pages are connected in `Construction_frontend`. Schema: `schema/finance.sql`. Where the build differs from
this text:

- **Commission payout is not built yet** (section 7). The partner commission installments do not exist, so
  `commission_installments.expense_id`, the payout service and "a bounced payment stops a commission approval" wait
  for the migration that builds them. The "Partner commission" head exists and the profit and loss already counts it.
- **A booking's schedule is locked at its first invoice, even a void one** (section 3): an invoice is a record and
  keeps pointing at its milestone, so the schedule cannot be deleted and rewritten after that. It can be rewritten
  as often as needed before any invoice. Repricing a booking that already has invoices is for the Sales feature to
  handle (it has to keep the invoiced milestones and re-spread the rest).
- **Idempotency** for invoices, payments, expenses and investments is stored on the row (`idempotency_key`,
  `request_hash`, one key per organization), not in the shared `idempotency_keys` table, which is not tenant scoped.
- **Statements are CSV only** (section 9): a spreadsheet is saved as CSV first. It avoids a new dependency and any
  formulas in the file. Limits, a dry run, per-account line hashes and "the same file twice is a 409" are as written.
- **Permission keys** are the seven in section 10. `finance.record` became `finance.payments` and `finance.reports`
  is gone (cash flow and profit and loss need `finance.view`); existing roles are moved by the migration.
- **Receipt and expense scans** (`proof_document_id`) exist in the tables but the API does not take a file yet.
- The audit category list keeps `Partners` and `Owners`, which other features added.
- `finance.close_period` is held by Administrator and Accounts. Project manager does not hold it or
  `finance.reconcile`.

Finance is the money side of a project: what buyers owe and have paid (payment plans, invoices, payments), what the
project spends and has been funded with (expenses, investments), the cash flow and profit and loss worked out from
those, and the bank reconciliation that checks the books against the bank.

It covers customer invoices and the project's own books. It does not cover vendor invoices, GST returns or payroll.

## 1. Purpose and dependencies

It needs from auth: `organizations`, `users`, the permission check, the audit log and `idempotency_keys`. It needs
`bookings` (sales), buyers and `documents` (owners), `commission_installments` (partners) and `spend_entries`
(marketing, read only, for the profit and loss). It adds one column to `commission_installments` (`expense_id`) and
two triggers on `bookings` (the milestone total check), described in `schema/finance.sql`.

## 2. Concepts

- **Payment plan**: a template of milestones (percent of the agreement value each). **Booking milestones** are a
  booking's own copy.
- **Invoice**: a demand raised to a buyer for a milestone or an ad hoc amount.
- **Payment**: money received from a buyer, as a receipt. It is **allocated** to invoices, or held as an advance.
- **Settlement**: what happens to the money received on a booking that is cancelled.
- **Expense**: money paid out. **Investment**: money put in (equity or a loan). **Head**: the category of an expense.
- **Bank account**, **statement**, **match**, **period**: the reconciliation (section 9).

Totals that are shown (invoiced, received, pending, overdue, cash in hand, profit) are never stored. They are worked
out when read, so they cannot drift. The only stored running figures are `invoices.received_amount` and
`payments.allocated_amount`, and the database keeps both exact (section 5).

## 3. Payment plans and milestones

- A plan has milestones whose percentages add up to exactly 100, checked at commit by the database. A project has at
  most one default plan.
- Applying a plan to a booking copies it: each milestone's amount is the agreement value times its percent, with
  the last one taking the rounding remainder. The milestone amounts add up to the agreement value exactly, checked at
  commit, from the booking side too, so repricing a booking has to rewrite its milestones in the same transaction.
- Milestone triggers: `on_booking`, `on_agreement`, `on_registration`, `on_date`, `on_stage`. The first three complete
  by themselves when the booking reaches that point. `on_date` completes on its date. `on_stage` is completed by a
  person (`finance.manage`) when construction reaches the stage.
- **Completing a milestone raises its invoice** in the same transaction, due `due_in_days` later. A milestone has at
  most one live invoice (database index), so completing twice returns the same invoice.

## 4. Invoices

- Raised from a milestone, or ad hoc (`finance.invoice`). The server builds it from the booking: it copies the buyer's
  name and address, the agreement value, the milestone name and share, so the paper never changes later. The client
  sends the booking, the milestone or amount, the due date and a tax percentage, never a total.
- `total_amount` and `tax_amount` are generated by the database. Tax is a percentage entered on the invoice, because
  the rate depends on the project and the company's accountant sets it. This is not a GST return.
- Numbering: a series per project and financial year (`INV/2026-27/0001`), taken from an atomic counter. A voided
  invoice keeps its number, so the record has no gaps and numbers are never reused.
- **A wrong invoice is voided** with a reason, only while nothing is received against it (database check), and a new
  one is raised. It keeps its number.
- **An Administrator (`roles:manage`) can also edit or delete one.** Editing changes the buyer's name and address, the
  amount, the tax, the due date and, on an ad hoc invoice, the description; the total never goes below what is
  received. The number, issue date, booking and milestone never change, and a void invoice is not edited (database
  triggers). Deleting needs a reason and an invoice that never had a payment. The number is not used again, so a
  deleted invoice leaves a gap: void one that the buyer already has. Both write an audit entry.
- Status is worked out: `paid` (received equals total), `partly paid`, `overdue` (due date passed, in the project's
  timezone, and not paid), `open`, `void`.
- **Reminders**: sending a reminder is a job that writes a row to `invoice_reminders` (who, when, channel), so the invoice
  shows what was sent. The message delivery itself is outside this feature.
- The printable invoice is rendered from the stored row.

## 5. Payments

- **Recording a payment** (`finance.payments`): booking, payer, amount, mode (cash, cheque, bank transfer, UPI, card,
  demand draft, home loan), reference, received date, deposit account, and an optional receipt scan. The receipt number
  comes from the counter (`RC/2026-27/0001`).
- A non-cash payment needs a reference, and a cheque or draft needs the date on it. The same mode, reference and amount
  cannot be recorded twice for a project (database index), which catches the usual double entry.
- **Cash**: Indian tax law does not allow receiving ₹2,00,000 or more in cash from one person in a day. The company's
  accountant must confirm the rule that applies. It is a setting (`finance.cash_receipt_limit`) checked per booking per
  day, on by default, because a database check cannot see other rows.
- **Allocation**: a payment can be split across invoices of the same booking (the database enforces the same booking),
  and part of it can stay unallocated as an advance. Allocation can be done in the recording call, applied oldest due
  first, or later.
- **A raised invoice starts due.** An advance is never used by raising an invoice: a person applies it
  (`POST /invoices/{id}/apply-advance`, oldest payment first, up to the balance). The one exception is the invoice of
  the on-booking milestone, which uses the booking amount the booking form already took.
- **The buyer's receipt** is a PDF of one payment (`GET /payments/{id}/receipt`): the company's logo and name, the
  receipt number and date, who paid and for which flat, the amount in figures and words, how it was paid, and the
  invoices it paid (what no invoice has used is printed as an advance). A bounced or void payment has none (409). A
  logo that is missing or cannot be read never stops a receipt.
- **The database keeps the running figures exact.** Every allocation change updates the invoice's `received_amount` and
  the payment's `allocated_amount` in the same statement. An invoice cannot receive more than its total, and a payment
  cannot allocate more than its amount (check constraints).
- **Bounce or void**: a cheque that bounces, or a payment entered in error, is marked `bounced` or `void` with a
  reason. It stays as a record. It must have no live allocations first (the database refuses otherwise), so the
  service voids its allocations and the invoices reopen, all in one transaction. A bounced payment also stops a
  partner commission approval that depends on collection.
- A payment is never edited. Only its status, notes, receipt scan and the running total change.
- **Home loan** payments (a bank disbursing to the project) are payments in the same way, with mode `home_loan`.

## 6. Cancelled bookings and refunds

- A booking with money received cannot be cancelled until a **settlement** exists (sales rule). The settlement records
  the money received, how much is forfeited, and the reason. The refund due is the received amount minus the amount
  forfeited (generated by the database), and the forfeited amount cannot exceed what was received.
- A refund is an expense with origin `refund`, linked to the settlement, with the head "Customer refunds". Refunds on one
  settlement cannot add up to more than the refund due (checked at commit).
- Open invoices of the cancelled booking are voided if nothing is received against them. Forfeited money is shown
  as other income in the profit and loss.

## 7. Investments and expenses

- **Investment** (`finance.expenses`): kind (`equity` or `loan`), source, amount, date, and an interest rate for loans
  only (database check). A wrong one is voided and re-entered.
- **Expense** (`finance.expenses`): head, amount, date, payee, optional reference, receipt scan, and optional paying
  account. It is an outflow record, not a vendor invoice. A wrong one is voided and re-entered. Amount and date are never
  edited.
- **Heads** are data (`finance.manage`). Two are kept by the system: "Partner commission" and "Customer refunds".
  A head of kind `financing` (for example loan principal repaid) moves cash but is not a cost in the profit and loss.
  **Marketing is not a head**: marketing cost is read from the spend log, so entering it here would count it twice
  (the database rejects a head named Marketing).
- **Commission payout**: paying a partner commission installment creates its expense (head "Partner commission") in the
  same transaction, and the installment points at it. A paid installment without its expense cannot exist (database
  check).

## 8. Cash flow and profit and loss

All figures are for a project and a date range, grouped by month or quarter in the project's timezone. Nothing is
entered by hand.

### Cash flow

- **Invested** = investments that are not voided (equity and loan shown separately).
- **Inflow** = recorded payments (by received date) plus bank interest.
- **Outflow** = expenses (by head) plus bank charges plus marketing spend read from the spend log (head "Marketing").
- **Cash in hand** = invested + inflow - outflow.
- **Expected inflow** = the unpaid balance of open invoices, by their due month.
- **Outflow by head** is the same outflow grouped by head.

### Profit and loss

- **Revenue**: percentage of completion. For each booking that is not cancelled, the agreement value (before tax)
  times the latest recorded completion percentage on or before the period end, minus what was recognised before. A
  booking cancelled in the period reverses its revenue. The completion percentage is an input recorded by finance in
  `completion_snapshots` (one per project and date), not a profit figure, so the profit and loss stays derived.
- **Other income**: bank interest and forfeited money on cancellations.
- **Costs**: expenses by head (excluding refunds and `financing` heads), partner commission, bank charges, and marketing
  from the spend log.
- **Profit** = revenue + other income - costs.
- This is a management view, not statutory accounts. Whether revenue is recognised over time or at transfer is for
  the company's accountant to decide. The inputs (agreement values, completion, cancellations) are all stored, so
  either method can be produced.

## 9. Bank reconciliation

- **Bank accounts** (`finance.manage`) belong to a project (for example the collections account and the RERA escrow
  account). Only the last four digits are stored. Payments and expenses can name the account they went through.
- **Uploading a statement** (`finance.reconcile`): CSV or XLSX, at most 5 MB and 20,000 rows, never executed and not
  kept after parsing. A dry run returns every error with its row number and writes nothing. Each line is stored with a
  hash, unique per account, so uploading an overlapping statement adds only the new lines, and the same file cannot be
  uploaded twice. Each line has exactly one of debit and credit (database check).
- **Matching**: a match pairs one bank line with one book entry (a payment, an expense, or an interest or charges
  adjustment). One bank line and one book entry each have at most one confirmed match (database indexes). A confirmed
  match must be the same account, the same side and the same amount, checked by the database.
  - **Auto-match** looks at unmatched lines of the same side and amount, within seven days of the entry date, with the
    reference matching. It confirms only when exactly one candidate fits completely, and records the rest as
    `suggested` with a confidence score for a person to decide.
  - **Not a match** records `rejected`, so the suggestion is not made again.
  - One bank line matching several book entries (a bulk deposit of several cheques) is not handled. Each must be matched
    on its own line.
- **Actions on an unmatched line**: `confirm`, `reject`, `unmatch`, `create_receipt` (an unmatched credit becomes a
  payment against a chosen booking, in the line's account, same date and amount, and is confirmed in the same
  transaction), `apply_to_invoice`, `record_interest` and `record_charges` (create an adjustment and confirm it).
- **Uncleared deposits** (recorded payments with no confirmed match) and **unpresented payments** (expenses with no
  confirmed match) are worked out when read. The summary shows matched lines against total lines, the book balance, the
  bank balance, and whether the difference is explained by those uncleared items.
- **Closing a month** (`finance.close_period`) needs every line matched or explained, and the difference explained, and
  stores both closing balances. **A closed month is locked by the database**: no payment, expense or adjustment of that
  account and month can be added, changed, voided or removed, and no match on a line of that month. Only the running
  total on a payment may still change. **Reopening** needs a reason, is audited, and is a separate permission step.

## 10. API

Under `/api/v1/projects/{project_id}/...`. Every call is scoped to the caller's organization, and another
organization's ids return 404. Lists use keyset pagination, limit capped at 100. Money is returned as strings.

### Reads (`finance.view`)

| Endpoint | Serves |
|---|---|
| `GET /invoices` | The list. Filters: `status` (all, open, overdue, paid), `booking_id`, `milestone_id`, `from`, `to`, `q` (invoice number, buyer). Each row has total, received, balance and percent paid. |
| `GET /invoices/stats` | The four tiles: invoiced, received, pending, overdue. One grouped query, same filters. |
| `GET /invoices/{id}` | Detail: billed to, agreement value, milestone, share, amounts, the payment timeline (allocations, with the reconciled or match-suggested state of each payment), the reminders sent. |
| `GET /payments` | Filters: `booking_id`, `mode`, `status`, `unallocated`, `from`, `to`. |
| `GET /finance/bookings` | **Built.** A small picker for the raise and record drawers: `q` matches the buyer's name, phone or email, the flat or the booking number; `include_cancelled`, `limit` (max 20). It stands in for the sales booking list until Sales has its own. Needs `finance.view`. |
| `GET /bookings/{id}/finance` | One booking's schedule, invoices, payments and balance in one response. |
| `GET /payment-plans`, `GET /expense-heads`, `GET /bank-accounts` | Small lists, returned with an `ETag`. |
| `GET /expenses`, `GET /investments` | Filters: `head_id`, `kind`, `from`, `to`, `voided`. |
| `GET /cash-flow` | `from`, `to`, `granularity` (`month` or `quarter`): the invested, inflow, outflow and cash-in-hand strip, the series, the outflow by head, and the expected inflow. One response. |
| `GET /profit-loss` | `from`, `to`: revenue, other income, costs by head, profit, and the waterfall. One response. |
| `GET /bank-accounts/{id}/reconciliation` | `month`: the summary, and the lines with `tab` (`to_review`, `matched`, `all`), with their suggestions and the uncleared items. |

### Writes

| Endpoint | Permission | Purpose |
|---|---|---|
| `POST /invoices` | `finance.invoice` | Raise. Idempotent by key. |
| `POST /invoices/actions` | `finance.invoice` | `void` (reason), `send_reminder`. One or many ids, same code. |
| `POST /payments` | `finance.payments` | Record, with optional allocations. Idempotent by key. |
| `POST /payments/actions` | `finance.payments` | `allocate`, `deallocate`, `bounce`, `void`. |
| `POST /bookings/{id}/payment-plan` | `finance.manage` | Apply a plan to a booking, or rewrite the schedule after a repricing. |
| `POST /milestones/actions` | `finance.manage` | `complete` (raises the invoice). |
| `POST /payment-plans`, `PATCH /payment-plans/{id}` | `finance.manage` | A plan with its milestones in one body, checked together. |
| `POST /bookings/{id}/settlement` | `finance.manage` | Record the cancellation settlement. |
| `POST /expenses`, `POST /investments` | `finance.expenses` | Record. Idempotent by key. |
| `POST /expenses/actions`, `POST /investments/actions` | `finance.expenses` | `void` (reason). |
| `POST /expense-heads`, `POST /bank-accounts`, `POST /completion-snapshots` | `finance.manage` | Setup, and the completion percentage. |
| `POST /bank-statements` | `finance.reconcile` | Upload, with `dry_run`. |
| `POST /reconciliation/actions` | `finance.reconcile` | `auto_match`, `confirm`, `reject`, `unmatch`, `create_receipt`, `apply_to_invoice`, `record_interest`, `record_charges`. |
| `POST /reconciliation/periods/actions` | `finance.close_period` | `close`, `reopen` (reason). |

Permission keys (`module.action`): `finance.view`, `finance.invoice`, `finance.payments`, `finance.expenses`,
`finance.manage`, `finance.reconcile`, `finance.close_period`. The Administrator role gets all of them. A bank
statement and the reconciliation need `finance.reconcile`, so someone who records payments cannot also approve the
match for their own entries unless they are given both.

## 11. Code structure: reuse without slowing it down

Module `app/modules/finance/`, same layout as the others.

- **One filter object per list** (`InvoiceFilters`, `PaymentFilters`, `ExpenseFilters`), used by the list and the stats,
  so the tiles always agree with the list.
- **One allocation function** for recording, allocating, deallocating, bouncing and reconciliation actions, so the
  rules for the running totals live in one place (and the database enforces them regardless).
- **One number function** (`next_number(project, kind, series)`) for invoices and receipts.
- **One match function** (`confirm_match`) used by manual confirm, auto-match, `create_receipt`, `record_interest` and
  `record_charges`.
- **One date-range aggregation helper** used by cash flow and profit and loss. Each is one query per statement with
  `GROUP BY` and `count(*) FILTER (WHERE ...)` or `sum(...) FILTER (...)`, never a loop. Payments and invoices are
  aggregated separately and joined after grouping, never joined first (joining first multiplies totals).
- **Projections, not entities, on read paths.** Statement lines stream and parse in bounded batches.

## 12. Integrity and security rules

- Tenant isolation: repository methods take the organization, every parent link is a composite foreign key (a payment
  and its bank account are in the same project, an allocation's payment and invoice are on the same booking), and row
  level security is applied as in the auth document.
- Money is `numeric(14,2)`. Totals are generated or derived, never typed in.
- Records are never edited: payments, expenses, investments and adjustments change only by voiding or by
  their running totals, enforced by one database trigger. Invoices too, but for an Administrator's corrections. Allocations, matches and settlements are append-or-void.
- Maker and checker where it matters: the person who records a payment can be required to be different from the person
  who closes the month (setting `finance.close_two_person`, on by default).
- A closed month is locked by the database, not only by the service.
- Audit entries (category `Finance`) for: invoice raised and voided, payment recorded, allocated, bounced and voided,
  milestone completed, settlement, expense and investment recorded and voided, plan changed, statement uploaded,
  every match decision, month closed and reopened. The auth `audit_log` category list needs `Finance` added in a
  migration.
- Statement files and receipts are untrusted: size and type limits, parsed not executed, formula injection guarded on
  every export, and the full bank account number is never stored.
- `uq_matches_pair` uses `NULLS NOT DISTINCT`, which needs PostgreSQL 15 or later.

## 13. Performance and resources

- Indexes: keyset `(project_id, issued_on DESC, id DESC)` for invoices, `(project_id, received_on DESC, id DESC)` for
  payments, `(project_id, expense_date DESC, id DESC)` for expenses; partial indexes for open invoices, unallocated
  payments and live (non-voided) expenses by date and head; bank lines by account and date.
- Every list is bounded, and reports aggregate in the database. Statement upload streams and inserts in batches of a
  fixed size, in one transaction per statement.
- No in-process cache and no new timer. The overdue state is a comparison at read time, not a job. Milestones that
  complete on a date are completed by the existing job runner in bounded batches, safe to run twice.
- The leak probe gets a run of the list, cash flow, profit and loss and upload paths.

## 14. Tests required

- Plans and milestones: percentages that do not total 100 are rejected, a booking's milestones must equal its
  agreement value, and repricing without rewriting the schedule fails at commit.
- Invoices: generated totals, one live invoice per milestone, void only while unpaid, and a voided milestone can be
  invoiced again. Numbers are unique and never reused.
- Allocation: the running totals equal the live allocations after every operation (property test over random
  sequences), over-allocation is rejected, allocation across bookings is rejected, and a payment with live allocations
  cannot be bounced.
- Duplicates: the same cheque or UTR recorded twice is rejected. Two simultaneous recordings produce one payment.
- Cash limit: a cash receipt over the limit in one day is rejected.
- Settlement: forfeit within the received amount, refunds within the refund due, and a booking with money received cannot
  be cancelled without one.
- Cash flow and profit and loss: results match a hand-calculated fixture, and a payment with many invoices does not
  multiply totals. Marketing is counted once.
- Reconciliation: statement dry run writes nothing, an overlapping upload adds only new lines, a confirmed match with a
  different amount, side or account is rejected, one line cannot be confirmed twice, auto-match confirms only a unique
  full match, and `create_receipt` is atomic.
- Closed month: every change in a closed month is rejected (payment, expense, adjustment, match), the running total on a
  payment still works, and reopening restores editing.
- Commission payout: the installment, its expense and the audit record are created together.
- Tenancy and permissions on every endpoint. Query count: listing 100 invoices runs a fixed number of queries.
  `alembic check` and the migration round trip pass.

## 15. Defaults chosen (change here if wrong)

- Revenue is recognised by percentage of completion on bookings that are not cancelled.
- A bounced payment stays as a record and reopens the invoices it paid.
- A closed month can be reopened, with a reason and an audit entry.
- One bank line matches one book entry.
- Tax is a percentage entered on the invoice. Invoice and receipt numbers run per project and financial year.
- Cash receipts are limited per booking per day by a setting, default on.
