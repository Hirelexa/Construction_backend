"""Strict module separation and the module head (an HR Manager runs HRMS and nothing else)."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenancy import bind_tenant, clear_bindings
from app.modules.auth.hrms_roles import HRMS_DEFAULT_ROLES
from app.modules.auth.models import ModuleMembership, ModuleRole, Role
from app.modules.auth.service import IdentityService
from tests.hrms_support import sign_in
from tests.support import GOOD_PASSWORD, SYSTEM

ME = "/api/v1/auth/me"
ADMIN = "/api/v1/admin"
CRM_ROUTE = f"/api/v1/projects/{uuid.uuid4()}/analytics/overview"


async def _company(identity: IdentityService, session: AsyncSession) -> uuid.UUID:
    org = await identity.create_organization("Split Builders", SYSTEM)
    await identity.create_user(
        org.id,
        role_name="Administrator",
        email="admin@split.test",
        name="Split Admin",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    await clear_bindings(session)
    return org.id


async def _hrms_member(
    identity: IdentityService, session: AsyncSession, org: uuid.UUID, email: str, role_key: str
) -> None:
    """A person invited into HRMS only: the no-access Member organization role plus an HRMS role."""
    user = await identity.create_user(
        org,
        role_name="Member",
        email=email,
        name=email.split("@")[0].title(),
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    await bind_tenant(session, org)
    role = await session.scalar(
        select(ModuleRole).where(
            ModuleRole.organization_id == org,
            ModuleRole.module_id == "hrms",
            ModuleRole.key == role_key,
        )
    )
    assert role is not None
    assert user.account_id is not None
    session.add(
        ModuleMembership(
            account_id=user.account_id,
            organization_id=org,
            module_id="hrms",
            role_id=role.id,
            status="active",
        )
    )
    await session.commit()
    await clear_bindings(session)


async def _module_roles(client: AsyncClient) -> dict[str, str]:
    response = await client.get(f"{ADMIN}/module-roles", params={"module_id": "hrms"})
    assert response.status_code == 200, response.text
    return {role["name"]: role["id"] for role in response.json()}


async def _members(client: AsyncClient) -> dict[str, dict[str, Any]]:
    response = await client.get(f"{ADMIN}/modules/hrms/members")
    assert response.status_code == 200, response.text
    return {m["email"]: m for m in response.json()["items"]}


async def test_a_new_company_has_only_hrms_roles_in_hrms_and_a_no_access_member_role(
    identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    await bind_tenant(session, org)
    hrms = set(
        (
            await session.scalars(
                select(ModuleRole.name).where(
                    ModuleRole.organization_id == org, ModuleRole.module_id == "hrms"
                )
            )
        ).all()
    )
    crm = set(
        (
            await session.scalars(
                select(ModuleRole.name).where(
                    ModuleRole.organization_id == org, ModuleRole.module_id == "crm"
                )
            )
        ).all()
    )
    member = await session.scalar(
        select(Role).where(Role.organization_id == org, Role.name == "Member")
    )
    await clear_bindings(session)
    assert hrms == {"Administrator", *(r.name for r in HRMS_DEFAULT_ROLES)}
    assert "Member" not in crm
    assert member is not None
    assert member.permissions == []
    assert not member.is_system


async def test_an_organization_role_reaches_crm_but_not_hrms(
    identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    user = await identity.create_user(
        org,
        role_name="Viewer",
        email="viewer@split.test",
        name="Vera Viewer",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    await bind_tenant(session, org)
    modules = set(
        (
            await session.scalars(
                select(ModuleMembership.module_id).where(
                    ModuleMembership.account_id == user.account_id
                )
            )
        ).all()
    )
    await clear_bindings(session)
    assert modules == {"crm"}


async def test_an_hr_manager_sees_only_hrms_and_is_refused_crm_and_organization_admin(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    await _hrms_member(identity, session, org, "hr@split.test", "hr_manager")
    client.headers.update(await sign_in(client, "hr@split.test"))

    me = (await client.get(ME)).json()
    assert me["modules"] == ["hrms"]
    assert me["permissions"] == []
    assert me["module_permissions"]["crm"] == []
    assert "hrms:access_manage" in me["module_permissions"]["hrms"]

    assert (await client.get(CRM_ROUTE)).status_code == 403
    for refused in (
        f"{ADMIN}/users",
        f"{ADMIN}/roles",
        f"{ADMIN}/modules/crm/members",
        f"{ADMIN}/module-roles?module_id=crm",
    ):
        assert (await client.get(refused)).status_code == 403, refused
    names = await _module_roles(client)
    assert set(names) == {"Administrator", *(r.name for r in HRMS_DEFAULT_ROLES)}


async def test_a_site_manager_is_not_a_module_head(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    await _hrms_member(identity, session, org, "site@split.test", "site_manager")
    client.headers.update(await sign_in(client, "site@split.test"))
    assert (await client.get(f"{ADMIN}/modules/hrms/members")).status_code == 403
    assert (
        await client.get(f"{ADMIN}/module-roles", params={"module_id": "hrms"})
    ).status_code == 403


async def test_the_head_staffs_hrms_but_cannot_grant_administrator_or_touch_the_org_admin(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    await _hrms_member(identity, session, org, "hr@split.test", "hr_manager")
    await _hrms_member(identity, session, org, "clerk@split.test", "employee")
    client.headers.update(await sign_in(client, "hr@split.test"))
    roles = await _module_roles(client)
    members = await _members(client)

    # Staffing: any built-in HRMS role.
    clerk = members["clerk@split.test"]["user_id"]
    done = await client.put(
        f"{ADMIN}/modules/hrms/members/{clerk}", json={"role_id": roles["Site Manager"]}
    )
    assert done.status_code == 204, done.text
    assert (await _members(client))["clerk@split.test"]["role_name"] == "Site Manager"

    # Not the Administrator role, and not the organization Administrator's own access.
    refused = await client.put(
        f"{ADMIN}/modules/hrms/members/{clerk}", json={"role_id": roles["Administrator"]}
    )
    assert refused.status_code == 403
    owner = members["admin@split.test"]["user_id"]
    changed = await client.put(
        f"{ADMIN}/modules/hrms/members/{owner}", json={"role_id": roles["Employee"]}
    )
    assert changed.status_code == 403


async def test_the_head_invites_into_hrms_only_and_the_invitee_is_a_member_without_crm(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    await _hrms_member(identity, session, org, "hr@split.test", "hr_manager")
    client.headers.update(await sign_in(client, "hr@split.test"))
    roles = await _module_roles(client)

    invited = await client.post(
        f"{ADMIN}/invitations",
        json={
            "email": "newsite@split.test",
            "target_type": "module",
            "target_module_id": "hrms",
            "module_role_id": roles["Site Manager"],
        },
    )
    assert invited.status_code == 201, invited.text
    assert invited.json()["role_name"] == "Member"

    # Revoking an HRMS invitation is the head's job too.
    revoked = await client.delete(f"{ADMIN}/invitations/{invited.json()['id']}")
    assert revoked.status_code == 204

    # The Administrator role, an organization invitation and a CRM invitation are all refused.
    for body in (
        {
            "email": "boss@split.test",
            "target_type": "module",
            "target_module_id": "hrms",
            "module_role_id": roles["Administrator"],
        },
        {"email": "org@split.test", "target_type": "organization", "role_id": str(uuid.uuid4())},
        {
            "email": "crm@split.test",
            "target_type": "module",
            "target_module_id": "crm",
            "module_role_id": roles["Employee"],
        },
    ):
        assert (await client.post(f"{ADMIN}/invitations", json=body)).status_code in {403, 404}, (
            body
        )


ROLES = f"{ADMIN}/module-roles"


def _new_role(name: str, *permissions: str, module: str = "hrms") -> dict[str, Any]:
    return {
        "module_id": module,
        "name": name,
        "description": f"{name} role",
        "permissions": list(permissions),
    }


async def test_the_head_makes_edits_and_deletes_a_custom_hrms_role(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    await _hrms_member(identity, session, org, "hr@split.test", "hr_manager")
    await _hrms_member(identity, session, org, "gate@split.test", "employee")
    client.headers.update(await sign_in(client, "hr@split.test"))

    made = await client.post(ROLES, json=_new_role("Gate Security", "hrms:view", "hrms:leave"))
    assert made.status_code == 201, made.text
    role = made.json()
    assert role["is_default"] is False
    assert role["permissions"] == ["hrms:leave", "hrms:view"]
    assert role["id"] in (await _module_roles(client)).values()

    # It can be given to someone like any other HRMS role.
    gate = (await _members(client))["gate@split.test"]["user_id"]
    given = await client.put(f"{ADMIN}/modules/hrms/members/{gate}", json={"role_id": role["id"]})
    assert given.status_code == 204, given.text

    # Editing: rename and change permissions. A role someone holds cannot be deleted.
    edited = await client.patch(
        f"{ROLES}/{role['id']}", json={"name": "Gate Staff", "permissions": ["hrms:view"]}
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["name"] == "Gate Staff"
    assert edited.json()["permissions"] == ["hrms:view"]
    in_use = await client.delete(f"{ROLES}/{role['id']}")
    assert in_use.status_code == 409

    # Once nobody holds it, it can go.
    back = await client.put(
        f"{ADMIN}/modules/hrms/members/{gate}",
        json={"role_id": (await _module_roles(client))["Employee"]},
    )
    assert back.status_code == 204
    assert (await client.delete(f"{ROLES}/{role['id']}")).status_code == 204
    assert "Gate Staff" not in await _module_roles(client)


async def test_the_head_cannot_hand_out_more_than_they_hold_or_leave_hrms(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    await _hrms_member(identity, session, org, "hr@split.test", "hr_manager")
    client.headers.update(await sign_in(client, "hr@split.test"))
    roles = await _module_roles(client)

    # HR Manager does not hold attendance_record, so cannot put it in a role.
    beyond = await client.post(ROLES, json=_new_role("Recorder", "hrms:attendance_record"))
    assert beyond.status_code == 403
    # Only HRMS permissions, and at least one; unknown keys are refused too.
    assert (await client.post(ROLES, json=_new_role("Seller", "sales:view"))).status_code == 422
    assert (await client.post(ROLES, json=_new_role("Empty"))).status_code == 422
    # Making someone else a head of HRMS is the Administrator's decision.
    assert (
        await client.post(ROLES, json=_new_role("Deputy", "hrms:access_manage"))
    ).status_code == 403
    assert (await client.post(ROLES, json=_new_role("Typo", "hrms:nope"))).status_code == 422
    # A name already taken, and the CRM module, are refused.
    assert (await client.post(ROLES, json=_new_role("Employee", "hrms:view"))).status_code == 409
    assert (
        await client.post(ROLES, json=_new_role("Seller", "sales:view", module="crm"))
    ).status_code == 403
    # Built-in roles and the Administrator role cannot be changed or deleted.
    for built_in in ("HR Manager", "Site Manager", "Administrator"):
        assert (
            await client.patch(f"{ROLES}/{roles[built_in]}", json={"description": "x"})
        ).status_code == 403
        assert (await client.delete(f"{ROLES}/{roles[built_in]}")).status_code == 403


async def test_a_role_the_head_lacks_permissions_for_stays_with_the_administrator(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    await _hrms_member(identity, session, org, "hr@split.test", "hr_manager")
    await _hrms_member(identity, session, org, "site@split.test", "site_manager")

    # An Administrator may use any HRMS permission.
    client.headers.update(await sign_in(client, "admin@split.test"))
    made = await client.post(
        ROLES, json=_new_role("Gate Recorder", "hrms:attendance_record", "hrms:view")
    )
    assert made.status_code == 201, made.text

    # The head cannot edit or delete it: it holds a permission the head does not.
    client.headers.update(await sign_in(client, "hr@split.test"))
    role_id = made.json()["id"]
    assert (await client.patch(f"{ROLES}/{role_id}", json={"name": "Taken"})).status_code == 403
    assert (await client.delete(f"{ROLES}/{role_id}")).status_code == 403

    # Someone who is not a head cannot make roles at all.
    client.headers.update(await sign_in(client, "site@split.test"))
    assert (await client.post(ROLES, json=_new_role("Nope", "hrms:view"))).status_code == 403


async def test_the_head_adds_an_employee_with_an_hrms_invitation(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    await _hrms_member(identity, session, org, "hr@split.test", "hr_manager")
    client.headers.update(await sign_in(client, "hr@split.test"))
    roles = await _module_roles(client)
    employees = "/api/v1/hrms/employees"

    created = await client.post(
        employees,
        json={
            "full_name": "Esha Nair",
            "email": "esha@split.test",
            "joined_on": "2026-12-01",
            "invite_module_role_id": roles["Site Manager"],
        },
    )
    assert created.status_code == 201, created.text

    # The Administrator role is not the head's to give, and the employee is not left half-made.
    refused = await client.post(
        employees,
        json={
            "full_name": "Boss",
            "email": "boss@split.test",
            "joined_on": "2026-12-01",
            "invite_module_role_id": roles["Administrator"],
        },
    )
    assert refused.status_code == 403
    listed = await client.get(employees)
    assert [e["full_name"] for e in listed.json()["items"]] == ["Esha Nair"]
