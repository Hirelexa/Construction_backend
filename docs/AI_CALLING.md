# AI lead calling

The Sales lead detail supports a consent-confirmed, one-lead outbound call through Sarvam. Provider
credentials remain in the backend environment. Calls use the lead's current phone number and a small
project context (project name, city, address, and timezone); the agent must not invent amenities,
prices, availability, or legal claims.

From the Marketing **AI calling** channel, a sales user can select an existing project lead or enter
a new person's name and phone number. New people are saved as leads with **AI calling** as their
source before the call is attempted. If the phone matches an existing lead, the capture API reuses
that lead and preserves its original source.

## Setup

1. Deploy a Construction-specific Sarvam app/version and prompt. The Build Connect agent includes
   Fern-specific claims and is not suitable for Construction OS. Configure the hosted prompt to use
   the runtime variables `user_name`, `property_viewed`, `project_city`, `project_location`, and
   `time_greeting`; treat these as context, not as evidence of consent.
2. Set all `SARVAM_*` values in the backend's local `.env` or production secret store. Set
   `SARVAM_WEBHOOK_URL` to the public `https://<api-host>/api/v1/webhooks/sarvam` endpoint and set
   `SARVAM_WEBHOOK_SECRET` to a separate random value of at least 32 characters. The backend adds a
   per-call HMAC signature and callback identifiers to the URL; do not add them yourself or expose
   the secret.
3. Configure the Sarvam app to return the documented final variables (`lead_disposition`,
   `call_summary`, callback date/time, and site-visit status/date/time). Apply database migrations
   with `alembic upgrade head`.
4. Verify an outbound test with a consenting test number and inspect the call history and lead
   activity. Do not use bulk calling until a separately controlled campaign flow is implemented.

## Safeguards and behavior

- Starting a call requires `sales:edit`, lead visibility, a confirmed-consent checkbox, a callable
  number, an idempotency key, and the project's local weekday calling window. The configured window
  defaults to 10:00–19:00 local time.
- Only one queued/ringing/uncertain call may exist per lead. An uncertain provider request is held
  for webhook reconciliation rather than automatically retried. A prior `dnc` disposition blocks
  later AI calls for that lead.
- Webhooks use a separate shared secret and bind the organization before database access. Call,
  project, attempt, and tenant identifiers must match; duplicate deliveries are idempotent.
- Call outcomes are added to the lead's call activity and can update the lead rating or create a
  requested follow-up. AI calls do not change the lead's original acquisition source.
- A site-visit time from the agent is recorded as a requested time only; it is not a confirmed
  booking in the Construction OS site-visit calendar.
- Call history is tenant-scoped. Transcript access requires the same lead visibility as the lead
  detail API. Anonymizing a lead scrubs its transcript, summary, qualification details, callback,
  site-visit context, and provider interaction reference. Calls for many leads exist only through
  campaigns and automations: they are queued and placed a few at a time within the calling hours by
  ``send-messages`` (docs/OUTREACH.md §4), never all at once. Automated retries are not available.

The API credential and hosted agent setup are deployment configuration, not source-controlled
values. Never copy secrets from Build Connect into this repository.
