"""The organization logo: upload, serve, replace, remove, limits, permissions and the audit trail.

Follows docs/ORGANIZATION_LOGO.md. Each test runs as the superuser and as a plain role, where row
level security really applies. Images are built here from a few bytes; no files are read.
"""

import hashlib
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.files import LocalStorage
from app.core.images import image_size
from app.db.tenancy import clear_bindings
from app.modules.auth.models import AUDIT_CATEGORIES
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import IdentityService
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM
from tests.test_flows_api import CSRF, cookie_of

ADMIN, SALES, VIEWER, BETA = inv.ADMIN, inv.SALES, inv.VIEWER, inv.BETA
call, ok = inv.call, inv.ok
LOGO = "/organization/logo"
SUPPORT_KEY = "test-support-key-0123456789"
SUPPORT = {"X-Support-Key": SUPPORT_KEY}
MB = 1024 * 1024


# --- tiny images ---------------------------------------------------------------------------------


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def png(width: int = 32, height: int = 32, shade: int = 0) -> bytes:
    """A real, decodable PNG (grey, 8 bit). ``shade`` makes two logos differ."""
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    rows = (b"\x00" + bytes([shade]) * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(rows))
        + _chunk(b"IEND", b"")
    )


def jpeg(width: int = 32, height: int = 32, *, marker: int = 0xC0, fill: bytes = b"") -> bytes:
    """A JPEG with a valid header (JFIF, frame, scan start). Only the header is read."""
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    frame = bytes([0xFF, marker]) + struct.pack(">HBHHB", 17, 8, height, width, 3)
    frame += b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    scan = b"\xff\xda" + struct.pack(">H", 12) + b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"
    return b"\xff\xd8" + app0 + fill + frame + scan + b"\x12\x34\x56" + b"\xff\xd9"


PNG = png()
JPEG = jpeg()


def padded(image: bytes, size: int) -> bytes:
    return image + b"\x00" * (size - len(image))


# --- the world ---------------------------------------------------------------------------------


@pytest.fixture
async def world(identity: IdentityService) -> None:
    acme = await identity.create_organization("Acme Builders", SYSTEM)
    beta = await identity.create_organization("Beta Builders", SYSTEM)
    for org, role, email in (
        (acme, "Administrator", ADMIN),
        (acme, "Sales executive", SALES),
        (acme, "Viewer", VIEWER),
        (beta, "Administrator", BETA),
    ):
        await identity.create_user(
            org.id, role_name=role, email=email, name=email.split("@")[0].title() + " Person",
            password=GOOD_PASSWORD, context=SYSTEM,
        )  # fmt: skip


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
    tmp_path: Path,
) -> AsyncClient:
    inv._TOKENS.clear()
    app = client._transport.app  # type: ignore[attr-defined]
    assert isinstance(app, FastAPI)
    digest = hashlib.sha256(SUPPORT_KEY.encode()).hexdigest()
    app.state.settings = app.state.settings.model_copy(
        update={"storage_dir": str(tmp_path), "support_key_hashes": [SecretStr(f"ops:{digest}")]}
    )
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


def stored(tmp_path: Path) -> list[Path]:
    return sorted(p for p in tmp_path.rglob("*") if p.is_file())


async def put(
    api: AsyncClient,
    content: bytes = PNG,
    who: str | None = ADMIN,
    name: str = "logo.png",
    mime: str = "image/png",
) -> Response:
    return await call(api, "PUT", LOGO, who, files={"file": (name, content, mime)})


async def organization_id(api: AsyncClient, who: str = ADMIN) -> str:
    return str((await ok(await call(api, "GET", "/auth/me", who)))["organization"]["id"])


async def put_support(
    api: AsyncClient,
    organization: str,
    content: bytes = PNG,
    headers: dict[str, str] | None = None,
) -> Response:
    api.cookies.clear()
    return await api.put(
        f"/internal/v1/organizations/{organization}/logo",
        files={"file": ("logo.png", content, "image/png")},
        headers=SUPPORT if headers is None else headers,
    )


async def audit_entries(api: AsyncClient) -> list[dict[str, Any]]:
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Organization&limit=100"))
    return list(log["items"])


# --- reading ---------------------------------------------------------------------------------


async def test_there_is_no_logo_until_one_is_uploaded(api: AsyncClient) -> None:
    for who in (ADMIN, VIEWER):
        response = await call(api, "GET", LOGO, who)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
    assert (await call(api, "GET", "/auth/me", ADMIN)).json()["organization"][
        "logo_version"
    ] is None


