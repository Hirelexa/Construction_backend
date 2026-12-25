# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""The acceptance fixture builders (F03, F11, F14, F17) run here against the in-process application and
the test database, exactly as the seed scripts run them against the local demo: every figure is the
expected one, a second run changes nothing, and no other project is touched. Synthetic data only."""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.files import TrustAllScanner
from app.core.storage import document_storage
from app.modules.auth.service import IdentityService
from app.modules.forecast.service import process_pending
from app.modules.planhub.files import scan_pending
from scripts import fixture_accounts as fx
from scripts import seed_fpna_f14_demo as f14
from scripts import seed_fpna_fixtures_demo as seed
from scripts.fixture_build import FY, TODAY, FixtureError
from scripts.fixture_runtime import Refused
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM


class AppRuntime:
    """The builders' runtime on the in-process application: queued work is run inline by ``settle``."""

    def __init__(
        self, api: AsyncClient, session: AsyncSession, app_role: AppRole, org: Any
    ) -> None:
        self.api, self.session, self.app_role, self.org = api, session, app_role, org
        self.emails = {"maker": ADMIN, "checker": PM}

    def email(self, who: str) -> str:
        return self.emails[who]

    async def call(
        self,
        who: str,
        method: str,
        tail: str,
        body: Any = None,
        *,
        params: Any = None,
        files: Any = None,
        expect: tuple[int, ...] = (200, 201, 202),
    ) -> Any:
        kw: dict[str, Any] = {"params": params, "headers": {"Idempotency-Key": uuid.uuid4().hex}}
        if body is not None:
            kw["json"] = body
        if files is not None:
            kw["files"] = files
        r = await inv.call(self.api, method, tail, self.emails[who], **kw)
        if r.status_code not in expect:
            raise Refused(method, tail, r.status_code, r.text)
        return r.json() if r.content else None

    async def execute(self, statement: str, **params: Any) -> None:
        async with inv.tamper(self.session, self.app_role):
            await self.session.execute(text(statement), {"o": self.org, **params})

    async def scalar(self, statement: str, **params: Any) -> Any:
        async with inv.tamper(self.session, self.app_role):
            return await self.session.scalar(text(statement), {"o": self.org, **params})

    async def rows(self, statement: str, **params: Any) -> list[Any]:
        async with inv.tamper(self.session, self.app_role):
            return list(
                (await self.session.execute(text(statement), {"o": self.org, **params})).all()
            )

    async def settle(self) -> None:
        async with inv.tamper(self.session, self.app_role):
            await scan_pending(self.session, document_storage(get_settings()), TrustAllScanner())
            await process_pending(self.session)


