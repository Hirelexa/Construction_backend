# Leads and lead sources: requirements

Status: implemented in `app/modules/leads/` (migration `0009`). Schema: `schema/leads.sql`. Section 17 lists
what was built differently from this document and what is left.

## 1. Purpose and dependencies

A lead is a person who has shown interest in buying a flat in one project. This feature stores leads, records
where each one came from (source, sub-source, campaign), lets a team enter or import them, and gives outside
systems (Instagram, Google Ads, WhatsApp, the website chatbot, later others) one public way to send leads in.

An organization has several projects. Leads belong to a project, and so do the lead counts, imports, intake
keys and assignment pools. Sources and sub-sources belong to the organization, so "Instagram" means the same
thing in every project and can be compared across them.

It needs from auth: `organizations`, `users`, the permission check and the audit log. It needs
`projects.organization_id` (see `schema/inventory.sql`). Other records point at a
lead by id later (for example a unit hold, or an opportunity), through their own nullable links. Nothing in
this feature depends on them.

## 2. Concepts

- **Project**: an existing table. A lead, an import, an intake key and an assignment rule each belong to one.
- **Lead**: one person in one project, identified by phone (and email). Stored once per project, however many
  times they arrive. The same person enquiring about two projects is two leads, each with its own owner,
  status and follow-ups, because each project has its own sales pipeline and its own cost per lead.
- **Source**: where a lead came from (Google Ads, Instagram, Walk-in, Broker, ...). A managed list, so reports
  are not split across "Instagram", "instagram" and "IG". It has a kind: digital, offline or built-in.
- **Sub-source**: a managed list under a source (for example Instagram: Lead form, Story, Bio link).
- **Campaign**: the campaign name text from the ad platform or the team. Free text, trimmed.
- **Owner**: the sales executive responsible for the lead.
- **Intake key**: a secret that lets one outside system send leads for one source into one project.
- **Duplicate arrival**: the same person arriving again. Recorded against the existing lead, never stored as a
  second lead.

## 3. The lead record

- Fields (matching the frontend lead): name, email, country code, mobile, secondary numbers, source,
  sub-source, campaign, owner, status, lost reason, qualification status, rating, labels, description,
  referral name, channel-partner-accompanied customer, ad details, next follow-up, site visits count, profile
  details (age, income, company, designation, and the profile block), budget (rupees, see migration `0025`;
  an import reads "95 L", "1.4 Cr" or "1,40,00,000"), what the buyer is looking for (migration `0028`:
  property types, any of `1 BHK`, `2 BHK`, `3 BHK`, `4 BHK`, `5+ BHK`, `Villa`, `Plot`, `Commercial`; purchase
  timeline, one of `immediate`, `30_days`, `90_days`, `6_months`, `later`; the city they live in, free text up to
  80 characters; and whether they are a non-resident Indian, `nri`), and the counters the AI calling and email
  tools update (`re_engaged_count`, `ivr_missed`, `email_replied`).
- Import columns for those, after `budget`: `bhk` ("3BHK", "2/3 BHK", "2 & 3 BHK", "villa"), `timeline`
  ("immediately", "1 month", "3 months", "within 90 days", "6 months", "later"), `city` and `nri` (yes/no/y/n/
  true/false). A cell that cannot be read is an error on its row; files without these columns import as before.
  The export has `property_types`, `purchase_timeline`, `city` and `nri` (yes/no), which the import reads back.
- Anonymising erases the city with the other personal details; budget, property types, timeline and NRI stay
  (they describe demand, not the person).
- A lead needs at least a usable phone or email. A name is optional, because a WhatsApp message may arrive with
  only a number. A database check enforces the contact rule.
- Normalisation on every write path:
  - Phone is parsed with the `phonenumbers` library against a default country (a setting) and stored as E.164
    (`+919876543210`). That normalised value is what duplicate detection uses.
  - Email is trimmed and lower-cased (stored `citext`).
  - Names and campaign are trimmed and limited in length. Control characters are rejected.
