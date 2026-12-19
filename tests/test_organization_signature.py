"""The authorised signatory's signature: upload, change, remove, who may read it, and the audit log.

Runs as the superuser and as a plain role, where row level security really applies.
"""

import base64
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fx
from tests.conftest import AppRole
from tests.finance_support import ACCOUNTS, ADMIN, BETA, PM, SALES, build, call, ok
from tests.test_organization_logo import PNG, padded, png, stored

world = fx.world
accounts = fx.accounts
api = fx.api
SIGNATURE = "/organization/signature"


@pytest.fixture
def files(client: AsyncClient, tmp_path: Path) -> Path:
    app = client._transport.app  # type: ignore[attr-defined]
    assert isinstance(app, FastAPI)
    app.state.settings = app.state.settings.model_copy(update={"storage_dir": str(tmp_path)})
    return tmp_path


async def put(
    api: AsyncClient,
    content: bytes | None = PNG,
    who: str = ADMIN,
    mime: str = "image/png",
    **form: str,
) -> Response:
    body: dict[str, Any] = {"data": {"name": "Ravi Kumar", "title": "Director"} | form}
    if content is not None:
        body["files"] = {"file": ("sign.png", content, mime)}
    return await call(api, "PUT", SIGNATURE, who, **body)


async def test_the_signature_is_saved_changed_and_removed(api: AsyncClient, files: Path) -> None:
    assert await ok(await call(api, "GET", SIGNATURE, ADMIN)) is None
    missing = await put(api, None)
    assert missing.status_code == 422
    assert "Choose an image" in missing.text

    assert (await put(api)).status_code == 204
    saved = await ok(await call(api, "GET", SIGNATURE, ADMIN))
    assert saved == {
        "data_url": "data:image/png;base64," + base64.b64encode(PNG).decode(),
        "width": 32,
        "height": 32,
        "name": "Ravi Kumar",
        "title": "Director",
    }

    # Only the details: the picture stays.
    assert (await put(api, None, name="  Asha Rao ", title="")).status_code == 204
    changed = await ok(await call(api, "GET", SIGNATURE, ADMIN))
    assert changed == saved | {"name": "Asha Rao", "title": None}

    # A new picture: the old file goes.
    assert (await put(api, png(40, 20))).status_code == 204
    replaced = await ok(await call(api, "GET", SIGNATURE, ADMIN))
    assert (replaced["width"], replaced["height"]) == (40, 20)
    assert len(stored(files)) == 1

    for _ in range(2):  # removing twice is safe
        assert (await call(api, "DELETE", SIGNATURE, ADMIN)).status_code == 204
    assert await ok(await call(api, "GET", SIGNATURE, ADMIN)) is None
    assert stored(files) == []

    log = await ok(await call(api, "GET", "/admin/audit-log?category=Organization&limit=100"))
    # (all rows share one transaction timestamp here, so their order is not asserted)
    assert sorted((e["action"], e["detail"]) for e in log["items"]) == [
        ("Signatory details changed", "Asha Rao"),
        ("Signature changed", "Ravi Kumar, Director"),
        ("Signature changed", "Ravi Kumar, Director"),
        ("Signature removed", "Ravi Kumar, Director"),
    ]


async def test_a_bad_file_or_name_is_refused(api: AsyncClient, files: Path) -> None:
    for response, status in (
        (await put(api, b"<svg></svg>"), 415),
        (await put(api, b"%PDF-1.4 not an image"), 415),
        (await put(api, padded(PNG, 1024 * 1024 + 1)), 413),
        (await put(api, png(8, 8)), 422),
        (await put(api, name="   "), 422),
        (await put(api, name="x" * 121), 422),
    ):
        assert response.status_code == status, response.text
    assert stored(files) == []


async def test_only_administrators_change_it_and_finance_reads_it(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, files: Path
) -> None:
    fin = await build(api, session, app_role)
    document = fin.path("/signature")
    assert await ok(await call(api, "GET", document, ACCOUNTS)) is None
    assert (await put(api)).status_code == 204

    for who in (ACCOUNTS, SALES):
        assert (await put(api, who=who)).status_code == 403
        assert (await call(api, "GET", SIGNATURE, who)).status_code == 403
        assert (await call(api, "DELETE", SIGNATURE, who)).status_code == 403
    assert (await ok(await call(api, "GET", document, ACCOUNTS)))["name"] == "Ravi Kumar"
    assert (await call(api, "GET", document, SALES)).status_code == 403

    # Managing roles is not enough: only the Administrator role itself.
    created = await call(
        api, "POST", "/admin/roles", ADMIN,
        json={"name": "Role editor", "permissions": ["roles:manage", "dashboard:view"]},
    )  # fmt: skip
    assert created.status_code == 201, created.text
    members = (await ok(await call(api, "GET", "/admin/users?limit=100", ADMIN)))["items"]
    pm_id = next(m["id"] for m in members if m["email"] == PM)
    moved = await call(
        api, "PATCH", f"/admin/users/{pm_id}", ADMIN, json={"role_id": created.json()["id"]}
    )
    assert moved.status_code == 200, moved.text
    assert (await put(api, who=PM)).status_code == 403
    assert (await call(api, "GET", SIGNATURE, PM)).status_code == 403
    assert (await call(api, "DELETE", SIGNATURE, PM)).status_code == 403

    # Another organization sees neither the signature nor the project.
    assert await ok(await call(api, "GET", SIGNATURE, BETA)) is None
    assert (await call(api, "GET", document, BETA)).status_code == 404


async def test_a_missing_file_prints_no_signature(api: AsyncClient, files: Path) -> None:
    assert (await put(api)).status_code == 204
    for path in stored(files):
        path.unlink()
    assert await ok(await call(api, "GET", SIGNATURE, ADMIN)) is None