async def runtime(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> AppRuntime:
    async with inv.tamper(session, app_role):
        org = await session.scalar(
            text("select id from organizations where name = 'Acme Builders'")
        )
    return AppRuntime(api, session, app_role, org)


async def counts(rt: AppRuntime, pid: str) -> dict[str, int]:
    out = {}
    for table in ("fpna_plans", "expenses", "fpna_cash", "fpna_facilities", "fpna_debt_events", "bank_accounts", "bookings", "invoices", "spend_entries", "fpna_insights", "approval_workflows"):  # fmt: skip
        out[table] = int(
            await rt.scalar(f"select count(*) from {table} where project_id = :p", p=pid)  # noqa: S608 - fixed table names
        )
    return out


async def unrelated(rt: AppRuntime) -> str:
    made = await rt.call("maker", "POST", "/projects", {"code": "other-acc", "name": "Unrelated (synthetic)"})  # fmt: skip
    return str(made["id"])


async def test_f03_every_record_in_april_and_the_figures_do_not_move_with_the_query_date(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    rt = await runtime(api, session, app_role)
    other = await unrelated(rt)
    first = await seed.build_f03(rt)
    assert first["fiscal_start"] == str(FY)
    assert first["month"] == f"{FY:%Y-%m}"
    assert all(v.startswith(f"{FY:%Y-%m}") for v in first["dates"].values())  # all in April
    assert first["line_1_april"] == {
        "revised": "1000000.00", "consumed": "700000.00", "open_commitments": "100000.00",
        "unpaid_in_consumed": "100000.00", "cleared_cash": "600000.00", "available": "200000.00",
        "transferable": "200000.00",
    }  # fmt: skip
    # nothing of April leaks into a later month when the year is asked for (the old defect: the unpaid
    # bill and the labour commitment were counted in the month of the query, as consumption)
    year = await rt.call(
        "maker", "GET", f"/projects/{first['project_id']}/fpna/utilization",
        params={"scope": "project", "start": str(FY), "end": f"{FY.year + 1}-03-31", "plan_id": first["plan_id"], "limit": 100},
    )  # fmt: skip
    line = first["lines"]["carry_forward"]
    later = [r for r in year["items"] if r["line_key"] == line and r["month"] != f"{FY:%Y-%m}"]
    assert later
    assert all((r["consumed"], r["open_commitments"]) == ("0.00", "0.00") for r in later)
    before = await counts(rt, first["project_id"])
    again = await seed.build_f03(rt)  # idempotent: found, only read back
    assert again == first
    assert await counts(rt, first["project_id"]) == before
    assert await rt.scalar("select count(*) from projects where code = 'f03-acc'") == 1
    assert set((await counts(rt, other)).values()) == {0}  # the unrelated project is untouched


async def test_f03_payment_terms_do_not_change_the_month_a_cost_belongs_to(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """Root cause of the demo defect ('rows fall in May', '4 lakh transferable'): utilization took the
    month of the expected payment (and, once overdue, of the query) instead of the month incurred."""
    rt = await runtime(api, session, app_role)
    rec = await seed.build_f03(rt)
    for days in (30, None):  # 30-day terms put the payment in May; no terms leave it undated
        await rt.execute(
            "update forecast_settings set contractor_payment_days = :d where project_id = :p",
            d=days, p=rec["project_id"],
        )  # fmt: skip
        for start, end in ((FY, FY.replace(day=30)), (FY, TODAY)):
            rows = await seed.f03_rows(rt, rec["project_id"], rec["plan_id"], start, end)
            got = {r["line_key"]: r for r in rows}[rec["lines"]["carry_forward"]]
            assert (got["consumed"], got["open_commitments"], got["transferable"]) == (
                "700000.00", "100000.00", "200000.00",
            ), (days, start, end, got)  # fmt: skip


async def test_f03_a_half_made_fixture_is_reported_and_left_alone(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    rt = await runtime(api, session, app_role)
    await rt.call("maker", "POST", "/projects", {"code": "f03-acc", "name": "F03 Budget Acceptance (synthetic)"})  # fmt: skip
    with pytest.raises(FixtureError, match="interrupted"):
        await seed.build_f03(rt)


async def test_f11_loan_lifecycle_and_classification_of_every_line(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    rt = await runtime(api, session, app_role)
    rec = await seed.build_f11(rt)
    assert (rec["cash_before_expenses"], rec["outstanding"], rec["undrawn"], rec["drawn"]) == (
        "35000000.00", "20000000.00", "30000000.00", "20000000.00",
    )  # fmt: skip
    assert rec["recognized_revenue"] is None  # borrowing is never revenue
    assert rec["financing_in"] == "20000000.00"
    assert rec["collected"] == "10000000.00"
    # sanction -> draw -> interest -> repayment: the version shows the schedule as financing outflows
    assert rec["forecast_engine"].startswith("fpna-forecast/")
    assert Decimal(rec["forecast_principal"]) > 0
    assert Decimal(rec["forecast_interest"]) > 0
    # debt service is on the 2 crore drawn, not the 5 crore sanction (scaled by 0.4)
    jan = next(p for p in rec["periods"] if p["start"] == "2027-01-01")
    assert (jan["interest"], jan["principal"]) == ("166666.67", "258274.23")
    by_class = {(x["direction"], x["class"]) for x in rec["lines"]}
    assert ("in", "financing") in by_class  # the draw
    # interest and repayments are the schedule's, in the financing-out columns of the version
    assert rec["debt_service"]
    assert all(x["class"] == "financing" for x in rec["debt_service"])
    receipt = [x for x in rec["lines"] if "receipt" in x["reference"]]
    assert [(x["direction"], x["class"], x["amount"]) for x in receipt] == [
        ("in", "operating", "10000000.00")
    ]
    assert all(x["class"] == "financing" for x in rec["lines"] if x not in receipt)
    assert by_class == {("in", "financing"), ("in", "operating")}
    first_row = rec["schedule_first_rows"][0]
    assert first_row  # the indicative or contractual schedule exists
    again = await seed.build_f11(rt)
    assert again["facility_id"] == rec["facility_id"]
    assert again["forecast_id"] == rec["forecast_id"]
    assert await rt.scalar("select count(*) from fpna_facilities where project_id = :p", p=rec["project_id"]) == 1  # fmt: skip


async def test_f14_restores_versioned_forecasts_85_with_and_35_without_new_borrowing(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    rt = await runtime(api, session, app_role)
    rec = await f14.build_f14(rt)
    assert (rec["closing_with_financing"], rec["closing_without_new_borrowing"]) == (
        "8500000.00", "3500000.00",
    )  # fmt: skip
    assert all(v["version_known"] for v in rec["versions"])
    before = await counts(rt, rec["project_id"])
    again = await f14.build_f14(rt, rec["project_id"])  # restore an existing project by id
    assert (
        again["forecast_with_financing_id"] == rec["forecast_with_financing_id"]
    )  # reused snapshot
    assert await counts(rt, rec["project_id"]) == before  # nothing added, nothing deleted
    # a project that is not the F14 fixture is refused, untouched
    other = await unrelated(rt)
    with pytest.raises(FixtureError, match="not the F14 fixture"):
        await f14.build_f14(rt, other)


async def test_f17_all_six_rules_fire_with_their_evidence_and_the_fixture_accounts_can_read_them(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, identity: IdentityService
) -> None:
    rt = await runtime(api, session, app_role)
    rec = await seed.build_f17(rt)
    ins = rec["insights"]
    assert set(ins) == set(seed.F17_KINDS)
    assert ins["overrun"]["evidence"] == {"overrun": "500000.00", "revised": "1000000.00"}
    assert ins["underspend"]["evidence"] == {"transferable": "1000000.00", "revised": "1000000.00"}
    assert ins["collection_risk"]["evidence"] == {"overdue": "2000000.00", "owed": "2000000.00"}
    assert ins["channel_cost"]["evidence"] == {"cost_per_booking": "300000.00", "bookings": "1"}
    assert set(ins["shortage"]["evidence"]) == {"first_breach", "peak_gap"}
    assert set(ins["debt_dependency"]["evidence"]) == {"first_breach_without_financing"}
    for i in ins.values():  # deterministic: labelled as the rules, never as a model
        assert (i["generated_by"], i["model_version"]) == ("rules", "rules-1")
    assert "channel_cost" not in rec["no_bookings_kinds"]  # no invented cost per booking
    before = await counts(rt, rec["project_id"])
    again = await seed.build_f17(rt)
    assert {k: v["id"] for k, v in again["insights"].items()} == {
        k: v["id"] for k, v in ins.items()
    }  # one finding is one record
    assert await counts(rt, rec["project_id"]) == before
    # the dedicated accounts: F17 reads the six; the F18 'denied' account is refused and writes nothing
    creds: dict[str, dict[str, str]] = {}
    async with inv.tamper(session, app_role):
        added = await fx.apply(session, identity, rt.org, creds)
        rows = await fx.verify(session, rt.org)
    assert added == 4  # f17, f18 and f18_denied on f17-acc; f17 on f17nb-acc
    assert [n for n, good in rows if not good and "f17" in n] == []
    seen = await login_call(api, creds["fixture_f17"], "GET", f"/projects/{rec['project_id']}/fpna/insights", params={"limit": 100})  # fmt: skip
    assert seen.status_code == 200, seen.text
    assert set(seed.F17_KINDS) <= {i["kind"] for i in seen.json()["items"]}
    n = await rt.scalar(
        "select count(*) from fpna_insights where project_id = :p", p=rec["project_id"]
    )
    denied = await login_call(
        api, creds["fixture_f18_denied"], "POST", f"/projects/{rec['project_id']}/fpna/insights/analyse",
        json={"forecast_id": rec["forecast_reserve_breach_id"], "month": rec["month"]},
    )  # fmt: skip
    assert denied.status_code == 403, denied.text
    assert await rt.scalar("select count(*) from fpna_insights where project_id = :p", p=rec["project_id"]) == n  # fmt: skip


async def login_call(
    api: AsyncClient, cred: dict[str, str], method: str, tail: str, **kw: Any
) -> Any:
    api.cookies.clear()
    r = await api.post(f"{inv.API}/auth/login", json=cred)
    assert r.status_code == 200, r.text
    headers = {
        "Authorization": f"Bearer {r.json()['access_token']}",
        "Idempotency-Key": uuid.uuid4().hex,
    }
    return await api.request(method, f"{inv.API}{tail}", headers=headers, **kw)
