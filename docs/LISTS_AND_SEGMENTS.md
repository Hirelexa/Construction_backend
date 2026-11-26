# Lead lists and segments

Status: implemented in `app/modules/leads/` (`audiences.py`, `audiences_router.py`, migration `0024`).
Schema: `schema/leads.sql`. The frontend shows them on the Campaign page (`/campaign/lists`, `/campaign/segments`).
Campaigns use them as their audience: see `docs/CAMPAIGNS.md`.

## 1. Concepts

Lists and segments are two ways of grouping the same leads. Neither copies a lead: a person stays one lead in
the project and can belong to any number of lists and segments at once.

- **List**: a static audience. Leads join it when someone adds them (from the leads table or the list page) or
  imports a file into it, and leave when someone removes them. Example: "November Property Expo".
  Categories: event, database, project, partner, sales, VIP, import, referral, other.
- **Segment**: a dynamic audience. Saved rules ("rating is Hot and label is NRI"), evaluated every time the segment
  is read, so its members change as the leads change. Nothing about who matched is stored. Example: "Hot leads".

Both belong to one project, like everything else about a lead.

## 2. Duplicates

| Case | What happens |
|---|---|
| A lead added to a list it is already in | Not added again (primary key `list_id, lead_id`). Reported as `already_in_list`. |
| The same lead id twice in one request | Counted once. |
| Two lists or two segments with the same name in a project | Refused with 409, ignoring case and surrounding spaces. |
| A file imported into a list holds people who are already leads | They are matched to their lead (the normal import duplicate rule), never created again, and join the list once. A person twice in the file joins once. |
| Lead B is merged into lead A | B's memberships move to A. Where both were in the same list, A stays in it once. |
| Counts | Each lead counts once. Archived and merged leads never count. |

## 3. Segment rules

A segment is a set of conditions. A list of values matches any of them (OR). Empty values and `false` mean "no
condition" and are not stored.

| Rule | Matches leads |
|---|---|
| `source_id` | from any of these sources |
| `status`, `qualification`, `rating` | with any of these values |
| `owner_id` / `unassigned` | owned by any of these people / with no owner (not both) |
| `labels` | with any of these labels |
| `campaign` | whose campaign text contains this |
| `created_within_days` | created in the last N days |
| `inactive_for_days` | with no activity for N days |
| `site_visit` | `done`: at least one completed visit; `none`: no visit yet |
| `follow_up_due` | with a follow-up that is due |
| `budget_min` / `budget_max` | with a budget of at least / at most this many rupees. Leads without a budget never match. Together they are one condition (a range). |
| `property_types` | looking for any of these (`1 BHK` … `5+ BHK`, `Villa`, `Plot`, `Commercial`) |
| `purchase_timeline` | buying within any of these (`immediate`, `30_days`, `90_days`, `6_months`, `later`) |
| `cities` | living in any of these cities, ignoring case and surrounding spaces |
| `nri` | `yes`: non-resident Indians only; `no`: residents only. Absent: either. |
| `score_min` / `score_max` | with a lead score (0 to 100, `docs/LEAD_SCORING.md`) of at least / at most this. The score is worked out with the project's scoring model when the segment is read, so a changed model moves the members at once. Like a budget, the two together are one condition (a range), and a lowest score above the highest is refused. |
| `list_id` | in this list (of the same project). A list used by a segment, at any level, cannot be deleted. |

How the conditions combine (the rules are JSON in `lead_segments.rules`, so no migration was needed):

- `match`: `all` (the default) means every top-level condition must hold; `any` means one is enough.
- `groups`: up to 5, one level only. Each is `{"match": "all" | "any", ...conditions}` and needs at least one
  condition. A group is one more term next to the top-level conditions, combined with them by the top-level
  `match`. So "Hot, and NRI or 3 BHK" is `{"rating": ["Hot"], "groups": [{"match": "any", "nri": "yes",
  "property_types": ["3 BHK"]}]}`.
- `exclude`: `{"match", ...conditions}`, at least one condition. Leads that match it are left out. A condition
  on an empty field (no rating, no budget) does not leave a lead out.
- At least one condition overall, at the top, in a group or in `exclude` ("everyone except lost leads" is
  allowed).
- Stored rules are compact: no empty values, and no `match` where it is `all`. Rules saved before `match`,
  `groups` and `exclude` existed read exactly as before (all of the conditions). Rules longer than 8,000
  characters of JSON are refused (the table holds at most 8 KB).

Examples: "Hot leads with a budget above ₹1 Cr" is `{"rating": ["Hot"], "budget_min": 10000000}`. "Hot or above
₹1 Cr, but not lost" is `{"match": "any", "rating": ["Hot"], "budget_min": 10000000, "exclude": {"status":
["Lost"]}}`.

Segment counts, previews, members (`GET /leads?segment_id=`) and campaign audiences all use the same rules
(`audiences.rules_to_filters`). The caller's visibility applies to the result as a whole.

## 4. API

Under `/api/v1/projects/{project_id}`. Seeing needs `marketing:view`; changing needs `marketing:campaign`.

| Endpoint | Notes |
|---|---|
| `GET /lead-lists` | `q`, `limit` (≤100, default 50), `offset`. Each with its member count. |
| `POST /lead-lists`, `GET/PATCH/DELETE /lead-lists/{id}` | PATCH needs `version` (409 when stale). DELETE keeps the leads. |
| `POST /lead-lists/{id}/members` | `{lead_ids}` (≤500) → `{added, already_in_list, skipped}`. `skipped`: not a lead of this project, not visible to the caller, archived or merged. |
| `POST /lead-lists/{id}/members/remove` | `{lead_ids}` → `{removed}` |
| `GET /lead-segments` | Each with its member count, worked out now. |
| `POST /lead-segments`, `GET/PATCH/DELETE /lead-segments/{id}` | PATCH needs `version`. |
| `POST /lead-segments/preview` | `{rules}` → `{count}`, for the live count while building. Saves nothing. |
| `GET /leads?list_id=` / `?segment_id=` | The members, through the normal leads list (permission `sales:view`), combinable with its filters. Also on `/leads/stats` and `/leads/export`. |
| `POST /leads/import?list_id=` | Import into a list (needs `sales:import` and `marketing:campaign`). The report adds `list_added` and `list_already`. |

## 5. Visibility and security

Member counts and member rows follow the leads rules: with `sales:view_all` a person sees every lead, otherwise
only the leads they own or created. The three tables carry `organization_id` with row level security, and every
parent link is a composite foreign key that includes the project, so a membership can never join a list and a
lead from different projects. The audit log records list and segment names and counts, never lead details.

## Later additions

New conditions (top level, groups and exclude): rating `Unknown`, timeline `unknown`, `budget_known`,
`property_type_known`, `site_visit` scheduled / missed / cancelled (besides done / none),
`opportunity_stage` (names), `booking`, `email_replied`, `ai_call_outcome`, `ai_call_disposition`,
`in_campaigns`, and `message_channel` + `message_status`. The preview returns `of_total` (current leads
the viewer may see). `GET /lead-segments/options` lists the labels in use (with counts) and the project's
opportunity stages. `GET /leads/{id}/audiences` shows a lead's lists, the segments it matches now (first
100 segments checked) and its campaigns.
