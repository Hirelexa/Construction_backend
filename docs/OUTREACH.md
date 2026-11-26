# Outreach: consent, templates and campaign sending

Status: implemented in `app/modules/outreach/` (migration `0030`), with one public function in
`app/modules/voice/interface.py` for calls. The frontend shows consent in the lead's details panel,
templates on the Campaign page (`/campaign/templates`) and sending on a running engagement campaign.

Campaigns are still planned and tracked as in `docs/CAMPAIGNS.md`. What is new: a running
**engagement** campaign can send a WhatsApp, SMS or email message, or place AI calls, to its fixed
members, and the app records what happened to each message.

## 1. Who may be messaged

Consent is kept per lead and per channel (`lead_consents`): `opted_in` or `opted_out`, with where it
came from (`manual`, `form`, `import`, `reply`, `unsubscribe_link`), a note (up to 300 characters),
who changed it and when. No row means nobody asked yet.

| Channel | Needs | Also needs |
|---|---|---|
| WhatsApp | a recorded `opted_in` | a phone number |
| Calls (AI) | a recorded `opted_in`; no earlier `dnc` call result | a phone number, the calling hours |
| SMS | no `opted_out` | a phone number |
| Email | no `opted_out` | an email address |

A lead that is archived, merged or anonymised is never messaged. Everyone who cannot be messaged gets
a `skipped` row with the reason, so the team sees why: `lead_unavailable`, `opted_out`,
`no_consent`, `no_phone`, `no_email` (checked in that order). The rule is checked when a message is
queued and again just before it goes out, so a lead who opts out in between is skipped.

Automations (`docs/AUTOMATIONS.md`) queue messages and AI calls for one lead at a time through
`app/modules/outreach/interface.py` (`queue_lead_messages`), under these same rules, with
`automation_id` set; the dispatcher below delivers them. An automation's "stop messages" action marks a
lead's queued messages `skipped` with the reason `cancelled` (sending the campaign again does not
re-queue a cancelled message).

Every consent change is written to the lead's activity log (through the leads interface) and to the
audit log (channel and status only, never the note).

## 2. Templates

`message_templates`: one per name in a project (ignoring case), for `whatsapp`, `sms` or `email`.
An email template has a subject; the others do not. A WhatsApp template may carry the name of the
template WhatsApp approved (`provider_template_id`). The body is at most 4,000 characters.

Placeholders: `{first_name}`, `{last_name}`, `{project_name}`, `{owner_name}`. Anything else in
braces is refused (422) when the template is saved, so nobody is ever sent a literal `{price}`. When a
lead has no first name the text says "there", no owner says "our team", no last name is left empty.

Templates are archived, never deleted (messages keep pointing at them). Changes need the `version`
they were based on (409 when stale). An archived template cannot be used to send.

## 3. Sending a campaign

`POST /projects/{id}/lead-campaigns/{campaign_id}/send` `{channel, template_id, dry_run}`
(`marketing:campaign`). Calls take no template.

- Only a **running engagement** campaign sends (409 otherwise), and only to its fixed members
  (`lead_campaign_members`).
- **Dry run** writes nothing: `will_send`, `skipped` by reason, `already_sent`, and `delivery` (where
  the messages would go: `log`, `console`, `smtp`, `sarvam`, or null when the channel is not set up).
- **Send** writes one row per member: `queued`, or `skipped` with the reason. A member the campaign
  already reached on that channel is left alone (a partial unique index on campaign, lead and
  channel, `ON CONFLICT`), so pressing send twice queues nothing new. A member skipped earlier is
  looked at again: if they have agreed since, they are queued now.
- Up to 50 emails, WhatsApp or SMS messages go out during the request, so a small campaign is done at
  once; the dispatcher sends the rest. Calls are never placed during the request: the dispatcher
  paces them.
- Sending to a channel that is not set up on the server is refused (409).

`GET /projects/{id}/lead-campaigns/{campaign_id}/messages?status&channel&limit&cursor`
(`marketing:view`): counts by channel and status, `sent_from_app` (sent or delivered, and delivered)
to show next to the numbers recorded by hand, and the messages newest first with the lead number,
channel, status, skip reason, error and times. The lead's name is shown only to someone who may open
the lead (the leads visibility rules); message texts and addresses are never returned.

## 4. The dispatcher

```
uv run python -m app.cli send-messages     # run it every minute
```

It takes queued rows whose time has come with `FOR UPDATE SKIP LOCKED`, 20 at a time (at most 1,000
per run), commits each batch, and is safe to run twice at once. Like `notify-due`, it needs a
database role that sees every organization. For each message it looks at the lead again, renders
the template and hands the message to its provider:

| Channel | Provider | Result |
|---|---|---|
| Email | `app/core/mailer.py`: the console log locally, SMTP when `SMTP_HOST` is set | `sent` |
| WhatsApp | `OUTREACH_WHATSAPP_PROVIDER` | `log`: `delivered` |
| SMS | `OUTREACH_SMS_PROVIDER` | `log`: `delivered` |
| Call | Sarvam, through `voice.interface.start_lead_call` | `sent` |

Every email carries a footer with an unsubscribe link. A failed email, WhatsApp or SMS is tried again
after 2 and then 4 minutes, up to 3 attempts, then marked `failed` with the reason (never the text).
A message that can never go out as it is (a bad address, a channel not set up, a template archived
after it was queued) fails at once.

