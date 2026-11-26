# Lead scoring

Status: implemented in `app/modules/leads/` (`scoring.py`, `scoring_router.py`, the score SQL in `repository.py`,
migration `0029`). Schema: `schema/leads.sql`. The frontend shows the model on the Campaign page
(`/campaign/scoring`) and each lead's score in the leads table and on the lead's page.

## 1. What the score is

A number from 0 to 100 that says how promising a lead is, and a band:

| Band | Score |
|---|---|
| High | at least `high_from` (default 70) |
| Medium | at least `medium_from` (default 40) |
| Low | below `medium_from` |

The score is **never stored**. It is one SQL expression (a sum of `CASE` terms, `repository.score_sql`) built
from the project's scoring model and worked out whenever leads are read, so it always reflects the lead as it is
now (a new rating, a site visit, a week without activity) and a changed model rescores every lead at once.
The lead list, its filters, segments, campaign audiences and the distribution on the scoring page all use that
one expression. A lead's breakdown is read from the same SQL, so it always adds up to the score shown.

## 2. Factors and default points

Each factor that applies adds its points. The total is clamped to 0..100.

| Group | Factor (`weights` key) | Applies when | Default |
|---|---|---|---|
| Rating | `rating_hot` | rating is Hot | 30 |
| Rating | `rating_warm` | rating is Warm | 15 |
| Rating | `rating_cold` | rating is Cold | 0 |
| Qualification | `qualified` | qualification is Qualified | 20 |
| Budget | `budget_1cr_plus` | budget is ₹1 Cr or more | 15 |
| Budget | `budget_50l_to_1cr` | budget is ₹50 L or more, below ₹1 Cr | 10 |
| Budget | `budget_below_50l` | any other budget (below ₹50 L) | 5 |
| Timeline | `timeline_immediate` | buying immediately | 20 |
| Timeline | `timeline_30_days` | buying within 30 days | 15 |
| Timeline | `timeline_90_days` | buying within 90 days | 10 |
| Timeline | `timeline_6_months` | buying within 6 months | 5 |
| Property | `property_type_known` | at least one property type is known | 5 |
| Site visit | `site_visit_done` | at least one completed site visit (`site_visit_count > 0`) | 20 |
| Status | `status_interested` | status is Interested or Requested Callback | 10 |
| Status | `status_active` | status is Active | 5 |
| Activity | `active_7_days` | activity (`activity_at`) in the last 7 days | 10 |
| Activity | `inactive_30_days` | no activity for 30 days or more | −10 |
| Engagement | `email_replied` | the lead replied to an email | 5 |

- **Lost and Junk/Invalid leads always score 0**, whatever else applies.
- A factor on an empty field does not apply: no rating gives no rating points, no budget no budget points, a
  timeline of "later" or none gives no timeline points. Ratings Hold and Booked give none either.
- Within a group at most one factor applies (a lead has one rating, one budget, one status, ...).
- With the defaults the most a lead can collect is 135 points, so a very strong lead is capped at 100.

## 3. A project's own model

A project has at most one row in `lead_scoring_models` (points for every factor, `high_from`, `medium_from`).
Without one the defaults above apply (`is_default: true`, `version: 0`).

- Every factor is required on save: the whole model is sent, so what is saved is exactly what was shown. Each
  is a whole number from −50 to 50 (strict: `"30"` and `30.5` are refused). Unknown keys are refused.
- `1 ≤ medium_from < high_from ≤ 100`.
- `version` is the one that was read (`0` for the defaults). When someone saved or reset the scoring since,
  the save is refused with 409 and nothing changes. Two people saving the first model at the same moment: one
  wins, the other gets 409 (the table allows one model per project).
- Resetting removes the row: the project follows the defaults again (including any later change to them), and
  the next save starts from version 0.
- A factor added to the code later gives its default points to models saved before it existed.
- Saving and resetting are audited (category Leads) with the band thresholds, never lead details.

## 4. API

Under `/api/v1/projects/{project_id}`. Seeing and previewing need `marketing:view`; saving and resetting need
`marketing:campaign`. Another organization's project is 404.

| Endpoint | Notes |
|---|---|
| `GET /lead-scoring` | `{weights, high_from, medium_from, is_default, version, updated_at, updated_by_name, distribution}`. `distribution` is `{high, medium, low}`: counts over every current lead of the project (not archived, not merged), whoever asks. Counts only, no lead details. |
| `PUT /lead-scoring` | `{weights, high_from, medium_from, version}` → the same shape. 409 when stale, 422 when invalid. |
| `POST /lead-scoring/preview` | `{weights, high_from, medium_from}` → `{high, medium, low}` with the proposed model. Nothing is saved. |
| `DELETE /lead-scoring` | Back to the defaults; answers with the scoring now in use (200). |

On the leads endpoints:

| Where | What |
|---|---|
| `GET /leads` rows, lead detail | `score` (0..100) and `score_band` (`High`, `Medium`, `Low`) |
| `GET /leads/{id}` | `score_breakdown`: `[{factor, label, points}]`, the factors that gave points (in the order above), then `cap` (points over 100, negative) or `floor` (points below 0, positive) when the clamp applied. A Lost or Junk lead has one line, `closed` with 0 points. |
| `GET /leads`, `/leads/stats`, `/leads/export`, bulk actions on a filter | `score_min` / `score_max` (0..100). Not on the organization-wide stats: each project has its own model (422). |
| Segment rules | `score_min` / `score_max` at the top level, in groups, in `exclude` and under `match: any`, where the two together are one condition (a range), like a budget. See `docs/LISTS_AND_SEGMENTS.md`. Campaign audiences built on such segments follow. |

## 5. Performance

The score is a sum of 18 `CASE` terms over columns of the lead row, with the weights as bound parameters, so
every project's score is the same statement. Reading the model is one indexed lookup per request (by
`project_id`, unique), and only when the request needs a score. Filtering on the score scans the project's
leads like the other computed conditions; there is no index on it because it changes with time.
