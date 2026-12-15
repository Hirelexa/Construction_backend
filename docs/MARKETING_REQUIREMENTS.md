# Marketing (manual version): requirements

Status: backend built (build order steps 1 to 5, section 12). The frontend Marketing page is connected in
`Construction_frontend` (step 6). Schema: `schema/marketing.sql`. Where the build differs from this text:

- The leads tables did not exist, so migration 0009 creates the foundation marketing reads
  (`lead_sources`, `intake_keys`, a subset of `leads`: see `schema/leads.sql`). The leads feature adds to them.
- Idempotency is stored on `spend_entries` (`idempotency_key`, `request_hash`, one key per organization)
  and not in the shared `idempotency_keys` table, which is not tenant scoped.
- An entry is created as `manual` and becomes `invoice` when its first file is attached, so the rule "an
  invoice entry has a file" cannot be broken by creating one without a file first.
- Files are sent as the raw request body (`Content-Type` and `X-File-Name` headers), not multipart, which
  avoids a new dependency. The purge of removed files is the `purge-attachments` command (no job runner exists).
- Dates are checked and grouped in Postgres, which has the timezone database.

## 1. Purpose and dependencies

Marketing answers one question for each project: **which channels are worth paying for?** It records what was
spent on each channel and compares it with the leads that channel produced, to give cost per lead, cost per
site visit and cost per booking.

People enter spend by hand and attach the invoice. The project also has a library for brochures and
images. Nothing is pulled from ad platforms or sent as a campaign; a connector can add spend later
through the same code, without changing marketing.

It needs from auth: `organizations`, `users`, the permission check and the audit log. It reads leads and lead
sources (`schema/leads.sql`) and needs `projects.organization_id` (see `schema/inventory.sql`). Leads, sources
and intake keys stay in the leads feature.

## 2. Concepts

- **Channel**: a lead source (Google Ads, Instagram, Hoarding, Walk-in, Broker, ...). There is no separate
  channel table. Marketing uses the organization's lead sources, so a channel added once is available to leads
  and to spend. Sources are organization-wide and spend is per project.
- **Spend entry**: money spent on one channel, in one project, on one date, optionally for one campaign.
- **Campaign**: free text, the same text that appears on leads. Spend and leads are matched by campaign through
  a normalised key (trimmed, spaces collapsed, case ignored).
- **Origin**: how a spend entry got here: `manual` (typed), `invoice` (typed with an invoice or receipt
  attached) or `synced` (written by a future connector).
- **Channel state** (what the UI badge shows), computed and never stored:
  - `Built in` for a source of kind `built_in`.
  - `Connected` for a digital source that has an active intake key in this project, so leads arrive
    automatically.
  - `Not connected` for a digital source with no active intake key in this project.
  - `Manual` for an offline source.

## 3. Spend entries

- Fields: project, channel, date, campaign (optional), amount, note, origin, who entered it.
- Rules, all also enforced by database constraints where possible:
  - Amount is greater than 0 and at most 1,000,000,000. Money is `numeric(14,2)`, never float. JSON returns
    amounts as strings.
  - Date is a calendar date in the project's timezone. It cannot be in the future and cannot be more than two
    years in the past. Both limits are settings. This catches typing mistakes such as 2062.
  - The channel must exist in the organization and be active.
  - One currency per project (INR). There is no currency conversion.
- **Spend is a record, so it is corrected by voiding, not by editing.** After creation, channel, date and amount
  cannot be changed. Note and campaign can be edited. To fix a wrong amount, void the entry (a reason is
  required) and add a new one. Voided entries stay in the table and the spend log, marked as voided, and are
  excluded from every total. Nothing is hard deleted, so totals can always be explained.
- `synced` entries are written only by a connector, carry an `external_ref`, and a repeated sync of the same
  `external_ref` changes nothing (a unique index). A person can void a synced entry but not edit it.
- **Double submit protection:** creating spend takes an `Idempotency-Key` header. A repeated request with the
  same key returns the first result and creates nothing, so a double click or a retry does not double the spend.
- Every create, edit and void is audited (category `Marketing`) with the amounts, never free text from a file.

## 4. Invoice and receipt attachments

- An entry can have up to 5 attachments. An entry with origin `invoice` must have at least one.
- Allowed: PDF, PNG, JPEG. At most 5 MB each. The type is checked by content, not only by file name or the
  declared content type.
