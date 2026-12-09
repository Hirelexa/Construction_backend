import uuid

import pytest

from app.core.errors import NotFoundError
from app.db.tenancy import bind_account, bind_tenant
from app.modules.auth.models import ModuleMembership
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import IdentityService
from app.modules.projects.schemas import ProjectCreate
from app.modules.projects.service import ProjectService
from tests.support import GOOD_PASSWORD, SYSTEM


async def _grant_hrms(
    repo: AuthRepository, account_id: uuid.UUID, organization_id: uuid.UUID, role: str
) -> None:
    """An organization role reaches HRMS only for the Administrator; anyone else is given an HRMS
    role on purpose, as an administrator does in Module access."""
    module_role = await repo.get_module_role(organization_id, "hrms", role)
    assert module_role is not None
    await repo.add_module_membership(
        ModuleMembership(
            account_id=account_id,
            organization_id=organization_id,
            module_id="hrms",
            role_id=module_role.id,
            status="active",
        )
    )


async def test_one_account_can_join_two_organizations(
    identity: IdentityService,
) -> None:
    alpha = await identity.create_organization("Scoped Alpha", SYSTEM)
    beta = await identity.create_organization("Scoped Beta", SYSTEM)

    alpha_user = await identity.create_user(
        alpha.id,
        role_name="Viewer",
        email="shared@scoped.test",
        name="Shared Person",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    beta_user = await identity.create_user(
        beta.id,
        role_name="Viewer",
        email="shared@scoped.test",
        name="Shared Person",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )

    assert alpha_user.account_id == beta_user.account_id
    assert alpha_user.id != beta_user.id
    assert await identity.repo.get_account(alpha_user.account_id) is not None

    await bind_tenant(identity.session, alpha.id)
    memberships = await identity.repo.list_organization_memberships(alpha_user.account_id)
    assert {membership.organization_id for membership in memberships} == {alpha.id, beta.id}


async def test_module_revocation_removes_module_access(
    identity: IdentityService,
) -> None:
    organization = await identity.create_organization("Module Scoped", SYSTEM)
    user = await identity.create_user(
        organization.id,
        role_name="Project manager",
        email="module@scoped.test",
        name="Module User",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )

    await bind_account(identity.session, user.account_id)
    await bind_tenant(identity.session, organization.id)
    repo = AuthRepository(identity.session)
    await _grant_hrms(repo, user.account_id, organization.id, "HR Manager")
    crm_before = await repo.module_permissions(user.account_id, organization.id, "crm")
    hrms_before = await repo.module_permissions(user.account_id, organization.id, "hrms")
    assert crm_before
    assert hrms_before

    revoked = await repo.set_module_membership_status(
        user.account_id, organization.id, "crm", "suspended"
    )
    assert revoked
    assert await repo.module_permissions(user.account_id, organization.id, "crm") == frozenset()
    assert await repo.module_permissions(user.account_id, organization.id, "hrms")


async def test_available_modules_follow_active_module_roles(identity: IdentityService) -> None:
    organization = await identity.create_organization("Module Landing", SYSTEM)
    user = await identity.create_user(
        organization.id,
        role_name="Viewer",
        email="module-landing@scoped.test",
        name="Module Landing User",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    await bind_account(identity.session, user.account_id)
    await bind_tenant(identity.session, organization.id)

    repo = AuthRepository(identity.session)
    await _grant_hrms(repo, user.account_id, organization.id, "HR Manager")
    access = await repo.module_permissions_by_module(user.account_id, organization.id)
    assert set(access) == {"crm", "hrms"}
    assert "hrms:view" in access["hrms"]

    await repo.set_module_membership_status(user.account_id, organization.id, "hrms", "suspended")
    access = await repo.module_permissions_by_module(user.account_id, organization.id)
    assert set(access) == {"crm"}


async def test_project_revocation_removes_project_access(
    identity: IdentityService,
) -> None:
    organization = await identity.create_organization("Project Scoped", SYSTEM)
    user = await identity.create_user(
        organization.id,
        role_name="Project manager",
        email="project@scoped.test",
        name="Project User",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    await bind_tenant(identity.session, organization.id)
    await bind_account(identity.session, user.account_id)

    project_service = ProjectService(identity.session)
    project = await project_service.create(
        ProjectCreate(name="Scoped Tower"),
        organization.id,
        account_id=user.account_id,
        permissions=frozenset({"sales:view"}),
    )

    repo = AuthRepository(identity.session)
    assert await repo.project_permissions(user.account_id, organization.id, project.id)

    revoked = await repo.set_project_membership_status(
        user.account_id, organization.id, project.id, "suspended"
    )
    assert revoked
    assert (
        await repo.project_permissions(user.account_id, organization.id, project.id) == frozenset()
    )


async def test_cross_organization_project_is_not_visible(
    identity: IdentityService,
) -> None:
    alpha = await identity.create_organization("Alpha Scoped", SYSTEM)
    beta = await identity.create_organization("Beta Scoped", SYSTEM)
    alpha_user = await identity.create_user(
        alpha.id,
        role_name="Viewer",
        email="cross@scoped.test",
        name="Cross User",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    beta_user = await identity.create_user(
        beta.id,
        role_name="Viewer",
        email="cross@scoped.test",
        name="Cross User",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )

    await bind_tenant(identity.session, alpha.id)
    alpha_project = await ProjectService(identity.session).create(
        ProjectCreate(name="Alpha Only"),
        alpha.id,
        account_id=alpha_user.account_id,
        permissions=frozenset({"sales:view"}),
    )

    await bind_tenant(identity.session, beta.id)
    with pytest.raises(NotFoundError):
        await ProjectService(identity.session).get(
            beta.id,
            alpha_project.id,
            account_id=beta_user.account_id,
        )
    assert beta_user.account_id == alpha_user.account_id
