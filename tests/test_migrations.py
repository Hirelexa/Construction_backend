"""Guards against migrations that cannot be reversed or that drift from the models."""

import asyncio
import uuid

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
