# ruff: noqa: ASYNC240 - a local reporting script: fixed read-only SQL, printed output
"""Dry-run access-impact report for the default-deny department rule, in a LOCAL database. Changes nothing.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.report_fpna_access_impact --out ../Implementation_References/RC4_runtime/DEPARTMENT_ACCESS_IMPACT_REPORT.md

For every CRM role it shows how many active people hold it, whether it already carries the explicit
all-departments grant, whether the migration rule would grant it (it holds a cross-department planning
key), and, for the people of roles that would NOT be granted, how many have a department assignment and
how many would see no department until an administrator assigns one. Names and emails are never printed.
"""

import argparse
import asyncio
from pathlib import Path

from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from app.modules.auth.permissions import has_cross_department_powers
from scripts.seed_planning_demo import guard

KEY = "fpna_access:all_departments"
FPNA = "fpna_"


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    url = guard("http://127.0.0.1")
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    lines = [
        "| Organization | Role | People | Has the grant now | Migration grants it | "
        "People with an assignment | People who would see no department |",
        "|---|---|---:|---|---|---:|---:|",
    ]
    totals = {"people": 0, "kept": 0, "affected": 0}
    async with create_session_factory(engine)() as session:
        orgs = (
            await session.execute(text("select id, name from organizations order by name"))
        ).all()
        for org, name in orgs:
            await bind_tenant(session, org)
            roles = (
                await session.execute(
                    text(
                        "select id, name from module_roles where organization_id = :o and module_id = 'crm' order by name"
                    ),
                    {"o": org},
                )
            ).all()
            for rid, rname in roles:
                perms = frozenset(
                    (
                        await session.scalars(
                            text(
                                "select permission from module_role_permissions where role_id = :r"
                            ),
                            {"r": rid},
                        )
                    ).all()
                )
                if not any(p.startswith(FPNA) for p in perms):
                    continue
                people = (
                    await session.scalar(
                        text(
                            "select count(*) from module_memberships where role_id = :r and status = 'active'"
                        ),
                        {"r": rid},
                    )
                ) or 0
                has = KEY in perms
                rule = has or has_cross_department_powers(perms)
                assigned = 0
                if not rule:
                    assigned = (
                        await session.scalar(
                            text(
                                "select count(distinct s.user_id) from fpna_department_scopes s join users u on u.id = s.user_id "
                                "join module_memberships m on m.account_id = u.account_id and m.organization_id = u.organization_id "
                                "where m.role_id = :r and m.status = 'active' and s.organization_id = :o"
                            ),
                            {"r": rid, "o": org},
                        )
                    ) or 0
                none = 0 if rule else max(people - assigned, 0)
                totals["people"] += people
                totals["kept" if rule else "affected"] += people
                lines.append(
                    f"| {name} | {rname} | {people} | {'yes' if has else 'no'} | {'yes' if rule else 'no'} | {assigned} | {none} |"
                )
    await engine.dispose()
    body = (
        "# Department access impact (dry run)\n\n"
        "Read-only. Synthetic/local data. Rule: roles with a cross-department planning key keep full access "
        "through the explicit `fpna_access:all_departments` grant; every other role's people see only the "
        "departments assigned to them (none until assigned).\n\n"
        + "\n".join(lines)
        + f"\n\nPeople in roles with planning access: {totals['people']}; keep all-departments access: "
        f"{totals['kept']}; limited to assignments (none until assigned): {totals['affected']}.\n"
    )
    Path(args.out).write_text(body)
    print(body)


if __name__ == "__main__":
    asyncio.run(main())
