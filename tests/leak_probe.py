"""Run in a fresh process by ``test_resources.py`` so no other test's objects can mask a leak.

Drives real traffic (reads and a create/delete write cycle) through the real app, then checks that
nothing was left behind. Exits non-zero with the reason when something leaks.
"""

import asyncio
import gc
import os
import sys
import tempfile
import tracemalloc
import uuid
from collections.abc import AsyncIterator
from tracemalloc import Snapshot

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.core.clock import today_in
from app.core.config import get_settings
from app.core.security.passwords import PasswordService
from app.db.session import get_session
from app.db.tenancy import bind_tenant
from app.main import create_app
from app.modules.auth.service import AuditContext, IdentityService

PASSWORD = "correct horse battery staple"

WARMUP_ROUNDS = 20
MEASURED_ROUNDS = 120
MAX_GROWTH_BYTES = 1_000_000  # steady state must not keep growing with request count


def live(kind: type) -> int:
    gc.collect()
    return sum(1 for obj in gc.get_objects() if isinstance(obj, kind))


PDF = b"%PDF-1.4 probe %%EOF"


async def one_round(
    http: AsyncClient, inventory: str, unit_id: str, customer: str, source_id: str
) -> None:
    assert (await http.get("/health/ready")).status_code == 200
    assert (await http.get("/api/v1/projects")).status_code == 200
    assert (await http.get("/api/v1/projects/not-a-uuid")).status_code == 422
    assert (await http.get("/api/v1/auth/me")).status_code == 200
    created = await http.post("/api/v1/projects", json={"code": "leak-probe", "name": "Leak probe"})
    assert created.status_code == 201
    assert (await http.delete(f"/api/v1/projects/{created.json()['id']}")).status_code == 204
    # the inventory read endpoints (docs/INVENTORY_REQUIREMENTS.md section 11)
    assert (await http.get(f"{inventory}/structure")).status_code == 200
    assert (await http.get(f"{inventory}/units", params={"limit": 20})).status_code == 200
    grid = await http.get(f"{inventory}/units", params={"view": "grid", "limit": 1000})
    assert grid.status_code == 200
    assert (await http.get(f"{inventory}/units/stats")).status_code == 200
    assert (
        await http.get(f"{inventory}/units/{unit_id}", params={"include": "history"})
    ).is_success
    assert (await http.get(f"{inventory}/parking-slots")).status_code == 200
    # the leads and sales read endpoints (docs/LEADS_REQUIREMENTS.md section 13, docs/SALES_REQUIREMENTS.md section 10)
    assert (await http.get("/api/v1/lead-sources")).status_code == 200
    for tail in (
        "/leads",
        "/leads/stats",
        "/lead-sources/rules",
        "/opportunities",
        "/opportunities/stats",
        "/site-visits",
        "/cost-sheets",
        "/bookings",
        "/bookings/stats",
    ):
        assert (await http.get(f"{inventory}{tail}")).status_code == 200, tail
    assert (await http.get(f"{inventory}/opportunities", params={"view": "board"})).is_success
    # the owners list and upload paths (docs/OWNERS_REQUIREMENTS.md section 11)
    assert (await http.get("/api/v1/customers", params={"limit": 100})).status_code == 200
    assert (await http.get("/api/v1/customers/stats")).status_code == 200
    assert (await http.get(f"{inventory}/owner-bookings", params={"limit": 100})).status_code == 200
    uploaded = await http.post(
        "/api/v1/documents",
        files={"file": ("probe.pdf", PDF, "application/pdf")},
        data={"doc_type": "kyc_other", "customer_id": customer},
    )
    assert uploaded.status_code == 201, uploaded.text
    assert (await http.delete(f"/api/v1/documents/{uploaded.json()['id']}")).status_code == 204
    # the partner list, its filters and the download (docs/PARTNERS_REQUIREMENTS.md section 10)
    listed = await http.get("/api/v1/partners", params={"rows": 100, "q": "probe"})
    assert listed.status_code == 200
    assert (await http.get("/api/v1/partners/facets")).status_code == 200
    assert (await http.get("/api/v1/partners/export")).status_code == 200
    assert (await http.get(f"{inventory}/commission-rules")).status_code == 200
    # the marketing endpoints (docs/MARKETING_REQUIREMENTS.md section 10): the summary, the log and an upload
    marketing = f"{inventory}/marketing"
    assert (
        await http.get(f"{marketing}/summary", params={"compare": "previous"})
    ).status_code == 200
    assert (await http.get(f"{marketing}/spend", params={"limit": 20})).status_code == 200
    spend = await http.post(
        f"{marketing}/spend",
        json={
            "source_id": source_id,
            "spend_date": str(today_in("Asia/Kolkata")),
            "amount": "10.00",
        },
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )
    assert spend.status_code == 201, spend.text
    upload = await http.post(
        f"{marketing}/spend/{spend.json()['id']}/attachments",
        content=b"%PDF-1.4 probe",
        headers={"Content-Type": "application/pdf", "X-File-Name": "probe.pdf"},
    )
    assert upload.status_code == 201, upload.text
    assert (await http.get(f"{marketing}/spend/export")).status_code == 200


