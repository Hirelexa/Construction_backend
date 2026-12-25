"""Global search: GET /api/v1/search (docs/SEARCH.md).

Each test runs as the superuser and as a plain role, where row level security really applies.
All timestamps inside one test are equal (one transaction), so the "newest first" tie-break is not
asserted; the prefix-first ranking is.
"""

import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import Rule
from app.db.tenancy import bind_tenant, clear_bindings
from app.modules.auth.models import Role, RolePermission
from app.modules.auth.service import IdentityService
from app.modules.search import service as search_service
from app.modules.search.helpers import escape_like, mask_email, mask_phone
from tests import finance_support as fx
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM
from tests.test_sales_api import booked, convert, lead

ADMIN, SALES, VIEWER, BETA, ACCOUNTS = inv.ADMIN, inv.SALES, inv.VIEWER, inv.BETA, fx.ACCOUNTS
NOBODY = "nobody@acme.test"
call, ok = inv.call, inv.ok
world = inv.world
accounts = fx.accounts

PAN = "ABCPE1234K"
AADHAAR_LAST4 = "4321"
KINDS = ["leads", "opportunities", "buyers", "bookings", "units", "partners", "invoices"]
LABELS = ["Leads", "Opportunities", "Buyers", "Bookings", "Units", "Partners", "Invoices"]


@pytest.fixture
async def nobody(world: None, identity: IdentityService, session: AsyncSession) -> None:
    """A member whose role holds no searchable permission at all."""
    org = await session.scalar(text("select id from organizations where name = 'Acme Builders'"))
    await bind_tenant(session, org)
    role = Role(
        organization_id=org,
        name="Nobody",
        description="Can only see the dashboard",
        permissions=[RolePermission(permission="dashboard:view")],
    )
    session.add(role)
    await session.flush()
    await identity.create_user(
        org, role_id=role.id, email=NOBODY, name="Nobody Person", password=GOOD_PASSWORD,
        context=SYSTEM,
    )  # fmt: skip


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
    accounts: None,
    nobody: None,
) -> AsyncClient:
    inv._TOKENS.clear()
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


@dataclass
class Data:
    fin: fx.Fin  # the main project, "Cedar"
    other: fx.Fin  # a second project of the same organization
    beta: fx.Fin  # a project of another organization
    leads: dict[str, str]
    opportunity: str
    booking: str
    invoice: dict[str, Any]
    customers: dict[str, str]
    partner: str
    units: dict[str, str]


async def make_lead(
    api: AsyncClient, fin: fx.Fin, source: str, first: str, last: str, phone: str, who: str = ADMIN
) -> str:
    return await lead(api, fin.site, source, phone, who, first_name=first, last_name=last)


async def make_unit(api: AsyncClient, fin: fx.Fin, number: str, position: int = 1) -> str:
    site = fin.site
    body = {
        "tower_id": site.towers["A"], "unit_type_id": site.types["2 BHK"], "number": number,
        "floor": 3, "position": position, "facing": "East", "carpet_area": "800.00",
        "saleable_area": "1000.00", "base_rate": "5000.00",
    }  # fmt: skip
    created = await ok(await call(api, "POST", site.path("/units"), ADMIN, json=body), 201)
    return str(created["id"])


