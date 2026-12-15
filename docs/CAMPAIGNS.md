# Campaigns

Status: implemented in `app/modules/leads/` (`campaigns.py`, `campaigns_router.py`, migration `0026`).
Schema: `schema/leads.sql`. The frontend shows them on the Campaign page (`/campaign/campaigns`).

Campaigns are **planned and tracked** here. A running engagement campaign can also send WhatsApp, SMS, email
or AI calls to its members from the app, with consent checks: see `docs/OUTREACH.md`. Results the team
gets from tools outside the app are recorded by hand.

## 1. Two kinds

| Kind | Reaches | Followed through |
|---|---|---|
| `engagement` | Leads already in the project: one or more lists and segments, minus lists and segments to leave out | Its members, fixed when it starts |
| `acquisition` | New people (ads, portals, expos) | The campaign name its leads arrive with (`tracking_name`), the same text as a lead's `campaign` and Marketing's spend entries, matched trimmed, with spaces collapsed and ignoring case |

An engagement audience skips, by default, leads already converted to an opportunity and Lost or Junk/Invalid
leads (`skip_converted`, `skip_lost`).

## 2. Status

`draft` → `scheduled` → `running` → `completed`, and `cancelled` from any of the first three
(`POST .../actions`: `schedule` needs a start date; `start`; `complete`; `cancel`).

| Status | What can change |
|---|---|
| draft, scheduled | everything |
| running | everything except the kind and the audience |
| completed, cancelled | the message and the recorded numbers |

Only a draft or cancelled campaign can be deleted.

## 3. Starting fixes the audience

While a campaign is planned its audience is worked out live. When it starts, the matching leads are stored in
`lead_campaign_members`, each person once, with their status, qualification and site visits at that moment.
Leads that match later are not added, and the report stays true after the lists and segments change.

## 4. Duplicates

| Case | What happens |
|---|---|
| A person in several included lists or segments | Counted and stored once (`UNION`; primary key campaign + lead). The preview shows `picked`, `duplicates_removed`, `excluded` and `total`. |
| The same list or segment chosen twice, or both included and left out | Kept once; included and left out together is refused (422). |
| Two campaigns with the same name in a project | Refused (409), ignoring case. |
| Lead B merged into lead A | B's memberships move to A, once each. |
| A list or segment that a campaign which has not started still needs | Cannot be deleted (409 names the campaign). After the start it can: the members stay. |

## 5. Results

From the leads (worked out when read): `people`, `contacted` (status no longer Not Contacted), `qualified`,
`site_visits`, `converted` (to an opportunity), `booked` (a booking that is not cancelled). For a started
engagement campaign also `new_qualified`, `new_site_visits` and `new_converted`: the change since it started.
An acquisition campaign adds `tracked_spend`, the sum of Marketing's spend entries with its campaign name.

Recorded by hand (`recorded` on PATCH): sent, delivered, responded, actual spend. Delivered cannot exceed sent,
and responded cannot exceed delivered.

## 6. API

Under `/api/v1/projects/{project_id}`. Seeing needs `marketing:view`; changing needs `marketing:campaign`.

| Endpoint | Notes |
|---|---|
| `GET /lead-campaigns` | `q`, `status` (repeatable), `kind`, `limit` (≤100), `offset`. Newest first. |
| `GET /lead-campaigns/options` | The campaigns Add lead offers: acquisition ones with a tracking name that are scheduled, running or completed. Names and channels only, so `sales:view` is enough. |
| `POST /lead-campaigns`, `GET/PATCH/DELETE /lead-campaigns/{id}` | PATCH needs `version` (409 when stale or when a field is locked by the status). |
| `POST /lead-campaigns/{id}/actions` | `{action, version}` |
| `POST /lead-campaigns/audience-preview` | The audience now, each person once. Saves nothing. |
| `POST /lead-campaigns/tracking-preview` | Leads and spend already carrying a campaign name. |
| `GET /leads?campaign_id=` | The campaign's people through the normal leads list (permission `sales:view`, lead visibility applies): fixed members once started, the live audience before, or the tracked leads. |

## 7. Visibility and security

Audience counts include every lead in the project, whoever asks, because a campaign reaches its whole audience.
Lead rows (`GET /leads?campaign_id=`) follow the leads visibility rules. The three tables carry `organization_id`
with row level security; audience rows and members point at lists, segments, leads and the campaign through
composite keys that include the project. Spend and bookings are read through thin table views, never the
Marketing or Sales models. The audit log records campaign names, actions and counts, never lead details.

## 8. Later additions (migrations 0032, 0033)

**Audience.** `skip_booked` (default on) leaves out customers: a live booking or rated Booked, at the start
and again at every send (skip reason `customer`). `skip_contacted_within_days` (1–30) skips, at send time,
a lead another campaign or automation messaged within that many days (`recently_contacted`).
Leads picked one by one in the form are added to a list "‹campaign› – picked leads" that the audience
includes, so there is still one audience model and one duplicate rule.

**Calendar (`run-campaigns`, every minute).** Scheduled campaigns start on their start date in the project's
timezone (members fixed then, as a manual start); running campaigns complete the day after their end date;
a campaign with `repeat_every_days` (until `repeat_until`) gets its next occurrence: its own campaign,
`series_id` = the first one, same audience sources, settings and planned sends, dates moved by the interval.
Rows are taken with `FOR UPDATE SKIP LOCKED` in bounded batches.

**Planned sends.** `GET/POST /lead-campaigns/{id}/sends` `{channel, template_id, send_at}` and
`DELETE /lead-campaigns/{id}/sends/{send_id}`. A send waits while the campaign has not started; when due on
a running campaign it is queued exactly like "Send now" (same consent and skip rules, a member already
reached is left alone); on a campaign that ended first it is cancelled.

**Before launch.** `POST /lead-campaigns/{id}/reach-preview`: per sending channel, how many would be
reached now, already sent, skipped by reason, and the estimated cost from the project's sending settings
(`GET/PUT /outreach-settings`: cost per WhatsApp, SMS, email, call; template approval on or off).

**Results.** The messages page also counts AI call outcomes and dispositions per campaign and the people
who opened each content link. Analytics adds revenue (agreement value of live bookings), ROAS, sent,
delivered and response rate per campaign (docs/ANALYTICS.md).
