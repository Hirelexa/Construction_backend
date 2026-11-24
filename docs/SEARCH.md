# Global search

`GET /api/v1/search` answers the web app's Ctrl+K box with real data: leads, opportunities, buyers, bookings,
units, partners and invoices, in one call. Code: `app/modules/search/` (router, service, schemas) plus one
read-only `search_*` function in the `interface.py` of each module that owns the data. It adds no table and no
migration.

## Request

| Query parameter | Rules |
|---|---|
| `q` | Required. 2 to 100 characters **after trimming**; anything else is a 422 (`validation_error`, field `query.q`). |
| `project_id` | Optional uuid. See "Scope". |
| `limit` | Optional, 1 to 10, default 5. It applies **per group**. |

Any signed-in member may call it. Signed out is 401. A user may make 60 searches a minute (429 with `Retry-After`,
counted per user in the shared `rate_limits` table).

## Response (200)

```json
{ "query": "sharma",
  "groups": [
    { "kind": "leads", "label": "Leads",
      "items": [ { "id": "<uuid>", "title": "Priya Sharma", "detail": "91•••••••210 · New", "project_id": "<uuid>" } ] } ] }
```

- `query` is the trimmed text. Only groups with at least one item are returned, always in this order:

| `kind` | `label` | `id` is | `title` | `detail` | `project_id` |
|---|---|---|---|---|---|
| `leads` | Leads | lead id | full name | masked phone, status | the lead's project |
| `opportunities` | Opportunities | opportunity id | the lead's name | `OP-000001`, stage | its project |
| `buyers` | Buyers | **customer** id | full name | masked phone (else masked email), KYC status | `null` |
| `bookings` | Bookings | booking id | `BK-000001` | buyer name, `unit, tower`, status | its project |
| `units` | Units | unit id | flat number | tower, unit type, status | its project |
| `partners` | Partners | partner id | name | company, partner code, status | `null` |
| `invoices` | Invoices | invoice id | invoice number | billed-to name, total, status | its project |

- `detail` is one short line (parts joined with ` · `) or `null`.
- There are no links in the response: the frontend turns `kind` + `id` into a page.
- A buyer is an owner of the organization, not of one project, so it has no `project_id`. Partners likewise.

## Scope

- Without `project_id`: every project of the caller's organization (isolation is the queries' own organization filter
  plus row level security, as everywhere).
- With `project_id`: project-scoped groups (leads, opportunities, bookings, units, invoices) search only that
  project; buyers are those who hold a live (not cancelled) booking in it; partners are still searched
  organization-wide. A project that is not in the caller's organization is a 404 (`not_found`).

## Permissions, per group

A group is searched only when the caller holds the permission that the matching list endpoint demands. A group the
caller may not read is left out silently (no 403); a caller who may read none gets `{"groups": []}`.

| Group | Permission | The list it mirrors |
|---|---|---|
| leads | `sales:view` | `GET /projects/{id}/leads` |
| opportunities | `sales:view` | `GET /projects/{id}/opportunities` |
| buyers | `owners:view` | `GET /customers` |
| bookings | `sales:view` | `GET /projects/{id}/bookings` |
| units | `inventory:view` | `GET /projects/{id}/units` |
| partners | `partners:view` | `GET /partners` |
| invoices | `finance:view` | `GET /projects/{id}/invoices` |

The searches reuse the lists' own filters, so they cannot show a row the list would not:

- Leads, opportunities and bookings: without `sales:view_all` a member finds only the records they own or created.
  Archived and merged leads are hidden.
- Buyers: archived customers are hidden (as in the directory), and so are erased ones.
- Invoices: void invoices are hidden (the list's default view).

## Matching and order

- Case-insensitive substring match (`ILIKE`) on the columns the list's own `q` filter uses:
  leads: name, email, phone digits (3 or more digits); opportunities: the lead's name or lead number;
  buyers: name, email, phone digits (3 or more); bookings: buyer name, buyer phone digits, booking number;
  units: flat number; partners: name, company name, partner code; invoices: invoice number, billed-to name.
- `%`, `_` and `\` in the text are escaped, so they match themselves and never act as wildcards.
- Within a group: matches that **start with** the text first, then the newest (units: then by number).
  "Starts with" is judged on the name (leads, opportunities, buyers, partners, bookings' buyer name), the flat
  number, or the invoice number or billed-to name.
- One bounded query per group (`limit` rows). The groups run one after the other on the request's session.

## What is never shown

- Phone numbers and emails are masked: the first two and last three digits of a phone
  (`+919876543210` is `91•••••••210`), the first letter of an email's local part (`p•••@example.com`). A booking's
  buyer phone and a partner's phone and email are not shown at all.
- PAN, Aadhaar, bank details and any other identity number are never read, shown or searchable.
