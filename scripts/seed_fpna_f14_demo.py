# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""The F14 acceptance project, in a LOCAL database: its own synthetic project whose cash plan is exactly

    opening balance 50 lakh, customer collections 100 lakh, other receipts 5 lakh, new borrowing 50 lakh,
    total outflows 120 lakh  ->  closing 85 lakh with the new borrowing, 35 lakh without it.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_f14_demo --credentials-file /private/tmp/claude-501/demo_credentials.json \\
      --out ../Implementation_References/RC4_runtime/f14-synthetic.json

The project and its bank account are made through the API. The four expected movements are cash-plan
assumptions (the way the tests make them: collections and outflows cannot be typed through the API, they
come from ERP records), dated next month. The script then runs both forecasts through the API and refuses
to write the file unless the closings are 85 and 35 lakh. Refuses outside local/test.
"""

import argparse
import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from scripts.seed_planning_demo import ORG, guard
from scripts.throttle import retry_after

TODAY = datetime.now(UTC).date()
FLOWS = (
    ("collections", "in", "10000000.00", "operating", "booking"),
    ("other-receipts", "in", "500000.00", "operating", "other_receipts"),
    ("new-borrowing", "in", "5000000.00", "financing", "financing_in"),
    ("outflows", "out", "12000000.00", "operating", "contractor"),
)


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    url = guard(args.api)
    creds = json.loads(Path(args.credentials_file).read_text())
    http = httpx.AsyncClient(base_url=args.api.rstrip("/") + "/api/v1", timeout=180)
    token: dict[str, str] = {}

    async def call(
        who: str,
        method: str,
        tail: str,
        body: Any = None,
        expect: tuple[int, ...] = (200, 201, 202),
    ) -> Any:
        if who not in token:
            for _ in range(30):
                r = await http.post("/auth/login", json=creds[who])
                if r.status_code != 429:
                    break
                await asyncio.sleep(retry_after(r))
            r.raise_for_status()
            token[who] = r.json()["access_token"]
        r = await http.request(
            method,
            tail,
            json=body,
            headers={"Authorization": f"Bearer {token[who]}", "Idempotency-Key": uuid.uuid4().hex},
        )
        if r.status_code not in expect:
            raise SystemExit(f"{method} {tail} -> {r.status_code} {r.text[:300]}")
        return r.json() if r.content else None

    project = await call(
        "admin",
        "POST",
        "/projects",
        {"code": f"f14-{uuid.uuid4().hex[:4]}", "name": "F14 Acceptance (synthetic)"},
    )
    account = await call(
        "admin", "POST", f"/projects/{project['id']}/bank-accounts",
        {"name": "F14 escrow (synthetic)", "bank_name": "Synthetic Bank", "account_last4": "1414", "account_type": "current",
         "opening_balance": "5000000.00", "opening_date": str(TODAY - timedelta(days=60))},
    )  # fmt: skip
    due = (TODAY.replace(day=1) + timedelta(days=40)).replace(day=10)
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    async with create_session_factory(engine)() as session:
        org = await session.scalar(text("select id from organizations where name = :n"), {"n": ORG})
        await bind_tenant(session, org)
        for key, direction, amount, klass, hint in FLOWS:
            src = {
                "module": "sales",
                "entity_type": "manual",
                "entity_id": str(uuid.uuid4()),
                "project_id": project["id"],
                "version": 1,
                "reference": key,
                "hint": hint,
            }
            await session.execute(
                text(
                    "insert into fpna_cash (id, organization_id, project_id, obligation_key, source, direction, class, stage, amount, remaining, due_on, forecast_on, digest) values (gen_random_uuid(), :o, :p, :k, cast(:s as jsonb), :d, :c, 'invoiced', :a, :a, :due, :due, 'f14')"
                ),
                {
                    "o": org,
                    "p": project["id"],
                    "k": f"assumption:{key}",
                    "s": json.dumps(src),
                    "d": direction,
                    "c": klass,
                    "a": amount,
                    "due": due,
                },
            )
        await session.commit()
    await engine.dispose()

    async def run(include: bool) -> dict[str, Any]:
        body = {
            "scope": "project",
            "as_of": str(TODAY),
            "start": str(TODAY.replace(day=1)),
            "months": 3,
            "grain": "month",
            "opening_source_id": account["id"],
            "reserve": "0.00",
            "include_financing": include,
        }
        job = await call("admin", "POST", f"/projects/{project['id']}/fpna/forecasts/run", body)
        for _ in range(60):
            state = await call("admin", "GET", f"/projects/{project['id']}/fpna/jobs/{job['id']}")
            if state["state"] in ("succeeded", "failed"):
                break
            await asyncio.sleep(5)
        if state["state"] != "succeeded":
            raise SystemExit(f"the forecast did not finish: {state}")
        result: dict[str, Any] = await call(
            "admin", "GET", f"/projects/{project['id']}/fpna/forecasts/{state['result_id']}"
        )
        return result

    with_new, without = await run(True), await run(False)
    closing_with, closing_without = (
        with_new["periods"][-1]["closing"],
        without["periods"][-1]["closing"],
    )
    if (closing_with, closing_without) != ("8500000.00", "3500000.00"):
        raise SystemExit(f"unexpected closings: {closing_with} and {closing_without}")
    Path(args.out).write_text(
        json.dumps(
            {
                "project_id": project["id"],
                "bank_account_id": account["id"],
                "organization_id": str(org),
                "movements_due_on": str(due),
                "opening": "5000000.00",
                "collections": "10000000.00",
                "other_receipts": "500000.00",
                "new_borrowing": "5000000.00",
                "outflows": "12000000.00",
                "closing_with_financing": closing_with,
                "closing_without_new_borrowing": closing_without,
                "forecast_with_financing_id": with_new["id"],
                "forecast_without_new_borrowing_id": without["id"],
            },
            indent=1,
        )
    )
    print(
        f"F14 project {project['id']}: closing {closing_with} with the new borrowing, {closing_without} without."
    )


if __name__ == "__main__":
    asyncio.run(main())
