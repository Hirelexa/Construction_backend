# Owners: requirements

Status: implemented in `app/modules/owners/` (migrations `0010` and `0011`). Schema: `schema/owners.sql`.

Implementation notes (decisions the text left open):
- Sales is not built yet, so the migrations also create the part of `bookings` that Owners reads, copied from
  `schema/sales.sql` (`app/modules/sales/models.py`), and add the `UNIQUE (id, project_id, organization_id)` key on
  `leads` that bookings link to. `leads` and `lead_sources` come from migration `0009`
  (`app/modules/leads/models.py`). The links to opportunities and cost sheets are left for Sales to add. Owners reads bookings, units and towers only in `app/modules/owners/repository.py`. The
  "sales booking filter object" does not exist yet, so the owner bookings list has its own `BookingFilters`; Sales
  should adopt it (or replace it and point Owners at the new one).
- "Manager" (changing the primary buyer after an agreement date, regenerating a signed contract, erasing a customer)
  is `owners.manage_templates`.
- Erasure: the `erase` customer action anonymises an archived customer once `OWNERS_ERASURE_RETENTION_DAYS` have
  passed since it was archived (default 2920, eight years; **the legal adviser must confirm the number**). The row
  stays for the cancelled bookings and the audit log; the personal fields are blanked and the documents deleted.
- Exports are CSV or XLSX (`?format=`). The XLSX writer is in `export.py`; it writes to a temporary file in batches,
  then streams it, so memory does not grow with the row count.
- Documents: the shared file service (storage, upload checks, ClamAV scanner) is `app/core/files.py`. Oversized
  uploads are refused by `UploadLimitMiddleware` before the body is read (413; 411 without a Content-Length).
  Signed links: `POST /documents/{id}/link` gives `/api/v1/document-links/{token}`, valid for
  `DOCUMENT_LINK_TTL_SECONDS` (default 300). The virus scan is ClamAV (`CLAMAV_HOST`), run by
  `python -m app.cli scan-documents`; deleted files are purged by `purge-documents`.
- Every list pages by keyset, including the owner bookings list under every sort (the cursor carries the sort).
- Audit entries name the actor and the target id, never a customer's name, PAN or contact details.

Owners is the record of who bought: the customer, their KYC, who is on each booking, the extended booking
details (agreement, registration, loan and so on), their documents, and the sale contract.

## 1. Purpose and dependencies

It needs from auth: `organizations`, `users`, the permission check, the audit log and `idempotency_keys`. It needs
`bookings` from the sales feature, and `leads` for the optional link from a customer to the lead they came from. It
shares the file storage interface that other features use for attachments.

Not in this feature: how the booking was priced or cancelled (sales), money paid and invoices (finance), broker
commission (partners), sending messages to owners, and digital signatures.

## 2. Concepts

- **Customer**: a person or company that buys. Belongs to the organization, not to one project, because the same
  person can own flats in several projects. Not the same as a lead: a lead is per project and about a sale that has
  not happened.
- **Booking party**: a customer on a booking, either the `primary` buyer or a `co_owner` (joint purchaser).
- **Booking details**: the extended facts about a booking. Access is permission controlled (section 5).
- **Document**: an uploaded file on a customer or a booking.
- **Contract**: a sale document generated for a booking from a template version.

## 3. Customers and personal data

- A customer has a name, contact, address, `is_nri`, KYC status and a link to the lead they came from.
- **PAN** is stored encrypted by the application (authenticated encryption, key id stored so keys can rotate). A
  separate keyed hash is stored for duplicate detection, and the last four characters for display. The full PAN is
  never returned by a normal read, never logged, and never in an audit entry. Revealing it is the `reveal_pan`
  action (`owners.reveal_pan`), rate limited, and audited each time with who and which customer.
- **Aadhaar** number is never stored. Only the last four digits and a masked copy of the document may be kept. Confirm
  the exact rules with the company's legal adviser before launch.
- Duplicate handling: the same PAN in one organization is one customer (unique index). Phone and email are soft
  matches, because families share them. Creating a customer with a matching phone or email returns the possible
  matches, and the user chooses to reuse one or create anyway. Two people saving the same PAN at once: one wins, the
  other gets 409 with the existing customer.
