# Auth, organizations, roles and invitations: requirements

Status: proposal for review. Nothing here is implemented yet. It supersedes the first schema sketch; section 10
lists what changed and why.

Scope: backend only. Support-created organizations, login, invitations, roles and permissions, audit log.

## 1. Principles (apply to every item below)

1. Deny by default. A new endpoint is unreachable until it declares who may call it.
2. The server decides identity, organization and time. The client never supplies `organization_id`, `actor`,
   `created_at` or `status`.
3. Tenant isolation is enforced in one place (the repository layer), not remembered per endpoint.
4. Secrets are stored hashed, never logged, and never returned after creation.
5. Every security-relevant action is audited, including failures.
6. Failures look the same to an outsider (no account or email enumeration, no timing differences).
7. Anything that can race (invites, refresh, last admin) is made atomic in the database, not checked in Python.

## 2. Actors

| Actor | How they authenticate | Can do |
|---|---|---|
| Support operator | Support API key (not a user) | Create an organization and its first admin. Resend that admin's invite. Nothing else. |
| Organization admin | Email and password | Manage users, invites, roles, view the audit log for their organization only. |
| Organization user | Email and password | Use the app according to their role's permissions. |
| Anonymous | none | Login, accept invite, forgot/reset password. |

There is no public sign-up. Support registration is the only way an organization starts.

## 3. Support registration

`POST /internal/v1/organizations` (hidden from OpenAPI, not under `/api`).

- Auth: `X-Support-Key` header, compared with `hmac.compare_digest` against a hash from settings. Disabled
  (404) when no key is configured. Production refuses to start with the key unset to a weak value. Support to
  be given two keys at a time so one can be rotated without downtime. Each key has an id that is written to
  the audit log as the actor.
- Network: rate limited. An optional IP allowlist setting (`SUPPORT_ALLOWED_IPS`, empty means off) is a later
  addition once it is known where support calls from.
- Input: organization name, admin name, admin email. `extra="forbid"`. Requires an `Idempotency-Key` header so a
  retry cannot create two organizations or send two emails.
- Effect, in ONE transaction: create the organization, seed the default roles with their permissions, create the
  Administrator invitation. Then, after commit, email the admin a set-password link.
- Response: organization id and admin email only. It never contains a token, link or password. Support must not
  be able to take over the account. If the email is lost, support triggers "resend invite", which revokes the
  old token and issues a new one.
- Failure cases: email already used by any user or open invite returns 409 with a generic message to support.
- Audit: category `Security`, actor `support:<key id>`, includes request id and source IP.

## 3a. Requesting access (the front door)

A company that wants Construction OS asks for it on a public form (`/request-access` in the frontend,
`POST /api/v1/access-requests`). The form only records a request: nothing is created, no account exists and
nobody can sign in. The platform team reviews each request and either approves it, which runs support
registration (section 3) with the request's company, contact name and email, or rejects it.

- Public and anonymous, so: `extra="forbid"`, validated lengths, rate limited per IP and per email, and always
  the same `202` answer. It never reveals whether an address already asked or already has an account.
- One pending request per email (a unique index). Asking again while one is pending stores nothing new.
- The requester gets an acknowledgement email. If `SUPPORT_NOTIFY_EMAIL` is set, the platform team gets a notice
  with the commands to review it. Neither email holds a link or a token.
- Review is by support only (the support key, or the command line): list, approve, reject. Approving is
  retry-safe (the idempotency key is derived from the request id) and refused for an address that has since
  become a user. A rejection is final for that request; the company may ask again later.
- Review endpoints: `GET /internal/v1/access-requests?status=`, `POST /internal/v1/access-requests/{id}/approve`
  and `/reject`. Command line: `access-requests`, `approve-request`, `reject-request`.
- There is no platform-team login or screen yet; that needs its own identity and is a later addition.

## 4. Login and sessions