- A lead's project is set when it is created and cannot be changed. Moving someone to another project is a new
  lead there (a copy with a note), so history and numbers stay truthful.
- `lead_number` is a readable per-organization number (`LD-000123`), allocated by a counter row, not by
  counting rows, and never reused.
- **Status**: `Not Contacted`, `Active`, `Interested`, `Requested Callback`, `Junk/Invalid`, `Lost`,
  `Converted to Opportunity`. Rules:
  - `Lost` needs a lost reason (database check as well).
  - `Converted to Opportunity` is set only by the conversion flow, never by a plain edit. Once converted, a
    lead cannot be set back by an edit.
  - Every status change is written to the lead's activity log.
- **Qualification** (`Qualification Pending`, `Qualified`, `Unqualified`) and **rating** (Cold, Warm, Hot, Hold,
  Booked) are independent of status.
- **Favourite** is per user (a lead can be a favourite of one person and not another), not a flag on the lead.
- **No hard delete.** Other records will point at a lead. "Delete" in the UI is archive (`archived_at`), and
  archived leads are hidden from lists by default and can be restored. A person's request to be forgotten is
  handled by **anonymise**: name, contact details and profile are blanked, `anonymized_at` is set, and the row
  and its counts stay so reports do not change. Both are audited.
- Optimistic concurrency: `version` is incremented on edit and `PATCH` needs the version it was based on, so two
  people editing the same lead do not overwrite each other silently.

## 4. Sources and attribution

- Sources, sub-sources and their order are data, shared by the whole organization. Adding a channel needs no
  deploy. Which campaign ran in which project is carried by the lead itself (its project and its campaign
  text), so no per-project copy of a source is needed.
- **First touch wins.** A lead's source is the one it first arrived from. Later arrivals are kept in the
  duplicates log with their own source and campaign, and never change the lead's source. This keeps cost per
  lead honest.
- Changing a lead's source by hand is allowed for `sales.edit`, updates `source_updated_at`, and writes an
  activity and audit entry with the old and new values.
- A source with leads cannot be deleted, only deactivated. A deactivated source stops accepting new leads
  (intake returns an error for its keys) and stays on old leads.

## 5. One capture path

Manual entry, file import and the public intake endpoint all call **one function**, `capture_lead(command)`.
The command carries the project, normalised contact details, source, sub-source, campaign, owner (optional), who or what
created it (`manual`, `import` or `intake`) and optional ad details. The function:

1. Normalises and validates the contact details.
2. Looks for an existing lead with the same phone in the same project.
3. If found: records a duplicate arrival, updates `activity_at`, and returns the existing lead with outcome
   `duplicate`. If that lead was archived it is restored and the activity says so.
4. If not found: allocates a lead number, creates the lead, applies assignment (section 7), writes the
   activity and audit rows, and returns outcome `created`.

Because every path goes through it, duplicate rules, assignment, attribution and audit are written and tested
once. A new channel is a thin adapter that builds the command. It never touches the leads tables.

Race safety: two arrivals of the same phone in the same project at the same moment must produce one lead. The
database enforces it (a partial unique index on project and phone). The insert is `INSERT ... ON CONFLICT DO NOTHING
RETURNING`, and on no row the function falls through to the duplicate path. There is no check-then-insert.

## 6. Duplicates

- **Same phone** (after normalisation) in the same project is a hard duplicate: stored once, as above.
- **Same phone in another project** of the organization is not a duplicate. It creates a lead in this
  project, and both leads show "also enquired about <project>" (looked up by phone, with an index, only when
  the detail is opened). This tells a salesperson that the buyer is shopping across projects.
- **Same email, different phone** in the same project is a possible duplicate, not a certain one (a family can share an email). It
  creates the lead and flags the pair for review, with a "possible duplicate" entry in the duplicates log. It
  never merges automatically.
- The lead shows a "merged duplicates" count and a small log: when each repeat arrived, from which source and
  campaign, and by which path.