- Customers are archived, not deleted (`archived_at`). A customer on a booking that is not cancelled cannot be
  archived. Erasure requests are handled by anonymising a customer with no live bookings, after the retention period
  the company's legal adviser sets, and are audited.

## 4. KYC

Status: `pending`, `submitted`, `verified`, `rejected`.

| Action | From | To | Permission |
|---|---|---|---|
| `submit_kyc` | pending, rejected | submitted | `owners.edit` |
| `verify_kyc` | submitted | verified | `owners.verify_kyc` |
| `reject_kyc` | submitted | rejected (needs a note) | `owners.verify_kyc` |

- The verifier cannot be the person who uploaded the KYC documents (setting `owners.kyc_two_person`, on by default).
- Changing the name, PAN or date of birth of a verified customer sets the status back to `pending`.
- The reviewer, time and note are stored. Every change is audited.
- A booking's KYC status is **not stored**. It is the least complete status among its parties, worked out when read.

## 5. Booking buyers and extended details

### Buyers

- One primary buyer and any number of co-owners per booking. The database allows only one primary and no repeated
  customer on a booking, and shares add up to at most 100 (checked at commit).
- Buyers are replaced as a set with one call, so the rules are checked together. Changing the primary buyer after an
  agreement date is recorded needs the manager permission and is audited.
- A cancelled booking keeps its buyers as history. "Units owned" counts only bookings that are not cancelled.

### Extended details

One row per booking, created on first edit. Of the 16 extended columns the product lists, only the facts that are not
already stored elsewhere are stored here. The rest are read from where they live:

| Column | Where it comes from |
|---|---|
| Agreement no., agreement date, registration no., stamp duty | `booking_details` |
| Home loan bank, sanctioned amount, loan status | `booking_details` |
| Corpus fund, maintenance deposit, relationship manager, possession date (est.) | `booking_details` |
| Registration date | `bookings.registered_on` (sales) |
| Co-owner / joint purchaser | `booking_parties` |
| KYC status | derived from the buyers (section 4) |
| Parking slot(s) | inventory, by unit |
| Lead source | the booking's lead |

Rules: an agreement number needs a date, a registration number is accepted only on a `registered` booking, loan
fields agree with the loan status (a sanctioned or disbursed loan has an amount, any loan has a bank), and agreement
and registration numbers are unique within a project. All except the registered check are also database constraints.

### Access to the extended fields

Users with `owners.view_extended` see them, and others do not. This is decided by the server, not the screen:

- The API returns one of two response shapes. Without the permission, the extended fields are **absent**, not
  empty or masked.
- Filtering or sorting by an extended field without the permission returns 403. Otherwise the order or the result
  count would reveal the hidden values.
- Summary counts that depend on extended fields (for example, loans sanctioned) are left out the same way.
- Exports use the same projection as the list, so an export can never contain more than the screen.
- Editing extended details needs `owners.edit` and `owners.view_extended`.

## 6. Documents

- Types: KYC (PAN, masked Aadhaar, address proof, photo, passport, other), signed agreement, sale deed, payment
  proof, other. KYC types belong to a customer. Agreement and sale deed belong to a booking. The database checks
  this.
- Upload (`owners.edit`): one request, at most 10 MB, PDF, PNG or JPEG. The type is checked from the file's first
  bytes, not from the header or the file name. The file is stored under a key the server generates, with its SHA-256
  and size, and the original name is kept only for display. Nothing is kept in memory beyond a bounded buffer.
- A new file is `scan_status = pending` until the virus scan marks it `clean`. It cannot be downloaded before that.
  `infected` files are quarantined.
- Download goes through the API (permission checked, audited for KYC documents) or a short-lived signed link, with
  `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff`.
- Replacing a document adds a new row and marks the old one `replaced_by`. The old file stays until purged. Deleting
  sets `deleted_at`, and a bounded job removes the file later.
- A contract's signed scan is a document of type `agreement_signed` on the same booking.

## 7. Contracts