async def test_the_logo_is_served_as_uploaded_with_safe_headers(api: AsyncClient) -> None:
    assert (await ok(await put(api))) == {"logo_version": 1}
    for who in (ADMIN, VIEWER, SALES):
        response = await call(api, "GET", LOGO, who)
        assert response.status_code == 200
        assert response.content == PNG
        assert response.headers["content-type"] == "image/png"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-disposition"] == "inline"
        assert response.headers["cache-control"] == "private, no-cache"
        assert response.headers["etag"] == '"1"'


async def test_a_cache_buster_in_the_query_is_ignored(api: AsyncClient) -> None:
    await ok(await put(api))
    response = await call(api, "GET", f"{LOGO}?v=7", ADMIN)
    assert (response.status_code, response.content) == (200, PNG)
    assert response.headers["etag"] == '"1"'


async def test_a_matching_if_none_match_gets_304(api: AsyncClient) -> None:
    await ok(await put(api))
    for header in ('"1"', 'W/"1"', '"0", "1"', "*"):
        response = await call(api, "GET", LOGO, ADMIN, headers={"If-None-Match": header})
        assert response.status_code == 304, header
        assert response.content == b""
        assert response.headers["etag"] == '"1"'
        assert response.headers["cache-control"] == "private, no-cache"
    stale = await call(api, "GET", LOGO, ADMIN, headers={"If-None-Match": '"0"'})
    assert (stale.status_code, stale.content) == (200, PNG)
    await ok(await put(api, png(40, 40, shade=9)))  # a new version no longer matches
    changed = await call(api, "GET", LOGO, ADMIN, headers={"If-None-Match": '"1"'})
    assert (changed.status_code, changed.headers["etag"]) == (200, '"2"')


async def test_the_logo_needs_a_signed_in_user(api: AsyncClient) -> None:
    await ok(await put(api))
    assert (await call(api, "GET", LOGO, None)).status_code == 401
    assert (await put(api, who=None)).status_code == 401
    assert (await call(api, "DELETE", LOGO, None)).status_code == 401


async def test_another_organization_never_sees_the_logo(api: AsyncClient, tmp_path: Path) -> None:
    await ok(await put(api, png(32, 32, shade=1)))
    assert (await call(api, "GET", LOGO, BETA)).status_code == 404  # Beta has none of its own
    assert (await call(api, "GET", "/auth/me", BETA)).json()["organization"]["logo_version"] is None
    await ok(await put(api, png(48, 48, shade=2), who=BETA))
    theirs = await call(api, "GET", LOGO, BETA)
    mine = await call(api, "GET", LOGO, ADMIN)
    assert theirs.content == png(48, 48, shade=2)
    assert mine.content == png(32, 32, shade=1)
    assert len(stored(tmp_path)) == 2
    assert (await call(api, "DELETE", LOGO, BETA)).status_code == 204  # only Beta's goes
    assert (await call(api, "GET", LOGO, ADMIN)).content == png(32, 32, shade=1)


# --- who may change it --------------------------------------------------------------------------


@pytest.mark.parametrize("who", [VIEWER, SALES])
async def test_only_an_administrator_can_change_or_remove_the_logo(
    api: AsyncClient, tmp_path: Path, who: str
) -> None:
    await ok(await put(api))
    refused = await put(api, png(40, 40), who=who)
    assert refused.status_code == 403
    assert (await call(api, "DELETE", LOGO, who)).status_code == 403
    assert (await call(api, "GET", LOGO, who)).status_code == 200
    assert (await call(api, "GET", LOGO, who)).content == PNG  # untouched
    assert len(stored(tmp_path)) == 1


# --- what is accepted ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("image", "mime"),
    [
        (png(16, 16), "image/png"),
        (png(4000, 16), "image/png"),
        (jpeg(), "image/jpeg"),
        (jpeg(4000, 4000, marker=0xC2), "image/jpeg"),  # progressive
        (jpeg(64, 48, fill=b"\xff\xff"), "image/jpeg"),  # fill bytes before a marker
    ],
)
async def test_png_and_jpeg_are_accepted(api: AsyncClient, image: bytes, mime: str) -> None:
    # The stated type and name are ignored: a PNG sent as ".txt" with a JPEG header is still a PNG.
    assert (
        await put(api, image, name="whatever.txt", mime="application/x-wrong")
    ).status_code == 200
    response = await call(api, "GET", LOGO, ADMIN)
    assert (response.content, response.headers["content-type"]) == (image, mime)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"GIF89a" + b"\x01\x00\x01\x00" + b"\x00" * 20, id="gif"),
        pytest.param(b'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"/>', id="svg"),
        pytest.param(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n", id="pdf"),
        pytest.param(b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 30, id="webp"),
        pytest.param(b"just some text, not a picture", id="text"),
    ],
)
async def test_other_files_are_refused_even_when_named_png(
    api: AsyncClient, tmp_path: Path, content: bytes
) -> None:
    response = await put(api, content, name="logo.png", mime="image/png")
    assert response.status_code == 415
    assert response.json()["error"]["code"] == "unsupported_media_type"
    assert stored(tmp_path) == []
    assert (await call(api, "GET", LOGO, ADMIN)).status_code == 404