### Passwords
- Hash: argon2id (`argon2-cffi`), parameters in settings, `needs_rehash` checked at login. Do not use `passlib`
  (unmaintained).
- Policy: minimum 12 characters, maximum 128 (bounds hashing cost, prevents a DoS), Unicode NFKC normalized,
  no composition rules. Reject the top common passwords and the user's own email or name. Breached-password check
  (HIBP k-anonymity) is a stage-2 improvement; the hook for it is in the validator.
- Never log, echo or return a password or hash. Schemas for responses never include `password_hash`.

### Login (`POST /api/v1/auth/login`)
- Email is trimmed and lower-cased. When the user does not exist, still run a dummy argon2 verify so response
  time does not reveal existence.
- One generic error (`invalid_credentials`, 401) for: unknown email, wrong password, suspended user, suspended
  organization, no password set yet. Suspended-account detail goes to the audit log, not the response.
- Throttling, not hard lockout. A hard lock lets an attacker lock an admin out on purpose. Use both: per
  account+IP and per IP, exponential backoff, window counters in Postgres (an in-memory limiter breaks with
  more than one worker). Never lock the account for the real owner from a different IP.
- Audit: success, and failure with reason, with IP and user agent. Do not write the attempted password.

### Tokens
- Access token: JWT, 15 minutes. Algorithm pinned on decode (`algorithms=["HS256"]`, never read from the
  header), `iss`, `aud`, `exp`, `iat`, `sub` (user id), `org` (organization id), `sid` (session id), `kid` for
  key rotation. Signing key from settings, must be 32+ random bytes, production refuses to start with the
  default. Library: `PyJWT`, not `python-jose`.
- Roles and permissions are NOT in the token. They are read from the database on each request (cheap, indexed),
  so a role change or suspension takes effect on the next request, not in 15 minutes. The same lookup rejects
  a suspended user or organization.
- Refresh token: 32 random bytes, only its SHA-256 stored. Rotated on every use. Absolute lifetime 30 days,
  idle lifetime 7 days.
- Reuse detection: presenting an already-rotated token revokes the whole family (session). To avoid logging a
  user out when two tabs refresh at once, the previous token stays valid for a 10 second grace window and
  returns the same new pair.
- Transport: refresh token in an `HttpOnly` cookie scoped to `Path=/api/v1/auth`. The access token is held in
  memory by the client, never in localStorage. Because the refresh endpoint then uses a cookie, it is protected
  against CSRF: the `SameSite` setting, an `Origin` check against the allowlist, and a required custom header.
  Hosting is a configuration choice, not a code change:

  | Setting | Local (default) | Production, frontend and API on the same parent domain | Frontend on a different domain |
  |---|---|---|---|
  | `AUTH_COOKIE_SECURE` | false | true | true |
  | `AUTH_COOKIE_SAMESITE` | lax | strict | none |
  | `AUTH_COOKIE_DOMAIN` | unset | `.yourdomain.com` (optional) | unset |

  `SameSite=None` is refused unless `Secure` is on, and production refuses to start with `Secure` off. Ports do
  not count as a different site, so `localhost:5173` talking to `localhost:8000` works with the local defaults.
  The preferred production layout is `app.yourdomain.com` plus `api.yourdomain.com`.
- CORS: explicit origin allowlist from settings, credentials on, no wildcard.
- Logout revokes the session. Changing or resetting a password revokes all other sessions. Users can list and
  revoke their own sessions (device, last used, IP).

### Password reset (required, not optional)
Without it a forgotten password is a support ticket and a security hole. `POST /auth/forgot-password` always
returns 202 whatever the email. The reset token is single use, 30 minutes, stored hashed, and the new password
goes through the same policy. Rate limited like login. Same token machinery as invitations.

## 5. Invitations

- Who: an organization admin, or any user holding `users:invite`. A user can never invite someone into a role
  that holds permissions they do not hold themselves (no privilege escalation). Only Administrators can invite
  Administrators.
