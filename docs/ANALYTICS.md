# Analytics

Status: implemented in `app/modules/analytics/` (`schemas`, `repository`, `service`, `router`). No tables and no
migration: everything is worked out when read, from the leads, sales, marketing and campaign tables. The frontend
shows it on the Campaign page, tab **Analytics** (`/campaign/analytics`).

## 1. What it adds

The Marketing page already answers "which channel is worth paying for" (spend, cost per lead, leads → site
visits → bookings per channel, `docs/MARKETING_REQUIREMENTS.md`). Analytics adds what Marketing does not show:

- the **whole funnel**: leads → contacted → qualified → site visits → opportunities → bookings;
- **first response time**: how fast someone answered the leads;
- **cost per qualified lead** and the **lead → booking rate**, with the **previous period** for comparison;
- **first touch versus last touch** attribution, by source or by campaign name;
- a **trend** per week or month;
- **every campaign** side by side, with its cost per qualified lead and per booking.

## 2. Period

- `from` and `to` are calendar dates in the project's timezone (default `Asia/Kolkata`). `from` is included,
  `to` is **excluded** (the same rule as Marketing). At most 366 days. Default: the last 90 days, ending today
  (`to` = tomorrow).
- **Leads are counted by when they were created in the period**, and followed to where they stand **now**. A lead
  created in October and booked in December counts as an October lead with a booking. The numbers of a past period
  can therefore still grow as its leads move on.
- **Spend is counted by its date** (`spend_date`), not by the leads it bought.
- The **previous period** has the same length and ends where the current one starts.

## 3. Which leads count

- Leads of the project created in the period.
- **Archived leads count** (archiving does not undo an enquiry). Anonymised leads count (the row and its counts
  stay).
- **Merged-away leads never count** (`merged_into_id` is set). The lead they were merged into counts once.

## 4. The numbers (`GET /overview`)

Each funnel step counts the leads that **reached it or a later one**, so a step never holds more leads than
the one before it (a lead marked qualified but still "Not Contacted" counts as contacted).

| Number | Definition |
|---|---|
| `leads` | Leads counted as in section 3. |
| `contacted` | Of those, status is no longer `Not Contacted` (any other status, including Lost, Junk/Invalid and Converted), **or the lead reached a later step**. |
| `qualified` | Qualification status `Qualified`, **or the lead reached a later step** (a visit, an opportunity or a booking). |
| `site_visits` | Leads with at least one **completed** site visit (a lead with three visits counts once), or with an opportunity or booking. |
| `opportunities` | Leads converted to an opportunity (an opportunity row exists; a lead converts once), or with a booking. |
| `bookings` | Leads with a booking that is **not cancelled** (booked or registered). |
| `spend` | Sum of spend entries dated in the period that are not voided. |
| `cost_per_lead` | `spend / leads`. |
| `cost_per_qualified_lead` | `spend / qualified`. |
| `cost_per_booking` | `spend / bookings`. |
| `lead_to_booking_rate` | `bookings / leads`, a share from 0 to 1. |
| `first_response.responded` | Leads that have had an answer from a person (below). |
| `first_response.median_hours`, `average_hours` | Hours from a lead's creation to its first answer, over the leads that have one. |
| `first_response.within_hour` | Leads answered within 1 hour of creation. |
| `first_response.within_hour_rate` | `within_hour / leads`: of **all** the period's leads, so a lead nobody answered counts against it. |
| `previous` | The same numbers for the previous period (`previous_from`, `previous_to`). |

**First answer**: the earliest activity on the lead of type `call`, `note`, `email`, `follow_up` or `status_change`
that has a person as its actor (`actor_id` is set), dated at or after the lead's creation. Not an answer:

- activities without a person (intake, import, automated calls);
- other types (assignment, duplicate, merge, archive, source change, ...);
- the note the leads module writes when it creates a lead (`Created (manual)`, `Created (import)`,
  `Created (intake)`, matched as `Created (%`), which records the creation, not an answer. If `leads/capture.py`
  changes that text, this rule must change with it.

Notes written by sales actions (a site visit scheduled, a cost sheet, a booking) are by a person and count as
answers. Activities stay on the lead they were written on, so a survivor of a merge is judged by its own log.

Rules, as in Marketing:

- **A ratio or cost with a zero denominator is `null`**, never 0 and never infinity.
- Rounding happens once, at the end: money to 2 places, ratios to 4, hours to 2, half up. Money and ratios are
  JSON strings.
- Leads and spend are added up separately and joined after grouping, so neither multiplies the other.

## 5. Sources and attribution (`GET /sources`)

Parameters: `attribution=first|last` (default `first`), `group_by=source|campaign` (default `source`).

- **First touch**: the lead's own source and campaign: where the person first came from (`leads.source_id`,
  `leads.campaign`). The leads module never changes it when the person enquires again.
- **Last touch**: the source and campaign of the lead's **latest repeat arrival** in `lead_duplicates`
  (by `arrived_at`, of the rows that are not `possible`), or the lead's own when it has none. A `possible` row is
  an email-only match, a different person until someone merges them, so it is not a touch. The latest arrival is
  the latest known today, even if it came after the period. The arrival is taken as a whole: if it carried no
  campaign, the lead has no campaign at last touch.