- Files go to object storage through a small `FileStorage` interface (local disk in development, a bucket in
  production). The database keeps only metadata: name, type, size, a SHA-256 and the storage key. Files are
  never stored in Postgres and never served from the API's own origin as inline content.
- Downloads are streamed or use a short-lived signed link, with `Content-Disposition: attachment` and
  `X-Content-Type-Options: nosniff`. A download checks the caller's permission and organization first.
- Original file names are kept for display only. The storage key is generated, never taken from the upload, so a
  name cannot cause path tricks.
- A removed attachment is marked deleted and the file is purged later by a bounded job.

## 4.1 Marketing assets

- Assets belong to one project and are shared with people who can view its Marketing page.
- PDF, PNG and JPEG files are accepted, up to 5 MB each. The server verifies the content signature,
  streams bytes to configured file storage, and stores only metadata in Postgres.
- Assets can be listed, downloaded as attachments, or removed. Removed files are marked and deleted by
  the daily `purge-attachments` command, which handles spend receipts as well.
- Uploading and removing assets needs `marketing.campaign`; viewing and downloading needs
  `marketing.view`.

## 5. How the numbers are calculated

Every number comes from leads and spend. Nothing is typed in or stored as a total.

For a project and a date range, per channel:

| Number | Definition |
|---|---|
| `spend` | Sum of non-voided spend entries dated in the range. |
| `leads` | Leads created in the range, not merged into another lead. Archived and anonymised leads still count, because archiving does not un-ring a lead. |
| `junk_leads` | Of those, status `Junk/Invalid`. |
| `qualified_leads` | Qualification status `Qualified`. |
| `site_visit_leads` | `site_visit_count > 0`. |
| `converted_leads` | Status `Converted to Opportunity`. |
| `booked_leads` | The live (not cancelled) bookings of those leads, so a lead that bought two flats counts as 2, as on the Bookings page. The `Booked` rating is not used: it can be edited after the booking. |
| `cost_per_lead` | `spend / leads`. |
| `cost_per_qualified_lead`, `cost_per_site_visit`, `cost_per_booking` | `spend` divided by the matching count. |
| `visit_rate` | `site_visit_leads / leads`. |

Rules that prevent wrong answers:
- **A ratio with a zero denominator is `null`, not 0 and not infinity.** A channel with spend and no leads shows
  "no leads yet", which is the most important finding on the page, and is never hidden or shown as free.
- **Spend and leads are added up separately and joined afterwards.** Joining the two tables first multiplies
  rows (3 spend entries and 10 leads become 30 rows), which silently inflates both. The canonical query shape is
  in section 9 and is tested for this.
- Spend is attributed to the range by its date, and leads by their created time converted to the project's
  timezone, so both use the same calendar days.
- **Unattributed leads** (no source) appear as an "Unattributed" row, so the totals still equal the lead count.
- Rounding happens once, at the edge: amounts to 2 decimals, half up. Percentages are returned as ratios.
- **Small samples:** a channel with fewer than 5 leads in the range is flagged `low_volume` so the ranking and
  the "worth paying for" list do not push a conclusion from 2 leads. The threshold is a setting.
- A channel appears when it is active, or when it has leads or spend in the range, so history is not lost for a
  channel that was turned off.
- The server returns data (best and worst channel, the comparison), not sentences. The insight banner text is
  written by the frontend from the numbers.

## 6. Who sees what

- Totals and per-channel numbers are aggregates across **all** leads of the project, whoever owns them. A
  person with `marketing.view` sees counts and spend, not people.
- The "Newest leads" table is not marketing data. It is the leads list, so it follows the leads visibility
  rules (own leads, or all with `sales.view_all`). Marketing never reads lead rows around those rules.
- Spend amounts need `marketing.view`. Adding spend needs `marketing.spend`, voiding needs `marketing.spend`
  with a reason.
- Viewing and downloading assets needs `marketing.view`; uploading and removing them needs
  `marketing.campaign`.

## 7. API

Under `/api/v1/projects/{project_id}/marketing/...`. Every call is scoped to the caller's organization, and
another organization's ids return 404.

### Reads (`marketing.view`)

