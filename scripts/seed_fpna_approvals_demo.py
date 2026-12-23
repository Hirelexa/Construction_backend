# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""Approval workflows for the financial planning subjects on more synthetic projects, in a LOCAL database.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_approvals_demo --credentials-file /private/tmp/claude-501/demo_credentials.json \\
      --project <project id> [--project <project id> ...]

Each subject gets the same one-level flow as the main synthetic project: a team role holding the project
manager and the Finance Head, and a workflow made, levelled and activated through the application's own
approval API (the team and its roles are inserted as the other seeds do). A project that already has an
active workflow for a subject is left as it is. Approval controls are not bypassed: the maker of a
record still cannot decide it. Refuses outside local/test or on a database that is not on this machine.
"""

import argparse
import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from scripts.seed_planning_demo import ORG, guard

SUBJECTS = (
    "fpna_budget",
    "fpna_adjustment",
    "fpna_revenue",
    "fpna_facility",
    "fpna_debt_event",
    "fpna_match",
    "fpna_closure",
    "fpna_transfer",
)


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--project", action="append", required=True)
    args = parser.parse_args()
    url = guard(args.api)
    creds = json.loads(Path(args.credentials_file).read_text())
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    todo: list[tuple[str, str, uuid.UUID]] = []
    async with create_session_factory(engine)() as session:
        org = await session.scalar(text("select id from organizations where name = :n"), {"n": ORG})
        await bind_tenant(session, org)
        employees = []
        for who in ("pm", "finance_head"):
            emp = await session.scalar(
                text(
                    "select e.id from employees e join users u on u.id = e.user_id where u.email = :e"
                ),
                {"e": creds[who]["email"]},
            )
            if emp is not None:
                employees.append(emp)
        for project in args.project:
            for subject in SUBJECTS:
                have = await session.scalar(
                    text(
                        "select 1 from approval_workflows where project_id = :p and subject_type = :s and status = 'active'"
                    ),
                    {"p": project, "s": subject},
                )
                if have:
                    continue
                role = uuid.uuid4()
                await session.execute(
                    text(
                        "insert into team_roles (id, organization_id, project_id, name) values (:i, :o, :p, :n)"
                    ),
                    {"i": role, "o": org, "p": project, "n": f"{subject} approver"},
                )
                for emp in employees:
                    await session.execute(
                        text(
                            "insert into team_members (id, organization_id, project_id, number, role_id, employee_id, allocation_percent, status) values (gen_random_uuid(), :o, :p, (select coalesce(max(number), 0) + 1 from team_members where project_id = :p), :r, :e, 100, 'active')"
                        ),
                        {"o": org, "p": project, "r": role, "e": emp},
                    )
                todo.append((project, subject, role))
        await session.commit()
    await engine.dispose()
    http = httpx.AsyncClient(base_url=args.api.rstrip("/") + "/api/v1", timeout=120)
    r = await http.post("/auth/login", json=creds["admin"])
    r.raise_for_status()
    head = {"Authorization": f"Bearer {r.json()['access_token']}"}

    async def call(method: str, tail: str, body: Any) -> Any:
        r = await http.request(
            method, tail, json=body, headers={**head, "Idempotency-Key": uuid.uuid4().hex}
        )
        if r.status_code not in (200, 201):
            raise SystemExit(f"{method} {tail} -> {r.status_code} {r.text[:300]}")
        return r.json()

    for project, subject, role in todo:
        flow = await call(
            "POST",
            f"/projects/{project}/approval-workflows",
            {"name": f"{subject} flow", "subject_type": subject, "status": "draft"},
        )
        await call(
            "POST",
            f"/projects/{project}/approval-levels",
            {
                "workflow_id": flow["id"],
                "level_order": 1,
                "name": "Checker",
                "approver_role_id": str(role),
            },
        )
        await call(
            "PUT",
            f"/projects/{project}/approval-workflows/{flow['id']}",
            {"name": f"{subject} flow", "subject_type": subject, "status": "active"},
        )
    print(f"{len(todo)} workflow(s) made on {len(args.project)} project(s).")


if __name__ == "__main__":
    asyncio.run(main())
