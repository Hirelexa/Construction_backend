# Partners: requirements

Status: **partly implemented** (migration 0010, `app/modules/partners`). Schema: `schema/partners.sql`.

| Part | Status |
|---|---|
| Partners, codes, onboarding, status actions, encrypted PAN and bank, reveal (sections 2, 3) | Done |
| Partner List, facets, CSV download, bulk actions, profile without the summary (section 7) | Done |
| Empanelment and commission rules with tranches (section 5, `PUT .../projects`, rule endpoints) | Done |
| Attribution, commissions, installments, payouts, statement, report, summary, partner documents | Waits for leads, sales (bookings), owners (documents) and finance |

Choices made while building the first part (change here if wrong):
- `partners.code_prefix` and `partners.require_rera` are environment settings (`PARTNER_CODE_PREFIX`,
  `PARTNER_REQUIRE_RERA`) until organization settings exist, so they apply to every organization.
- Download is CSV only; XLSX would need a spreadsheet library. The rows are capped at 50,000 and read
  in one bounded query, then encoded in batches.
- The trigram search index is left out: the list is small and the search is a bounded `ILIKE` per
  organization. Add it with the statement or report endpoints if search gets slow.
- Setting `tds_percent` needs `finance:payments` as well as `partners:manage` ("set by the finance team").
- The Project manager role gets `partners:view`, `partners:manage` and `partners:approve`; the Viewer
  gets `partners:view`. Commission approval, payment and bank reveal stay with the Administrator.
- A `collection_percent` tranche is refused (422) until finance records payments.
- Partner create does not take an `Idempotency-Key` yet; the payout `pay` call will.

Partners are the channel partners and brokers who bring buyers. This feature covers who they are, which projects they
may work on, which leads and bookings came from them, and the commission they earn and are paid.

## 1. Purpose and dependencies

It needs from auth: `organizations`, `users`, the permission check, the audit log and `idempotency_keys`. It needs
`leads` and `bookings` (from sales) and `documents` (from owners, for partner papers). Four small additions are made to
existing tables, all in `schema/partners.sql`: `leads.partner_id` and `leads.partner_claimed_at`, `bookings.partner_id`,
`documents.partner_id` with partner document types.

Not in this feature: partner logins (partners do not use the system; staff record on their behalf), the bank transfer
itself (done outside, only the reference is recorded), and tax returns (no TDS or GST filing).

## 2. Concepts

- **Partner**: a person who brings buyers, with an optional company or firm name. Belongs to the organization. Has a
  **partner code** (for example `BON076`), a status (`pending`, `active`, `suspended`, `terminated`), labels, a source
  manager (the staff member who manages them), a locality and a pincode.
- **Empanelment**: a partner is allowed to work on a project, optionally with a commission rule of their own.
- **Commission rule**: a rate, a basis (agreement value or base price), GST, and **tranches** (when it is paid, in
  parts that add up to 100 percent).
- **Commission**: what one booking earns its partner. One per booking. It copies the rule's numbers when it is created.
- **Installment**: one payable part of a commission. Status `pending`, `eligible`, `approved`, `paid`, `void`.

## 3. Partner onboarding and data

- **The Partner List** is the main screen. Its columns are name, partner code, status, company or firm name, email,
  mobile, and a row action menu. Its filters are status, label, source manager, locality and pincode, with a search box
  (name, company, partner code), **Download**, and **Bulk actions**. Calling or messaging a partner uses the mobile
  number, nothing is stored for it. The list is ordered by partner code, newest first.
- The partner code is made by the system: the organization's prefix (setting `partners.code_prefix`) and a number
  that never repeats, taken from an atomic counter. It is unique in the organization and cannot be edited.
- Created as `pending`. Activation (`partners.approve`) needs a PAN, bank details, and the approval itself (the
  database refuses an `active` partner without them). If the organization setting `partners.require_rera` is on (the
  default), a RERA number is needed too.
- Papers (PAN card, RERA certificate, GST certificate, signed partner agreement, bank proof) are uploaded as
  documents, with the same rules as other documents (size, type check, scan before download).
- **PAN and bank account number** are stored encrypted by the application, with a key id for rotation. Reads return
  the last four characters only. Revealing the full value is an action (`partners.reveal_bank`), audited each time,
  and the values are never in logs or audit entries. The same PAN cannot belong to two partners, and neither can the
  same RERA number.
