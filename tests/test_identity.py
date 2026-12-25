import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError
from app.core.security.passwords import PasswordPolicyError, PasswordService
from app.modules.auth.hrms_roles import HRMS_DEFAULT_ROLES
from app.modules.auth.models import (
    AuditLog,
    ModuleRole,
    ModuleRolePermission,
    OrganizationModule,
    Role,
    User,
)
from app.modules.auth.permissions import ADMINISTRATOR, DEFAULT_ROLES
from app.modules.auth.service import IdentityService, slugify
from tests.support import GOOD_PASSWORD, SYSTEM


async def make_user(identity: IdentityService, org_id: object, email: str, role: str = "Viewer"):  # type: ignore[no-untyped-def]
    return await identity.create_user(
        org_id,  # type: ignore[arg-type]
        role_name=role,
        email=email,
        name="Test Person",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )


def test_slugify() -> None:
    assert slugify("Hirelexa Constructions, Pvt. Ltd.") == "hirelexa-constructions-pvt-ltd"
    assert slugify("  --  ") == "organization"
    assert len(slugify("x" * 500)) == 80


@pytest.mark.shipped_viewer
async def test_new_organization_gets_the_default_roles(
    identity: IdentityService, session: AsyncSession
) -> None:
    org = await identity.create_organization("Acme Builders", SYSTEM)
    assert org.slug == "acme-builders"
    assert org.status == "active"
    roles = {r.name: r for r in await identity.repo.list_roles(org.id)}
    assert set(roles) == {d.name for d in DEFAULT_ROLES}
    assert roles[ADMINISTRATOR].is_system
    assert roles[ADMINISTRATOR].permissions == []  # resolved in code, so nothing is stored
    for default in DEFAULT_ROLES:
        stored = {p.permission for p in roles[default.name].permissions}
        assert stored == set(default.permissions), default.name
    assert not any(r.is_system for name, r in roles.items() if name != ADMINISTRATOR)
    action = await session.scalar(select(AuditLog.action).where(AuditLog.organization_id == org.id))
    assert action == "Created organization"


async def test_new_organization_gets_entitlements_and_hrms_default_roles(
    identity: IdentityService, session: AsyncSession
) -> None:
    org = await identity.create_organization("HRMS Foundation Builders", SYSTEM)

    modules = set(
        (
            await session.scalars(
                select(OrganizationModule.module_id).where(
                    OrganizationModule.organization_id == org.id
                )
            )
        ).all()
    )
    assert modules == {"crm", "hrms"}

    roles = list(
        (
            await session.scalars(
                select(ModuleRole).where(
                    ModuleRole.organization_id == org.id,
                    ModuleRole.module_id == "hrms",
                    ModuleRole.key.is_not(None),
                )
            )
        ).all()
    )
    assert {role.key for role in roles} == {default.key for default in HRMS_DEFAULT_ROLES}
    for default in HRMS_DEFAULT_ROLES:
        role = next(role for role in roles if role.key == default.key)
        assert role.name == default.name
        assert role.is_default
        permissions = set(
            (
                await session.scalars(
                    select(ModuleRolePermission.permission).where(
                        ModuleRolePermission.role_id == role.id
                    )
                )
            ).all()
        )
        assert permissions == default.permissions


async def test_organization_names_must_be_unique(identity: IdentityService) -> None:
    await identity.create_organization("Acme Builders", SYSTEM)
    with pytest.raises(ConflictError):
        await identity.create_organization("ACME  builders", SYSTEM)