async def seed_inventory(http: AsyncClient) -> tuple[str, str]:
    """A project with one tower, one type, one flat and one bay. Returns its URL prefix and the flat."""
    project = await http.post("/api/v1/projects", json={"code": "inv-probe", "name": "Inventory"})
    assert project.status_code == 201, project.text
    base = f"/api/v1/projects/{project.json()['id']}"
    tower = await http.post(f"{base}/towers", json={"name": "A", "floors": 5})
    kind = await http.post(f"{base}/unit-types", json={"name": "2 BHK", "bedrooms": 2})
    area = await http.post(f"{base}/parking-areas", json={"name": "Basement 1"})
    unit = await http.post(
        f"{base}/units",
        json={
            "tower_id": tower.json()["id"], "unit_type_id": kind.json()["id"], "number": "A-0101",
            "floor": 1, "position": 1, "facing": "East", "carpet_area": "900.00",
            "saleable_area": "1100.00", "base_rate": "6000.00",
        },
    )  # fmt: skip
    assert unit.status_code == 201, unit.text
    slot = await http.post(
        f"{base}/parking-slots", json={"area_id": area.json()["id"], "bay_number": 1}
    )
    assert slot.status_code == 201, slot.text
    return base, unit.json()["id"]


async def seed_and_sign_in(http: AsyncClient, connection: AsyncConnection) -> None:
    """One organization and Administrator, all inside the probe's own rolled-back transaction."""
    async with AsyncSession(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as session:
        identity = IdentityService(
            session, PasswordService(time_cost=1, memory_kib=1024, parallelism=1)
        )
        context = AuditContext(actor_label="leak-probe")
        organization = await identity.create_organization("Leak Probe Builders", context)
        await identity.create_user(
            organization.id, role_name="Administrator", email="probe@probe.test",
            name="Probe", password=PASSWORD, context=context,
        )  # fmt: skip
    login = await http.post(
        "/api/v1/auth/login", json={"email": "probe@probe.test", "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    http.headers["Authorization"] = f"Bearer {login.json()['access_token']}"


async def seed_source(connection: AsyncConnection) -> str:
    """One lead source for the probe's organization (there is no API for sources yet)."""
    async with AsyncSession(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as session:
        organization = await session.scalar(
            text("select id from organizations where name = 'Leak Probe Builders'")
        )
        await bind_tenant(session, organization)
        source = await session.scalar(
            text(
                "insert into lead_sources (organization_id, name, kind) "
                "values (:o, 'Probe channel', 'digital') returning id::text"
            ),
            {"o": organization},
        )
        await session.commit()
    return str(source)


async def drive(app: FastAPI, engine: AsyncEngine) -> tuple[Snapshot, Snapshot]:
    """Send the traffic. Everything it opens is a local, so nothing outlives the call."""
    # Requests share one connection inside a transaction that is rolled back at the end, so the
    # probe leaves nothing in the database (the audit log cannot be deleted from).
    async with engine.connect() as connection:
        outer = await connection.begin()

        # FastAPI may keep the override function alive after the run, so it reaches the connection
        # through this holder, which is emptied below, rather than closing over it.
        holder: dict[str, AsyncConnection] = {"connection": connection}

        async def probe_session() -> AsyncIterator[AsyncSession]:
            async with AsyncSession(
                bind=holder["connection"],
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            ) as session:
                yield session

        app.dependency_overrides[get_session] = probe_session
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://probe") as http:
            await seed_and_sign_in(http, connection)
            inventory, unit_id = await seed_inventory(http)
            customer = await http.post(
                "/api/v1/customers", json={"full_name": "Probe Owner", "phone": "9876543210"}
            )
            assert customer.status_code == 201, customer.text
            owner = customer.json()["id"]
            source_id = await seed_source(connection)
            for _ in range(WARMUP_ROUNDS):
                await one_round(http, inventory, unit_id, owner, source_id)
            gc.collect()
            tracemalloc.start()
            before = tracemalloc.take_snapshot()
            for _ in range(MEASURED_ROUNDS):
                await one_round(http, inventory, unit_id, owner, source_id)
            gc.collect()
            after = tracemalloc.take_snapshot()
            tracemalloc.stop()
        await outer.rollback()
    holder.clear()
    app.dependency_overrides.clear()
    return before, after


async def main() -> list[str]:
    problems: list[str] = []
    # Uploaded files (owner documents, spend attachments) go to folders that are removed
    # afterwards, never the real storage.
    with tempfile.TemporaryDirectory() as documents, tempfile.TemporaryDirectory() as files:
        os.environ["STORAGE_DIR"] = documents
        os.environ["MARKETING_STORAGE_DIR"] = files
        get_settings.cache_clear()
        problems += await probe()
    return problems


async def probe() -> list[str]:
    problems: list[str] = []
    app = create_app(get_settings())
    async with app.router.lifespan_context(app):
        engine: AsyncEngine = app.state.engine
        before, after = await drive(app, engine)

        growth = sum(stat.size_diff for stat in after.compare_to(before, "filename"))
        if growth > MAX_GROWTH_BYTES:
            top = after.compare_to(before, "lineno")[:5]
            problems.append(f"memory grew {growth} bytes over {MEASURED_ROUNDS} rounds: {top}")
        if engine.pool.checkedout() != 0:  # type: ignore[attr-defined]
            problems.append(f"{engine.pool.checkedout()} connections still checked out")  # type: ignore[attr-defined]
        if (sessions := live(AsyncSession)) != 0:
            problems.append(f"{sessions} AsyncSession objects still alive")
        if (connections := live(AsyncConnection)) != 0:
            problems.append(f"{connections} AsyncConnection objects still alive")

    stray = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if stray:
        problems.append(f"{len(stray)} asyncio tasks still pending: {stray}")
    print(f"growth={growth} bytes over {MEASURED_ROUNDS} rounds")  # noqa: T201
    return problems


if __name__ == "__main__":
    failures = asyncio.run(main())
    for failure in failures:
        print(f"LEAK: {failure}", file=sys.stderr)  # noqa: T201
    sys.exit(1 if failures else 0)