- The partner's `tds_percent` is set by the finance team. A change affects only commissions created afterwards.
- Changing a partner's bank details is audited, and the person who changed them cannot approve a payout to that
  partner afterwards (checked against the audit record). Changed payment details are a common route for fraud.

| Action | From | To | Permission |
|---|---|---|---|
| `approve` | pending | active | `partners.approve` |
| `suspend` (needs a reason) | active | suspended | `partners.approve` |
| `reactivate` | suspended | active | `partners.approve` |
| `terminate` (needs a reason) | any except terminated | terminated | `partners.approve` |

A suspended or terminated partner cannot be attributed new leads or bookings. Commissions already earned continue to
their payment.

## 4. Attribution

- A lead names its partner when it is captured (`leads.partner_id`, with the time of the claim). A lead can name only
  a partner who is empanelled for its project, and the database enforces this with a composite foreign key. A
  booking has the same rule.
- **Protection period**: from the claim time, setting `partners.protection_days` (default 90), another partner or a
  direct entry cannot claim the same person. A second arrival for the same phone number goes down the existing
  duplicate path in leads and is recorded there, with who held the claim. After the period, a manager may move the
  lead to another partner.
- Changing a lead's partner is a manager action (`partners.approve`) with a reason, audited. After any installment of
  that booking is approved, attribution cannot change.
- A booking copies the partner from its lead when it is created. This feature adds one step to booking creation, in
  the same transaction: create the commission (section 6).

## 5. Commission rules

- A rule belongs to a project: a name, a rate (more than 0 and at most 100 percent), a basis, a GST percentage, an
  effective period, and tranches.
- Each tranche has a trigger and a share. Triggers:

| Trigger | The installment becomes eligible when |
|---|---|
| `booking` | the commission is created |
| `agreement` | the booking's agreement date is recorded (owners) |
| `registration` | the booking is registered (sales) |
| `collection_percent` | the buyer has paid at least this percentage of the agreement value (finance) |

- The shares of a rule's tranches add up to exactly 100, checked at commit by the database, so a rule can never leave
  part of a commission unpayable. A rule with no tranches is rejected.
- A project has one **default** rule at any time (the database refuses overlapping default periods). A partner can
  have their own rule for a project through empanelment.
- Resolution order when a commission is created: the partner's rule for the project, else the project's default for
  the booking date. If none applies, the booking is still created, with no commission. A booking that has a partner
  and no commission is listed as missing, and a manager fixes the rule and runs `create_missing`, so a booking never
  fails for a commission reason. A rule that uses `collection_percent` can be saved only
  when payment data exists to evaluate it, otherwise the API returns 422.
- Editing a rule affects only commissions created afterwards.

## 6. Commissions and installments

**Creation** (inside booking creation): resolve the rule, copy the rate, basis, GST and the partner's TDS percentage,
take the base amount from the booking (agreement value or base price), and build the installments. Amounts:

- gross = `base_amount x rate`, GST = gross x GST percentage, TDS = gross x TDS percentage, each rounded to two
  places by the database (generated columns). Net payable = gross + GST - TDS.
- Installments split each of the three amounts by the tranche share. The last installment takes the rounding
  remainder, so the parts add up exactly. The database checks at commit that they do.
- The rates, thresholds and whether GST applies to a given partner are to be confirmed by the company's accountant.
  They are stored values, not built-in rules.

**Eligibility** is automatic. One function, `evaluate_installments(booking_id)`, runs in the same transaction after
each event that can change it: booking created, agreement date set, booking registered, payment recorded or reversed.
It moves `pending` to `eligible` and writes a `commission_events` row with actor `system`. It is safe to call twice.
Approval checks the condition again at that moment, so a payment that bounced after eligibility stops the approval.

**Approval and payment**:

- `approve` (`partners.commission_approve`): `eligible` to `approved`. Partner must be active or suspended, not
  terminated, unless a manager overrides with a reason.
- `pay` (`partners.commission_pay`): `approved` to `paid`, with a payment reference. The person who pays is never the
  person who approved (database check). The call needs an `Idempotency-Key`, and it is a conditional update, so a
  double click or a retry never pays twice.