- **Manual merge** (`sales.edit` plus `sales.assign`, because it can move ownership), only between leads of
  the same project: the chosen lead survives,
  the other is marked `merged_into_id` and is hidden from lists. Its activities, duplicates log and follow-ups
  move to the survivor. The merged row is kept so anything that points at it still resolves. Merge is audited
  and cannot be undone by a plain edit.

## 7. Assignment and visibility

- A new lead has an owner when one is given, otherwise it falls to the assignment rule for its project and
  source, otherwise it is **unassigned** and shows in that project's "Unassigned" queue.
- Optional per project and source: **round robin** across a chosen list of active sales executives, since
  different projects have different sales teams. The pointer is advanced
  with one atomic update, so two simultaneous leads do not go to the same person. Suspended users are skipped.
- Assigning or reassigning (single or bulk) needs `sales.assign` and is audited with the old and new owner. It
  records `assigned_at`.
- **Visibility:** a user with only `sales.view` sees the leads they own and the ones they created. A user with
  `sales.view_all` sees every lead of the project. Roles are organization-wide for now, so both rules apply
  to whichever project the user has selected. The scoping is applied in the one shared filter, so
  every list, count and export obeys it. An id outside a user's scope returns 404.

## 8. Public intake endpoint

`POST /api/v1/intake/leads`. This is the one door for outside systems.

- **Authentication:** `X-Intake-Key` header. The key is 32 random bytes, shown once when created, and stored
  only as a SHA-256 hash with a short visible prefix for identification. A key is bound to one source in one
  project, so the caller cannot choose the source, the project or the organization. Keys can be revoked and rotated. Last-used time is
  recorded. The comparison is constant time. Nothing else on the API accepts an intake key.
- **Payload** (strict schema, size limit 32 KB): `external_id` (the platform's own id for the lead, strongly
  recommended), `name` or `first_name` and `last_name`, `phone`, `email`, `sub_source` (a name, matched to the
  source's list, unknown values are ignored and noted), `campaign`, `message`, `ad` (the ad details block),
  `received_at` (optional, must not be in the future or older than a limit).
- **Idempotency:** the same `external_id` from the same source into the same project is accepted once. A retried webhook returns the
  same result and does nothing twice. This is a database unique index, not a lookup.
- **Responses:** `201` created, `200` duplicate. The body has an outcome and an opaque reference, never the
  lead's name, phone or email, so a leaked key cannot be used to read people. `401` for a bad or revoked key
  (one generic body), `422` for an invalid payload, `429` when rate limited.
- **Never lose a lead.** Reject only when there is no usable phone or email at all. A bad phone with a good
  email is accepted. Every call, including rejected ones, is written to `lead_intake_events` with the payload so
  an admin can see and recover failures. A rising rejection count for a key is visible on the sources page.
- **Retention:** intake payloads contain personal data. Payloads are removed after a retention period (default
  90 days) by a bounded purge job. The event row (outcome, time, lead reference) is kept.
- **Rate limit** per key (shared store, same mechanism as auth). A runaway integration cannot flood the table.
- **Adapters, later:** a platform that signs its own webhooks (for example Meta or WhatsApp) gets a small
  adapter in front that verifies the platform signature and calls `capture_lead`. The leads code does not change.
  The adapter's secret is separate from intake keys.

## 9. Import

`POST /api/v1/leads/import` accepts a CSV or XLSX.

- Limits: file size, 5,000 rows, content type and extension checked, parsed with a safe reader, never executed,
  not stored after parsing (the result is).
- Two phases: `dry_run=true` returns row counts and every error with its row number and field, and writes
  nothing. The real run is all or nothing in one transaction.
- An import loads into one project, chosen by the user. The user maps columns to fields. A default source
  applies to rows that do not name one. Unknown source or
  sub-source names are errors, not silently created.
- Duplicates inside the file and against existing leads follow the rules in section 6. They are counted and
  listed, not errors.
- The import record keeps counts (created, duplicate, error) and the lead rows keep `import_id`, so every lead
  can be traced to the file that brought it in.
- Cells starting with `=`, `+`, `-` or `@` are stored as text and never treated as formulas, here and in export.

## 10. API

Consolidated and built on shared code, the same approach as inventory. Lead endpoints are under
`/api/v1/projects/{project_id}/...`, and sources are organization-wide under `/api/v1/lead-sources`. Every
call is scoped to the caller's organization (another organization's ids return 404) and to the visibility
rules in section 7. Paths below are relative to the project unless stated.

