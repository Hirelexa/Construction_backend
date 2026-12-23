# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""The planning hub: access, configuration, exceptions, audit and private files."""

import io
import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.files import TrustAllScanner
from app.core.storage import document_storage
from app.db.tenancy import clear_bindings
from app.modules.planhub.exceptions import raise_issue, resolve_issue
from app.modules.planhub.files import scan_pending
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, world  # noqa: F401  (fixtures)
from tests.sp_support import ADMIN, PM, VIEWER, call, key, minimal_xlsx, ok


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
    accounts: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncClient:
    inv._TOKENS.clear()
    monkeypatch.setattr(get_settings(), "storage_dir", str(tmp_path))
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


async def upload(
    api: AsyncClient, fin: fs.Fin, raw: bytes, purpose: str, who: str = ADMIN, name: str = "a.xlsx"
) -> Any:
    return await call(
        api,
        "POST",
        fin.path("/planning-files"),
        who,
        data={"purpose": purpose},
        files={"file": (name, io.BytesIO(raw), "application/octet-stream")},
        headers=key(),
    )


async def scan(session: AsyncSession, app_role: AppRole) -> None:
    async with inv.tamper(session, app_role):
        await scan_pending(session, document_storage(get_settings()), TrustAllScanner())


async def test_access_lists_what_the_caller_may_use(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    admin = await ok(await call(api, "GET", fin.path("/planning-access"), ADMIN))
    assert "sales_planning:approve" in admin["permissions"]
    assert {"sales_plans", "billing", "forecasts", "imports"} <= set(admin["available_features"])
    viewer = await ok(await call(api, "GET", fin.path("/planning-access"), VIEWER))
    assert viewer["permissions"]
    assert all(
        p.endswith(":view") or p == "fpna_access:all_departments" for p in viewer["permissions"]
    )
    assert "imports" not in viewer["available_features"]
    assert (await call(api, "GET", fin.path("/planning-access"), inv.BETA)).status_code == 404


async def test_configuration_defaults_then_versioned_updates(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    first = await ok(await call(api, "GET", fin.path("/planning-configuration"), VIEWER))
    assert (first["currency"], first["reserve"], first["version"]) == ("INR", "0.00", 1)
    assert [r["offset_days"] for r in first["reminder_rules"]] == [-7, -3, 0, 3, 7, 15, 30]
    body = {"reserve": "5000000.00", "grace_days": 3, "expected_version": 1}
    headers = {"Idempotency-Key": "config-key-0001"}
    saved = await call(
        api, "PATCH", fin.path("/planning-configuration"), ADMIN, json=body, headers=headers
    )
    assert saved.status_code == 200
    assert saved.json()["reserve"] == "5000000.00"
    assert saved.json()["version"] == 1  # the first save
    again = await call(
        api, "PATCH", fin.path("/planning-configuration"), ADMIN, json=body, headers=headers
    )
    assert again.json() == saved.json()
    stale = await call(
        api,
        "PATCH",
        fin.path("/planning-configuration"),
        ADMIN,
        json={"grace_days": 9, "expected_version": 5},
        headers=key(),
    )
    assert stale.status_code == 409
    nxt = await ok(
        await call(
            api,
            "PATCH",
            fin.path("/planning-configuration"),
            ADMIN,
            json={"grace_days": 9, "expected_version": 1},
            headers=key(),
        )
    )
    assert (nxt["version"], nxt["grace_days"], nxt["reserve"]) == (2, 9, "5000000.00")
    assert (
        await call(
            api, "PATCH", fin.path("/planning-configuration"), VIEWER, json=body, headers=key()
        )
    ).status_code == 403


async def test_one_open_item_per_problem_and_resolution_goes_through_the_source(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    source = uuid.uuid4()
    async with inv.tamper(session, app_role):
        for _ in range(3):  # the same problem reported again and again
            await raise_issue(
                session,
                organization_id=uuid.UUID(fin.org),
                project_id=uuid.UUID(fin.project),
                dedupe_key=f"reserve-breach:{source}",
                code="reserve_breach",
                message="Cash falls below the reserve in March.",
                severity="blocking",
                source_type="cashflow_forecast",
                source_id=source,
            )
    items = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"]
    assert len(items) == 1
    item = items[0]
    assert item["issue"]["code"] == "reserve_breach"
    owner = (await ok(await call(api, "GET", fin.path("/planning-access"), ADMIN)))["project_id"]
    assert owner == fin.project
    me = await sql_user(session, app_role, ADMIN)
    assigned = await ok(
        await call(
            api,
            "POST",
            fin.path(f"/planning-exceptions/{item['id']}/actions"),
            ADMIN,
            json={"action": "assign", "owner_id": me, "expected_version": item["version"]},
            headers=key(),
        )
    )
    assert (assigned["status"], assigned["owner_id"]) == ("assigned", me)
    stale = await call(
        api,
        "POST",
        fin.path(f"/planning-exceptions/{item['id']}/actions"),
        ADMIN,
        json={"action": "resolve", "reason": "fixed", "expected_version": item["version"]},
        headers=key(),
    )
    assert stale.status_code == 409
    async with inv.tamper(session, app_role):
        assert await resolve_issue(
            session,
            organization_id=uuid.UUID(fin.org),
            project_id=uuid.UUID(fin.project),
            dedupe_key=f"reserve-breach:{source}",
        )
    done = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"][0]
    assert done["status"] == "resolved"
    # The same problem coming back reopens the one item; it does not add another.
    async with inv.tamper(session, app_role):
        await raise_issue(
            session,
            organization_id=uuid.UUID(fin.org),
            project_id=uuid.UUID(fin.project),
            dedupe_key=f"reserve-breach:{source}",
            code="reserve_breach",
            message="Cash falls below the reserve again.",
            severity="blocking",
            source_type="cashflow_forecast",
            source_id=source,
        )
    again = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"]
    assert len(again) == 1
    assert again[0]["status"] == "assigned"
    assert again[0]["version"] > done["version"]


async def sql_user(session: AsyncSession, app_role: AppRole, email: str) -> str:
    async with inv.tamper(session, app_role):
        return str(
            await session.scalar(
                text(
                    "select u.id::text from users u join accounts a on a.id = u.account_id where a.email = :e"
                ),
                {"e": email},
            )
        )


async def test_files_are_scanned_scoped_and_downloaded_only_with_permission(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    book = minimal_xlsx([["Tower", "Units"], ["A", "2"]])
    made = await upload(api, fin, book, "import_xlsx")
    assert made.status_code == 201, made.text
    doc = made.json()
    assert doc["media_type"].endswith("spreadsheetml.sheet")
    # Not downloadable until it has been scanned.
    waiting = await call(
        api, "GET", fin.path(f"/planning-files/{doc['document_id']}/download"), ADMIN
    )
    assert waiting.status_code == 409
    await scan(session, app_role)
    got = await call(api, "GET", fin.path(f"/planning-files/{doc['document_id']}/download"), ADMIN)
    assert got.status_code == 200
    assert got.content == book
    assert got.headers["content-disposition"].startswith("attachment")
    assert got.headers["x-content-type-options"] == "nosniff"
    # Another organization and a user without the permission cannot read it.
    assert (
        await call(api, "GET", fin.path(f"/planning-files/{doc['document_id']}/download"), inv.BETA)
    ).status_code == 404
    assert (
        await call(api, "GET", fin.path(f"/planning-files/{doc['document_id']}/download"), VIEWER)
    ).status_code == 403


async def test_a_file_of_the_wrong_type_or_size_is_refused_and_a_retry_stores_one(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    assert (
        await upload(api, fin, png, "import_xlsx")
    ).status_code == 415  # a picture is no workbook
    assert (await upload(api, fin, b"just text", "payment_proof")).status_code == 415
    assert (await upload(api, fin, b"", "payment_proof")).status_code == 422
    huge = b"%PDF-" + b"0" * (11 * 1024 * 1024)
    assert (await upload(api, fin, huge, "payment_proof")).status_code in (413, 422)
    pdf = b"%PDF-1.4\n" + b"x" * 200
    headers = {"Idempotency-Key": "upload-key-0001"}

    async def send() -> Any:
        return await call(
            api,
            "POST",
            fin.path("/planning-files"),
            ADMIN,
            data={"purpose": "payment_proof"},
            files={"file": ("proof.pdf", io.BytesIO(pdf), "application/pdf")},
            headers=headers,
        )

    first, again = await send(), await send()
    assert first.status_code == again.status_code == 201
    assert first.json() == again.json()
    async with inv.tamper(session, app_role):
        stored = await session.scalar(text("select count(*) from planning_files"))
    assert stored == 1
    # A person without the evidence permission cannot add proof.
    assert (
        await upload(api, fin, pdf, "payment_proof", who=VIEWER, name="p.pdf")
    ).status_code == 403
    _ = PM
