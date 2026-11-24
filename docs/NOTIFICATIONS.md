# In-app notifications

The bell in the web app shows what happened that one person should know about. A notification belongs to
one person (the recipient). It can be read, cleared and listed; it is never edited. Module code is in
`app/modules/notifications/`.

## The API (all under `/api/v1/notifications`)

Any signed-in user may call these; there is no permission to hold. Every call sees only the caller's own
rows. A row of someone else (or of another organization) is `404`, exactly like a row that does not exist.

| Call | Result |
| --- | --- |
| `GET /notifications?limit=20&cursor=&unread_only=false&project_id=` | `200 {items, next_cursor, unread_count}` |
| `GET /notifications/unread-count?project_id=` | `200 {unread_count}` (light call for polling) |
| `POST /notifications/{id}/read` | `200` the updated notification (idempotent: keeps the first `read_at`) |
| `POST /notifications/read-all?project_id=` | `200 {updated}` |
| `DELETE /notifications/{id}` | `204` (clear; idempotent) |
| `POST /notifications/clear-all?project_id=` | `200 {cleared}` |

A notification:

```json
{ "id": "uuid", "kind": "lead_assigned", "title": "A lead was assigned to you", "body": "Asha Rao",
  "link": "/sales/leads", "project_id": "uuid or null", "created_at": "ISO datetime", "read_at": "ISO datetime or null" }
```

- **List.** Newest first. `limit` is 1 to 50 (default 20, otherwise `422`). Paging is keyset: pass the
  `next_cursor` of a page back as `cursor`; it is `null` on the last page. A bad cursor is `422`. Cleared
  rows never appear. `unread_only=true` leaves out read rows.
- **`project_id`.** When given, the list, the count and the two bulk calls cover that project's
  notifications **and** the organization-wide ones (those with no project). Without it they cover everything
  the person has.
- **`unread_count`.** Unread, uncleared rows in the same filter, counted over everything, not just the page.
- **Read.** Marking a row read twice keeps the first time. A cleared row is `404` for "read" (it is gone from
  the person's view); clearing it again is `204`.
- **Clear.** Sets `cleared_at`; the row stays for the audit trail until the retention purge.
- **Bulk.** `read-all` and `clear-all` are one `UPDATE` each (atomic), over exactly the rows the list shows
  for the same `project_id`. They never touch another person's rows.

## Data

Table `notifications` (migration `0019`): `id`, `organization_id`, `user_id` (the recipient), `project_id`
(null = organization-wide), `kind`, `title` (160), `body` (300), `link` (200, an in-app path starting with
a single `/`), `dedupe_key` (120), `created_at`, `read_at`, `cleared_at`. Unique `(user_id, dedupe_key)`
(rows without a key are never blocked) and an index on `(user_id, created_at desc, id desc)`. Row level
security is on and forced, with the same tenant policy as the other tables.

## Creating notifications from other modules

Only through `app/modules/notifications/interface.py`, inside the caller's own transaction (it adds the row
and flushes; the caller's service commits):

```python
await notify(session, organization_id=..., user_id=..., kind=..., title=..., body=None, link=None,
             project_id=None, dedupe_key=None, actor_id=None) -> bool
await notify_users_with_permission(session, organization_id=..., permission="finance:view", kind=..., title=...,
                                   ..., actor_id=None) -> int
```

- `notify` returns `False` and writes nothing when `actor_id` is the recipient (nobody is told about their own
  action) or when that person already has a row with the same `dedupe_key`. It does no network work.
- `notify_users_with_permission` finds the organization's **active** users whose role holds the permission
  (through `app/modules/auth/interface.py`; the Administrator role holds every permission) and calls `notify`
  for each, at most 500 people.
- Text is clipped to the column sizes. A `link` that is not an in-app path raises `ValueError` (a bug, not data).
- `format_rupees(Decimal)` formats money for a notification: `Decimal("100000")` becomes `₹1,00,000.00`.

## Events

| Event | Who is told | kind / title / body | link | project | dedupe key |
| --- | --- | --- | --- | --- | --- |
| A lead gets an owner: manual create with an owner, bulk assign, import, round robin from intake | the new owner, unless they are the actor | `lead_assigned` / "A lead was assigned to you" / the lead's name | `/sales/leads` | the lead's | none (every assignment is an event) |
| A booking is created | the owner of the booked lead, if any and not the actor | `booking_created` / "Booking created" / "Unit A-0101 for Buyer" | `/sales/bookings` | the booking's | `booking:<booking_id>` |
| A payment is recorded | active users with `finance:view`, except the actor | `payment_received` / "Payment received" / "₹1,00,000.00 from Buyer (receipt RC-...)" | `/finance/invoices` | the payment's | `payment:<payment_id>` |
| An invitation is accepted | the person who sent it, if still active | `invitation_accepted` / "`<name>` joined" / their email | `/admin/users` | none | `invitation-accepted:<user_id>` |
| A lead's follow-up has arrived (reminder) | the lead's owner | `follow_up_due` / "Follow-up due" / the lead's name | `/sales/leads` | the lead's | `follow-up:<lead_id>:<follow-up date, UTC>` |
| A site visit starts within 24 hours (reminder) | the visit's host | `site_visit_soon` / "Site visit coming up" / lead and time (UTC) | `/sales/leads` | the visit's | `visit:<visit_id>` |
| A unit hold ends within 2 hours (reminder) | the person holding it | `hold_expiring` / "A unit hold is about to expire" / unit and time (UTC) | `/inventory` | the unit's | `hold:<unit_id>:<expires_at as YYYY-MM-DDTHH, UTC>` |
| An invoice is unpaid and past its due date (reminder) | active users with `finance:view` | `invoice_overdue` / "Invoice overdue" / number, buyer, balance, due date | `/finance/invoices` | the invoice's | `overdue:<invoice_id>` |

Notes on the reminders:

- A lead's follow-up counts when it arrived in the last 7 days, the lead has an owner and is open (not lost,
  junk, converted, archived, merged or anonymised). A rescheduled follow-up on another date is a new reminder;
  on the same date it is not.
- A site visit has a host (`host_id`) or it is skipped; the lead's owner is not used as a fallback.
- An invoice counts as overdue in its project's own calendar (the same rule as the invoice list), when it
  went overdue in the last 14 days, so a long-forgotten invoice does not keep being rescanned.
- Extending a hold changes `expires_at` and so its dedupe key: the new end time can remind again.

## The reminder job

`python -m app.cli notify-due` writes the reminders above. It is bounded (500 rows per page, 20 pages per kind
per run) and safe to run twice: each reminder carries a dedupe key, so a second run writes nothing new. It
runs outside any organization, so it needs the same database role as the other operator commands (one that
sees every organization). Each module answers "what is due" through its own `interface.py`; `app/cli.py` only
composes the answers. Run it every 5 minutes, for example (same style as the daily purge in
`docs/DEPLOYMENT.md`):

```bash
(crontab -l; echo '*/5 * * * * cd /opt/construction/deploy && set -a && . ./.env.prod && set +a && docker compose run --rm -e DATABASE_URL="postgresql+asyncpg://postgres:${POSTGRES_PASSWORD}@db:5432/construction" api python -m app.cli notify-due >> /var/log/construction-notify.log 2>&1') | crontab -
```

## Retention

`python -m app.cli purge-expired` (daily) also deletes notifications older than 90 days (read or not, cleared
or not), in batches of 5,000. The cleared rows stay until then so there is an audit trail.