async def test_create_user_hashes_the_password_and_normalises_the_email(
    identity: IdentityService, passwords: PasswordService
) -> None:
    org = await identity.create_organization("Acme Builders", SYSTEM)
    user = await identity.create_user(
        org.id,
        role_name=ADMINISTRATOR,
        email="  Praveena@Example.COM ",
        name=" Praveena K ",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    assert user.email == "praveena@example.com"
    assert user.name == "Praveena K"
    assert user.status == "active"
    assert user.password_hash.startswith("$argon2id$")
    assert GOOD_PASSWORD not in user.password_hash
    assert passwords.verify(GOOD_PASSWORD, user.password_hash)
    assert user.role.name == ADMINISTRATOR


async def test_create_user_rejects_a_weak_password_without_creating_anything(
    identity: IdentityService, session: AsyncSession
) -> None:
    org = await identity.create_organization("Acme Builders", SYSTEM)
    with pytest.raises(PasswordPolicyError):
        await identity.create_user(
            org.id,
            role_name="Viewer",
            email="a@b.test",
            name="A B",
            password="password1234",
            context=SYSTEM,
        )
    assert await session.scalar(select(User).where(User.email == "a@b.test")) is None


async def test_the_same_email_in_another_organization_joins_one_account_ignoring_case(
    identity: IdentityService, session: AsyncSession
) -> None:
    """Scoped access: an email is one global account that can belong to many organizations."""
    first = await identity.create_organization("Acme Builders", SYSTEM)
    second = await identity.create_organization("Other Builders", SYSTEM)
    original = await make_user(identity, first.id, "dup@example.com")
    joined = await make_user(identity, second.id, "DUP@example.com")
    assert joined.email == "dup@example.com"
    assert joined.account_id == original.account_id
    assert joined.organization_id == second.id
    assert joined.id != original.id


async def test_the_same_email_cannot_be_added_twice_to_one_organization_as_a_new_user(
    identity: IdentityService,
) -> None:
    org = await identity.create_organization("Acme Builders", SYSTEM)
    first = await make_user(identity, org.id, "dup@example.com")
    again = await make_user(identity, org.id, "DUP@example.com")
    assert again.id == first.id  # the existing member is updated, never duplicated


async def test_create_user_with_an_unknown_role_is_not_found(identity: IdentityService) -> None:
    org = await identity.create_organization("Acme Builders", SYSTEM)
    with pytest.raises(NotFoundError):
        await make_user(identity, org.id, "a@b.test", role="Wizard")


async def test_a_role_cannot_be_reached_from_another_organization(
    identity: IdentityService,
) -> None:
    first = await identity.create_organization("Acme Builders", SYSTEM)
    second = await identity.create_organization("Other Builders", SYSTEM)
    foreign = await identity.repo.get_role_by_name(second.id, "Viewer")
    assert foreign is not None
    assert await identity.repo.get_role(first.id, foreign.id) is None


async def test_creating_a_user_writes_an_audit_entry_without_the_password(
    identity: IdentityService, session: AsyncSession
) -> None:
    org = await identity.create_organization("Acme Builders", SYSTEM)
    await make_user(identity, org.id, "a@b.test")
    entry = (await session.scalars(select(AuditLog).where(AuditLog.action == "Created user"))).one()
    assert (entry.category, entry.actor_label) == ("Users", "support:test")
    assert entry.target_type == "user"
    assert entry.detail == "a@b.test"
    dump = " ".join(str(v) for v in vars(entry).values())
    assert GOOD_PASSWORD not in dump
    assert "argon2" not in dump


@pytest.mark.shipped_viewer
async def test_permissions_load_with_the_role(
    identity: IdentityService, session: AsyncSession
) -> None:
    org = await identity.create_organization("Acme Builders", SYSTEM)
    session.expunge_all()
    viewer = await session.scalar(
        select(Role).where(Role.organization_id == org.id, Role.name == "Viewer")
    )
    assert viewer is not None
    expected = next(d.permissions for d in DEFAULT_ROLES if d.name == "Viewer")
    assert {p.permission for p in viewer.permissions} == expected


async def test_status_columns_only_accept_known_values(
    identity: IdentityService, session: AsyncSession
) -> None:
    org = await identity.create_organization("Acme Builders", SYSTEM)
    with pytest.raises(DBAPIError, match="ck_organizations_status"):
        await session.execute(
            text("update organizations set status = 'deleted' where id = :id"), {"id": org.id}
        )
