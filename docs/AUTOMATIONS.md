# Automations

Status: implemented in `app/modules/automations/` (migration `0031`). The frontend shows them on the Campaign
page (`/campaign/automations`).

An automation is a rule of one project: **when** something happens to a lead (the trigger), **only if** the lead
also matches some conditions (optional), **then** do one to five things (the actions). Example: "when a new lead
arrives, only if it came from Instagram, send the WhatsApp welcome template and give it to the next salesperson".

## 1. Tables

| Table | Holds |
|---|---|
| `automations` | The rule: name (unique per project, ignoring case), description, `active`, `activated_at` (when it was last switched on), `trigger_type` and `trigger_config`, `conditions` (segment rules or null), `actions` (1 to 5), `include_existing`, `round_robin_next` (where the next round robin turn starts), `last_run_at`, `created_by`, `version`. |
| `automation_runs` | One lead handled for one trigger event: `trigger_key`, `status` (`done`, `partial`, `failed`, `skipped`, `baseline`), `outcome` (one entry per action: `{action, result: ok / skipped / failed, reason}`), `error` (why a run was skipped), `ran_at`. |

**The duplicate rule.** `automation_runs` is unique on `(automation_id, lead_id, trigger_key)`. Every trigger
gives each event a key, and the runner only acts on the runs its `INSERT ... ON CONFLICT DO NOTHING RETURNING`
actually wrote. However often the runner runs, and even when two runners run at the same moment, a lead is
handled once per event.

Both tables carry `organization_id` with row level security, and point at the project, the automation and the lead
through composite keys that include the project. Runs point at the lead by id: no personal data is copied.
`outreach_messages.automation_id` points at the automation that queued a message (kept, set to null, when the
automation is deleted).

## 2. Triggers

Two kinds:

- **Event triggers** fire on something that happened: only events from the moment the automation was switched on
  (`activated_at`) count, and only events of the last 7 days are looked at (the runner runs every minute; the
  window only bounds how far back each run looks). Nothing that happened while it was off is caught up.
