# Organization logo

Each organization (customer account) can have one company logo. It is shown in the app header for every user of
that organization. Code: `app/modules/auth/organization_logo.py` (rules), `logo_router.py` (HTTP),
`internal_router.py` (support), `app/core/images.py` (size from the header). Migration `0017`.

## Who can do what

| Who | What |
|---|---|
| Any signed-in user of the organization | Read the logo (`GET /api/v1/organization/logo`). |
| Administrator (`roles:manage`) | Set, replace or remove it (`PUT` / `DELETE` on the same URL). |
| Support operator (`X-Support-Key`) | Set or replace it when the organization is registered, or later. |

Another organization's logo is never reachable: the organization comes from the caller's token (or, for support, the
URL), and row level security backs it up in the database.

## The API

All under `/api/v1` unless noted. Errors use the normal envelope.

### `GET /organization/logo`
- 200 with the raw image bytes. `Content-Type` is `image/png` or `image/jpeg`.
- Headers: `X-Content-Type-Options: nosniff`, `Content-Disposition: inline`, `Cache-Control: private, no-cache`
  and a strong `ETag` that is the logo version in quotes, e.g. `"3"`.
- `If-None-Match` is honoured: a match (or `*`) returns 304 with the same headers and no body.
- A `?v=<n>` query is ignored; it only lets the frontend bust a cache.
- 404 when the organization has no logo.

### `PUT /organization/logo`
- Multipart form with one field, `file`. Needs `roles:manage` (403 otherwise).
- Returns 200 `{"logo_version": <int>}`.

### `DELETE /organization/logo`
- Needs `roles:manage`. Returns 204, also when there is no logo.

### `PUT /internal/v1/organizations/{organization_id}/logo` (support)
- Same body, same checks, same response. Authenticated with `X-Support-Key` (the same key as the other
  `/internal/v1` endpoints; not part of the public OpenAPI docs). 404 for an unknown organization.

### Session data
`organization.logo_version` is part of the organization in the responses of `POST /auth/login`, `POST /auth/refresh`
and `GET /auth/me`: `null` when there is no logo, otherwise the current version number.

## What is accepted

| Rule | Value | Refused with |
|---|---|---|
| Type | real PNG or JPEG, decided from the file's first bytes (never the name or the stated type) | 415 `unsupported_media_type` (SVG, GIF, WebP, PDF, text, ...) |
| Size | at most 2 MB (2 097 152 bytes) | 413 `payload_too_large` |
| Pixels | width and height each from 16 to 4000, read from the header without decoding | 422 `unprocessable` |
| Header | the PNG IHDR or a JPEG start-of-frame marker must be present and readable | 422 `unprocessable` |
| Empty file | | 422 `unprocessable` |

The whole multipart request is also bounded by the shared upload guard (about 10 MB), which answers 413 before the
body is read.

There is **no virus scan step** for logos. Only a file that really is a PNG or JPEG is accepted, it is never
interpreted by the server, and it is always served with its own type, `nosniff` and `inline`, so there is nothing for a
scanner to add. (Owner documents, which allow PDF, do go through the scanner.)

## Storage and the version

- The bytes go through `LocalStorage(settings.storage_dir)` under a server-made key `<organization id>/<random hex>`.
  The uploaded file name is never stored or used as a path.
- The organization row keeps `logo_key`, `logo_content_type`, `logo_version` and `logo_updated_at`.
- `logo_version` starts at 0, goes up by one on every change and on removal, and never goes back. Removing the logo
  shows `null` to clients but keeps the number, so an old cached copy can never look current again.
- Replacing: the new file is stored first; the old object is deleted only after the new logo is committed. If the
  database write fails the new file is deleted and the old logo stays. A failure to delete an old file is logged and
  ignored; it never fails the request (a stray file is harmless).
- Removing: the row is cleared and committed, then the object is deleted.
- Concurrent changes take turns (the organization row is locked), so versions are never skipped or repeated.

## Audit

Category `Organization`, in the organization's own audit log: "Company logo changed" (detail: type and pixel size,
for example `PNG, 256 x 256 px`) and "Company logo removed". The actor is the Administrator's name, or
`support:<key id>`. Removing when there is no logo writes nothing. No file names or bytes are logged.

## How the frontend should use it

1. After login, refresh or `/auth/me`, read `user.organization.logo_version`. `null` means show the default mark and
   do not call the endpoint.
2. Otherwise fetch `GET /api/v1/organization/logo` with the bearer token (an `<img src>` cannot send it, so fetch the
   bytes and use an object URL), and cache the result keyed by the version. Use the same version as a cache buster,
   `GET /organization/logo?v=<version>`.
3. When a new session reports the same version, reuse the cached image. When it differs, fetch again. The `ETag`
   and `If-None-Match` also work as usual; the server answers 304 when nothing changed.
4. After an Administrator changes or removes the logo, use the returned `logo_version` (or 204 meaning `null`) to
   update the header at once. Other users see it the next time their session data is loaded.
5. A 404 on `GET` means the logo was removed since the session data was read; fall back to the default mark.

## Downgrading the migration

`alembic downgrade 0016` drops the four columns and restores the older audit category list as `NOT VALID`: the audit
log is append-only, so entries already written with the category `Organization` stay, and the old list is enforced
for new entries only. Logo files already in the storage are left in place.
