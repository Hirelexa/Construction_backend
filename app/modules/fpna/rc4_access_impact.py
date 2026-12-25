"""D-11: the access-impact review of the department migration, as a read-only operation.

The approved requirement is a migration access-impact review before production use; the further
instruction is that a rollback must not remove independently granted rights. This answers, per CRM role
of the organization that holds a financial planning key:

* how many active people hold it, whether it carries the explicit all-departments grant now, and whether
  the migration rule (a cross-department planning key) gives it;
* where the grant came from: written by the migration (``fpna_access_grant_provenance``, removed on a
  rollback) or given independently (kept on a rollback);
* on this project, how many of its people have a department assignment and how many would see no
  department at all until one is assigned.

It changes nothing. It returns role names and counts only: no person's name, email, phone or any other
personal detail (``scripts/report_fpna_access_impact.py`` is the same review as an offline file).
"""

import uuid
from typing import Literal

from pydantic import Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import PageParams
from app.modules.auth.permissions import CROSS_DEPARTMENT_MODULES
from app.modules.fpna.rc432 import Rc432

ALL = "fpna_access:all_departments"
Impact = Literal["keeps_all_departments", "limited_to_assignments", "no_department_access"]
Origin = Literal["migration", "independent", "none"]


class Rc432AccessImpactFilter(Rc432):
    role_id: uuid.UUID | None = None
    affected_only: bool = False


class Rc432AccessImpactRole(Rc432):
    role_id: uuid.UUID
    role_name: str
    people: int = Field(ge=0)
    fpna_permissions: list[str]
    has_all_departments_grant: bool
    migration_rule_grants: bool
    grant_origin: Origin
    removed_on_rollback: bool
    people_with_assignment: int = Field(ge=0)
    people_without_department: int = Field(ge=0)
    impact: Impact


class Rc432AccessImpactSummary(Rc432):
    roles: int = Field(ge=0)
    people: int = Field(ge=0)
    keep_all_departments: int = Field(ge=0)
    limited_to_assignments: int = Field(ge=0)
    without_department: int = Field(ge=0)
    grants_removed_on_rollback: int = Field(ge=0)
    grants_kept_on_rollback: int = Field(ge=0)


class Rc432AccessImpactPage(Rc432):
    project_id: uuid.UUID
    rule: str
    summary: Rc432AccessImpactSummary
    items: list[Rc432AccessImpactRole]
    total: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    offset: int = Field(ge=0)


RULE = (
    "A role holding a cross-department planning key (or organization scope) keeps every department "
    "through the explicit fpna_access:all_departments grant; every other role's people see only the "
    "departments assigned to them, and none until one is assigned. A rollback removes only the grants "
    "the migration wrote (grant_origin = migration)."
)

# One row per CRM role with a planning key, every figure computed in the database (no whole-table read).
_ROLES = """
WITH r AS (
  SELECT mr.id, mr.name,
    ARRAY(SELECT g.permission FROM module_role_permissions g
          WHERE g.role_id = mr.id AND g.permission LIKE 'fpna\\_%' ORDER BY g.permission) AS perms,
    (SELECT count(*) FROM module_memberships m
      WHERE m.role_id = mr.id AND m.organization_id = :o AND m.status = 'active') AS people,
    EXISTS (SELECT 1 FROM module_role_permissions g
            WHERE g.role_id = mr.id AND g.permission = :grant) AS has_grant,
    EXISTS (SELECT 1 FROM fpna_access_grant_provenance v
            WHERE v.role_id = mr.id AND v.permission = :grant AND v.origin LIKE 'migration-%') AS by_migration,
    EXISTS (SELECT 1 FROM module_role_permissions g
            WHERE g.role_id = mr.id AND (g.permission = 'fpna_access:organization'
              OR split_part(g.permission, ':', 1) = ANY(CAST(:cross AS text[])))) AS rule,
    (SELECT count(DISTINCT u.id) FROM module_memberships m
       JOIN users u ON u.account_id = m.account_id AND u.organization_id = m.organization_id
       JOIN fpna_department_scopes s ON s.user_id = u.id AND s.organization_id = m.organization_id
        AND (s.project_id IS NULL OR s.project_id = :p)
      WHERE m.role_id = mr.id AND m.organization_id = :o AND m.status = 'active') AS assigned
  FROM module_roles mr
  WHERE mr.organization_id = :o AND mr.module_id = 'crm'
    AND EXISTS (SELECT 1 FROM module_role_permissions g
                WHERE g.role_id = mr.id AND g.permission LIKE 'fpna\\_%')
), x AS (
  SELECT r.*, (r.has_grant OR r.rule) AS keeps,
    CASE WHEN r.has_grant OR r.rule THEN 0 ELSE greatest(r.people - r.assigned, 0) END AS without
  FROM r
  WHERE (CAST(:role AS uuid) IS NULL OR r.id = CAST(:role AS uuid))
)
"""


def _origin(has_grant: bool, by_migration: bool) -> Origin:
    if not has_grant:
        return "none"
    return "migration" if by_migration else "independent"


async def access_impact(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    page: PageParams,
    flt: Rc432AccessImpactFilter,
) -> Rc432AccessImpactPage:
    """The caller has been checked (permission, all departments) and the project belongs to them."""
    args = {
        "o": organization_id, "p": project_id, "grant": ALL, "cross": sorted(CROSS_DEPARTMENT_MODULES),
        "role": flt.role_id,
    }  # fmt: skip
    where = "WHERE NOT x.keeps" if flt.affected_only else ""
    summary = (
        await session.execute(
            text(
                _ROLES + "SELECT count(*) AS roles, coalesce(sum(people), 0) AS people,"
                " coalesce(sum(people) FILTER (WHERE keeps), 0) AS kept,"
                " coalesce(sum(people) FILTER (WHERE NOT keeps), 0) AS limited,"
                " coalesce(sum(without), 0) AS without,"
                " count(*) FILTER (WHERE has_grant AND by_migration) AS removed,"
                " count(*) FILTER (WHERE has_grant AND NOT by_migration) AS kept_grants"
                f" FROM x {where}"
            ),
            args,
        )
    ).one()
    rows = (
        await session.execute(
            text(_ROLES + f"SELECT * FROM x {where} ORDER BY name, id LIMIT :n OFFSET :off"),
            {**args, "n": page.limit, "off": page.offset},
        )
    ).all()
    items = [
        Rc432AccessImpactRole(
            role_id=r.id,
            role_name=r.name,
            people=r.people,
            fpna_permissions=list(r.perms),
            has_all_departments_grant=r.has_grant,
            migration_rule_grants=r.rule,
            grant_origin=_origin(r.has_grant, r.by_migration),
            removed_on_rollback=r.has_grant and r.by_migration,
            people_with_assignment=r.assigned,
            people_without_department=r.without,
            impact="keeps_all_departments"
            if r.keeps
            else ("limited_to_assignments" if r.assigned else "no_department_access"),
        )  # fmt: skip
        for r in rows
    ]
    return Rc432AccessImpactPage(
        project_id=project_id,
        rule=RULE,
        summary=Rc432AccessImpactSummary(
            roles=summary.roles,
            people=summary.people,
            keep_all_departments=summary.kept,
            limited_to_assignments=summary.limited,
            without_department=summary.without,
            grants_removed_on_rollback=summary.removed,
            grants_kept_on_rollback=summary.kept_grants,
        ),  # fmt: skip
        items=items,
        total=summary.roles,
        limit=page.limit,
        offset=page.offset,
    )