Calls follow the rules of calls started by hand (`docs/AI_CALLING.md`): the project's weekday calling
window, no `dnc` result, one active call per lead, and an idempotency key per message, so a call is
never placed twice. At most `OUTREACH_MAX_CALLS_PER_RUN` (default 5) calls start per run; outside the
calling hours, or while the lead is on another call, the message stays queued and is looked at again
15 minutes later. A call is never retried automatically; an unclear answer from Sarvam is settled by
its webhook. The call's outcome is on the lead's AI call history; the message stays `sent`.

## 5. Unsubscribe link

The email footer links to `{APP_BASE_URL}/unsubscribe/{token}`, a public page of the frontend. The
token holds the organization, project and lead ids (no personal data), signed with an HMAC key
derived from `JWT_SECRET`; links signed before a rotation keep working while the old secret is in
`JWT_PREVIOUS_KEYS`. It does not expire.

- `GET /api/v1/unsubscribe/{token}`: the project's name and whether the email opt-out is already
  recorded. Nothing else about the person.
- `POST /api/v1/unsubscribe/{token}`: records email `opted_out` with source `unsubscribe_link`
  (logged on the lead and in the audit log). Safe to repeat. A merged lead's link applies to the lead
  it was merged into.

Both are rate limited per IP (20 a minute, 200 an hour) and need no sign-in. A forged or altered
token is answered 404.

## 6. Setup

| Setting | Default | Notes |
|---|---|---|
| `OUTREACH_WHATSAPP_PROVIDER` | unset | Only `log` exists. Unset means `log` locally and "not set up" in staging and production, which refuse `log`. |
| `OUTREACH_SMS_PROVIDER` | unset | The same. |
| `OUTREACH_MAX_CALLS_PER_RUN` | 5 | 0 turns campaign calls off. |
| `SMTP_*`, `APP_BASE_URL` | | Email and the unsubscribe link (see the README). |
| `SARVAM_*` | | Calls (see `docs/AI_CALLING.md`). |

Locally nothing reaches a real person: WhatsApp and SMS go to the server log (logger
`app.outreach.log`) and email to the console log unless `SMTP_HOST` is set. Schedule
`send-messages` every minute next to `notify-due`.

## 7. Privacy and security

- The three tables carry `organization_id` with row level security; consents, messages and templates
  point at leads, campaigns and templates through composite keys that include the project.
- Leads, campaigns, members, projects and users are read through thin table views, never the other
  modules' models; activity entries go through the leads interface; calls through the voice
  interface.
- Anonymising a lead erases the addresses and texts it was sent and the notes on its consent (a
  database trigger); the rows and their counts stay.
- The audit log records sends (campaign name, channel and counts), consent changes (channel and
  status) and template changes (name and channel). Never message texts or contact details.

## 8. Not built yet

- Real WhatsApp and SMS providers (WhatsApp Business API, an SMS gateway). Until then those channels
  only write to the log.
- Delivery webhooks: email stays `sent` (SMTP gives no delivery receipt) and call outcomes stay on the
  call, not the message.
- Inbound replies: a "STOP" reply on WhatsApp or SMS is not read; record it by hand (source `reply`).
- Sending to a single lead from its page (automations do it per lead, see `docs/AUTOMATIONS.md`).
- Merging leads carries consent over per channel: an opt-out on either lead wins; otherwise the kept
  lead's answer stays and a channel only the merged lead answered is taken over (in
  the merge transaction).

## 10. Later additions (migrations 0032, 0033)

- **Consent for many leads:** `POST /lead-consents/bulk` `{lead_ids (≤500) | list_id, channel, status,
  source, note, replace_opt_outs}` (`marketing:campaign`). One statement; an existing opt-out is kept
  unless `replace_opt_outs`; one activity per changed lead; the audit log gets counts only.
- **Template approval:** with the project setting on, a new or rewritten template is `pending` until
  someone other than its last writer approves it (`POST /message-templates/{id}/approval`). Sends,
  planned sends and automations refuse templates that are not approved.
- **Placeholders:** `{project_city}`, `{project_address}` everywhere; `{visit_date}`, `{visit_time}`,
  `{visit_host}` only in automations on a site visit trigger (the message stores `site_visit_id` and is
  rendered at send time in the project timezone, so a rescheduled visit shows the new time).
- **Content library:** `GET /campaign-assets`, `POST /campaign-assets/links` (video or page, https),
  `POST /campaign-assets/files` (PDF/PNG/JPEG ≤10 MB through `core.files`, virus scanned by
  `run-campaigns` before use), `PATCH /campaign-assets/{id}` (rename, archive), `GET …/{id}/file`.
  A template carries up to 3 (`asset_ids`); each message gets one signed link per item,
  `{APP_BASE_URL}/l/{token}` (ids only, HMAC like the unsubscribe link). The public
  `GET /api/v1/links/{token}` (rate limited) records the first open per message and item
  (`outreach_clicks`) and redirects to the page or serves the file.
- **A lead's messages:** `GET /leads/{id}/messages` (`sales:view` and lead visibility): channel, status,
  skip reason, campaign or automation, template, times. Never the text or the address.