### Reads (`sales.view` unless stated)

| Endpoint | Serves |
|---|---|
| `GET /leads` | The list, by-channel view, unassigned queue, follow-ups due, and "my leads". Filters: `source_id`, `sub_source_id`, `campaign`, `status`, `qualification`, `rating`, `owner_id` (or `unassigned`), `created_from`, `created_to`, `follow_up_due`, `archived`, `q` (name, phone or email), `budget_min`, `budget_max`, `property_type`, `purchase_timeline`, `city` (any of, ignoring case), `nri` (true/false), `list_id`, `segment_id`, `campaign_id`. Keyset pagination (`cursor`), limit capped at 100. |
| `GET /leads/stats` | Counts, grouped by `source`, `sub_source`, `campaign`, `status`, `owner` or `day`. Takes the same filters as the list. One grouped query. |
| `GET /leads/{id}` | Detail, with `include=activities,duplicates` (latest entries, bounded). |
| `GET /leads/stats` across projects: `GET /api/v1/leads/stats` | Counts for the whole organization, grouped by `project` as well, for the owner's multi-project view. Needs `sales.view_all`. |
| `GET /api/v1/lead-sources` | Sources and their sub-sources, organization-wide, with an `ETag`. |
| `GET /lead-sources/rules` | This project's round robin rules and members, and its intake-key status (never the key). |
| `GET /leads/export` (`sales.export`) | CSV of the same filtered set, capped (50,000 rows), streamed, audited. |

### Writes

| Endpoint | Permission | Purpose |
|---|---|---|
| `POST /leads` | `sales.edit` | Manual entry, through `capture_lead`. Returns `201` or `200` with the existing lead when it is a duplicate. |
| `PATCH /leads/{id}` | `sales.edit` | Edit fields. Rejects `status` changes that need a reason, `owner_id`, `archived_at` and `merged_into_id`. Needs `version`. |
| `POST /leads/actions` | per action | The only way to change status, owner, archive state or favourites. Body: `action` (`assign`, `set_status`, `archive`, `restore`, `anonymise`, `favourite`, `unfavourite`), and either `lead_ids` or the same filters as the list. One lead and a bulk action are the same call. Returns changed and skipped counts, with the reason for each skip. One audit entry per call. |
| `POST /leads/{id}/activities` | `sales.edit` | Add a note, call log or follow-up date. |
| `POST /leads/{id}/merge` | `sales.edit` and `sales.assign` | Section 6. |
| `POST /leads/import`, `GET /leads/imports/{id}` | `sales.import` | Section 9. |
| `POST`, `PATCH` on `/api/v1/lead-sources` and `/api/v1/lead-sources/{id}/sub-sources` | `sales.sources` | Manage the organization's sources and sub-sources. |
| `PUT /lead-sources/rules/{source_id}` | `sales.sources` | Set this project's round robin members for a source. |
| `POST /lead-sources/{id}/intake-keys`, `DELETE .../{key_id}` | `sales.sources` | Create (returns the key once, for this project) and revoke. |

Public: `POST /api/v1/intake/leads` (section 8). The project comes from the key, never from the request.

### Permission keys

The frontend already has `sales.view`, `sales.edit`, `sales.convert` and `sales.delete`. `sales.delete` means
archive. This feature adds `sales.view_all`, `sales.assign`, `sales.import`, `sales.export` and `sales.sources`.
Administrator holds all of them by default. The format (`module.action`) follows the frontend.

