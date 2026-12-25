# ruff: noqa: ASYNC240 - a local verification script: fixed SQL, printed results
"""Live check of the RC4.3.2 synthetic accounts on the running local backend. Prints a pass/fail table; never
prints a password or a token.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.verify_fpna_access_demo --credentials-file /private/tmp/claude-501/demo_credentials.json

One login per account (the throttle is untouched). It creates a synthetic bank row and cash entry on the
common project (Cedar) for the ownership journey, and a policy that it retires at the end. Local only.
"""

import argparse
import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from scripts.seed_planning_demo import ORG, guard
from scripts.throttle import retry_after

CEDAR = "aa3f7a34-0e23-4989-ad4e-b1b13823fc86"
TODAY = datetime.now(UTC).date()
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    args = parser.parse_args()
    url = guard(args.api)
    creds = json.loads(Path(args.credentials_file).read_text())
    http = httpx.AsyncClient(base_url=args.api.rstrip("/") + "/api/v1", timeout=120)
    tokens: dict[str, str] = {}

    async def call(
        who: str, method: str, tail: str, body: Any = None, params: Any = None
    ) -> httpx.Response:
        if who not in tokens:
            for _ in range(30):  # the login throttle is respected: wait it out
                r = await http.post("/auth/login", json=creds[who])
                if r.status_code != 429:
                    break
                await asyncio.sleep(retry_after(r))
            r.raise_for_status()
            tokens[who] = r.json()["access_token"]
        return await http.request(
            method, tail, json=body, params=params,
            headers={"Authorization": f"Bearer {tokens[who]}", "Idempotency-Key": uuid.uuid4().hex},
        )  # fmt: skip

    fp = f"/projects/{CEDAR}/fpna"
    # 1. every account sees the common project
    for who in (
        "accounts",
        "accounts_maker_2",
        "accounts_supervisor",
        "accounts_checker",
        "finance_head",
        "policy_admin",
        "policy_viewer",
        "policy_approver",
        "viewer",
    ):
        r = await call(who, "GET", "/projects", params={"limit": 100})
        names = [p["id"] for p in r.json().get("items", [])] if r.status_code == 200 else []
        check(f"{who}: sees the common project", CEDAR in names, f"{r.status_code}")
    # 2. policy roles
    org = None
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    async with create_session_factory(engine)() as s:
        org = await s.scalar(text("select id from organizations where name = :n"), {"n": ORG})
        await bind_tenant(s, org)
        roles = {
            r.name: r.id
            for r in (
                await s.execute(
                    text(
                        "select id, name from module_roles where organization_id = :o and module_id = 'crm'"
                    ),
                    {"o": org},
                )
            ).all()
        }
    two = [roles["Finance"], roles["Project manager"]]
    body = {
        "name": f"Verify {uuid.uuid4().hex[:6]}", "transaction_type": "inter_project_transfer", "currency": "INR", "min_amount": "0.00",
        "max_amount": "1000.00", "mode": "sequential", "required_count": 2, "delegation_allowed": False, "effective_from": "2020-01-01",
        "levels": [{"order": 1, "name": "Finance", "approver_role_id": str(two[0])}, {"order": 2, "name": "Manager", "approver_role_id": str(two[1])}],
        "reason": "Synthetic verification band",
    }  # fmt: skip
    check(
        "policy_viewer: lists policies",
        (await call("policy_viewer", "GET", f"{fp}/approval-policies")).status_code == 200,
    )
    check(
        "policy_viewer: cannot create",
        (await call("policy_viewer", "POST", f"{fp}/approval-policies", body)).status_code == 403,
    )
    check(
        "viewer (restricted): no policy access",
        (await call("viewer", "GET", f"{fp}/approval-policies")).status_code == 403,
    )
    check(
        "policy_admin: validates",
        (await call("policy_admin", "POST", f"{fp}/approval-policies/validate", body)).status_code
        == 200,
    )
    made = await call("policy_admin", "POST", f"{fp}/approval-policies", body)
    check(
        "policy_admin: creates a draft",
        made.status_code == 201,
        made.text[:120] if made.status_code != 201 else "",
    )
    if made.status_code == 201:
        pol = made.json()
        act = {"expected_version": pol["version"], "action": "activate", "reason": "Verification"}
        check(
            "policy_admin: cannot activate their own draft",
            (
                await call(
                    "policy_admin", "POST", f"{fp}/approval-policies/{pol['id']}/actions", act
                )
            ).status_code
            == 403,
        )
        check(
            "policy_viewer: cannot activate",
            (
                await call(
                    "policy_viewer", "POST", f"{fp}/approval-policies/{pol['id']}/actions", act
                )
            ).status_code
            == 403,
        )
        done = await call(
            "policy_approver", "POST", f"{fp}/approval-policies/{pol['id']}/actions", act
        )
        check(
            "policy_approver: activates the independent draft",
            done.status_code == 200 and done.json()["status"] == "active",
            done.text[:100] if done.status_code != 200 else "",
        )
        sim = await call(
            "policy_admin",
            "POST",
            f"{fp}/approval-policies/simulate",
            {
                "transaction_type": "inter_project_transfer",
                "amount": "500.00",
                "project_id": CEDAR,
                "as_of": str(TODAY),
            },
        )
        check(
            "policy_admin: simulates the route",
            sim.status_code == 200 and sim.json()["coverage"] == "covered",
        )
        end = await call(
            "policy_approver",
            "POST",
            f"{fp}/approval-policies/{pol['id']}/actions",
            {
                "expected_version": done.json()["version"],
                "action": "retire",
                "reason": "Verification finished",
            },
        )
        check("policy_approver: retires it again", end.status_code == 200)
    # 3. the reconciliation journey on the common project
    async with create_session_factory(engine)() as s:
        await bind_tenant(s, org)
        acct = await s.scalar(
            text(
                "select id from bank_accounts where project_id = :p and organization_id = :o and is_active order by created_at limit 1"
            ),
            {"p": CEDAR, "o": org},
        )
        stmt, line, ref = uuid.uuid4(), uuid.uuid4(), uuid.uuid4().hex[:8]
        await s.execute(
            text(
                "insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'verify.csv', :h, 1)"
            ),
            {"s": stmt, "o": org, "a": acct, "d": TODAY, "h": uuid.uuid4().hex},
        )
        await s.execute(
            text(
                "insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id, txn_date, description, line_hash, debit, credit, reference) values (:l, :o, :a, :st, :d, 'Synthetic verification payment', :h, 7000, 0, :r)"
            ),
            {
                "l": line,
                "o": org,
                "a": acct,
                "st": stmt,
                "d": TODAY,
                "h": uuid.uuid4().hex,
                "r": ref,
            },
        )
        cash = uuid.uuid4()
        src = {
            "module": "sales",
            "entity_type": "manual",
            "entity_id": str(uuid.uuid4()),
            "project_id": CEDAR,
            "version": 1,
            "reference": f"verify-{ref}",
            "hint": "contractor",
        }
        await s.execute(
            text(
                "insert into fpna_cash (id, organization_id, project_id, obligation_key, source, direction, class, stage, amount, remaining, due_on, forecast_on, digest) values (:i, :o, :p, :k, cast(:s as jsonb), 'out', 'operating', 'invoiced', 7000, 7000, :d, :d, 'verify')"
            ),
            {
                "i": cash,
                "o": org,
                "p": CEDAR,
                "k": f"assumption:verify-{ref}",
                "s": json.dumps(src),
                "d": TODAY,
            },
        )
        await s.commit()
    await engine.dispose()
    rows = (
        await call(
            "accounts",
            "GET",
            f"{fp}/bank-rows",
            params={"start": str(TODAY), "end": str(TODAY), "account_id": str(acct)},
        )
    ).json()["items"]
    row = next(r for r in rows if r["id"] == str(line))
    cash_rows = (
        await call(
            "accounts",
            "GET",
            f"{fp}/cash",
            params={
                "start": str(TODAY),
                "end": str(TODAY),
                "scope": "project",
                "direction": "out",
                "limit": 100,
            },
        )
    ).json()["items"]
    entry = next(c for c in cash_rows if c["obligation_key"] == f"assumption:verify-{ref}")
    data = {
        "bank_row_id": row["id"],
        "bank_version": row["version"],
        "reason": "Synthetic ownership journey",
        "allocations": [
            {
                "cash_id": entry["id"],
                "version": entry.get("version", 1),
                "amount": "7000.00",
            }
        ],
    }
    made_match = await call("accounts", "POST", f"{fp}/matches", data)
    check(
        "Maker A: prepares a match",
        made_match.status_code == 201,
        made_match.text[:140] if made_match.status_code != 201 else "",
    )
    m = made_match.json()
    edit = {
        "expected_version": m["version"],
        "reason": "Correction",
        "allocations": data["allocations"],
    }
    check(
        "Maker B: cannot edit Maker A's draft",
        (await call("accounts_maker_2", "PUT", f"{fp}/matches/{m['id']}", edit)).status_code == 403,
    )
    check(
        "Supervisor: sees the match history",
        (await call("accounts_supervisor", "GET", f"{fp}/matches/{m['id']}/history")).status_code
        == 200,
    )
    owner_b = (await call("accounts_maker_2", "GET", f"{fp}/department-scopes/me")).status_code
    users = {k: v for k, v in (await _user_ids(url, org, creds)).items()}
    moved = await call(
        "accounts_supervisor",
        "POST",
        f"{fp}/matches/{m['id']}/reassign",
        {
            "expected_version": m["version"],
            "to_user_id": users["accounts_maker_2"],
            "reason": "Covering for leave",
        },
    )
    check(
        "Supervisor: reassigns with a reason",
        moved.status_code == 200,
        moved.text[:140] if moved.status_code != 200 else f"dept-scope/me={owner_b}",
    )
    m2 = (await call("accounts_maker_2", "GET", f"{fp}/matches/{m['id']}")).json()
    check(
        "Maker A: no longer holds it",
        (
            await call(
                "accounts",
                "PUT",
                f"{fp}/matches/{m['id']}",
                {
                    "expected_version": m2["version"],
                    "reason": "x y z",
                    "allocations": data["allocations"],
                },
            )
        ).status_code
        == 403,
    )
    sent = await call(
        "accounts_maker_2",
        "POST",
        f"{fp}/matches/{m['id']}/actions",
        {"expected_version": m2["version"], "action": "submit", "reason": "Send it"},
    )
    check(
        "Maker B: completes their step (submit)",
        sent.status_code == 200,
        sent.text[:140] if sent.status_code != 200 else "",
    )
    m3 = sent.json()
    decide = {
        "expected_version": m3["version"],
        "action": "approve",
        "reason": "Approve",
        "approval_id": m3["approval_id"],
    }
    for who in ("accounts", "accounts_supervisor", "accounts_maker_2"):
        check(
            f"{who}: cannot approve it",
            (await call(who, "POST", f"{fp}/matches/{m['id']}/actions", decide)).status_code == 403,
        )
    ok = await call("accounts_checker", "POST", f"{fp}/matches/{m['id']}/actions", decide)
    check(
        "Checker: independently approves",
        ok.status_code == 200 and ok.json()["status"] == "approved",
        ok.text[:140] if ok.status_code != 200 else "",
    )
    width = max(len(n) for n, _o, _d in RESULTS)
    for n, o, d in RESULTS:
        print(f"{'PASS' if o else 'FAIL'}  {n.ljust(width)}  {d}")
    print(f"\n{sum(1 for _n, o, _d in RESULTS if o)} of {len(RESULTS)} checks passed")


async def _user_ids(url: str, org: Any, creds: dict[str, Any]) -> dict[str, str]:
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    out: dict[str, str] = {}
    async with create_session_factory(engine)() as s:
        await bind_tenant(s, org)
        for k, v in creds.items():
            uid = await s.scalar(
                text("select u.id from users u where u.email = :e and u.organization_id = :o"),
                {"e": v["email"], "o": org},
            )
            if uid:
                out[k] = str(uid)
    await engine.dispose()
    return out


if __name__ == "__main__":
    asyncio.run(main())