- Create: email (normalized), role id (must belong to the caller's organization). Token = 32 random bytes,
  URL-safe, hashed with SHA-256, expiry 7 days. The link puts the token in the URL fragment
  (`/accept-invite#token=...`) so it never appears in server logs or Referer headers, and the client POSTs it in
  the body.
- Exactly one open invite per email and organization (partial unique index). Inviting again revokes the previous
  token and issues a new one (this is also "resend").
- Reject if the email already belongs to a user (409, admin-only endpoint so the detail is fine).
- Accept (`POST /auth/accept-invite`): the single-use check is ONE statement,
  `UPDATE invitations SET accepted_at = now() WHERE token_hash = :h AND accepted_at IS NULL AND revoked_at IS NULL AND expires_at > now() RETURNING ...`.
  Zero rows returns one generic error. Never check-then-update in Python (two clicks would create two users).
  The same transaction creates the user, writes the audit entry, and issues the session.
- The user row is created at accept time, not at invite time. A pending invitation is a row in `invitations`,
  and the Users list merges pending invites in as "Invited". This avoids half-created accounts with no
  password.
- Revoke: sets `revoked_at`. Expired and old accepted rows are purged by a scheduled job.

## 6. Roles and permissions

- The permission catalogue is code (the 24 `module:action` keys from the frontend), not data. Unknown keys are
  rejected, so a typo cannot silently grant nothing or everything.
- Roles are per organization. The Administrator role is `is_system`: cannot be renamed, edited or deleted, and
  always resolves to every permission (including permissions added later), so it is not stored as rows.
- Editing roles needs `roles:manage`, which only Administrator holds by default. A user cannot change their own
  role.
- Authorization lives in the service layer and a `require_permission(...)` dependency. Not only in routers, so
  future background jobs cannot bypass it.
- Last-admin protection: demoting, suspending or deleting the last active Administrator is refused. It runs in
  one transaction that locks the organization's admin rows (`SELECT ... FOR UPDATE`), otherwise two admins
  removing each other at once can leave zero admins.
- A role in use (users or open invites) cannot be deleted. The error lists the count.

## 7. Multi-tenancy

- Every tenant table carries `organization_id`. Repository methods require an organization argument, and there
  is no unscoped `get(id)` for tenant data.
- Cross-organization access returns 404, not 403, so ids cannot be probed.
- Defense in depth: Postgres row level security keyed on a per-transaction setting (`app.org_id`). If a
  query forgets the filter, the database still refuses it. Support operations use a separate role that
  bypasses it. Treat this as part of the first release, because retrofitting it later is painful.
- A test per endpoint proves an admin of organization A gets 404 on organization B's ids.

## 8. Audit log

- Append-only. Enforce in the database (revoke UPDATE and DELETE for the app role, or a trigger), not by
  convention.
- Written in the same transaction as the change, so a rolled back change leaves no entry and a committed one
  always has one. Failed security events (bad login, bad token) are written on their own.
- Fields: actor, `actor_label` (survives user deletion), category, action, target type and id, detail, IP,
  request id, time. IP is taken only from a trusted proxy header (configured forwarded-allow-ips), otherwise
  anyone can forge it.
- Never store tokens, passwords, reset links or full request bodies.
- Reading is scoped to the caller's organization and needs `audit:view`. Paginated, capped at 100, export is
  streamed and capped.
- Retention is a setting. It is not deleted by the app.

## 9. Operational requirements

- Email sender is an interface with two backends: SMTP and console. SMTP is configured with `SMTP_HOST`,
  `SMTP_PORT`, `SMTP_SECURE`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM` (`SMTP_SECURE=true` means implicit TLS,
  normally port 465; otherwise STARTTLS, normally port 587). The console backend prints links, is used by
  tests and when SMTP is not configured locally, and is refused when `ENVIRONMENT=production`. Sending happens after commit and failures are logged and visible via "resend". If
  loss becomes unacceptable, move to a transactional outbox table and a worker (the interface does not change).
- Rate limiting covers login, forgot-password, accept-invite, invite create, and the support endpoint. Needs a
  shared store, so start with a Postgres table of window counters and move to Redis if it becomes hot.
- Logging: structured, never logs `Authorization`, cookies, tokens, passwords or email bodies. Request id on
  every line (already present).
- Security headers on all responses, HSTS in production, API docs off in production (already).
- Dependencies: `argon2-cffi`, `PyJWT`. Nothing unmaintained in the auth path.
- Schemas use `extra="forbid"` so unknown fields (`role`, `status`, `organization_id`) are errors, not ignored,
  and cannot be mass-assigned.
- Settings validation fails startup in production for: default secret, missing support key hash, console email
  backend, wildcard CORS.

## 10. Changes from the first sketch

| First sketch | Now | Why |
|---|---|---|
| Hard account lockout | Throttling by account+IP and IP | Lockout is a denial-of-service tool against admins |
| User row created as `invited` with null password | Created at accept; pending invites live in `invitations` | No half-created accounts, simpler states |
| No password reset | Required in phase 1 | Forgotten passwords are guaranteed |
| Token in invite link query | Token in URL fragment, POST body | Keeps it out of logs and Referer |
| Refresh rotation only | Rotation plus 10 s grace and family revoke | Two tabs would otherwise log the user out |
| Support API key only | Key id per operator, rotation, IP allowlist, idempotency, no token in response | Support must not be able to take over accounts |
| Filter by organization in each query | Repository-enforced plus row level security | One forgotten filter is a data breach |
| Permissions only in app code | Escalation rules and last-admin lock | Classic privilege and lock-out bugs |
| Audit as a plain table | Append-only in the DB, same transaction | A mutable audit log is not evidence |

Schema additions this implies: `refresh_tokens` gets `user_agent`, `ip`, `last_used_at`, `replaced_by` (for the
grace window); `users` gets `password_changed_at`; `audit_log` gets `target_type`, `target_id`, `request_id`;
a `password_reset_tokens` table (hashed token, user, expiry, used time); a `rate_limits` table; an
`idempotency_keys` table for the support endpoint.

## 11. Required tests (security suite, not only happy paths)

Invite: expired, reused, revoked, two simultaneous accepts (one wins). Refresh: reuse revokes the family,
two simultaneous refreshes both succeed within the grace window. Login: unknown email and wrong password are
indistinguishable in body and status, throttling works, suspended user cannot log in or use a still-valid access
token. Tenancy: cross-organization 404 on every endpoint, plus a row level security test that bypasses the
filter. Roles: cannot escalate, cannot remove the last admin (including concurrently), cannot edit the system
role. Support: wrong key, missing key, replayed idempotency key. Audit: entry exists for every action, cannot be
updated or deleted by the app role. Secrets: no response, log line or audit row contains a token or password.

## 12. Build order

1. Security core: settings validation, password hashing, JWT, rate limiting, email interface.
2. Organizations, users, roles, permission catalogue, row level security, audit table.
3. Login, refresh, logout, sessions, `me`.
4. Support registration endpoint and CLI.
5. Invitations, accept-invite, password reset.
6. Admin endpoints (users, roles, audit log), then connect the frontend.
7. Later: TOTP MFA for administrators, breached-password check, support IP allowlist.

## 13. Decisions

1. Refresh token travels in an `HttpOnly` cookie. Cookie flags and domain are settings (section 4), so moving
   between local, same-domain hosting and a different frontend domain needs no code change.
2. Email is SMTP, configured through the `SMTP_*` settings (section 9).
3. MFA is out of scope for now. Login is built so it can be added later.
4. Project-level access is out of scope. Access is controlled by roles and permissions only; every user sees
   all projects of their organization.
5. The support IP allowlist is out of scope for now (optional setting, off by default).