- **State triggers** fire the first time a lead *is* in some state. When one is switched on, the leads already in
  that state are recorded as `baseline` runs and are never acted on, unless `include_existing` is set ("also apply
  to leads who already match"). `include_existing` is always false on event triggers.

| Trigger | Settings | Catches | Key |
|---|---|---|---|
| `lead_created` | | A lead created in the project (by hand, import or intake) from switch-on on. | `created` |
| `no_response` (state) | `hours` 1..720 | A lead still `Not Contacted`, created at least `hours` ago, that no person has answered: no call, note, email, follow-up or status change logged by a signed-in user (the "Created (...)" note written at creation does not count; this is the analytics definition of a response). | `no_response` |
| `call_attempts` (state) | `count` 1..20 | A lead with at least `count` call attempts that did not reach it. Attempts are the calls a person logged on the lead (activity type `call` with a signed-in user) plus the AI calls in `voice_calls` with the outcome `no_answer`, `busy` or `failed`. "Not reached" means the lead is still `Not Contacted` and has no AI call with the outcome `connected` (when a person reaches a lead they move its status on). | `calls:<count>` |
| `status_changed` | `statuses` (1..7) | A status change made by a person to one of these statuses (`Status: X to Y` entries of the lead's log, and conversion to an opportunity). A change an automation made does not count, so two automations can never pass a lead back and forth. Each change is its own event. | `status:<activity id>` |
| `score_reached` (state) | `min_score` 1..100 | A lead whose score (`docs/LEAD_SCORING.md`, worked out now) is at least `min_score`. | `score:<min_score>` |
| `joined_segment` (state) | `segment_id` | A lead that matches the segment's rules now. A deleted segment catches nobody. | `segment:<segment id>` |
| `site_visit_scheduled` | | A site visit booked from switch-on on. | `visit_scheduled:<visit id>` |
| `site_visit_upcoming` | `hours_before` 1..168 | A visit still `scheduled` that starts within `hours_before` hours. A visit already that close when the automation is switched on is caught too. One reminder per visit, even if it is moved. | `visit_upcoming:<visit id>` |
| `site_visit_completed` | | A visit marked `completed` from switch-on on. | `visit_completed:<visit id>` |
| `site_visit_missed` | | A visit marked `no_show` from switch-on on. | `visit_missed:<visit id>` |
| `booking_confirmed` | | A booking made from switch-on on that is not cancelled when the runner looks. | `booking:<booking id>` |

Only current leads are caught: archived, merged and anonymised leads never are. A state trigger fires once per lead
and key: a lead that drops below a score of 70 and climbs back does not fire again. Changing a setting changes the
key (`score:80` is a new state), see section 5.

## 3. Conditions ("only if")

Optional segment rules (`docs/LISTS_AND_SEGMENTS.md`: `match` all/any, up to 5 `groups`, `exclude`, score,
lists, ...), checked on save exactly as a segment's (lists must be of the project; 422 otherwise) and evaluated by
the leads module's own rule logic (`leads.interface.matching_lead_ids` / `leads_matching`), as of the moment the
runner looks.

- **Event triggers:** the conditions are checked when the runner handles the event. A lead that does not match gets
  a `skipped` run with the error "Did not match the conditions." and the event is used up (it is not looked at
  again, so unmatched events never pile up).
- **State triggers:** the conditions are part of the state. The lead fires the first time it matches the trigger
  *and* the conditions; one that matches the trigger but not the conditions yet is not used up.

## 4. Actions ("then")

One to five, run in order. Each one acts on the whole batch of leads at once and records its own outcome per lead:
`ok`, `skipped` (with why: nothing to do for this lead) or `failed` (with why). Each action runs in its own
savepoint: a failing action is undone and recorded as failed, and the next one still runs. The same action twice
(two messages on one channel, the same list or label twice) is refused (422).

| Action | Settings | Does |
|---|---|---|
| `send_message` | `channel` (`whatsapp`, `sms`, `email`), `template_id` | Queues one message for the lead with `automation_id` set, under the campaign consent rules (`docs/OUTREACH.md` section 1). A lead who may not be messaged gets a `skipped` message row and the action is `skipped` with the reason ("No WhatsApp consent recorded."). The `send-messages` dispatcher delivers it and checks consent again just before. |
| `ai_call` | | The same for an AI call (channel `call`, no template): needs a recorded call opt-in; the dispatcher paces calls and keeps the calling hours. |
| `assign_owner` | `user_id`, or `round_robin` (2..20 people) | Sets the owner as the leads actions do (version bump, an assignment entry, the owner is notified). A round robin takes turns over the people still active, continuing where it stopped (`round_robin_next`). "Already has this owner" is skipped. |
| `add_to_list` | `list_id` | Adds the lead to a list of the project (once). A deleted list fails. |
| `set_status` | `status` (not `Converted to Opportunity`), `lost_reason` (Lost only, required) | As the leads actions: never from Converted to Opportunity, logged `Status: X to Y`. |
| `set_rating` | `rating` (`Cold`, `Warm`, `Hot`, `Hold`) | Sets the rating, logged as a note. |
| `add_label` | `label` (1..40) | Adds the label unless the lead has it (in any case) or already has 20. |
| `create_follow_up` | `title` (1..200), `due_in_hours` 0..720 | A follow-up due that many hours after the run; the lead's next follow-up becomes the earliest open one. |
| `stop_messages` | | Stops the lead's queued messages that have not gone out (campaign and automation ones): they become `skipped` with the reason `cancelled`, and stay stopped (sending the campaign again does not re-queue them). |

Lead changes go only through `leads.interface` (conditional updates under row locks, the activity log written in
the same transaction with the actor label `Automation: <name>` and no person, the version bumped where the leads
module bumps it). Messages go only through `outreach.interface`.

A run's status: `done` (nothing failed, something was done), `partial` (some actions failed, others did not),
`failed` (every action that did something failed), `skipped` (the conditions did not match, or every action was
skipped).

## 5. Switching on and off, editing

- An automation is created switched off. `activate` sets `activated_at` to now and, for a state trigger without
  `include_existing`, records the leads that match now (trigger and conditions) as `baseline` (one set-based
  `INSERT ... SELECT`).
- `deactivate` stops new runs. Messages already queued still go out (use `stop_messages`, or delete the automation).
- Changing the trigger, its settings, the conditions or `include_existing` of an automation that is on starts it
  afresh exactly as switching it on does, so a wider rule never fires at once for everyone it now matches.
  Changing actions, the name or the description does not.
- Deleting removes the automation and its run history and stops the messages it queued that have not gone out.
- Saving checks that everything it points at belongs to the project (or organization) and can be used: the
  template (not archived, the right channel), the list, the segment, active people, and that the channel is set
  up on this server (422 with what is wrong). An edit checks only the parts it changes (renaming one whose
  template was archived since is allowed); switching on checks everything again.
- Every change needs the `version` it was based on (409 when stale); a name already used in the project is 409.

## 6. The runner

```
uv run python -m app.cli run-automations     # run it every minute, next to send-messages
```

For every active automation (of every organization, so the database role must see them all, as for
`send-messages`), a batch of 100 leads at a time, at most 500 leads per automation per run (and 1,000 automations
per run):

1. Lock the automation row with `FOR UPDATE SKIP LOCKED`: a second runner busy with the same automation moves on.
2. Find, in SQL, the leads the trigger catches that this automation has not handled for that key yet (one event
   per lead per batch, oldest first). Nothing is loaded into memory beyond the batch.
3. Apply the conditions (event triggers; see section 3).
4. `INSERT` the runs `ON CONFLICT DO NOTHING RETURNING`: only the new ones go on.
5. Do the actions, store each run's outcome, set `last_run_at`, commit.

An automation that fails as a whole is logged and rolled back, and the others still run. "Run now" runs one
automation through exactly this code. Messages and calls are only queued; `send-messages` delivers them (locally
WhatsApp and SMS go to the server log and email to the console; nothing reaches a real person).

Cost: an event trigger looks at the events of the last 7 days from its switch-on; a state trigger scans the
project's current leads each run, like a segment count. `lead_activities` has a partial index on status changes
(`ix_lead_activities_status_changes`) for `status_changed`.

## 7. API

Under `/api/v1/projects/{project_id}`. Seeing needs `marketing:view`; changing, switching and "Run now" need
`marketing:campaign`. Another organization's project or automation is 404.

| Endpoint | Notes |
|---|---|
| `GET /automations` | `q`, `limit` (≤100), `offset`. By name, each with `runs_last_7_days` (done, partial or failed) and `last_run_at`. |
| `POST /automations` | `{name, description, trigger_type, trigger_config, conditions, actions, include_existing}` → 201, switched off. |
| `GET /automations/{id}`, `PATCH /automations/{id}`, `DELETE /automations/{id}` | PATCH needs `version`; only what is sent changes; `conditions: null` removes them; a new `trigger_type` needs its `trigger_config`. |
| `POST /automations/{id}/activate`, `/deactivate` | `{version}`. Switching on what is already on changes nothing. |
| `POST /automations/{id}/preview` | Who the next run would act on if it ran now (as if switched on now when it is off), and what would happen. Writes nothing. |
| `POST /automations/preview` | The same for a rule not saved yet (the builder's live preview). |
| `POST /automations/{id}/run-now` | `{handled, done, partial, failed, skipped}`. 409 when it is off. |
| `GET /automations/{id}/runs` | `status` (repeatable), `limit` (≤100), `offset`. Newest first; `baseline` runs are never listed. Each with the lead's number, its name (null when the viewer may not open the lead: the leads visibility rules), `trigger_type` (read from the key), `trigger_key`, `status`, `outcome`, `error`, `ran_at`. |

A preview is `{count, more, already_matching, last_7_days, leads, actions}`: `count` leads the next run would act on
now (at most 500, `more` when there are more), `already_matching` (a state trigger that is off without
`include_existing`: the leads that match now and would be left alone), `last_7_days` (event triggers except
`site_visit_upcoming`: how many events of the last 7 days it would have caught, conditions applied), up to 20 of the
leads (number, and name as the viewer may see it), and per action `{type, will_do, skipped: [{reason, count}]}`
(the consent check of message and call actions; other actions count every lead).

## 8. Privacy and audit

The audit log (category Marketing) records creating, changing, switching on and off, deleting and "Run now", with
the automation's name and counts (how many leads were left alone, how many messages were stopped), never lead
details. What the runner does to each lead is in `automation_runs` and in the lead's own activity log, not in the
audit log.

## 9. Decisions and not built yet

- `round_robin_next` is a column the brief did not list: the round robin needs to remember whose turn is next.
- Deleting a list or segment an automation uses is not blocked: the action fails ("The list no longer exists.")
  or the segment trigger catches nobody, and switching the automation on again is refused until it is changed.
- No delivery status on the run: a message action records "queued" or why it was skipped; whether it was then
  sent is on the message (`outreach_messages`).
- Changes an automation makes do not fire `status_changed` (loop guard). Other triggers (a label that makes a lead
  join a segment, for example) do see them.

## Later additions (migration 0033)

- Trigger `ai_call_completed` (`{outcomes?, dispositions?}`; key `call:<call id>`): an AI call's result
  came back.
- Actions `remove_from_list {list_id}`, `set_qualification {qualification}`, `remove_label {label}`, and
  `apply_call_answers {overwrite}`: fills budget, BHK (property types) and purchase timeline from the
  lead's latest AI call with answers; by default only empty fields, unreadable answers are left alone.
  Adding and removing the same list (or label) in one automation is refused.
- Messages sent for `site_visit_scheduled` / `site_visit_upcoming` carry the visit, so their template may
  use `{visit_date}`, `{visit_time}`, `{visit_host}`; other automations refuse such a template.
