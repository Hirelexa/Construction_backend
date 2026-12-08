"""Which modules a company has: seeding, enforcement, switching on and off (stories A-1 to A-6)."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.db.tenancy import bind_tenant, clear_bindings
from app.modules.auth.hrms_roles import HRMS_ROLE_KEYS
from app.modules.auth.models import ModuleRole
from app.modules.auth.service import IdentityService
from tests.hrms_support import sign_in
from tests.support import GOOD_PASSWORD, SYSTEM

ME = "/api/v1/auth/me"
TRADES = "/api/v1/hrms/workforce/trades"
CRM_ROUTE = f"/api/v1/projects/{uuid.uuid4()}/analytics/overview"


async def _company(identity: IdentityService, session: AsyncSession, **kw: object) -> uuid.UUID:
    org = await identity.create_organization("Solo Builders", SYSTEM, **kw)  # type: ignore[arg-type]
    await identity.create_user(
        org.id,
        role_name="Administrator",
        email="admin@solo.test",
        name="Solo Admin",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    await clear_bindings(session)
    return org.id


async def _role_keys(session: AsyncSession, org: uuid.UUID, module_id: str) -> list[str | None]:
    await bind_tenant(session, org)
    rows = await session.scalars(
        select(ModuleRole.key).where(
            ModuleRole.organization_id == org, ModuleRole.module_id == module_id
        )
    )
    keys = list(rows.all())
    await clear_bindings(session)
    return keys


async def test_a_company_gets_only_the_modules_it_has(
    identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session, modules=["hrms"])
    assert await _role_keys(session, org, "crm") == []
    keys = {k for k in await _role_keys(session, org, "hrms") if k}
    assert keys == set(HRMS_ROLE_KEYS)


async def test_unknown_or_empty_module_lists_are_refused(identity: IdentityService) -> None:
    with pytest.raises(UnprocessableError):
        await identity.create_organization("Bad Builders", SYSTEM, modules=["procurement"])
    with pytest.raises(UnprocessableError):
        await identity.create_organization("Empty Builders", SYSTEM, modules=[])


async def test_a_company_without_crm_is_refused_on_crm_routes_and_can_switch_it_back(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session, modules=["hrms"])
    client.headers.update(await sign_in(client, "admin@solo.test"))

    me = (await client.get(ME)).json()
    assert me["modules"] == ["hrms"]
    assert (await client.get(TRADES)).status_code == 200
    refused = await client.get(CRM_ROUTE)
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "module_not_enabled"

    # Support switches CRM on: roles are created once, however often it is switched on.
    await bind_tenant(session, org)
    assert await identity.enable_module(org, "crm", None) is True
    assert await identity.enable_module(org, "crm", None) is False
    await session.commit()
    await clear_bindings(session)
    await bind_tenant(session, org)
    names = (
        await session.scalars(
            select(ModuleRole.name).where(
                ModuleRole.organization_id == org, ModuleRole.module_id == "crm"
            )
        )
    ).all()
    assert len(names) == len(set(names)) > 0
    await clear_bindings(session)


async def test_suspending_a_module_blocks_everyone_and_enabling_restores_it(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    client.headers.update(await sign_in(client, "admin@solo.test"))
    assert (await client.get(TRADES)).status_code == 200

    await bind_tenant(session, org)
    assert await identity.suspend_module(org, "hrms") is True
    assert await identity.suspend_module(org, "hrms") is False
    await session.commit()
    await clear_bindings(session)

    blocked = await client.get(TRADES)
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "module_not_enabled"
    assert (await client.get(ME)).json()["modules"] == ["crm"]

    await bind_tenant(session, org)
    await identity.enable_module(org, "hrms", None)
    await session.commit()
    await clear_bindings(session)
    assert (await client.get(TRADES)).status_code == 200
    await bind_tenant(session, org)
    count = await session.scalar(
        select(func.count())
        .select_from(ModuleRole)
        .where(ModuleRole.organization_id == org, ModuleRole.key == "hr_manager")
    )
    assert count == 1
    await clear_bindings(session)


async def test_unknown_module_is_404_in_the_admin_api(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    await _company(identity, session)
    client.headers.update(await sign_in(client, "admin@solo.test"))
    assert (await client.get("/api/v1/admin/module-roles?module_id=procurement")).status_code == 404
    assert (await client.get("/api/v1/admin/module-roles?module_id=crm")).status_code == 200
