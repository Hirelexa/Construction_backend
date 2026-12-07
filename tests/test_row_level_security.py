"""Tenant isolation enforced by the database, not by the queries.

The test database user is a superuser, which bypasses row level security, so every test here
switches to a plain role (``app_role``). That is the only way these tests can fail when a
policy is wrong.
"""

import uuid
from dataclasses import dataclass

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.db.tenancy import bind_login_email, bind_tenant, clear_bindings
from app.modules.auth.models import (
    AuditLog,
    CustomRole,
    ModuleMembership,
    Organization,
    OrganizationModule,
    Role,
    RolePermission,
    User,
)
from app.modules.auth.service import AuditContext, IdentityService
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM


@dataclass
class Tenants:
    a: uuid.UUID
    b: uuid.UUID
    user_a: uuid.UUID
    user_b: uuid.UUID


@pytest.fixture
async def tenants(identity: IdentityService) -> Tenants:
    a = await identity.create_organization("Alpha Builders", SYSTEM)
    b = await identity.create_organization("Beta Builders", SYSTEM)
    user_a = await identity.create_user(
        a.id,
        role_name="Viewer",
        email="alice@alpha.test",
        name="Alice A",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    user_b = await identity.create_user(
        b.id,
        role_name="Viewer",
        email="bob@beta.test",
        name="Bob B",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    return Tenants(a.id, b.id, user_a.id, user_b.id)


async def count(session: AsyncSession, model: type) -> int:
    return await session.scalar(select(func.count()).select_from(model)) or 0


async def as_tenant(session: AsyncSession, app_role: AppRole, org: uuid.UUID | None) -> None:
    await clear_bindings(session)
    await app_role.on()
    if org is not None:
        await bind_tenant(session, org)


async def test_the_test_user_really_bypasses_rls_which_is_why_tests_switch_role(
    session: AsyncSession, tenants: Tenants
) -> None:
    await clear_bindings(session)
    assert await count(session, User) >= 2  # superuser sees every tenant


async def test_with_no_organization_bound_nothing_is_visible(
    session: AsyncSession, app_role: AppRole, tenants: Tenants
) -> None:
    await as_tenant(session, app_role, None)
    for model in (Organization, Role, RolePermission, User, AuditLog):
        assert await count(session, model) == 0, model.__name__


async def test_each_organization_sees_only_its_own_rows_even_without_a_filter(
    session: AsyncSession, app_role: AppRole, tenants: Tenants
) -> None:
    await as_tenant(session, app_role, tenants.a)
    # No WHERE clause anywhere: this is a query that "forgot" its organization filter.
    assert {u.email for u in (await session.scalars(select(User))).all()} == {"alice@alpha.test"}
    assert {o.id for o in (await session.scalars(select(Organization))).all()} == {tenants.a}
    roles = (await session.scalars(select(Role))).all()
    assert {r.organization_id for r in roles} == {tenants.a}
    assert len(roles) == 2  # Administrator and Member
    audit = (await session.scalars(select(AuditLog))).all()
    assert audit
    assert {e.organization_id for e in audit} == {tenants.a}


async def test_module_rows_follow_their_organization(
    session: AsyncSession, app_role: AppRole, tenants: Tenants
) -> None:
    await as_tenant(session, app_role, tenants.a)
    modules = (await session.scalars(select(OrganizationModule))).all()
    assert modules
    assert {m.organization_id for m in modules} == {tenants.a}
    memberships = (await session.scalars(select(ModuleMembership))).all()
    assert memberships
    assert {m.organization_id for m in memberships} == {tenants.a}


async def test_custom_roles_follow_their_organization(
    session: AsyncSession, app_role: AppRole, tenants: Tenants
) -> None:
    for org, label in ((tenants.a, "Alpha Clerk"), (tenants.b, "Beta Clerk")):
        session.add(CustomRole(organization_id=org, module_id="hrms", label=label, permissions=[]))
    await session.flush()
    await as_tenant(session, app_role, tenants.a)
    assert [r.label for r in (await session.scalars(select(CustomRole))).all()] == ["Alpha Clerk"]
    session.add(CustomRole(organization_id=tenants.b, module_id="hrms", label="Sneaky"))
    with pytest.raises(DBAPIError, match="row-level security"):
        await session.flush()


async def test_switching_organization_switches_what_is_visible(
    session: AsyncSession, app_role: AppRole, tenants: Tenants
) -> None:
    await as_tenant(session, app_role, tenants.a)
    assert {u.email for u in (await session.scalars(select(User))).all()} == {"alice@alpha.test"}
    await bind_tenant(session, tenants.b)
    assert {u.email for u in (await session.scalars(select(User))).all()} == {"bob@beta.test"}


async def test_another_organizations_row_cannot_be_fetched_by_id(
    session: AsyncSession, app_role: AppRole, tenants: Tenants
) -> None:
    await as_tenant(session, app_role, tenants.a)
    assert await session.scalar(select(User).where(User.id == tenants.user_b)) is None
    other_org = await session.scalar(select(Organization).where(Organization.id == tenants.b))
    assert other_org is None


async def test_another_organizations_rows_cannot_be_updated_or_deleted(
    session: AsyncSession, app_role: AppRole, tenants: Tenants
) -> None:
    await as_tenant(session, app_role, tenants.a)
    updated = await session.execute(
        text("update users set name = 'Hacked' where id = :id"), {"id": tenants.user_b}
    )
    deleted = await session.execute(
        text("delete from users where id = :id"), {"id": tenants.user_b}
    )
    assert (updated.rowcount, deleted.rowcount) == (0, 0)  # type: ignore[attr-defined]
    await app_role.off()
    assert await session.scalar(select(User.name).where(User.id == tenants.user_b)) == "Bob B"


async def test_a_user_cannot_be_created_in_another_organization(
    session: AsyncSession, app_role: AppRole, tenants: Tenants
) -> None:
    await as_tenant(session, app_role, tenants.a)
    role = (await session.scalars(select(Role).where(Role.name == "Member"))).one()
    session.add(
        User(
            organization_id=tenants.b,  # the other tenant
            role_id=role.id,
            email="mallory@beta.test",
            name="Mallory",
            password_hash="x",
        )
    )
    with pytest.raises(DBAPIError, match="row-level security"):
        await session.flush()


async def test_login_can_read_exactly_the_one_user_it_is_signing_in(
    session: AsyncSession, app_role: AppRole, tenants: Tenants, identity: IdentityService
) -> None:
    await as_tenant(session, app_role, None)  # anonymous: no organization known yet
    await bind_login_email(session, "alice@alpha.test")
    found = await identity.repo.find_user_for_login("alice@alpha.test")
    assert found is not None
    assert found.organization_id == tenants.a
    assert await count(session, User) == 1  # not "all users"
    assert await identity.repo.find_user_for_login("bob@beta.test") is None  # not another email


async def test_login_lookup_is_read_only(
    session: AsyncSession, app_role: AppRole, tenants: Tenants
) -> None:
    await as_tenant(session, app_role, None)
    await bind_login_email(session, "alice@alpha.test")
    updated = await session.execute(
        text("update users set name = 'x' where email = 'alice@alpha.test'")
    )
    assert updated.rowcount == 0  # type: ignore[attr-defined]


async def test_login_lookup_does_not_open_other_tables(
    session: AsyncSession, app_role: AppRole, tenants: Tenants
) -> None:
    await as_tenant(session, app_role, None)
    await bind_login_email(session, "alice@alpha.test")
    for model in (Organization, Role, RolePermission, AuditLog):
        assert await count(session, model) == 0, model.__name__


async def test_audit_entries_without_an_organization_can_be_written_but_not_read_back(
    session: AsyncSession, app_role: AppRole, tenants: Tenants, identity: IdentityService
) -> None:
    """A failed login for an email that does not exist has no organization to attach to."""
    await as_tenant(session, app_role, tenants.a)
    await identity.record_audit(
        AuditContext(actor_label="anonymous"),
        organization_id=None,
        category="Security",
        action="Failed sign-in",
    )
    visible = (
        await session.scalars(select(AuditLog).where(AuditLog.action == "Failed sign-in"))
    ).all()
    assert visible == []


async def test_audit_entries_cannot_be_written_for_another_organization(
    session: AsyncSession, app_role: AppRole, tenants: Tenants
) -> None:
    await as_tenant(session, app_role, tenants.a)
    session.add(
        AuditLog(
            organization_id=tenants.b, actor_label="x", category="Security", action="Forged entry"
        )
    )
    with pytest.raises(DBAPIError, match="row-level security"):
        await session.flush()


async def test_the_binding_survives_a_commit_because_services_commit_mid_request(
    engine: AsyncEngine,
) -> None:
    """``SET LOCAL`` ends with its transaction; the session hook must re-apply it on the next."""
    org = uuid.uuid4()
    async with AsyncSession(engine) as own:
        await bind_tenant(own, org)
        await own.commit()  # the transaction that held the setting ends here
        value = await own.scalar(text("select current_setting('app.org_id', true)"))
        assert value == str(org)
        await clear_bindings(own)
        await own.commit()
        assert await own.scalar(text("select app_org_id()")) is None