- Bulk approve and bulk pay use the same action endpoint and the same code. The response lists what changed and what
  was skipped, with the reason.
- Recording the payment also creates the matching outflow entry in finance, in the same transaction.

**Recalculation**: if the booking is repriced in sales, `recalculate` updates the base amount and re-splits the
installments, but only while none is approved or paid. Otherwise the call returns 409 and a manager handles it by hand.

**Booking cancelled**: the commission becomes `cancelled`, installments not yet paid become `void`, and installments
already paid stay `paid` with `recovery_status = due`. A manager then marks each one `recovered` (with a reference and
note) or `waived` (with a reason). Open recoveries are listed. The cancellation function in sales calls this step.

## 7. API

Partners belong to the organization (`/api/v1/partners/...`). Rules and the payout queue sit under
`/api/v1/projects/{project_id}/...` where they are about one project. Every call is scoped to the caller's
organization, and another organization's ids return 404. Lists use keyset pagination, limit capped at 100, except the Partner List (see its row). Money is
returned as strings.

### Reads

| Endpoint | Permission | Serves |
|---|---|---|
| `GET /partners` | `partners.view` | The Partner List. Filters: `status`, `label`, `source_manager_id`, `locality`, `postal_code`, `q`. Returns exactly the list columns (name, code, status, company, email, mobile), nothing else, so it stays cheap. Paged with `page` and `rows` (20, 50 or 100) and returns the total, because the screen shows "1 to 20 of 75" and page numbers. A partner list is small, so this is the one list that does not use keyset paging. |
| `GET /partners/facets` | `partners.view` | The values for the label, source manager, locality and pincode filters, in one query. |
| `GET /partners/export` | `partners.view` | **Download**: the same filters and the same columns, CSV or XLSX, streamed, at most 50,000 rows, formula injection guarded, audited with the row count. |
| `GET /partners/{id}` | `partners.view` | Profile with last four of PAN and account, empanelments, document list, and the summary: leads, bookings, agreement value, and commission accrued, approved and paid, from two grouped queries joined after grouping. |
| `GET /partners/report` | `partners.view` | **View reports**: the same summary for every partner over a date range (`from`, `to`), with the list filters, paged, and exportable. |
| `GET /projects/{pid}/leads?has_partner=true` | `sales.view` | The **Leads** page under Partners: the leads list from the leads feature, filtered to leads that came through a partner (`has_partner`, `partner_id`), with the partner shown on each row. It uses the leads filter object. |
| `GET /partners/{id}/statement` | `partners.view` | Bookings and commission for a date range, as JSON or CSV, for settling with the partner. Formula-injection guarded. |
| `GET /projects/{pid}/commission-rules` | `partners.view` | Rules with their tranches. |
| `GET /commissions` | `partners.view` | Filters: `partner_id`, `project_id`, `booking_id`, `status`. |
| `GET /commissions/{id}` | `partners.view` | Detail with installments and the event log. |
| `GET /commission-installments` | `partners.view` | The payout queue. Filters: `status`, `partner_id`, `project_id`, `recovery_status`. |
| `GET /commissions/stats` | `partners.view` | Totals by status, partner or project. One grouped query, same filters. |

### Writes

| Endpoint | Permission | Purpose |
|---|---|---|
| `POST /partners`, `PATCH /partners/{id}` | `partners.manage` | Create and edit. `PATCH` needs `version` and never changes status. |
| `POST /partners/{id}/actions` | per action | `approve`, `suspend`, `reactivate`, `terminate`, `reveal_pan`, `reveal_bank`. |
| `POST /partners/actions` | per action | **Bulk actions** from the list: `add_label`, `remove_label`, `assign_source_manager`, `suspend`, `reactivate`. Either `partner_ids` or the same filters as the list. It is the same code as the single action, and returns changed and skipped counts with the reason for each skip. One audit entry per call. |
| `PUT /partners/{id}/projects` | `partners.manage` | Replace the set of empanelments and each rule. |
| `POST /projects/{pid}/commission-rules`, `PATCH .../{id}` | `partners.manage` | A rule with its tranches in one body, checked together. |
| `POST /commissions/actions` | `partners.approve` | `recalculate`, `reattribute`, `create_missing`. |
| `POST /commission-installments/actions` | per action | `approve` (`partners.commission_approve`), `pay` (`partners.commission_pay`), `void` and `set_recovery` (`partners.approve`). |