## 11. Code structure: reuse without slowing it down

Module `app/modules/leads/`, same layout as the other modules, with:

- **`capture_lead`** (section 5), the only place a lead is created.
- **One filter object** (`LeadFilters`) and **one function** (`apply_lead_filters(statement, filters,
  viewer)`) in the repository. It includes the visibility scoping. The list, stats, export and bulk actions all
  use it, so "assign everything I can see on this filter" selects exactly what the list showed.
- **One actions function** in the service for single and bulk changes (conditional updates, then the activity
  and audit rows in the same transaction).
- **Projections, not entities, on the read paths.** The list selects only the columns it returns. Full objects
  are loaded for writes and the detail call.
- **One response mapper per shape** (list row, detail), so masking and formatting live in one place.
- No generic "do everything" endpoint. Each endpoint keeps its own schema, permission and limit. Sharing happens
  inside the repository and service, never by widening an API.

## 12. Privacy and security rules

- Phone and email are personal data. They never appear in logs, error messages, audit `detail` text or intake
  responses. Logs and audit entries use the lead number and id.
- Tenant isolation: repository methods take the organization and the project, and every parent link in the
  schema is a composite foreign key `(id, organization_id)`, so a lead can never point at another
  organization's project, source or key. Row level security is applied as described in the auth document.
- Visibility scoping (section 7) is enforced in the repository, not in routers.
- Export is its own permission, capped, audited with the filter used, and sanitised against formula injection.
- Intake keys are hashed, shown once, revocable, bound to one source, and unusable anywhere else.
- Audit entries (category `Leads`) for: create, edit of source or owner, status change, assign, archive,
  restore, anonymise, merge, import, export, source and key changes. The auth `audit_log` category list needs
  `Leads` added in a migration.
- Responses use explicit schemas. `extra="forbid"` on every request body, except the intake `ad` block, which
  is a size-limited object stored as given.

## 13. Performance and resources

- Indexes: keyset order `(project_id, created_at DESC, id DESC)`, `(project_id, owner_id, status)`,
  `(project_id, source_id, created_at)`, follow-ups `(owner_id, next_follow_up_at)`, a unique index on
  `(project_id, phone_e164)`, an index on `(organization_id, phone_e164)` for the cross-project lookup, an
  email index, and a trigram index for name search.
- **Keyset pagination**, not offset: a list of 100,000 leads is as fast on page 1,000 as on page 1.
- Every list is bounded. Detail `include` lists are bounded. Export and import have hard row limits and process
  in batches, streaming the file.
- The intake endpoint does one insert and a counter update. It does no outbound call and no heavy work, so a
  burst from an ad platform does not tie up workers.
- The counter row serialises lead creation per organization. At the expected volume (tens per second at most)
  this is fine. If it ever is not, switch to a per-organization sequence without changing the API.
- No module-level caches, dictionaries or lists that grow, and no in-process result cache. The `ETag` on
  `GET /lead-sources` is computed from the data and holds nothing in memory.
- Sessions are per request. Nothing is held across requests. The intake purge job works in bounded batches and
  reuses the existing job runner. No new timer or polling loop is added.
- The leak probe (`tests/leak_probe.py`) gets a run of the read endpoints and the intake endpoint, and its
  zero-growth assertions must still pass.

## 14. Tests required

- Projects: the same phone in two projects gives two leads, in one project gives one. Lists, stats, export and
  actions never return another project's leads. An intake key cannot write to a different project. An import
  loads only into its project. Round robin pools are per project.
- Capture: the same phone through manual, import and intake gives one lead and the right outcomes. Two
  simultaneous intakes of one phone give one lead. A repeated `external_id` creates nothing.
- Duplicates: normalisation (`98765 43210`, `+91 98765 43210` and `09876543210` match), email-only matches are
  flagged and not merged, archived leads are restored on re-arrival, merge moves history and keeps the row.
