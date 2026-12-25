# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""The dedicated accounts and project access for the F03, F11, F17 and F18 acceptance fixtures: least
privilege, repeatable, and confined to the fixture projects. Synthetic data only."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenancy import bind_tenant
from app.modules.auth.permissions import MODULE_PERMISSIONS
from app.modules.auth.service import IdentityService
from scripts import fixture_accounts as fx
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, call, ok


def test_grants_are_real_keys_and_least_privilege() -> None:
    for item, keys in fx.GRANTS.items():
        assert set(keys) <= MODULE_PERMISSIONS, item
        assert len(set(keys)) == len(keys), item
        assert not any(k.endswith(":manage") for k in keys), item  # nobody administers policy
    assert not any(k.startswith("fpna_insight:") for k in fx.GRANTS["f18_denied"])
    assert {k for k in fx.GRANTS["f11"] if k.startswith("fpna_insight")} == set()
    assert {k for k in fx.GRANTS["f03"] if k.startswith("fpna_debt")} == set()
    assert {fx.email_of(i) for i in fx.GRANTS} == {
        "fixture.f03@synthetic.test",
        "fixture.f11@synthetic.test",
        "fixture.f17@synthetic.test",
        "fixture.f18@synthetic.test",
        "fixture.f18.denied@synthetic.test",
    }


async def test_accounts_are_created_once_and_membership_is_confined(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, identity: IdentityService
) -> None:
    for code in fx.PROJECTS:
        await ok(
            await call(
                api, "POST", "/projects", ADMIN, json={"code": code, "name": f"{code} synthetic"},
                headers={"Idempotency-Key": uuid.uuid4().hex},
            ),
            201,
        )  # fmt: skip
    other: dict[str, Any] = await ok(
        await call(
            api, "POST", "/projects", ADMIN, json={"code": "other-1", "name": "Unrelated synthetic"},
            headers={"Idempotency-Key": uuid.uuid4().hex},
        ),
        201,
    )  # fmt: skip
    creds: dict[str, dict[str, str]] = {}
    async with inv.tamper(session, app_role):
        org = await session.scalar(
            text("select id from organizations where name = 'Acme Builders'")
        )
        await bind_tenant(session, org)
        before = await fx.verify(session, org)
        added = await fx.apply(session, identity, org, creds)
        first = dict(creds)
        again = await fx.apply(session, identity, org, creds)
        rows = await fx.verify(session, org)
        users = await session.scalar(
            text("select count(*) from accounts where email like 'fixture.%@synthetic.test'")
        )
        roles = await session.scalar(
            text("select count(*) from module_roles where name like 'Acceptance Fixture %'")
        )
        stray = await session.scalar(
            text(
                "select count(*) from project_memberships m join accounts a on a.id = m.account_id where a.email like 'fixture.%' and m.project_id = :p"
            ),
            {"p": other["id"]},
        )
    assert any(not good for _, good in before)  # nothing exists yet: the check fails
    assert [name for name, good in rows if not good] == []
    assert added == 6  # one membership per item and project
    assert again == 0  # the re-run adds nothing
    assert creds == first  # no password was reissued
    assert users == 5
    assert roles == 5
    assert stray == 0  # the unrelated project was never touched
    assert set(creds) == {f"fixture_{i}" for i in fx.GRANTS}