- **Template**: plain text with `{{placeholders}}` from a fixed list kept in code: unit number, floor, tower, project
  name, buyer name and phone, co-owner names, agreement value, booking date, agreement date, and so on.
- Saving a template with an unknown placeholder returns 422. The text is **never run as a template language**, only
  the known placeholders are replaced, so nobody can run code or read other data through a template.
- Editing a template creates a new version (database trigger blocks changing an existing version). One version per
  name is active. Old versions stay, because contracts point at them.
- **Generate** (`owners.contracts`) for a booking that is not cancelled and has a primary buyer: the values are filled
  in, and the result and the values are stored on the contract. It never changes afterwards, even if the booking or
  the template does. Generating again makes the next generation, and older ones stay as records.
- The printable document (PDF, with the number of copies asked for) is made from the stored text.
- **Signed copy**: the user uploads the scan, and it is attached to the latest generation. It is set once. A signed
  contract cannot be regenerated without a manager action.
- Digital signature is not part of this feature.

## 8. API

Customers belong to the organization: `/api/v1/customers/...`. Anything about a booking sits under
`/api/v1/projects/{project_id}/...`. Every call is scoped to the caller's organization, and another organization's
ids return 404. Lists use keyset pagination, limit capped at 100.

### Reads

| Endpoint | Permission | Serves |
|---|---|---|
| `GET /customers` | `owners.view` | The owner directory (cards and table). Filters: `project_id`, `tower_id`, `kyc_status`, `is_nri`, `min_units`, `q` (name, phone, email). Includes the unit count. |
| `GET /customers/stats` | `owners.view` | Counts: KYC pending, NRI, two or more units. One grouped query, same filters. |
| `GET /customers/{id}` | `owners.view` | Profile, units owned (bookings), document list. Payments come from finance, by booking. |
| `GET /projects/{pid}/owner-bookings` | `owners.view` | The Owners bookings list. Uses the sales booking filter object. Extended fields only with `owners.view_extended`. |
| `GET /projects/{pid}/owner-bookings/stats` | `owners.view` | Counts by status, tower, loan status (extended). |
| `GET /projects/{pid}/bookings/{id}/owner-details` | `owners.view` | Buyers, details, contracts, documents of one booking. |
| `GET /documents` | `owners.view` | Filter by `customer_id` or `booking_id`. Metadata only. |
| `GET /documents/{id}/download` | `owners.view` | The file. |
| `GET /contract-templates`, `GET /bookings/{id}/contracts`, `GET /contracts/{id}/document` | `owners.view` | Templates, a booking's contracts, the printable document. |
| `GET /customers/export`, `GET /projects/{pid}/owner-bookings/export` | `owners.view` | CSV or XLSX, streamed, at most 50,000 rows, same projection as the list, formula injection guarded (cells starting with `=`, `+`, `-`, `@` are prefixed). Audited with the row count. |

### Writes

| Endpoint | Permission | Purpose |
|---|---|---|
| `POST /customers`, `PATCH /customers/{id}` | `owners.edit` | Create (idempotent by key) and edit. `PATCH` needs `version` and never touches KYC status or the archive state. |
| `POST /customers/{id}/actions` | per action | `submit_kyc`, `verify_kyc`, `reject_kyc`, `archive`, `restore`, `reveal_pan`. |
| `PUT /projects/{pid}/bookings/{id}/parties` | `owners.edit` | Replace the set of buyers. |
| `PATCH /projects/{pid}/bookings/{id}/details` | `owners.edit` and `owners.view_extended` | Edit extended details. Needs `version`. |
| `POST /documents` | `owners.edit` | Upload. |
| `POST /documents/{id}/replace`, `DELETE /documents/{id}` | `owners.edit` | Replace and soft delete. |
| `POST /contract-templates`, `PATCH /contract-templates/{id}` | `owners.manage_templates` | New version, and switch a version off. |
| `POST /bookings/{id}/contracts`, `POST /contracts/{id}/signed-copy` | `owners.contracts` | Generate, and attach the signed scan. |

