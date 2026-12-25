# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""The F14 acceptance project, in a LOCAL database: its own synthetic project whose cash plan is exactly

    opening balance 50 lakh, customer collections 100 lakh, other receipts 5 lakh, new borrowing 50 lakh,
    total outflows 120 lakh  ->  closing 85 lakh with the new borrowing, 35 lakh without it.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_f14_demo --credentials-file /private/tmp/claude-501/demo_credentials.json \\
      --out ../Implementation_References/RC4_runtime/f14-synthetic.json [--project-id <existing F14 project>]

Idempotent and restoring. With ``--project-id`` (the F14 project an earlier version of this script made,
whose two forecasts predate forecast versions) or when the fixed-code project ``f14-acc`` exists, the
project is checked (its name and its four movements must be exactly the F14 ones; nothing in it is
changed) and both forecasts are run again: each new snapshot carries its calculation version, the old
snapshots stay as they are (nothing is deleted). Otherwise the project is made first. The project, its
bank account and both forecasts go through the API; the four movements are cash-plan assumptions (the
way the tests make them), dated the 10th of next month. The script refuses to write the file unless the
closings are 85 and 35 lakh and both versions are known. Refuses outside local/test.
"""

import argparse
import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine, create_session_factory
from scripts import fixture_build as fb
from scripts.fixture_build import TODAY, FixtureError, month_start
from scripts.fixture_runtime import HttpRuntime, Runtime
from scripts.seed_planning_demo import ORG, guard

F14_CODE, F14_NAME, ACCOUNT = "f14-acc", "F14 Acceptance (synthetic)", "F14 escrow (synthetic)"
FLOWS = (
    ("collections", "in", "10000000.00", "operating", "booking"),
    ("other-receipts", "in", "500000.00", "operating", "other_receipts"),
    ("new-borrowing", "in", "5000000.00", "financing", "financing_in"),
    ("outflows", "out", "12000000.00", "operating", "contractor"),
)


async def movements(rt: Runtime, pid: str) -> dict[str, tuple[str, str, str]]:
    rows = await rt.rows(
        "select obligation_key, direction, class, amount from fpna_cash where project_id = :p and obligation_key like 'assumption:%'",
        p=pid,
    )
    return {r.obligation_key.split(":", 1)[1]: (r[1], r[2], f"{r[3]:.2f}") for r in rows}


async def build_f14(rt: Runtime, project_id: str | None = None) -> dict[str, Any]:
    want = {k: (d, c, a) for k, d, a, c, _ in FLOWS}
    if project_id is None:
        pid, new = await fb.project(rt, F14_CODE, F14_NAME)
    else:
        pid, new = project_id, False
        name = await rt.scalar(
            "select name from projects where id = :p and organization_id = :o", p=pid
        )
        if name != F14_NAME:
            raise FixtureError(f"project {pid} is not the F14 fixture (its name is {name!r})")
    if new:
        await fb.bank_account(rt, pid, ACCOUNT, "1414", "5000000.00", TODAY - timedelta(days=60))
        due = month_start(TODAY, 1).replace(day=10)
        for key, direction, amount, klass, hint in FLOWS:
            await fb.cash_assumption(rt, pid, key, direction, amount, due, klass=klass, hint=hint)
    have = await movements(rt, pid)
    if have != want:
        raise FixtureError(f"project {pid} does not hold exactly the F14 movements: {have}")
    due_on = await rt.scalar(
        "select min(due_on) from fpna_cash where project_id = :p and obligation_key like 'assumption:%'",
        p=pid,
    )
    account = await fb.account_by_name(rt, pid, ACCOUNT)
    with_new = await fb.forecast(rt, pid, account, include=True)
    without = await fb.forecast(rt, pid, account, include=False)
    closings = (with_new["periods"][-1]["closing"], without["periods"][-1]["closing"])
    if closings != ("8500000.00", "3500000.00"):
        raise FixtureError(f"unexpected F14 closings: {closings}")
    versions = [await fb.version_of(rt, pid, f["id"]) for f in (with_new, without)]
    if not all(v["version_known"] for v in versions):
        raise FixtureError(
            "an F14 snapshot has no recorded version (a legacy snapshot was reused: run again on another day)"
        )
    listed = await rt.call(
        "maker", "GET", f"/projects/{pid}/fpna/forecast-versions",
        params={"kind": "planning", "limit": 100},
    )  # fmt: skip
    ids = {v["forecast_id"] for v in listed["items"] if v["version_known"]}
    if not {with_new["id"], without["id"]} <= ids:
        raise FixtureError("the F14 versions are not listed")
    await rt.call(
        "maker", "GET", f"/projects/{pid}/fpna/forecast-versions/compare",
        params={"left": with_new["id"], "right": without["id"]},
    )  # fmt: skip
    return {
        "project_code": F14_CODE if project_id is None else None,
        "project_id": pid,
        "bank_account_id": account,
        "organization_id": str(rt.org),
        "movements_due_on": str(due_on),
        "opening": "5000000.00",
        "collections": "10000000.00",
        "other_receipts": "500000.00",
        "new_borrowing": "5000000.00",
        "outflows": "12000000.00",
        "closing_with_financing": closings[0],
        "closing_without_new_borrowing": closings[1],
        "forecast_with_financing_id": with_new["id"],
        "forecast_without_new_borrowing_id": without["id"],
        "versions": [
            {
                k: v[k]
                for k in ("forecast_id", "engine_version", "as_of", "trigger", "version_known")
            }
            for v in versions
        ],
        "listing": "GET /projects/{project}/fpna/forecast-versions?kind=planning",
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--project-id", help="the existing F14 project to restore")
    parser.add_argument("--maker", default="admin", help="credentials key of the maker")
    args = parser.parse_args()
    url = guard(args.api)
    creds = json.loads(Path(args.credentials_file).read_text())
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    async with create_session_factory(engine)() as s:
        org = await s.scalar(text("select id from organizations where name = :n"), {"n": ORG})
    rt = HttpRuntime(args.api, creds, engine, org, {"maker": args.maker, "checker": args.maker})
    try:
        out = await build_f14(rt, args.project_id)
    finally:
        await rt.aclose()
        await engine.dispose()
    Path(args.out).write_text(json.dumps(out, indent=1))
    print(
        f"F14 project {out['project_id']}: closing {out['closing_with_financing']} with the new borrowing, {out['closing_without_new_borrowing']} without; both versions known."
    )


if __name__ == "__main__":
    asyncio.run(main())