- Attribution: first touch stays, a manual source change is audited.
- Intake: bad, revoked and wrong-source keys, oversized and invalid payloads, rate limit, no personal data in
  responses, rejected payloads kept, payloads purged after retention.
- Assignment: unassigned pool, round robin spreads evenly under concurrency and skips suspended users, bulk
  assign, visibility scoping (own vs all) on list, stats, export and detail.
- Status: `Lost` needs a reason, `Converted to Opportunity` cannot be set by an edit, every change is logged.
- Import: dry run writes nothing, all or nothing on error, row and size limits, formula-injection cells,
  duplicate counts, traceable by `import_id`.
- Reuse: the list, stats, export and bulk actions agree for the same filters.
- Query count: listing 100 leads runs a fixed number of queries, not one per lead.
- Privacy: anonymise blanks personal fields and keeps counts, and no log line or audit row contains a phone or
  email.
- Tenancy: another organization's lead, source and key return 404, and the composite foreign keys reject a
  cross-organization link at the database level.
- `alembic check` and the migration round trip pass for the new migrations.

## 15. Build order

1. Migration and models: sources, sub-sources, leads, duplicates, activities, counters.
2. `capture_lead`, the shared filter, and the read side: `GET /leads`, `/leads/stats`, `/leads/{id}`,
   `/lead-sources`.
3. Writes: manual create and edit, actions, activities, merge, sources and sub-sources.
4. Intake keys and the public intake endpoint, with the intake log and the purge job.
5. Import and export.
6. Round robin assignment.
7. Connect the frontend leads screens.

## 16. Defaults chosen (change here if wrong)

- A lead belongs to one project, fixed at creation. The same person in two projects is two leads.
- Duplicates are matched on normalised phone within a project. Email alone only flags a possible duplicate.
- First-touch attribution.
- Phone default country is a setting (default India, `IN`).
- Intake payload retention 90 days. Import limit 5,000 rows. Export limit 50,000 rows.
- A user with only `sales.view` sees only the leads they own or created, in the selected project.
- Sources and sub-sources are shared by the organization. Round robin and intake keys are per project.
- Archive replaces delete, and anonymise handles erasure requests.
- Round robin is optional per source and off by default.

## 17. As built: differences and what is left

- **Import is CSV only.** XLSX needs a spreadsheet reader (a new dependency) and was left out. Columns are matched by
  common header names (`name`, `mobile`, `email`, `source`, `campaign`, ...) instead of a user-drawn mapping.
  A row whose phone is present but invalid is an error, unlike intake, which keeps the lead if the email is good.
- **Intake does not write `audit_log` rows.** There is no signed-in user to attribute them to. The lead's
  activity log records `intake:<source>` and `lead_intake_events` records every call.
- **Merge leaves the merged lead's activities where they are.** `lead_activities` is append-only (a trigger), so
  they cannot be moved. The survivor's detail reads them through the merge link. Duplicates log rows are moved.
- **The trigram name index exists only in the migration.** Alembic cannot compare an operator-class expression
  index, so `migrations/env.py` skips `ix_leads_name_trgm` in `alembic check`.
- **Permissions.** `sales:view_all`, `sales:assign`, `sales:import`, `sales:export` and `sales:sources` are in the
  catalogue (keys use `:`). The Sales executive default role no longer holds every `sales:` key: it keeps view,
  edit, convert and book, so a sales executive sees only the leads they own or created. Migration `0009` adds the
  new keys to existing "Project manager" roles. The frontend's permission list must gain the same five keys.
- **Operations.** `python -m app.cli purge-expired` also clears intake payloads older than
  `INTAKE_PAYLOAD_RETENTION_DAYS` (90). Other settings: `DEFAULT_PHONE_REGION` (`IN`),
  `INTAKE_RATE_PER_MINUTE` (120 per key). A wrong key counts against the caller's address (20 per minute).
- **Not built:** the frontend screens (build order step 7), XLSX import, a platform-signature adapter.
