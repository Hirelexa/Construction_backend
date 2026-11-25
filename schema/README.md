# schema

Design reference for the database. Alembic migrations in `migrations/versions` are the source of truth;
nothing here is run by the app. Update the file here in the same commit as the migration that changes it.

| File | Contents |
|---|---|
| `auth.sql` | Organizations, roles and permissions, users, invitations, password reset, sessions, audit log, rate limits, idempotency keys, row level security. See `docs/AUTH_REQUIREMENTS.md` for the reasoning. |
| `inventory.sql` | Towers, unit types, units, status history, holds, parking areas and slots. Depends on `auth.sql` and `projects`. See `docs/INVENTORY_REQUIREMENTS.md`. |
| `leads.sql` | Lead sources and sub-sources, intake keys, leads, duplicates, intake log, activities, imports, favourites, lists, segments and campaigns. Depends on `auth.sql`. See `docs/LEADS_REQUIREMENTS.md`, `docs/LISTS_AND_SEGMENTS.md` and `docs/CAMPAIGNS.md`. |
| `marketing.sql` | Spend entries and invoice attachments, plus two small changes to `projects` and `leads`. Depends on `auth.sql` and `leads.sql`. See `docs/MARKETING_REQUIREMENTS.md`. |
| `sales.sql` | Opportunity stages and opportunities, site visits, cost sheets, bookings, charge lines, booking events, numbering, plus three small changes to `leads`, `units` and `unit_holds`. Depends on `auth.sql`, `inventory.sql` and `leads.sql`. See `docs/SALES_REQUIREMENTS.md`. |
| `owners.sql` | Customers (with KYC and encrypted PAN), booking buyers, extended booking details, contract templates and contracts, documents. Depends on `auth.sql`, `leads.sql` and `sales.sql`. See `docs/OWNERS_REQUIREMENTS.md`. |
| `partners.sql` | Partners (with encrypted PAN and bank account), empanelment, commission rules and tranches, commissions, installments and events, plus changes to `leads`, `bookings` and `documents`. Depends on `auth.sql`, `leads.sql`, `sales.sql` and `owners.sql`. See `docs/PARTNERS_REQUIREMENTS.md`. |
| `finance.sql` | Payment plans and booking milestones, invoices, payments and allocations, cancellation settlements, investments, expenses, bank accounts, statements, matches and month close, plus one column on `commission_installments`. Depends on `auth.sql`, `sales.sql`, `owners.sql`, `partners.sql` and, read only, `marketing.sql`. Needs PostgreSQL 15 or later. See `docs/FINANCE_REQUIREMENTS.md`. |

The existing `projects` table is created by `migrations/versions/20261120_1200_0001_create_projects.py`.