async def test_a_file_over_two_megabytes_is_refused(api: AsyncClient, tmp_path: Path) -> None:
    assert (await put(api, padded(PNG, 2 * MB))).status_code == 200  # exactly 2 MB is fine
    too_big = await put(api, padded(png(40, 40), 2 * MB + 1))
    assert too_big.status_code == 413
    assert too_big.json()["error"]["code"] == "payload_too_large"
    assert len(stored(tmp_path)) == 1  # the earlier logo stays
    assert (await put(api, padded(PNG, 11 * MB))).status_code == 413  # stopped by the upload guard


@pytest.mark.parametrize(
    "image",
    [
        pytest.param(png(15, 32), id="png-narrow"),
        pytest.param(png(32, 15), id="png-short"),
        pytest.param(png(4001, 32), id="png-wide"),
        pytest.param(png(32, 4001), id="png-tall"),
        pytest.param(jpeg(15, 32), id="jpeg-narrow"),
        pytest.param(jpeg(32, 4001), id="jpeg-tall"),
        pytest.param(jpeg(0, 0), id="jpeg-zero"),
        pytest.param(PNG[:20], id="png-truncated-in-ihdr"),
        pytest.param(PNG[:8], id="png-signature-only"),
        pytest.param(PNG[:8] + _chunk(b"IDAT", b"\x00" * 13) + PNG[8:], id="png-no-ihdr"),
        pytest.param(JPEG[:2] + b"\xff", id="jpeg-soi-only"),
        pytest.param(JPEG[:21], id="jpeg-cut-before-frame"),
        pytest.param(JPEG[:26], id="jpeg-cut-inside-frame"),
        pytest.param(JPEG[:2] + b"\xff\xda\x00\x02", id="jpeg-scan-before-frame"),
        pytest.param(JPEG[:3] + b"\xe0\x00\x04abzz not a marker", id="jpeg-garbage"),
        pytest.param(
            JPEG.replace(b"\xff\xc0\x00\x11", b"\xff\xc0\x00\x04", 1), id="jpeg-short-sof"
        ),
    ],
)
async def test_a_wrong_size_or_an_unreadable_header_is_refused(
    api: AsyncClient, tmp_path: Path, image: bytes
) -> None:
    response = await put(api, image, mime="image/jpeg" if image[:1] == b"\xff" else "image/png")
    assert response.status_code == 422
    assert stored(tmp_path) == []
    assert (await call(api, "GET", LOGO, ADMIN)).status_code == 404


async def test_an_empty_file_or_a_missing_file_part_is_refused(api: AsyncClient) -> None:
    assert (await put(api, b"")).status_code == 422
    assert (await call(api, "PUT", LOGO, ADMIN, data={"note": "x"})).status_code == 422


def test_the_header_reader_reads_sizes_without_decoding() -> None:
    assert image_size(png(123, 45), "image/png") == (123, 45)
    assert image_size(jpeg(123, 45), "image/jpeg") == (123, 45)
    assert image_size(jpeg(7, 9, marker=0xC1), "image/jpeg") == (7, 9)
    # DHT (0xC4) and DAC (0xCC) sit between the frame markers but are not frames.
    tables = b"\xff\xc4\x00\x03\x00" + b"\xff\xcc\x00\x03\x00"
    assert image_size(jpeg(11, 12, fill=tables), "image/jpeg") == (11, 12)


# --- replacing and removing ---------------------------------------------------------------------


async def test_replacing_the_logo_deletes_the_old_file_and_bumps_the_version(
    api: AsyncClient, tmp_path: Path
) -> None:
    assert (await ok(await put(api, png(32, 32, shade=1)))) == {"logo_version": 1}
    first = stored(tmp_path)
    assert len(first) == 1
    assert (await ok(await put(api, jpeg(40, 40)))) == {"logo_version": 2}
    second = stored(tmp_path)
    assert len(second) == 1
    assert second != first  # a new object under a new server-made key; the old one is gone
    response = await call(api, "GET", LOGO, VIEWER)
    assert (response.content, response.headers["etag"]) == (jpeg(40, 40), '"2"')
    # <organization id>/<32 hex>: the name never reaches the storage
    assert second[0].relative_to(tmp_path).parts[0] == await organization_id(api)
    assert (await ok(await put(api, png(32, 32, shade=3)))) == {"logo_version": 3}
    assert len(stored(tmp_path)) == 1


