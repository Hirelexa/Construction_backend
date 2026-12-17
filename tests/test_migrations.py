"""Guards against migrations that cannot be reversed or that drift from the models."""

import asyncio
import uuid
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.modules.auth.hrms_roles import HRMS_DEFAULT_ROLES


def _config() -> Config:
    return Config("alembic.ini")


def test_models_match_migrations() -> None:
    """Fails if a model changed without a migration (``alembic check``)."""
    command.check(_config())


def test_migrations_round_trip() -> None:
    config = _config()
    command.downgrade(config, "base")
    command.upgrade(config, "head")


def test_crm_permission_backfill_reaches_organizations_that_already_existed() -> None:
    """Roles are stored per organization, so a permission added to the catalogue later must be
    copied to existing organizations by a migration or their sidebar loses those sections."""
    config = _config()
    organization_id = uuid.uuid4()
    tables = ("organizations", "module_roles", "module_role_permissions")

    async def run(statements: list[tuple[str, dict[str, Any]]]) -> list[Any]:
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as connection:
                for table in tables:
                    await connection.execute(
                        text(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
                    )
                rows: list[Any] = []
                for sql, values in statements:
                    result = await connection.execute(text(sql), values)
                    rows = list(result.all()) if result.returns_rows else []
                for table in reversed(tables):
                    await connection.execute(text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
                return rows
        finally:
            await engine.dispose()

    command.downgrade(config, "0092")
    seed: list[tuple[str, dict[str, Any]]] = [
        (
            "INSERT INTO organizations (id, name, slug) VALUES (:id, 'Backfill Check', :slug)",
            {"id": organization_id, "slug": f"backfill-{organization_id.hex}"},
        )
    ]
    for name in ("Administrator", "Project manager", "Custom role"):
        role_id = uuid.uuid4()
        seed.append(
            (
                "INSERT INTO module_roles (id, organization_id, module_id, name, description) "
                "VALUES (:id, :org, 'crm', :name, '')",
                {"id": role_id, "org": organization_id, "name": name},
            )
        )
        seed.append(
            (
                "INSERT INTO module_role_permissions (role_id, permission) "
                "VALUES (:id, 'sales:view')",
                {"id": role_id},
            )
        )
    asyncio.run(run(seed))
    try:
        command.upgrade(config, "head")
        rows = asyncio.run(
            run(
                [
                    (
                        "SELECT r.name, p.permission FROM module_role_permissions p "
                        "JOIN module_roles r ON r.id = p.role_id WHERE r.organization_id = :org",
                        {"org": organization_id},
                    )
                ]
            )
        )
        held: dict[str, set[str]] = {}
        for name, permission in rows:
            held.setdefault(name, set()).add(permission)
        for key in (
            "presales:view",
            "postsales:view",
            "milestones:view",
            "commhub:view",
            "reports:view",
        ):
            assert key in held["Administrator"], key
            assert key in held["Project manager"], key
        assert "partners:view" in held["Administrator"]
        # The organization-level keys stay out of the CRM module role.
        assert "roles:manage" not in held["Administrator"]
        # A role the organization made itself is not ours to change.
        assert held["Custom role"] == {"sales:view"}
    finally:
        asyncio.run(run([("DELETE FROM organizations WHERE id = :org", {"org": organization_id})]))


def test_site_configuration_roles_work_in_the_crm_after_the_migration() -> None:
    """A role made or edited in Site configuration while the CRM copies were not being kept lives
    on the organization role only, so the person never sees the screen and a role with no copy
    cannot be given in Module access. The migration repairs both, adds only, and leaves
    Administrator, hand-set module permissions and roles without CRM permissions alone."""
    config = _config()
    organization_id = uuid.uuid4()
    project_id = uuid.uuid4()
    accounts_id, desk_id, hr_only_id, member_id, admin_id = (uuid.uuid4() for _ in range(5))
    accounts_module_id = uuid.uuid4()
    tables = (
        "organizations",
        "organization_modules",
        "projects",
        "roles",
        "role_permissions",
        "module_roles",
        "module_role_permissions",
        "project_roles",
        "project_role_permissions",
    )

    async def run(statements: list[tuple[str, dict[str, Any]]]) -> list[Any]:
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as connection:
                for table in tables:
                    await connection.execute(
                        text(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
                    )
                rows: list[Any] = []
                for sql, values in statements:
                    result = await connection.execute(text(sql), values)
                    rows = list(result.all()) if result.returns_rows else []
                for table in reversed(tables):
                    await connection.execute(text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
                return rows
        finally:
            await engine.dispose()

    def held(table: str, role_table: str, name: str) -> set[str]:
        query = (
            f"SELECT p.permission FROM {table} p JOIN {role_table} r ON r.id = p.role_id "  # noqa: S608
            "WHERE r.organization_id = :org AND r.name = :name"
        )
        rows = asyncio.run(run([(query, {"org": organization_id, "name": name})]))
        return {row[0] for row in rows}

    command.downgrade(config, "0093")
    org = {"org": organization_id}
    seed: list[tuple[str, dict[str, Any]]] = [
        (
            "INSERT INTO organizations (id, name, slug) VALUES (:org, 'Sync Check', :slug)",
            {**org, "slug": f"sync-{organization_id.hex}"},
        ),
        ("INSERT INTO organization_modules (organization_id, module_id) VALUES (:org, 'crm')", org),
        (
            "INSERT INTO projects (id, organization_id, code, name) VALUES (:id, :org, 'SYNC', 'P')",
            {**org, "id": project_id},
        ),
    ]
    for role_id, name, system in (
        (accounts_id, "Accounts", False),
        (desk_id, "Inventory desk", False),
        (hr_only_id, "HR only", False),
        (member_id, "Member", False),
        (admin_id, "Administrator", True),
    ):
        seed.append(
            (
                "INSERT INTO roles (id, organization_id, name, description, is_system) "
                "VALUES (:id, :org, :name, 'd', :system)",
                {**org, "id": role_id, "name": name, "system": system},
            )
        )
    for role_id, permissions in (
        (accounts_id, ("finance:view", "inventory:view", "inventory:open", "hrms:view")),
        (desk_id, ("dashboard:view", "inventory:view", "roles:manage")),
        (hr_only_id, ("hrms:view", "users:invite")),
    ):
        for permission in permissions:
            seed.append(
                (
                    "INSERT INTO role_permissions (role_id, permission) VALUES (:id, :p)",
                    {"id": role_id, "p": permission},
                )
            )
    # Accounts already has a CRM copy, edited by hand on Module access; the others have none.
    seed.append(
        (
            "INSERT INTO module_roles (id, organization_id, module_id, name, description) "
            "VALUES (:id, :org, 'crm', 'Accounts', '')",
            {**org, "id": accounts_module_id},
        )
    )
    for permission in ("finance:view", "dashboard:view"):
        seed.append(
            (
                "INSERT INTO module_role_permissions (role_id, permission) VALUES (:id, :p)",
                {"id": accounts_module_id, "p": permission},
            )
        )
    asyncio.run(run(seed))
    try:
        command.upgrade(config, "head")

        # A role with a copy: the missing grant arrives, the hand-set one stays, no HRMS key moves.
        assert held("module_role_permissions", "module_roles", "Accounts") == {
            "finance:view",
            "dashboard:view",
            "inventory:view",
            "inventory:open",
        }
        # A role with no copy gets one, holding only its CRM permissions, in the CRM and in the project.
        desk = {"dashboard:view", "inventory:view"}
        assert held("module_role_permissions", "module_roles", "Inventory desk") == desk
        assert held("project_role_permissions", "project_roles", "Inventory desk") == desk
        assert held("project_role_permissions", "project_roles", "Accounts") == {
            "finance:view",
            "inventory:view",
            "inventory:open",
        }
        # Nothing is made for roles without CRM permissions, nor for Administrator.
        for name in ("HR only", "Member", "Administrator"):
            names = held("module_role_permissions", "module_roles", name)
            assert names == set(), name
        created = asyncio.run(
            run(
                [
                    (
                        "SELECT name FROM module_roles "
                        "WHERE organization_id = :org AND module_id = 'crm'",
                        org,
                    )
                ]
            )
        )
        assert sorted(row[0] for row in created) == ["Accounts", "Inventory desk"]
    finally:
        asyncio.run(run([("DELETE FROM organizations WHERE id = :org", org)]))


def test_viewer_roles_are_narrowed_to_the_dashboard_and_reports() -> None:
    """Viewer used to read every module. Existing Viewer roles lose that, in all three places the
    permissions are stored, keep anything an admin added, gain the dashboard and reports they may
    lack, and a differently named role built from Viewer is not touched."""
    config = _config()
    organization_id = uuid.uuid4()
    project_id = uuid.uuid4()
    org_viewer, org_copy, module_viewer, project_viewer = (uuid.uuid4() for _ in range(4))
    tables = (
        "organizations",
        "projects",
        "roles",
        "role_permissions",
        "module_roles",
        "module_role_permissions",
        "project_roles",
        "project_role_permissions",
    )

    async def run(statements: list[tuple[str, dict[str, Any]]]) -> list[Any]:
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as connection:
                for table in tables:
                    await connection.execute(
                        text(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
                    )
                rows: list[Any] = []
                for sql, values in statements:
                    result = await connection.execute(text(sql), values)
                    rows = list(result.all()) if result.returns_rows else []
                for table in reversed(tables):
                    await connection.execute(text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
                return rows
        finally:
            await engine.dispose()

    def held(table: str, role_id: uuid.UUID) -> set[str]:
        query = f"SELECT permission FROM {table} WHERE role_id = :id"  # noqa: S608
        return {row[0] for row in asyncio.run(run([(query, {"id": role_id})]))}

    command.downgrade(config, "0094")
    org = {"org": organization_id}
    everything = (
        "commhub:view",
        "dashboard:view",
        "finance:view",
        "hrms:view",
        "inventory:view",
        "marketing:view",
        "milestones:view",
        "owners:view",
        "partners:view",
        "postsales:view",
        "presales:view",
        "reports:view",
        "sales:view",
    )
    seed: list[tuple[str, dict[str, Any]]] = [
        (
            "INSERT INTO organizations (id, name, slug) VALUES (:org, 'Viewer Check', :slug)",
            {**org, "slug": f"viewer-{organization_id.hex}"},
        ),
        (
            "INSERT INTO projects (id, organization_id, code, name) VALUES (:id, :org, 'VW', 'P')",
            {**org, "id": project_id},
        ),
        (
            "INSERT INTO roles (id, organization_id, name, description) "
            "VALUES (:id, :org, 'Viewer', 'd')",
            {**org, "id": org_viewer},
        ),
        (
            "INSERT INTO roles (id, organization_id, name, description) "
            "VALUES (:id, :org, 'Viewer copy', 'd')",
            {**org, "id": org_copy},
        ),
        (
            "INSERT INTO module_roles (id, organization_id, module_id, name, description) "
            "VALUES (:id, :org, 'crm', 'Viewer', '')",
            {**org, "id": module_viewer},
        ),
        (
            "INSERT INTO project_roles (id, organization_id, project_id, name, description) "
            "VALUES (:id, :org, :project, 'Viewer', '')",
            {**org, "id": project_viewer, "project": project_id},
        ),
    ]
    grants = (
        ("role_permissions", org_viewer, (*everything, "sales:edit")),  # one added by an admin
        ("role_permissions", org_copy, ("sales:view", "finance:view")),
        (
            "module_role_permissions",
            module_viewer,
            ("dashboard:view", "finance:view", "sales:view"),
        ),
        ("project_role_permissions", project_viewer, ("sales:view", "owners:view")),
    )
    for table, role_id, permissions in grants:
        for permission in permissions:
            seed.append(
                (
                    f"INSERT INTO {table} (role_id, permission) VALUES (:id, :p)",  # noqa: S608
                    {"id": role_id, "p": permission},
                )
            )
    asyncio.run(run(seed))
    try:
        command.upgrade(config, "head")
        # The organization role: only the dashboard and reports remain, plus what an admin added.
        assert held("role_permissions", org_viewer) == {
            "dashboard:view",
            "reports:view",
            "sales:edit",
        }
        # The CRM role and the project role: narrowed, and the dashboard and reports are there.
        assert held("module_role_permissions", module_viewer) == {"dashboard:view", "reports:view"}
        assert held("project_role_permissions", project_viewer) == {
            "dashboard:view",
            "reports:view",
        }
        # A role that only started life as a Viewer is the organization's own now.
        assert held("role_permissions", org_copy) == {"sales:view", "finance:view"}
    finally:
        asyncio.run(run([("DELETE FROM organizations WHERE id = :org", org)]))


def test_hrms_role_migration_seeds_entitlements_without_reassigning_memberships() -> None:
    config = _config()
    organization_id = uuid.uuid4()
    account_id = uuid.uuid4()
    legacy_role_id = uuid.uuid4()
    membership_id = uuid.uuid4()
    project_id = uuid.uuid4()
    contractor_id = uuid.uuid4()
    deployment_id = uuid.uuid4()

    async def seed_legacy_membership() -> None:
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as connection:
                for table in (
                    "organizations",
                    "accounts",
                    "module_roles",
                    "module_memberships",
                ):
                    await connection.execute(
                        text(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
                    )
                await connection.execute(
                    text("""
                        INSERT INTO organizations (id, name, slug)
                        VALUES (:id, 'Migration Check Builders', :slug)
                    """),
                    {"id": organization_id, "slug": f"migration-{organization_id.hex}"},
                )
                await connection.execute(
                    text("""
                        INSERT INTO accounts (id, email, name, password_hash)
                        VALUES (:id, :email, 'Migration Check', 'not-a-real-hash')
                    """),
                    {"id": account_id, "email": f"{organization_id.hex}@migration.test"},
                )
                await connection.execute(
                    text("""
                        INSERT INTO module_roles
                            (id, organization_id, module_id, name, description)
                        VALUES (:id, :organization_id, 'hrms', 'Legacy HRMS role', '')
                    """),
                    {"id": legacy_role_id, "organization_id": organization_id},
                )
                await connection.execute(
                    text("""
                        INSERT INTO module_memberships
                            (id, account_id, organization_id, module_id, role_id)
                        VALUES (:id, :account_id, :organization_id, 'hrms', :role_id)
                    """),
                    {
                        "id": membership_id,
                        "account_id": account_id,
                        "organization_id": organization_id,
                        "role_id": legacy_role_id,
                    },
                )
                for table in (
                    "module_memberships",
                    "module_roles",
                    "accounts",
                    "organizations",
                ):
                    await connection.execute(text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
        finally:
            await engine.dispose()

    async def verify_seeded_roles() -> None:
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    text("SELECT set_config('app.org_id', :organization_id, true)"),
                    {"organization_id": str(organization_id)},
                )
                modules = set(
                    (
                        await connection.execute(
                            text("""
                                SELECT module_id FROM organization_modules
                                WHERE organization_id = :organization_id
                            """),
                            {"organization_id": organization_id},
                        )
                    ).scalars()
                )
                assert modules == {"crm", "hrms"}

                for default in HRMS_DEFAULT_ROLES:
                    role = (
                        await connection.execute(
                            text("""
                                SELECT id, name, is_default FROM module_roles
                                WHERE organization_id = :organization_id
                                  AND module_id = 'hrms' AND key = :key
                            """),
                            {"organization_id": organization_id, "key": default.key},
                        )
                    ).one()
                    assert role.name == default.name
                    assert role.is_default
                    permissions = set(
                        (
                            await connection.execute(
                                text("""
                                    SELECT permission FROM module_role_permissions
                                    WHERE role_id = :role_id
                                """),
                                {"role_id": role.id},
                            )
                        ).scalars()
                    )
                    assert permissions == default.permissions

                membership_role = await connection.scalar(
                    text("""
                        SELECT role_id FROM module_memberships WHERE id = :membership_id
                    """),
                    {"membership_id": membership_id},
                )
                assert membership_role == legacy_role_id

                work_order = (
                    await connection.execute(
                        text("""
                            SELECT id, authorised_manpower, status
                            FROM contractor_work_orders
                            WHERE organization_id = :organization_id
                              AND work_order_no = :work_order_no
                        """),
                        {
                            "organization_id": organization_id,
                            "work_order_no": (f"LEGACY-{deployment_id.hex[:8].upper()}"),
                        },
                    )
                ).one()
                deployment_work_order_id = await connection.scalar(
                    text("""
                        SELECT work_order_id FROM contractor_deployments
                        WHERE id = :deployment_id
                    """),
                    {"deployment_id": deployment_id},
                )
                assert work_order.authorised_manpower == 13
                assert work_order.status == "active"
                assert deployment_work_order_id == work_order.id
                rate = (
                    await connection.execute(
                        text("""
                            SELECT daily_rate, overtime_rate, skill_level, effective_from
                            FROM work_order_rates
                            WHERE organization_id = :organization_id
                              AND work_order_id = :work_order_id
                        """),
                        {
                            "organization_id": organization_id,
                            "work_order_id": work_order.id,
                        },
                    )
                ).one()
                assert rate.daily_rate == 875.50
                assert rate.overtime_rate == 125.00
                assert rate.skill_level == "legacy"
                assert str(rate.effective_from) == "2026-01-01"

                with pytest.raises(IntegrityError):
                    async with connection.begin_nested():
                        await connection.execute(
                            text("""
                                INSERT INTO work_order_rates (
                                  organization_id, work_order_id, trade_id, skill_level,
                                  daily_rate, overtime_rate, effective_from
                                )
                                SELECT
                                  :organization_id, :work_order_id, trade_id, 'legacy',
                                  900, 130, '2026-06-01'
                                FROM work_order_rates
                                WHERE organization_id = :organization_id
                                  AND work_order_id = :work_order_id
                            """),
                            {
                                "organization_id": organization_id,
                                "work_order_id": work_order.id,
                            },
                        )
        finally:
            await engine.dispose()

    async def seed_legacy_deployment() -> None:
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as connection:
                for table in (
                    "projects",
                    "labour_contractors",
                    "contractor_deployments",
                    "muster_rolls",
                ):
                    await connection.execute(
                        text(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
                    )
                await connection.execute(
                    text("""
                        INSERT INTO projects (id, organization_id, code, name, status)
                        VALUES (:id, :organization_id, :code, 'Migration project', 'active')
                    """),
                    {
                        "id": project_id,
                        "organization_id": organization_id,
                        "code": f"mig-{project_id.hex}",
                    },
                )
                await connection.execute(
                    text("""
                        INSERT INTO labour_contractors
                            (id, organization_id, name, trade)
                        VALUES (:id, :organization_id, 'Migration contractor', 'Mason')
                    """),
                    {"id": contractor_id, "organization_id": organization_id},
                )
                await connection.execute(
                    text("""
                        INSERT INTO contractor_deployments (
                          id, organization_id, project_id, contractor_id, trade,
                          daily_wage_rate, overtime_hourly_rate, start_date, status
                        )
                        VALUES (
                          :id, :organization_id, :project_id, :contractor_id, 'Mason',
                          875.50, 125, '2026-01-01', 'active'
                        )
                    """),
                    {
                        "id": deployment_id,
                        "organization_id": organization_id,
                        "project_id": project_id,
                        "contractor_id": contractor_id,
                    },
                )
                await connection.execute(
                    text("""
                        INSERT INTO muster_rolls (
                          organization_id, project_id, deployment_id, work_date,
                          headcount, total_wage
                        )
                        VALUES (
                          :organization_id, :project_id, :deployment_id, '2026-01-02',
                          13, 11381.50
                        )
                    """),
                    {
                        "organization_id": organization_id,
                        "project_id": project_id,
                        "deployment_id": deployment_id,
                    },
                )
                for table in (
                    "muster_rolls",
                    "contractor_deployments",
                    "labour_contractors",
                    "projects",
                ):
                    await connection.execute(text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
        finally:
            await engine.dispose()

    try:
        command.downgrade(config, "base")
        command.upgrade(config, "0056")
        asyncio.run(seed_legacy_membership())
        command.upgrade(config, "0059")
        asyncio.run(seed_legacy_deployment())
        command.upgrade(config, "head")
        asyncio.run(verify_seeded_roles())
        command.downgrade(config, "0057")
    finally:
        command.downgrade(config, "base")
        command.upgrade(config, "head")


def test_hrms_staff_become_employees_and_hrms_org_roles_are_copied() -> None:
    """0070: HRMS staff without a record get one (or their matching record is linked); a
    contractor and the organization's own Administrator do not; an organization role holding
    HRMS permissions is copied to an HRMS role that nobody is given."""
    config = _config()
    org = uuid.uuid4()
    ids = {k: uuid.uuid4() for k in ("admin", "member", "crew", "hr", "con")}
    people = {k: (uuid.uuid4(), uuid.uuid4()) for k in ("owner", "hr1", "hr2", "con")}  # acct, user
    tables = (
        "organizations",
        "roles",
        "role_permissions",
        "accounts",
        "users",
        "module_roles",
        "module_role_permissions",
        "module_memberships",
        "employees",
        "employee_counters",
    )

    async def run(sql: list[tuple[str, dict[str, object]]], read: str | None = None) -> list[Any]:
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as c:
                forced = [
                    t
                    for t in tables
                    if await c.scalar(
                        text(
                            "SELECT relforcerowsecurity FROM pg_class WHERE oid = to_regclass(:t)"
                        ),
                        {"t": t},
                    )
                ]
                for t in forced:
                    await c.execute(text(f"ALTER TABLE {t} NO FORCE ROW LEVEL SECURITY"))
                await c.execute(text("SET LOCAL row_security = off"))
                for statement, params in sql:
                    await c.execute(text(statement), params)
                rows = list((await c.execute(text(read), {"org": org})).all()) if read else []
                for t in forced:
                    await c.execute(text(f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY"))
                return rows
        finally:
            await engine.dispose()

    def email(key: str) -> str:
        return f"{key}.{org.hex[:8]}@migration.test"

    seed: list[tuple[str, dict[str, object]]] = [
        (
            "INSERT INTO organizations (id, name, slug) VALUES (:id, 'Staff Check', :slug)",
            {"id": org, "slug": f"staff-{org.hex}"},
        ),
        (
            "INSERT INTO roles (id, organization_id, name, is_system) VALUES "
            "(:admin, :org, 'Administrator', true), (:member, :org, 'Member', false), "
            "(:crew, :org, 'Gate Crew', false)",
            {"admin": ids["admin"], "member": ids["member"], "crew": ids["crew"], "org": org},
        ),
        (
            "INSERT INTO role_permissions (role_id, permission) VALUES "
            "(:crew, 'hrms:view'), (:crew, 'hrms:leave'), (:crew, 'leads:view')",
            {"crew": ids["crew"]},
        ),
        (
            "INSERT INTO module_roles (id, organization_id, module_id, name, key) VALUES "
            "(:hr, :org, 'hrms', 'HR Manager', 'hr_manager'), "
            "(:con, :org, 'hrms', 'Contractor', 'contractor')",
            {"hr": ids["hr"], "con": ids["con"], "org": org},
        ),
        (
            "INSERT INTO employees (organization_id, employee_code, full_name, email, joined_on) "
            "VALUES (:org, 'EMP-0007', 'Hr Two (old record)', upper(:mail), '2026-01-01')",
            {"org": org, "mail": email("hr2")},
        ),
        (
            "INSERT INTO employee_counters (organization_id, last_number) VALUES (:org, 7)",
            {"org": org},
        ),
    ]
    for key, (account, user) in people.items():
        role = ids["admin"] if key == "owner" else ids["member"]
        module_role = ids["con"] if key == "con" else ids["hr"]
        seed += [
            (
                "INSERT INTO accounts (id, email, name, password_hash) "
                "VALUES (:id, :mail, :name, 'not-a-real-hash')",
                {"id": account, "mail": email(key), "name": key.upper()},
            ),
            (
                "INSERT INTO users (id, organization_id, role_id, account_id, email, name, "
                "password_hash) VALUES (:id, :org, :role, :acct, :mail, :name, 'not-a-real-hash')",
                {
                    "id": user,
                    "org": org,
                    "role": role,
                    "acct": account,
                    "mail": email(key),
                    "name": key.upper(),
                },
            ),
            (
                "INSERT INTO module_memberships (account_id, organization_id, module_id, role_id) "
                "VALUES (:acct, :org, 'hrms', :role)",
                {"acct": account, "org": org, "role": module_role},
            ),
        ]

    try:
        command.downgrade(config, "0069")
        asyncio.run(run(seed))
        command.upgrade(config, "0070")

        employees = asyncio.run(
            run(
                [],
                "SELECT e.employee_code, u.name FROM employees e "
                "LEFT JOIN users u ON u.id = e.user_id "
                "WHERE e.organization_id = :org ORDER BY e.employee_code",
            )
        )
        # HR2's existing record is linked; HR1 gets the next code; the contractor and the
        # organization's Administrator get none.
        assert [tuple(r) for r in employees] == [("EMP-0007", "HR2"), ("EMP-0008", "HR1")]
        counter = asyncio.run(
            run([], "SELECT last_number FROM employee_counters WHERE organization_id = :org")
        )
        assert counter[0][0] == 8

        copies = asyncio.run(
            run(
                [],
                "SELECT h.name, p.permission, "
                "(SELECT count(*) FROM module_memberships m WHERE m.role_id = h.id) "
                "FROM module_roles h JOIN module_role_permissions p ON p.role_id = h.id "
                "WHERE h.organization_id = :org AND h.module_id = 'hrms' "
                "AND h.name = 'Gate Crew' ORDER BY p.permission",
            )
        )
        assert [tuple(r) for r in copies] == [
            ("Gate Crew", "hrms:leave", 0),
            ("Gate Crew", "hrms:view", 0),
        ]
    finally:
        # Only this organization's rows: going down to "base" is not needed (0070 is data only).
        command.upgrade(config, "head")
        cleanup = [
            "DELETE FROM employees WHERE organization_id = :org",
            "DELETE FROM employee_counters WHERE organization_id = :org",
            "DELETE FROM module_memberships WHERE organization_id = :org",
            "DELETE FROM users WHERE organization_id = :org",
            "DELETE FROM module_roles WHERE organization_id = :org",
            "DELETE FROM roles WHERE organization_id = :org",
            "DELETE FROM accounts WHERE id = ANY(:accounts)",
            "DELETE FROM organizations WHERE id = :org",
        ]
        accounts = [account for account, _ in people.values()]
        asyncio.run(run([(sql, {"org": org, "accounts": accounts}) for sql in cleanup]))