| Endpoint | Serves |
|---|---|
| `GET /summary` | The channel cards, the All channels total, the value map, the ranked "worth paying for" list, the lead funnel (leads, site visits, bookings) and the comparison with the previous period, all from one response. Parameters: `from`, `to` (a range of at most 366 days), `compare=previous` (optional), `group_by=source` (default), `campaign`, `month` or `week`. |
| `GET /spend` | The spend log. Filters: `source_id`, `from`, `to`, `campaign`, `origin`, `voided`. Keyset pagination, limit capped at 100, and the total of the filtered, non-voided entries in the same response. |
| `GET /spend/{id}` | One entry with its attachments and void details. |
| `GET /spend/{id}/attachments/{attachment_id}` | Download (section 4). |
| `GET /spend/export` | CSV of the filtered log, capped at 50,000 rows, streamed, audited. Cells that start with `=`, `+`, `-` or `@` are written as text. |
| `GET /assets` | Bounded, project-scoped asset list. Accepts `offset` and `limit`. |
| `GET /assets/{id}/file` | Download a project asset as an attachment. |

The channel dropdown for "Add spend" uses the organization's lead sources, and "Newest leads" uses the leads
list. Marketing adds no separate endpoints for them.

### Writes (`marketing.spend`)

| Endpoint | Purpose |
|---|---|
| `POST /spend` | Create an entry. Requires `Idempotency-Key`. |
| `PATCH /spend/{id}` | Edit note or campaign only. Needs the `version` it was based on. |
| `POST /spend/{id}/void` | Void with a reason. |
| `POST /spend/{id}/attachments` | Upload one file (multipart, limits in section 4). |
| `DELETE /spend/{id}/attachments/{attachment_id}` | Remove an attachment. Refused if it is the last one on an `invoice` entry. |
| `POST /assets` | Upload a project asset (raw PDF/PNG/JPEG body, max 5 MB). Needs `marketing.campaign`. |
| `DELETE /assets/{id}` | Remove a project asset. Needs `marketing.campaign`. |

Permission keys follow the frontend catalogue: `marketing.view` and `marketing.spend`. The frontend also lists
`marketing.campaign` and `marketing.connect`. `marketing:campaign` is now the permission for the Campaign
page (lists, segments, campaigns, templates, content, automations; docs/CAMPAIGNS.md). `marketing.connect` is
not used (connecting a channel is managing its intake key in the leads feature).
Permission keys follow the frontend catalogue: `marketing.view`, `marketing.spend`,
`marketing.campaign` (asset management), and `marketing.connect` (intake-key management). Existing
`sales.sources` permission also continues to allow intake-key management.

## 8. Connectors later (what must not change)

A connector for an ad platform will:
- call the same `record_spend` service function this feature uses, with origin `synced` and an `external_ref`;
- never write to the spend tables directly;
- rely on the unique `external_ref` index to be safe to re-run.

No marketing calculation changes when a spend connector is added. Connecting a platform's lead forms
uses the project-scoped intake keys in the leads feature:

- Create or revoke an individual channel key with
  `/api/v1/projects/{project_id}/lead-sources/{source_id}/intake-keys` (`marketing.connect` or
  `sales.sources`). The create response includes the secret once; the UI does not store or show it again.
- Configure the external form or integration to `POST /api/v1/intake/leads` with its lead JSON and
  the key in `X-Intake-Key`. Creating a key only enables lead intake for that source; it does not
  configure or enable a third-party provider.

## 9. Code structure: reuse without slowing it down

Module `app/modules/marketing/`, same layout as the other modules, with:

- **One summary function** in the repository that builds the per-channel numbers. The cards, the total, the
  value map, the ranking, the funnel and the by-campaign or by-month views are all the same query with a
  different `group_by`, so every screen shows numbers that agree with each other.
- **Two aggregates, joined after grouping.** The canonical shape:

  ```sql
  WITH lead_agg AS (
    SELECT source_id, count(*) AS leads, ...
    FROM leads
    WHERE project_id = :project AND merged_into_id IS NULL
      AND created_at >= :from_ts AND created_at < :to_ts
    GROUP BY source_id
  ), spend_agg AS (
    SELECT source_id, sum(amount) AS spend
    FROM spend_entries
    WHERE project_id = :project AND voided_at IS NULL
      AND spend_date >= :from_date AND spend_date < :to_date
    GROUP BY source_id
  )
  SELECT s.id, s.name, coalesce(l.leads, 0) AS leads, coalesce(p.spend, 0) AS spend,
         round(p.spend / nullif(l.leads, 0), 2) AS cost_per_lead
  FROM lead_sources s
  LEFT JOIN lead_agg l ON l.source_id = s.id
  LEFT JOIN spend_agg p ON p.source_id = s.id
  WHERE s.organization_id = :org AND (s.is_active OR l.source_id IS NOT NULL OR p.source_id IS NOT NULL);
  ```