async def test_removing_the_logo_clears_it_and_the_version_still_goes_up(
    api: AsyncClient, tmp_path: Path
) -> None:
    await ok(await put(api))
    assert (await call(api, "GET", "/auth/me", ADMIN)).json()["organization"]["logo_version"] == 1
    removed = await call(api, "DELETE", LOGO, ADMIN)
    assert (removed.status_code, removed.content) == (204, b"")
    assert (await call(api, "GET", LOGO, VIEWER)).status_code == 404
    assert (await call(api, "GET", "/auth/me", ADMIN)).json()["organization"][
        "logo_version"
    ] is None
    assert stored(tmp_path) == []
    # Removing again is a no-op: still 204, and it is not audited a second time.
    assert (await call(api, "DELETE", LOGO, ADMIN)).status_code == 204
    # The version never goes back, so an old cached copy can never look current again.
    assert (await ok(await put(api, png(40, 40)))) == {"logo_version": 3}
    assert (await call(api, "GET", "/auth/me", ADMIN)).json()["organization"]["logo_version"] == 3


async def test_removing_when_there_is_no_logo_is_a_204(api: AsyncClient) -> None:
    assert (await call(api, "DELETE", LOGO, ADMIN)).status_code == 204
    assert await audit_entries(api) == []


async def test_a_file_that_cannot_be_deleted_does_not_fail_the_request(
    api: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await ok(await put(api, png(32, 32, shade=1)))

    async def broken(self: LocalStorage, key: str) -> None:
        raise OSError("disk says no")

    monkeypatch.setattr(LocalStorage, "delete", broken)
    assert (await ok(await put(api, png(40, 40, shade=2)))) == {"logo_version": 2}
    assert (await call(api, "DELETE", LOGO, ADMIN)).status_code == 204
    assert (await call(api, "GET", LOGO, ADMIN)).status_code == 404
    assert len(stored(tmp_path)) == 2  # both old files were left behind, nothing else broke


async def test_a_failure_while_saving_keeps_the_old_logo_and_removes_the_new_file(
    api: AsyncClient, session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await ok(await put(api))
    before = stored(tmp_path)

    async def broken(self: AuthRepository, **values: object) -> None:
        raise RuntimeError("the audit write failed")

    monkeypatch.setattr(AuthRepository, "add_audit", broken)
    assert (await put(api, png(40, 40))).status_code == 500
    await session.rollback()  # the shared test session keeps the failed transaction otherwise
    monkeypatch.undo()
    assert stored(tmp_path) == before
    after = await call(api, "GET", LOGO, ADMIN)
    assert (after.content, after.headers["etag"]) == (PNG, '"1"')


# --- session data -------------------------------------------------------------------------------


async def test_login_refresh_and_me_carry_the_logo_version(api: AsyncClient) -> None:
    api.cookies.clear()
    login = await api.post("/api/v1/auth/login", json={"email": ADMIN, "password": GOOD_PASSWORD})
    assert login.json()["user"]["organization"]["logo_version"] is None
    await ok(await put(api))
    await ok(await put(api, png(40, 40)))

    api.cookies.clear()
    login = await api.post("/api/v1/auth/login", json={"email": ADMIN, "password": GOOD_PASSWORD})
    assert login.status_code == 200
    assert login.json()["user"]["organization"]["logo_version"] == 2
    cookie = cookie_of(login)
    token = login.json()["access_token"]

    api.cookies.clear()
    me = await api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.json()["organization"]["logo_version"] == 2

    refreshed = await api.post(
        "/api/v1/auth/refresh", headers={**CSRF, "Cookie": f"refresh_token={cookie}"}
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["user"]["organization"]["logo_version"] == 2

    await call(api, "DELETE", LOGO, ADMIN)
    api.cookies.clear()
    again = await api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert again.json()["organization"]["logo_version"] is None


# --- the audit trail ----------------------------------------------------------------------------


async def test_changes_are_audited_without_names_or_bytes(api: AsyncClient) -> None:
    assert "Organization" in AUDIT_CATEGORIES
    await ok(await put(api, PNG, name="Secret Plans (final).png"))
    await ok(await put(api, JPEG, name="other.jpg", mime="image/jpeg"))
    await call(api, "DELETE", LOGO, ADMIN)
    await call(api, "DELETE", LOGO, ADMIN)  # nothing to remove: not audited

    entries = await audit_entries(api)
    # (all rows share one transaction timestamp here, so their order is not asserted)
    assert sorted(e["action"] for e in entries) == [
        "Company logo changed",
        "Company logo changed",
        "Company logo removed",
    ]
    assert {e["category"] for e in entries} == {"Organization"}
    assert {e["actor_label"] for e in entries} == {"Admin Person"}
    text = str(entries)
    for forbidden in ("Secret", "final", "other.jpg", "logo.png", "PNG\\r", "JFIF", "x89"):
        assert forbidden not in text, forbidden
    assert len(text) < 2000
    # Another organization does not see these entries.
    assert (await call(api, "GET", "/admin/audit-log?category=Organization", BETA)).json()[
        "items"
    ] == []
    # The category can be filtered like any other.
    assert (await call(api, "GET", "/admin/audit-log?category=Gossip", ADMIN)).status_code == 422


# --- support ------------------------------------------------------------------------------------


async def test_support_can_set_the_logo_of_an_organization(api: AsyncClient) -> None:
    org = await organization_id(api)
    assert (await ok(await put_support(api, org))) == {"logo_version": 1}
    assert (await call(api, "GET", LOGO, VIEWER)).content == PNG
    assert (await ok(await put_support(api, org, jpeg(40, 40)))) == {"logo_version": 2}
    assert (await call(api, "GET", LOGO, ADMIN)).content == jpeg(40, 40)
    assert (await call(api, "GET", "/auth/me", ADMIN)).json()["organization"]["logo_version"] == 2
    entries = await audit_entries(api)
    assert [(e["action"], e["actor_label"]) for e in entries] == [
        ("Company logo changed", "support:ops"),
        ("Company logo changed", "support:ops"),
    ]


@pytest.mark.parametrize("headers", [{}, {"X-Support-Key": "wrong-key"}, {"X-Support-Key": ""}])
async def test_support_needs_the_support_key(
    api: AsyncClient, tmp_path: Path, headers: dict[str, str]
) -> None:
    org = await organization_id(api)
    response = await put_support(api, org, headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_support_key"
    assert stored(tmp_path) == []
    # An Administrator's own token is not a support key either.
    token = await inv.token_for(api, ADMIN)
    as_admin = await put_support(api, org, headers={"Authorization": f"Bearer {token}"})
    assert as_admin.status_code == 401
    assert (await call(api, "GET", LOGO, ADMIN)).status_code == 404


async def test_support_gets_404_for_an_unknown_organization(api: AsyncClient) -> None:
    response = await put_support(api, "5a1a2f9e-0c1f-4d5c-9d38-2f8f3b1f0a11")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert (await put_support(api, "not-a-uuid")).status_code == 422


async def test_support_uploads_follow_the_same_rules(api: AsyncClient, tmp_path: Path) -> None:
    org = await organization_id(api)
    assert (await put_support(api, org, b"GIF89a" + b"\x00" * 30)).status_code == 415
    assert (await put_support(api, org, png(15, 15))).status_code == 422
    assert (await put_support(api, org, padded(PNG, 2 * MB + 1))).status_code == 413
    assert stored(tmp_path) == []


async def test_the_support_endpoint_is_hidden_from_the_api_docs(api: AsyncClient) -> None:
    assert "/internal/" not in (await api.get("/openapi.json")).text
    assert "/organization/logo" in (await api.get("/openapi.json")).text


async def test_admin_can_update_organization_name(api: AsyncClient) -> None:
    response = await call(api, "PATCH", "/organization", ADMIN, json={"name": "  Hirelexa Group  "})
    assert response.status_code == 200
    assert response.json()["name"] == "Hirelexa Group"
    assert (await call(api, "GET", "/auth/me", ADMIN)).json()["organization"][
        "name"
    ] == "Hirelexa Group"

    audit = (await call(api, "GET", "/admin/audit-log", ADMIN)).json()["items"]
    assert any(item["action"] == "Organization name changed" for item in audit)


@pytest.mark.parametrize("who", [VIEWER, SALES])
async def test_non_admin_cannot_update_organization_name(api: AsyncClient, who: str) -> None:
    response = await call(api, "PATCH", "/organization", who, json={"name": "Not Allowed"})
    assert response.status_code == 403


async def test_blank_organization_name_is_rejected(api: AsyncClient) -> None:
    response = await call(api, "PATCH", "/organization", ADMIN, json={"name": "   "})
    assert response.status_code == 422