One action is added to the leads action endpoint: `set_partner`, which applies the protection rule above.

Permission keys (`module.action`): `partners.view`, `partners.manage`, `partners.approve`,
`partners.commission_approve`, `partners.commission_pay`, `partners.reveal_bank`. The frontend currently has no
Partners screens or keys, so these are new. The Administrator role gets all of them.

## 8. Code structure: reuse without slowing it down

Module `app/modules/partners/`, same layout as the others.

- **`resolve_rule(partner, project, date)`**: the only place that picks a rule.
- **`build_installments(base, rule, tax rates)`**: a pure function that returns the amounts with the remainder
  handled. It has no database access, so it is easy to test on its own.
- **`evaluate_installments(booking_id)`**: the only place that decides eligibility, called from every event.
- **One transition function for installments.** Single and bulk are the same call, each a conditional update.
- **One filter object per list**, used by the list, stats and statement.
- **Aggregates joined after grouping**, never joined first, so a partner with many bookings and many installments
  does not multiply totals (the same trap as the marketing numbers).

## 9. Integrity and security rules

- Tenant isolation through the repository, composite foreign keys, and row level security, as in the auth document.
- Encrypted personal and bank data, never in responses beyond the last four characters, never in logs.
- Maker and checker: approval and payment by different people (database check), and the person who changed a
  partner's bank details cannot approve their payout.
- `commission_events` is append-only (database trigger). Commissions, installments and rules in use cannot be deleted
  (restrictive foreign keys).
- Audit entries (category `Partners`) for every action in section 7, every reveal of a PAN or bank number, and every
  change of bank details. The auth `audit_log` category list needs `Partners` added in a migration.
- A partner cannot be attributed to a lead or booking in a project they are not empanelled for, and cannot be
  made active without the required details, both enforced by the database.

## 10. Performance and resources

- Indexes: the unique partner code (the list order), `(organization_id, status)`, trigram on name, company and code, a
  GIN index on labels, source manager, locality and pincode,
  the payout queue `(status, eligible_at)` for eligible and approved only, and pending installments by trigger.
- Eligibility looks only at the installments of one booking, so an event never scans the table.
- Every list is bounded. Statements stream in batches. No in-process cache and no new timer. The leak probe gets a
  run of the list and statement endpoints.

## 11. Tests required

- Amounts: for several bases and rates the installments add up exactly to the commission (including awkward
  rounding), and a deliberate mismatch is rejected at commit.
- Rule resolution: partner rule over default, effective dates, overlapping defaults rejected, a rule with tranches
  not totalling 100 rejected.
- Eligibility for each trigger, calling the function twice changes nothing, and a bounced payment stops an approval.
- Maker and checker: the approver cannot pay, and a user who changed bank details cannot approve.
- Double payment: two simultaneous `pay` calls and a retry with the same key produce one payment.
- Cancellation: unpaid installments become void, paid ones are marked for recovery, and recovery can be recovered or
  waived.
- Attribution: a partner not empanelled is rejected at the database, the protection period blocks a second claim, and
  attribution is locked after an approval.
- Encryption: PAN and account numbers are not in any response, log or audit entry, and reveal is audited.
- Totals: partner summary totals are correct for a partner with many bookings and many installments.
- Partner List: each filter alone and combined, the search box, paging with the total, the partner code is unique and
  never reused (two partners created at once get different codes), and download returns the same rows as the list.
- Bulk actions: add and remove a label, assign a source manager, with ids and with filters, and skipped rows are
  reported with a reason.
- Tenancy and permissions on every endpoint. `alembic check` and the migration round trip pass.

## 12. Defaults chosen (change here if wrong)

- Commission is calculated on the agreement value, unless the rule says base price.
- A rule has at most one default per project at a time, and the commission is created at booking.
- Partner codes use the organization's prefix and three digits (`BON076`). Protection period 90 days. RERA number required to activate a partner.
- Approval and payment are two different people.
- A paid commission on a cancelled booking is recorded as recoverable, not taken back automatically.