- **One recorder** (`record_spend`) in the service for manual entries and, later, connectors. It owns the
  validation, the idempotency, the audit and the attachment rule.
- **One filter object** for the spend log, the export and the total, so the export is exactly what the screen
  showed.
- Projections, not entities, on read paths. One response mapper per shape.
- No generic "report" endpoint. Each endpoint keeps its own schema, permission and limit.

## 10. Performance and resources

- Indexes: spend `(project_id, source_id, spend_date)` for non-voided entries, a keyset index for the log, and
  the lead indexes that already exist `(project_id, source_id, created_at)`.
- The summary reads two grouped aggregates, each bounded by a date range of at most 366 days and by the number of
  channels. It does not load lead rows into the application.
- Every list is bounded. Export streams in batches. Uploads are size limited and streamed to storage, never
  held whole in memory.
- No rollup table now. If the summary becomes slow on very large lead tables, a daily rollup per project and
  channel can be added behind the same function without changing any endpoint.
- No module-level caches, dictionaries or lists that grow, and no in-process result cache. Sessions are per
  request. The attachment purge job runs in bounded batches and reuses the existing job runner, with no new
  timer.
- The leak probe (`tests/leak_probe.py`) gets a run of `GET /summary`, `GET /spend` and an upload, and its
  zero-growth assertions must still pass.

## 11. Tests required

- Numbers: a channel with 3 spend entries and 10 leads gives the right cost per lead (no row multiplication), a
  channel with spend and no leads gives `null` and not 0, voided spend is excluded, unattributed leads appear and
  the totals equal the lead count, merged leads are not counted.
- Dates and timezones: a lead created just before and just after midnight in the project's timezone lands on
  the right day, range boundaries are inclusive of the start and exclusive of the end, and the previous-period
  comparison covers an equal-length range.
- Money: amounts are exact (`0.1 + 0.2` cases), serialised as strings, and rounded half up once at the edge.
- Spend rules: zero, negative, future, far-past and too-large values are rejected, an inactive or foreign
  channel is rejected, amount, date and channel cannot be edited, a void needs a reason and cannot be undone.
- Idempotency: a repeated `Idempotency-Key` creates one entry. A repeated `external_ref` creates one entry.
- Attachments: type checked by content (a renamed `.exe` is rejected), size limit, count limit, an `invoice`
  entry cannot lose its last attachment, downloads are checked against the organization, a hostile file name
  cannot escape the storage key.
- Visibility: marketing aggregates include all leads of the project while "Newest leads" follows lead
  visibility.
- Tenancy: another organization's entry, attachment and channel return 404, and the composite foreign keys
  reject a cross-organization link at the database level.
- Query count: the summary runs a fixed number of queries whatever the number of channels or leads.
- `alembic check` and the migration round trip pass for the new migrations.

## 12. Build order

1. Migration and models: spend entries and attachments, the two small changes to existing tables.
2. `record_spend`, the spend log and the spend writes with audit and idempotency.
3. The summary function and `GET /summary`, with the numbers tests above.
4. Attachments and the `FileStorage` interface.
5. Export.
6. Connect the frontend Marketing page.

## 13. Defaults chosen (change here if wrong)

- Channels are the organization's lead sources. Spend is per project.
- Spend is corrected by voiding and re-entering, not by editing amounts.
- Cost per lead counts every non-merged lead, including junk, and shows junk separately.
- A channel with fewer than 5 leads in the range is flagged `low_volume`.
- Date limits: not in the future, at most two years back. Amount limit 1,000,000,000.
- Attachments: PDF, PNG, JPEG, 5 MB, at most 5 per entry.
- Reporting uses the project's timezone (default `Asia/Kolkata`).
- Booked leads come from the booking records, never from the lead's `Booked` rating.