- `group_by=campaign` groups by the campaign name normalised like `campaign_key` (trimmed, spaces collapsed,
  ignoring case). The row's `key` is that normalised name and its `label` one of the spellings used.
- **Each lead is credited to exactly one row**, with its contacted, qualified, visit, opportunity and booking
  status. So every column adds up to the overview's totals (tested).
- **Spend per row** is the spend of that source, or of that campaign key, in the period, whatever the
  attribution: spend stays where the money went. A row can have spend and no leads (its cost per lead is `null`).
- **"Other / not set"** (`key: null`): leads with no source (or no campaign), and spend with no campaign (by
  campaign; spend always has a source).
- Bounded: at most 100 rows. Past that, the smallest rows (fewest leads, then least spend) are added into
  "Other / not set" and `folded` says how many, so the totals still hold.
- Rows come biggest first (leads, then spend), "Other / not set" last.

## 6. Trend (`GET /trend`)

Parameter: `interval=week|month` (default `week`). One point per week (Monday to Sunday) or calendar month
touching the period, empty ones included, so at most 54 or 13. `start` and `end` (exclusive) are cut to the
period, so the first and last points can be partial. Per point: `leads` created in it and how many of **those**
are `qualified`, have a completed `site_visits` and have `bookings` now (as in section 4), and the `spend` dated in
it.

## 7. Campaigns (`GET /campaigns`)

One row per lead campaign of the project (`lead_campaigns`), newest first, paginated (`limit` ≤ 100, `offset`).
**Not limited by the period**: each campaign over its whole life, like its own page.

| Field | Definition |
|---|---|
| `people`, `people_basis` | Engagement, started: its fixed members (`members`). Engagement, not started: 0 (`not_started`): its people are fixed when it starts. Acquisition: leads carrying its tracking name, matched like `campaign_key` (`tracking_name`), or 0 when it has none (`no_tracking_name`). Merged-away leads never count; archived ones do. |
| `qualified`, `site_visits`, `converted`, `booked` | Of those people now, as in section 4 (`converted` = has an opportunity). |
| `spend`, `spend_basis` | The actual spend recorded on the campaign (`recorded`); otherwise, for an acquisition campaign, the non-voided spend entries with its campaign name, all dates (`tracked`); otherwise `null`. |
| `cost_per_qualified_lead`, `cost_per_booking` | `spend / qualified`, `spend / booked`; `null` without spend or without the count. |

Differences from the campaign's own page: there, an acquisition campaign leaves out archived leads and an engagement
campaign that has not started shows its live audience. Analytics counts archived leads everywhere, and counts only
people who are fixed members, so a draft cannot look like a result.

## 8. API, permissions and tenancy

Under `/api/v1/projects/{project_id}/analytics`, all `GET`, all needing `marketing:view` (the Sales executive role
gets 403, Viewer 200). The numbers are aggregates over every lead of the project, whoever owns them; no lead row
is returned. Another organization's project returns 404. Wrong parameters, `from` not before `to` or a period over
366 days return 422.

| Endpoint | Parameters |
|---|---|
| `GET /overview` | `from`, `to` |
| `GET /sources` | `from`, `to`, `attribution`, `group_by` |
| `GET /trend` | `from`, `to`, `interval` |
| `GET /campaigns` | `limit`, `offset` |

## 9. How it is built

- The module owns no tables. It reads `leads`, `lead_sources`, `lead_duplicates`, `lead_activities`,
  `lead_campaigns`, `lead_campaign_members`, `site_visits`, `opportunities`, `bookings`, `spend_entries` and
  `projects` through thin `table()`/`column()` views and imports no other module's internals.
- Every query filters on the organization and the project (row level security is a second wall) and is set
  based: counts are grouped in Postgres; the visit, opportunity and booking sets are uncorrelated subqueries
  (hashed once); the last arrival is a `LATERAL ... LIMIT 1` on the duplicates index; first response is a
  correlated `min()` on the activities index. No lead row is loaded into the application.
- A fixed number of queries per request: overview 5, sources 3 (2 by campaign), trend 3, campaigns 3.
- Reads only; nothing is cached or stored.

Tests: `tests/test_analytics_api.py` (funnel and costs, first response, previous period, trend, null ratios,
first versus last touch with every column adding up to the totals, folding past the row limit, campaign rows,
permissions, tenancy, period checks).

## Later additions

- `revenue`: the agreement value of the leads' live bookings (no GST or parking lines); `roas` = revenue ÷
  spend (null when no spend). On the funnel, every source row, the totals and every campaign row.
- `contact_rate` and `qualification_rate`: contacted ÷ leads and qualified ÷ leads.
- Overview `visits`: site visits of the period's leads that were not cancelled, the no-shows among them,
  and `no_show_rate`.
- `attribution=linear`: each real arrival of a person (the lead's own source plus each duplicate that is
  not just "possible") gets an equal share of the lead, so a lead's shares add up to 1 and the rows still
  add up to the totals. Counts are then decimals (2 places).
- Campaign rows: `sent` and `delivered` (from the app, or the hand-recorded numbers when larger),
  `responded` (recorded) and `response_rate` = responded ÷ delivered (or sent).
