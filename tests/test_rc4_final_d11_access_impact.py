# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""D-11: the read-only access-impact review. A dedicated key, project tenancy, the shared page limits,
a closed query, role names and counts only (no personal data), and nothing changes."""

import uuid

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.permissions import CROSS_DEPARTMENT_MODULES
from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, VIEWER, call
from tests.test_fpna_department_scope import grant, scope, setup

CROSS = sorted(CROSS_DEPARTMENT_MODULES)


async def grants(session: AsyncSession, app_role: AppRole) -> int:
    from tests import test_inventory_api as inv

    async with inv.tamper(session, app_role):
        return int(await session.scalar(text("select count(*) from module_role_permissions")) or 0)


async def budget_only(session: AsyncSession, app_role: AppRole, fin: object) -> None:
    """The Viewer role keeps budget keys only: the migration rule would not give it every department."""
    await fp.sql(
        session, app_role,
        "delete from module_role_permissions where (split_part(permission, ':', 1) = any(:c)"
        " or permission = 'fpna_access:organization') and role_id in ("
        " select m.role_id from module_memberships m join accounts a on a.id = m.account_id"
        " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o)",
        c=CROSS, e=VIEWER, o=fin.org,  # type: ignore[attr-defined]
    )  # fmt: skip


ROW_KEYS = {
    "role_id", "role_name", "people", "fpna_permissions", "has_all_departments_grant",
    "migration_rule_grants", "grant_origin", "removed_on_rollback", "people_with_assignment",
    "people_without_department", "impact",
}  # fmt: skip


async def test_the_review_lists_roles_and_counts_only_and_changes_nothing(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    await budget_only(session, app_role, fin)
    path = fp.path(fin, "/access-impact")
    before = await grants(session, app_role)
    got = await call(api, "GET", path, ADMIN, params={"limit": 100})
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["project_id"] == str(fin.project)
    assert {
        k for row in body["items"] for k in row
    } == ROW_KEYS  # no name, email or phone of anyone
    assert "@" not in got.text
    viewer = next(r for r in body["items"] if r["role_name"] == "Viewer")
    # the Viewer role holds budget keys and no cross-department key: limited, and nobody assigned yet
    assert (viewer["has_all_departments_grant"], viewer["migration_rule_grants"]) == (False, False)
    assert (viewer["grant_origin"], viewer["removed_on_rollback"]) == ("none", False)
    assert viewer["impact"] == "no_department_access"
    assert viewer["people_without_department"] == viewer["people"] >= 1
    assert body["summary"]["roles"] == body["total"] == len(body["items"])
    # an assignment on this project changes the figure; the review reads it, writes nothing
    await scope(api, ids, ids["viewer_id"], "marketing")
    again = (await call(api, "GET", path, ADMIN, params={"role_id": viewer["role_id"]})).json()
    assert [r["impact"] for r in again["items"]] == ["limited_to_assignments"]
    assert again["items"][0]["people_with_assignment"] == 1
    only = (await call(api, "GET", path, ADMIN, params={"affected_only": "true"})).json()
    assert only["items"]
    assert all(r["impact"] != "keeps_all_departments" for r in only["items"])
    assert await grants(session, app_role) == before  # the review wrote nothing
    # pagination: the shared PageQuery limits
    page = (await call(api, "GET", path, ADMIN, params={"limit": 1, "offset": 0})).json()
    assert (len(page["items"]), page["limit"], page["total"]) == (1, 1, body["total"])
    assert (await call(api, "GET", path, ADMIN, params={"limit": 101})).status_code == 422
    # a closed query: an unknown parameter is refused, not ignored
    assert (await call(api, "GET", path, ADMIN, params={"email": "x"})).status_code == 422


async def test_the_review_is_refused_without_the_dedicated_key_or_outside_the_tenant(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    path = fp.path(fin, "/access-impact")
    refused = await call(api, "GET", path, VIEWER)
    assert refused.status_code == 403
    assert refused.json()["error"]["code"]  # the one error envelope
    # the key alone is not enough for a limited person: the review covers every department
    await grant(session, app_role, fin, "fpna_access:impact")
    assert (await call(api, "GET", path, VIEWER)).status_code == 403
    await grant(session, app_role, fin, "fpna_access:all_departments")
    assert (await call(api, "GET", path, VIEWER)).status_code == 200
    # another organization's or an unknown project is not found
    elsewhere = f"/projects/{uuid.uuid4()}/fpna/access-impact"
    assert (await call(api, "GET", elsewhere, ADMIN)).status_code == 404