@pytest.fixture
async def data(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> Data:
    """Something called Sharma in every group, in the Cedar project, plus decoys elsewhere."""
    fin = await fx.build(api, session, app_role, ADMIN, "cedar")
    other = await fx.build(api, session, app_role, ADMIN, "tower")
    beta = await fx.build(api, session, app_role, BETA, "beta-tower")
    await inv.open_all(api, fin.site)
    sources = {}
    for who in (ADMIN, BETA):
        made = await ok(
            await call(
                api, "POST", "/lead-sources", who, json={"name": "Walk-in", "kind": "offline"}
            ),
            201,
        )
        sources[who] = str(made["id"])

    leads = {
        # The prefix match is created first, so "newest first" alone would put it last.
        "anil": await make_lead(api, fin, sources[ADMIN], "Sharma", "Anil", "+919811122233"),
        "priya": await make_lead(api, fin, sources[ADMIN], "Priya", "Sharma", "+919876543210"),
        "karan": await make_lead(api, fin, sources[ADMIN], "Karan", "Sharma", "+919844455566"),
        "sunil": await make_lead(api, fin, sources[ADMIN], "Sunil", "Sharma", "+919833344455", SALES),
        "meera": await make_lead(api, other, sources[ADMIN], "Meera", "Sharma", "+919822233344"),
        "bina": await make_lead(api, beta, sources[BETA], "Bina", "Sharma", "+919855566677", BETA),
    }  # fmt: skip
    opportunity = str((await convert(api, fin.site, leads["priya"]))["id"])
    booking = str((await booked(api, fin.site, leads["karan"]))["id"])
    invoice = await fx.raise_invoice(api, fin, booking, "123456.00")

    customers = {}
    for key, body in {
        "neha": {"full_name": "Neha Sharma", "phone": "9876500009", "pan": PAN,
                 "aadhaar_last4": AADHAAR_LAST4},
        "ira": {"full_name": "Ira Sharma", "email": "ira.sharma@example.com"},
        "zed": {"full_name": "Zed Verma", "phone": "9876500010"},
    }.items():  # fmt: skip
        created = await ok(await call(api, "POST", "/customers", ADMIN, json=body), 201)
        customers[key] = str(created["id"])
    partner = str(
        (
            await ok(
                await call(
                    api, "POST", "/partners", ADMIN,
                    json={"name": "Sharma Associates", "phone_e164": "+919800000001",
                          "company_name": "Sharma Realty"},
                ),
                201,
            )
        )["id"]
    )  # fmt: skip
    units = {
        "cedar": await make_unit(api, fin, "Sharma-01"),
        "other": await make_unit(api, other, "Sharma-02"),
    }
    return Data(fin, other, beta, leads, opportunity, booking, invoice, customers, partner, units)


async def search(
    api: AsyncClient, q: str, who: str | None = ADMIN, *, expect: int = 200, **params: Any
) -> Any:
    response = await call(api, "GET", "/search", who, params={"q": q, **params})
    return await ok(response, expect)


def groups(body: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    return {g["kind"]: g["items"] for g in body["groups"]}


def shown(body: dict[str, Any]) -> str:
    """Everything a person can read in the answer: titles and details."""
    return " | ".join(
        f"{i['title']} | {i['detail'] or ''}" for g in body["groups"] for i in g["items"]
    )


# --- the contract ------------------------------------------------------------------------------


async def test_search_is_closed_to_the_signed_out(api: AsyncClient, data: Data) -> None:
    assert (await call(api, "GET", "/search", None, params={"q": "sharma"})).status_code == 401
    assert (await call(api, "GET", "/search", None)).status_code == 401  # 401 before 422


async def test_every_group_is_found_in_its_fixed_order(api: AsyncClient, data: Data) -> None:
    body = await search(api, "sharma")
    assert body["query"] == "sharma"
    assert [g["kind"] for g in body["groups"]] == KINDS
    assert [g["label"] for g in body["groups"]] == LABELS
    by_kind = groups(body)
    for kind, items in by_kind.items():
        assert items, kind
        for item in items:
            assert set(item) == {"id", "title", "detail", "project_id"}
            uuid.UUID(item["id"])

    leads = {i["id"]: i for i in by_kind["leads"]}
    assert set(leads) == {data.leads[k] for k in ("anil", "priya", "karan", "sunil", "meera")}
    assert leads[data.leads["priya"]]["title"] == "Priya Sharma"
    assert leads[data.leads["priya"]]["project_id"] == data.fin.project
    assert leads[data.leads["meera"]]["project_id"] == data.other.project

    (opportunity,) = by_kind["opportunities"]
    assert opportunity["id"] == data.opportunity
    assert opportunity["title"] == "Priya Sharma"
    assert opportunity["detail"] == "OP-000001 · Opportunity Created"
    assert opportunity["project_id"] == data.fin.project

    buyers = {i["id"]: i for i in by_kind["buyers"]}
    assert set(buyers) == {data.customers["neha"], data.customers["ira"]}  # a customer id
    assert buyers[data.customers["neha"]]["title"] == "Neha Sharma"
    assert buyers[data.customers["neha"]]["project_id"] is None

    (booking,) = by_kind["bookings"]
    assert booking["id"] == data.booking
    assert booking["title"] == "BK-000001"
    assert booking["detail"] == "Karan Sharma · A-0101, A · Booked"
    assert booking["project_id"] == data.fin.project

    units = {i["id"]: i for i in by_kind["units"]}
    assert set(units) == {data.units["cedar"], data.units["other"]}
    assert units[data.units["cedar"]]["title"] == "Sharma-01"
    assert units[data.units["cedar"]]["detail"].startswith("A · 2 BHK · ")
    assert units[data.units["cedar"]]["project_id"] == data.fin.project

    (partner,) = by_kind["partners"]
    assert partner["id"] == data.partner
    assert partner["title"] == "Sharma Associates"
    assert partner["project_id"] is None
    assert "Sharma Realty" in partner["detail"]

    (invoice,) = by_kind["invoices"]
    assert invoice["id"] == data.invoice["id"]
    assert invoice["title"] == data.invoice["invoice_number"]
    assert invoice["detail"] == "Karan Sharma · ₹123,456.00 · Open"
    assert invoice["project_id"] == data.fin.project


async def test_a_unit_shows_its_tower_type_and_status(api: AsyncClient, data: Data) -> None:
    body = await search(api, "A-0101", project_id=data.fin.project)
    (unit,) = groups(body)["units"]
    assert unit["title"] == "A-0101"
    assert unit["detail"] == "A · 2 BHK · Booked"  # the booking took it
    assert unit["id"] == data.fin.units["A-0101"]
    # Searching by a part of the number finds the others of the same tower, numbers first.
    several = groups(await search(api, "0101", project_id=data.fin.project))["units"]
    assert {i["title"] for i in several} == {"A-0101", "B-0101"}


async def test_each_kind_is_found_by_its_own_text(api: AsyncClient, data: Data) -> None:
    only = {
        "anil": ("leads", data.leads["anil"]),
        "Zed Verma": ("buyers", data.customers["zed"]),
        "Sharma Associates": ("partners", data.partner),
        data.invoice["invoice_number"]: ("invoices", data.invoice["id"]),
        "BK-000001": ("bookings", data.booking),
    }
    for text_, (kind, entity) in only.items():
        body = await search(api, text_)
        assert entity in {i["id"] for i in groups(body).get(kind, [])}, (text_, kind)
    # A phone fragment finds the buyer, and the lead whose number it is a part of.
    body = await search(api, "500009")
    assert [i["id"] for i in groups(body)["buyers"]] == [data.customers["neha"]]
    assert "leads" not in groups(body)
    # Case does not matter.
    assert groups(await search(api, "SHARMA ASSOCIATES"))["partners"][0]["id"] == data.partner
    # Nothing matches: no groups, still 200.
    assert (await search(api, "no-such-thing"))["groups"] == []


async def test_the_query_is_trimmed_and_checked(api: AsyncClient, data: Data) -> None:
    assert (await search(api, "  sharma  "))["query"] == "sharma"
    for bad in ("a", " a ", "   ", "x" * 101):
        body = await search(api, bad, expect=422)
        assert body["error"]["code"] == "validation_error", bad
        assert body["error"]["details"][0]["field"] == "query.q"
    assert len((await search(api, "x" * 100))["groups"]) == 0
    missing = await call(api, "GET", "/search")
    assert missing.status_code == 422
    assert (
        await call(api, "GET", "/search", params={"q": "sharma", "limit": 0})
    ).status_code == 422
    assert (
        await call(api, "GET", "/search", params={"q": "sharma", "limit": 11})
    ).status_code == 422
    assert (
        await call(api, "GET", "/search", params={"q": "sharma", "project_id": "nope"})
    ).status_code == 422


async def test_limit_applies_per_group(api: AsyncClient, data: Data) -> None:
    default = groups(await search(api, "sharma"))
    assert len(default["leads"]) == 5  # five leads match; the default is 5
    one = groups(await search(api, "sharma", limit=1))
    assert [len(items) for items in one.values()] == [1] * len(KINDS)
    two = groups(await search(api, "sharma", limit=2))
    assert len(two["leads"]) == 2
    assert len(two["buyers"]) == 2
    assert len(two["units"]) == 2
    assert len(two["partners"]) == 1
    assert len(groups(await search(api, "sharma", limit=10))["leads"]) == 5


async def test_prefix_matches_come_first(api: AsyncClient, data: Data) -> None:
    # "Sharma Anil" was created before "Priya Sharma" and the others, so it is not the newest.
    leads = groups(await search(api, "sharma", project_id=data.fin.project))["leads"]
    assert leads[0]["id"] == data.leads["anil"]
    assert len(leads) == 4
    one = groups(await search(api, "sharma", project_id=data.fin.project, limit=1))["leads"]
    assert [i["id"] for i in one] == [data.leads["anil"]]
    # Units: a number that starts with the text before one that only contains it.
    await make_unit(api, data.fin, "X-Sharma", position=2)
    units = groups(await search(api, "sharma", project_id=data.fin.project))["units"]
    assert [i["title"] for i in units] == ["Sharma-01", "X-Sharma"]
    # Buyers and partners rank the same way.
    await ok(
        await call(
            api, "POST", "/customers", ADMIN,
            json={"full_name": "Sharma Zubin", "phone": "9876500011"},
        ),
        201,
    )  # fmt: skip
    buyers = groups(await search(api, "sharma"))["buyers"]
    assert buyers[0]["title"] == "Sharma Zubin"


async def test_percent_and_underscore_are_not_wildcards(api: AsyncClient, data: Data) -> None:
    for sneaky in ("sh%ma", "sh_rma", "%%", "__", "%harma", "\\\\", "s%", "_harma", "sharma\\"):
        assert (await search(api, sneaky))["groups"] == [], sneaky
    assert escape_like("a%b_c\\d") == "a\\%b\\_c\\\\d"
    # The phone fragment path and the invoice path escape too.
    assert (await search(api, "%%%%"))["groups"] == []
    assert (await search(api, "INV%"))["groups"] == []


# --- scoping -----------------------------------------------------------------------------------


async def test_a_project_narrows_everything_but_partners_and_buyers(
    api: AsyncClient, data: Data
) -> None:
    mine = groups(await search(api, "sharma", project_id=data.fin.project))
    assert data.leads["meera"] not in {i["id"] for i in mine["leads"]}
    assert {i["project_id"] for g in ("leads", "units") for i in mine[g]} == {data.fin.project}
    assert [i["id"] for i in mine["units"]] == [data.units["cedar"]]
    assert [i["id"] for i in mine["partners"]] == [data.partner]  # organization-wide
    assert [i["id"] for i in mine["invoices"]] == [data.invoice["id"]]

    elsewhere = groups(await search(api, "sharma", project_id=data.other.project))
    assert [i["id"] for i in elsewhere["leads"]] == [data.leads["meera"]]
    assert [i["id"] for i in elsewhere["units"]] == [data.units["other"]]
    assert [i["id"] for i in elsewhere["partners"]] == [data.partner]  # still found
    for kind in ("opportunities", "bookings", "invoices", "buyers"):
        assert kind not in elsewhere  # all of those belong to the first project


async def test_buyers_in_a_project_are_those_with_a_live_booking_there(
    api: AsyncClient, data: Data
) -> None:
    created = await ok(
        await call(
            api, "POST", "/customers", ADMIN,
            json={"full_name": "Tara Sharma", "phone": "9876500012"},
        ),
        201,
    )  # fmt: skip
    await ok(
        await call(
            api, "PUT", data.fin.path(f"/bookings/{data.booking}/parties"), ADMIN,
            json={"parties": [{"customer_id": created["id"], "role": "primary",
                               "share_percent": "100"}]},
        )
    )  # fmt: skip
    inside = groups(await search(api, "sharma", project_id=data.fin.project))["buyers"]
    assert [i["id"] for i in inside] == [created["id"]]
    assert "buyers" not in groups(await search(api, "sharma", project_id=data.other.project))


async def test_another_organizations_project_is_not_found_and_its_data_never_shows(
    api: AsyncClient, data: Data
) -> None:
    for who, project in ((ADMIN, data.beta.project), (BETA, data.fin.project)):
        body = await search(api, "sharma", who, expect=404, project_id=project)
        assert body["error"]["code"] == "not_found"
    assert (await search(api, "sharma", ADMIN, expect=404, project_id=str(uuid.uuid4())))["error"][
        "code"
    ] == "not_found"

    ours = await search(api, "sharma")
    assert data.leads["bina"] not in {i["id"] for g in ours["groups"] for i in g["items"]}
    assert "Bina" not in shown(ours)
    theirs = await search(api, "sharma", BETA)
    assert [g["kind"] for g in theirs["groups"]] == ["leads"]
    assert [i["id"] for i in theirs["groups"][0]["items"]] == [data.leads["bina"]]
    assert (await search(api, "A-0101", BETA, project_id=data.beta.project))["groups"][0][
        "kind"
    ] == "units"
    # The same unit number is in both organizations, and each only sees its own.
    ours_units = groups(await search(api, "A-0101"))["units"]
    their_units = groups(await search(api, "A-0101", BETA))["units"]
    assert {i["project_id"] for i in their_units} == {data.beta.project}
    assert {i["project_id"] for i in ours_units} <= {data.fin.project, data.other.project}


# --- permissions --------------------------------------------------------------------------------


async def test_a_group_needs_the_permission_of_its_own_list_endpoint(
    api: AsyncClient, data: Data
) -> None:
    # A sales executive: sales:view (own records only), owners:view, inventory:view; no finance,
    # no partners. The lead is their own, so it is found; the others' are not.
    body = await search(api, "sharma", SALES)
    seen = groups(body)
    assert [g["kind"] for g in body["groups"]] == ["leads", "buyers", "units"]
    assert [i["id"] for i in seen["leads"]] == [data.leads["sunil"]]
    assert "invoices" not in seen
    assert "partners" not in seen

    # Accounts: finance:view and owners:view only.
    body = await search(api, "sharma", ACCOUNTS)
    assert [g["kind"] for g in body["groups"]] == ["buyers", "invoices"]

    # A viewer holds every :view permission but not sales:view_all, so sees none of the leads,
    # opportunities and bookings that belong to someone else.
    body = await search(api, "sharma", VIEWER)
    assert [g["kind"] for g in body["groups"]] == ["buyers", "units", "partners", "invoices"]

    # Nobody searchable: 200 and an empty list, not 403.
    assert await search(api, "sharma", NOBODY) == {"query": "sharma", "groups": []}

    # The administrator sees everything.
    assert [g["kind"] for g in (await search(api, "sharma"))["groups"]] == KINDS


async def test_a_member_without_view_all_sees_only_their_own_sales_records(
    api: AsyncClient, data: Data
) -> None:
    leads = groups(await search(api, "sharma", SALES))["leads"]
    assert [i["title"] for i in leads] == ["Sunil Sharma"]
    # Their own opportunity and booking are found; the administrator's are not.
    await convert(api, data.fin.site, data.leads["sunil"], SALES)
    sunil_booking = await booked(api, data.fin.site, data.leads["sunil"], "A-0201", who=SALES)
    seen = groups(await search(api, "sharma", SALES))
    assert [i["title"] for i in seen["opportunities"]] == ["Sunil Sharma"]
    assert [i["id"] for i in seen["bookings"]] == [sunil_booking["id"]]
    # The project manager holds sales:view_all and sees all of them.
    assert len(groups(await search(api, "sharma", fx.PM))["opportunities"]) == 2
    assert len(groups(await search(api, "sharma", fx.PM))["bookings"]) == 2
    # The same call with sales:view_all (the project manager) sees all five.
    assert len(groups(await search(api, "sharma", fx.PM))["leads"]) == 5


# --- what is shown ---------------------------------------------------------------------------------


async def test_contact_details_are_masked_and_identity_numbers_never_appear(
    api: AsyncClient, data: Data
) -> None:
    body = await search(api, "sharma")
    by_id = {i["id"]: i for g in body["groups"] for i in g["items"]}
    anil = by_id[data.leads["anil"]]
    assert anil["detail"] == "91•••••••233 · Not Contacted"
    neha = by_id[data.customers["neha"]]
    assert neha["detail"].startswith("91•••••••009")
    ira = by_id[data.customers["ira"]]
    assert ira["detail"].startswith("i•••@example.com")

    readable = shown(body)
    for secret in (
        "+919876543210", "9876543210", "+919811122233", "9811122233", "+919876500009", "9876500009", "ira.sharma@example.com",
        "+919844455566", "+919800000001", PAN, AADHAAR_LAST4,
    ):  # fmt: skip
        assert secret not in readable, secret
    assert "e+91" not in readable

    # An identity number is not searchable either.
    assert (await search(api, PAN))["groups"] == []
    assert (await search(api, PAN.lower()))["groups"] == []
    # A phone fragment finds the buyer without showing more than the search text already gave.
    found = groups(await search(api, "9876500009"))["buyers"]
    assert [i["id"] for i in found] == [data.customers["neha"]]
    assert "9876500009" not in shown(await search(api, "9876500009"))


async def test_the_masking_helpers() -> None:
    assert mask_phone("+919876543210") == "91•••••••210"
    assert mask_phone("9876543210") == "98•••••210"
    assert mask_phone("12345") == "•••••"
    assert mask_phone(None) is None
    assert mask_email("priya@example.com") == "p•••@example.com"
    assert mask_email("nonsense") == "•••"
    assert mask_email("") is None


async def test_archived_and_void_records_are_not_found(api: AsyncClient, data: Data) -> None:
    archived = await call(
        api, "POST", data.fin.path("/leads/actions"), ADMIN,
        json={"action": "archive", "lead_ids": [data.leads["karan"]]},
    )  # fmt: skip
    assert archived.status_code == 200, archived.text
    leads = groups(await search(api, "sharma", project_id=data.fin.project))["leads"]
    assert data.leads["karan"] not in {i["id"] for i in leads}
    voided = await call(
        api, "POST", data.fin.path("/invoices/actions"), ADMIN,
        json={"action": "void", "invoice_ids": [data.invoice["id"]], "reason": "Raised in error"},
    )  # fmt: skip
    assert voided.status_code == 200, voided.text
    assert "invoices" not in groups(await search(api, "sharma"))


# --- rate limit ----------------------------------------------------------------------------------


async def test_search_is_limited_to_60_requests_a_minute_per_user(
    api: AsyncClient, data: Data, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Align windows to a full day so 61 requests cannot straddle a 1-minute clock boundary on CI.
    limit = search_service.RATE_LIMIT.limit
    monkeypatch.setattr(search_service, "RATE_LIMIT", Rule(limit=limit, window_seconds=86400))
    for _ in range(limit):
        assert (
            await call(api, "GET", "/search", NOBODY, params={"q": "sharma"})
        ).status_code == 200
    blocked = await call(api, "GET", "/search", NOBODY, params={"q": "sharma"})
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1
    assert blocked.json()["error"]["code"] == "rate_limited"
    # Another person is not affected.
    assert (await call(api, "GET", "/search", ADMIN, params={"q": "sharma"})).status_code == 200