Permission keys (`module.action`, as in the frontend): `owners.view`, `owners.view_extended`, `owners.edit`,
`owners.verify_kyc`, `owners.reveal_pan`, `owners.contracts`, `owners.manage_templates`. The frontend does not have
these yet. The Administrator role gets all of them. Sales executives get `owners.view` and `owners.edit`, not
`owners.view_extended`.

## 9. Code structure: reuse without slowing it down

Module `app/modules/owners/`, same layout as the others.

- **One projection function per response shape** (basic and extended). The list, detail and export all choose the
  shape the same way, from the caller's permission, in one dependency. A new endpoint cannot forget the rule.
- **Reuse the sales booking filter object** for the owner bookings list and export, so "the same filter gives the same
  rows" holds across features, and join the buyers and details in the same query.
- **One transition function for KYC**, and one for the buyers set. The directory stats use one grouped query with
  `count(*) FILTER (WHERE ...)`.
- **One file service** (shared with other features) for upload, scan state, storage key and download. Controllers do
  not touch storage directly.
- **No lookups in a loop.** Unit counts, co-owner names and document counts come from one aggregate joined after
  grouping, not per row.

## 10. Integrity and security rules

- Tenant isolation: repository methods take the organization, links are composite foreign keys, and row level
  security is applied as in the auth document.
- Personal data is minimised in responses (last four of PAN and Aadhaar, nothing more) and excluded from logs and
  error messages.
- Append-style records: a generated contract and a template version cannot be edited (database triggers), and the
  signed copy is set once.
- Bookings that have buyers, details, contracts or documents cannot be deleted (restrictive foreign keys).
- Audit entries (category `Owners`) for: customer create, edit, KYC actions, PAN reveal, archive, buyers changed,
  details changed, document upload, replace, delete, KYC document download, contract generated, signed copy
  attached, and exports. The auth `audit_log` category list needs `Owners` added in a migration.
- Uploaded files are untrusted: size limit, magic byte check, generated key, scan before download, no execution, no
  inline display.

## 11. Performance and resources

- Indexes: keyset `(organization_id, created_at DESC, id DESC)`, trigram on the name, phone and email lookups,
  `(organization_id, kyc_status)`, `booking_parties (customer_id)`, and the document indexes by owner.
- Every list is bounded. Exports stream in batches, so memory does not grow with the row count. Upload reads in a
  bounded buffer and rejects early on size.
- No in-process cache and no new timer. The purge and scan jobs run on the existing job runner in bounded batches.
- The leak probe gets a run of the list and upload paths.

## 12. Tests required

- Permission projection: a user without `owners.view_extended` gets no extended field in the list, detail, stats and
  export, gets 403 when filtering or sorting by one, and a user with it gets all of them.
- PAN: stored encrypted, never returned or logged, duplicate returns 409, reveal is rate limited and audited.
- KYC: every allowed and disallowed transition, the verifier is not the uploader, and an edit resets a verified
  customer.
- Buyers: one primary, no repeated customer, shares at most 100, and replacing the set is all or nothing.
- Details: each constraint (loan fields, agreement date, unique numbers, registration only when registered).
- Documents: wrong magic bytes with a correct header, oversize file, unscanned file download refused, replace keeps
  history, a KYC file cannot be attached to a booking only.
- Contracts: unknown placeholder rejected, template text is not executed (a `{{ 7*7 }}` and a template-language
  payload stay as text), a contract does not change when its template or booking does, and the signed copy is set
  once.
- Export: formula injection cells are neutralised, and the row cap is enforced.
- Tenancy: another organization's customer, booking and document return 404, and the database rejects a cross
  organization link.
- Query count: listing 100 owners or bookings runs a fixed number of queries.
- `alembic check` and the migration round trip pass for the new migrations.

## 13. Defaults chosen (change here if wrong)

- Customers belong to the organization. A customer is not created from a lead automatically, only through the booking
  flow or by hand, and keeps a link to the lead.
- The verifier of KYC must be a different person from the uploader.
- Contract templates are plain text with fixed placeholders, not a document editor.
- A booking's KYC status is derived, not stored.
- Files are limited to 10 MB and to PDF, PNG and JPEG.
