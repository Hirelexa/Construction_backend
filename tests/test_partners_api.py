"""Partners: the Partner List, onboarding and status, encrypted PAN and bank, bulk actions,
empanelment and commission rules (docs/PARTNERS_REQUIREMENTS.md section 11, first part).

Each test runs as the superuser and as a plain role, where row level security really applies.
"""
# ruff: noqa: PT018  (tests: compact asserts)

import csv
import io
import itertools
import uuid
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenancy import clear_bindings
from app.modules.auth.service import IdentityService
from tests import test_inventory_api as inventory
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM
from tests.test_flows_api import superuser

API = "/api/v1"
PW = GOOD_PASSWORD
ADMIN, PM, VIEWER, BETA = "admin@acme.test", "pm@acme.test", "viewer@acme.test", "admin@beta.test"
PAN = "ABCDE1234F"
ACCOUNT = "123456789012"
BANK = {"account_holder": "Ravi Kumar", "account_number": ACCOUNT, "ifsc": "HDFC0001234"}


@pytest.fixture
async def world(identity: IdentityService) -> None:
    acme = await identity.create_organization("Acme Builders", SYSTEM)
    beta = await identity.create_organization("Beta Builders", SYSTEM)
    for org, role, email in (
        (acme, "Administrator", ADMIN),
        (acme, "Project manager", PM),
        (acme, "Viewer", VIEWER),
        (beta, "Administrator", BETA),
    ):
        await identity.create_user(
            org.id, role_name=role, email=email, name=email.split("@")[0].title() + " Person",
            password=PW, context=SYSTEM,
        )  # fmt: skip


def _client_ns(api: object) -> int:
    """A number that belongs to this client object alone. ``id(api)`` is reused by Python once a client is gone, so
    a token signed in by an earlier test (whose session the rebuilt database no longer has) could be picked up
    by a later one and fail with 401 ``invalid_token`` depending on how fast the run was."""
    ns = vars(api).get("_token_ns")
    if ns is None:
        ns = next(_NS)
        vars(api)["_token_ns"] = ns
    return int(ns)


_NS = itertools.count(1)
_TOKENS: dict[tuple[int, str], str] = {}


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
) -> AsyncClient:
    _TOKENS.clear()
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


async def call(
    api: AsyncClient, method: str, path: str, who: str | None = ADMIN, **kw: Any
) -> Response:
    api.cookies.clear()
    headers: dict[str, str] = {}
    if who:
        key = (_client_ns(api), who)
        if key not in _TOKENS:
            login = await api.post(f"{API}/auth/login", json={"email": who, "password": PW})
            assert login.status_code == 200, login.text
            _TOKENS[key] = str(login.json()["access_token"])
            api.cookies.clear()
        headers["Authorization"] = f"Bearer {_TOKENS[key]}"
    return await api.request(method, f"{API}{path}", headers=headers, **kw)


async def ok(response: Response, code: int = 200) -> Any:
    assert response.status_code == code, response.text
    return response.json() if response.content else None


def body(name: str = "Ravi Kumar", n: int = 1, **extra: Any) -> dict[str, Any]:
    return {"name": name, "phone_e164": f"+9198000000{n:02d}", **extra}


async def create(api: AsyncClient, who: str = ADMIN, **kw: Any) -> dict[str, Any]:
    return await ok(await call(api, "POST", "/partners", who, json=body(**kw)), 201)  # type: ignore[no-any-return]


async def user_id(api: AsyncClient, who: str) -> str:
    return str((await ok(await call(api, "GET", "/auth/me", who)))["id"])


async def audit(api: AsyncClient) -> list[dict[str, Any]]:
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Partners&limit=100"))
    return log["items"]  # type: ignore[no-any-return]


async def project(api: AsyncClient, code: str = "cedar") -> str:
    created = await ok(await call(api, "POST", "/projects", json={"code": code, "name": code}), 201)
    return str(created["id"])


def complete(n: int = 1) -> dict[str, Any]:
    """What approval needs: a PAN, bank details and (by default) a RERA number."""
    return {"pan": f"ABCDE{1233 + n:04d}F", "bank": BANK, "rera_number": f"PRM/KA/RERA/{n}"}


# --- the Partner List ---------------------------------------------------------------------------


async def test_codes_are_issued_in_order_and_never_repeat(api: AsyncClient) -> None:
    codes = [(await create(api, n=n))["partner_code"] for n in range(1, 4)]
    assert codes == ["BON001", "BON002", "BON003"]
    # Another organization has its own counter.
    assert (await create(api, who=BETA))["partner_code"] == "BON001"


async def test_the_partner_code_cannot_be_sent_or_edited(api: AsyncClient) -> None:
    sent = await call(api, "POST", "/partners", json=body(partner_code="X01"))
    assert sent.status_code == 422
    p = await create(api)
    edited = await call(
        api, "PATCH", f"/partners/{p['id']}", json={"version": 1, "partner_code": "X01"}
    )
    assert edited.status_code == 422
    status = await call(
        api, "PATCH", f"/partners/{p['id']}", json={"version": 1, "status": "active"}
    )
    assert status.status_code == 422


async def test_a_mobile_number_or_an_email_is_required(api: AsyncClient) -> None:
    response = await call(api, "POST", "/partners", json={"name": "No Contact"})
    assert response.status_code == 422
    assert (await ok(await call(api, "POST", "/partners", json={
        "name": "Email Only", "email": "e@x.test"
    }), 201))["phone_e164"] is None  # fmt: skip


async def test_the_list_returns_exactly_its_columns_newest_first(api: AsyncClient) -> None:
    await create(api, name="First", n=1, company_name="Alpha Realty", email="a@x.test")
    await create(api, name="Second", n=2)
    page = await ok(await call(api, "GET", "/partners"))
    assert page["total"] == 2
    assert (page["page"], page["rows"]) == (1, 20)
    assert [r["partner_code"] for r in page["items"]] == ["BON002", "BON001"]
    assert set(page["items"][1]) == {
        "id", "name", "partner_code", "status", "company_name", "email", "phone_e164"
    }  # fmt: skip


async def test_paging_with_page_numbers_and_the_total(api: AsyncClient) -> None:
    for n in range(1, 26):
        await create(api, name=f"P{n}", n=n)
    first = await ok(await call(api, "GET", "/partners?rows=20&page=1"))
    second = await ok(await call(api, "GET", "/partners?rows=20&page=2"))
    assert first["total"] == second["total"] == 25
    assert (len(first["items"]), len(second["items"])) == (20, 5)
    assert not {r["id"] for r in first["items"]} & {r["id"] for r in second["items"]}
    assert (await call(api, "GET", "/partners?rows=30")).status_code == 422
    assert (await call(api, "GET", "/partners?page=0")).status_code == 422


async def test_each_filter_alone_and_combined(api: AsyncClient) -> None:
    pm = await user_id(api, PM)
    a = await create(
        api, name="Asha", n=1, company_name="Sunrise Homes", labels=["gold"], locality="Whitefield",
        postal_code="560066", source_manager_id=pm,
    )  # fmt: skip
    b = await create(api, name="Bala", n=2, labels=["silver", "gold"], locality="Indiranagar",
                     postal_code="560038")  # fmt: skip
    c = await create(api, name="Chitra", n=3, labels=["silver"])
    await ok(await call(api, "POST", f"/partners/{c['id']}/actions",
                        json={"action": "terminate", "reason": "Left the business"}))  # fmt: skip

    async def ids(query: str) -> set[str]:
        page = await ok(await call(api, "GET", f"/partners?{query}"))
        return {r["id"] for r in page["items"]}

    assert await ids("status=terminated") == {c["id"]}
    assert await ids("status=pending&status=terminated") == {a["id"], b["id"], c["id"]}
    assert await ids("label=gold") == {a["id"], b["id"]}
    assert await ids("label=silver&label=gold") == {a["id"], b["id"], c["id"]}
    assert await ids(f"source_manager_id={pm}") == {a["id"]}
    assert await ids("locality=Indiranagar") == {b["id"]}
    assert await ids("postal_code=560066") == {a["id"]}
    assert await ids("label=silver&status=pending") == {b["id"]}
    # The search box: name, company and partner code; % and _ are literal characters.
    assert await ids("q=sunrise") == {a["id"]}
    assert await ids("q=bala") == {b["id"]}
    assert await ids(f"q={c['partner_code'].lower()}") == {c["id"]}
    assert await ids("q=%25") == set()


async def test_facets_list_the_filter_choices(api: AsyncClient) -> None:
    pm = await user_id(api, PM)
    await create(api, n=1, labels=["gold"], locality="Whitefield", postal_code="560066",
                 source_manager_id=pm)  # fmt: skip
    await create(api, n=2, labels=["silver", "gold"], locality="Indiranagar")
    facets = await ok(await call(api, "GET", "/partners/facets"))
    assert facets["labels"] == ["gold", "silver"]
    assert facets["localities"] == ["Indiranagar", "Whitefield"]
    assert facets["postal_codes"] == ["560066"]
    assert facets["source_managers"] == [{"id": pm, "name": "Pm Person"}]


async def test_download_returns_the_same_rows_as_the_list_and_is_guarded(
    api: AsyncClient,
) -> None:
    await create(api, name="=HYPERLINK(1)", n=1, labels=["gold"])
    await create(api, name="Plain", n=2, labels=["gold"])
    await create(api, name="Other", n=3)
    response = await call(api, "GET", "/partners/export?label=gold")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == ["Name", "Partner code", "Status", "Company or firm", "Email", "Mobile"]
    listed = await ok(await call(api, "GET", "/partners?label=gold"))
    assert [r[1] for r in rows[1:]] == [r["partner_code"] for r in listed["items"]]
    assert rows[2][0] == "'=HYPERLINK(1)"  # never a formula in a spreadsheet
    entry = next(e for e in await audit(api) if e["action"] == "Downloaded partner list")
    assert entry["detail"] == "2 rows"
    assert (await call(api, "GET", "/partners/export?format=xlsx")).status_code == 422


# --- onboarding, status and personal data -------------------------------------------------------


async def test_pan_and_bank_account_are_never_returned_or_audited(api: AsyncClient) -> None:
    created = await ok(
        await call(api, "POST", "/partners", json=body(pan=PAN.lower(), bank=BANK)), 201
    )
    assert created["pan_last4"] == "234F"
    assert created["bank"] == {
        "bank_name": None, "account_holder": "Ravi Kumar", "account_last4": "9012",
        "ifsc": "HDFC0001234",
    }  # fmt: skip
    detail = await call(api, "GET", f"/partners/{created['id']}")
    listed = await call(api, "GET", "/partners")
    exported = await call(api, "GET", "/partners/export")
    for response in (detail, listed, exported):
        assert PAN not in response.text
        assert ACCOUNT not in response.text
    await ok(await call(api, "PATCH", f"/partners/{created['id']}",
                        json={"version": 1, "bank": {**BANK, "account_number": "999988887777"}}))  # fmt: skip
    for entry in await audit(api):
        assert PAN not in entry["detail"]
        assert ACCOUNT not in entry["detail"]
        assert "999988887777" not in entry["detail"]
    assert "Changed bank details" in [e["action"] for e in await audit(api)]


async def test_stored_values_are_encrypted(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    p = await create(api, pan=PAN, bank=BANK)
    async with superuser(session, app_role):
        row = (
            await session.execute(
                text("SELECT pan_encrypted, pan_hash, bank_account_encrypted FROM partners "
                     "WHERE id = :id"), {"id": p["id"]},
            )
        ).one()  # fmt: skip
    assert PAN.encode() not in row.pan_encrypted
    assert ACCOUNT.encode() not in row.bank_account_encrypted
    assert len(row.pan_hash) == 64
    assert PAN not in row.pan_hash


async def test_reveal_returns_the_value_once_audited_and_uncached(api: AsyncClient) -> None:
    p = await create(api, pan=PAN, bank=BANK)
    pan = await call(api, "POST", f"/partners/{p['id']}/actions", json={"action": "reveal_pan"})
    assert (await ok(pan)) == {"field": "pan", "value": PAN}
    assert pan.headers["cache-control"] == "no-store"
    bank = await ok(
        await call(api, "POST", f"/partners/{p['id']}/actions", json={"action": "reveal_bank"})
    )
    assert bank == {"field": "bank_account", "value": ACCOUNT}
    actions = [e["action"] for e in await audit(api)]
    assert actions.count("Revealed PAN") == 1
    assert actions.count("Revealed bank account") == 1
    # The Project manager can approve partners but not see their bank details.
    denied = await call(
        api, "POST", f"/partners/{p['id']}/actions", PM, json={"action": "reveal_pan"}
    )
    assert denied.status_code == 403
    empty = await create(api, n=2)
    missing = await call(
        api, "POST", f"/partners/{empty['id']}/actions", json={"action": "reveal_pan"}
    )
    assert missing.status_code == 404


async def test_the_same_pan_or_rera_cannot_belong_to_two_partners(api: AsyncClient) -> None:
    await create(api, n=1, pan=PAN, rera_number="PRM/KA/1")
    same_pan = await call(api, "POST", "/partners", json=body(n=2, pan=PAN))
    assert same_pan.status_code == 409
    assert "PAN" in same_pan.json()["error"]["message"]
    same_rera = await call(api, "POST", "/partners", json=body(n=3, rera_number="PRM/KA/1"))
    assert same_rera.status_code == 409
    # Another organization may hold the same numbers.
    await create(api, who=BETA, n=4, pan=PAN, rera_number="PRM/KA/1")


async def test_approval_needs_pan_bank_and_rera(api: AsyncClient) -> None:
    p = await create(api)
    refused = await call(api, "POST", f"/partners/{p['id']}/actions", json={"action": "approve"})
    assert refused.status_code == 409
    assert "PAN, bank details, RERA number" in refused.json()["error"]["message"]
    await ok(await call(api, "PATCH", f"/partners/{p['id']}", json={"version": 1, **complete()}))
    approved = await ok(
        await call(api, "POST", f"/partners/{p['id']}/actions", PM, json={"action": "approve"})
    )
    assert approved["status"] == "active"
    assert approved["approved_at"] is not None
    again = await call(api, "POST", f"/partners/{p['id']}/actions", json={"action": "approve"})
    assert again.status_code == 409


async def test_the_database_refuses_an_active_partner_without_details(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    p = await create(api)
    async with superuser(session, app_role):
        with pytest.raises(DBAPIError, match="ck_partners_active_complete"):
            async with session.begin_nested():
                await session.execute(
                    text("UPDATE partners SET status = 'active', approved_at = now() "
                         "WHERE id = :id"), {"id": p["id"]},
                )  # fmt: skip


async def test_suspend_reactivate_and_terminate(api: AsyncClient) -> None:
    p = await create(api, **complete())
    path = f"/partners/{p['id']}/actions"
    await ok(await call(api, "POST", path, json={"action": "approve"}))
    assert (await call(api, "POST", path, json={"action": "suspend"})).status_code == 422
    suspended = await ok(await call(api, "POST", path, json={"action": "suspend", "reason": "KYC"}))
    assert (suspended["status"], suspended["status_reason"]) == ("suspended", "KYC")
    active = await ok(await call(api, "POST", path, json={"action": "reactivate"}))
    assert (active["status"], active["status_reason"]) == ("active", None)
    gone = await ok(await call(api, "POST", path, json={"action": "terminate", "reason": "Fraud"}))
    assert gone["status"] == "terminated"
    again = await call(api, "POST", path, json={"action": "terminate", "reason": "Again"})
    assert again.status_code == 409
    edit = await call(
        api, "PATCH", f"/partners/{p['id']}", json={"version": gone["version"], "name": "X"}
    )
    assert edit.status_code == 409
    actions = [e["action"] for e in await audit(api)]
    for done in (
        "Approved partner",
        "Suspended partner",
        "Reactivated partner",
        "Terminated partner",
    ):
        assert done in actions


async def test_a_pending_partner_can_be_terminated_without_details(api: AsyncClient) -> None:
    p = await create(api)
    gone = await call(api, "POST", f"/partners/{p['id']}/actions",
                      json={"action": "terminate", "reason": "Duplicate entry"})  # fmt: skip
    assert (await ok(gone))["status"] == "terminated"


async def test_edits_need_the_current_version(api: AsyncClient) -> None:
    p = await create(api)
    path = f"/partners/{p['id']}"
    first = await ok(await call(api, "PATCH", path, json={"version": 1, "city": "Bengaluru"}))
    assert (first["city"], first["version"]) == ("Bengaluru", 2)
    stale = await call(api, "PATCH", path, json={"version": 1, "city": "Mysuru"})
    assert stale.status_code == 409
    assert (await call(api, "PATCH", path, json={"version": 2})).status_code == 422
    assert (await call(api, "PATCH", path, json={"version": 2, "name": None})).status_code == 422


async def test_tds_is_stored_and_affects_nothing_else(api: AsyncClient) -> None:
    p = await create(api, tds_percent="5.00")
    assert p["tds_percent"] == "5.00"
    assert (
        await call(api, "POST", "/partners", json=body(n=2, tds_percent="101"))
    ).status_code == 422


async def test_the_source_manager_must_belong_to_the_organization(api: AsyncClient) -> None:
    stranger = await user_id(api, BETA)
    response = await call(api, "POST", "/partners", json=body(source_manager_id=stranger))
    assert response.status_code == 422


# --- bulk actions -------------------------------------------------------------------------------


async def test_bulk_labels_by_ids_report_skips_with_reasons(api: AsyncClient) -> None:
    a = await create(api, n=1, labels=["gold"])
    b = await create(api, n=2)
    ghost = str(uuid.uuid4())
    result = await ok(await call(api, "POST", "/partners/actions", json={
        "action": "add_label", "label": "gold", "partner_ids": [a["id"], b["id"], ghost],
    }))  # fmt: skip
    assert (result["changed"], result["skipped"]) == (1, 2)
    assert result["changed_partners"] == [{"id": b["id"], "partner_code": "BON002"}]
    reasons = {s["id"]: s["reason"] for s in result["skipped_partners"]}
    assert reasons == {a["id"]: "Already has this label.", ghost: "Not found."}
    removed = await ok(await call(api, "POST", "/partners/actions", json={
        "action": "remove_label", "label": "gold", "partner_ids": [a["id"]],
    }))  # fmt: skip
    assert removed["changed"] == 1
    assert (await ok(await call(api, "GET", f"/partners/{a['id']}")))["labels"] == []
    # One audit entry per call, not per partner.
    assert [e["action"] for e in await audit(api)].count("Added partner label") == 1


async def test_bulk_by_filters_assigns_a_source_manager(api: AsyncClient) -> None:
    pm = await user_id(api, PM)
    a = await create(api, n=1, locality="Whitefield")
    await create(api, n=2, locality="Indiranagar")
    result = await ok(await call(api, "POST", "/partners/actions", json={
        "action": "assign_source_manager", "source_manager_id": pm,
        "filters": {"locality": ["Whitefield"]},
    }))  # fmt: skip
    assert result["changed_partners"] == [{"id": a["id"], "partner_code": "BON001"}]
    detail = await ok(await call(api, "GET", f"/partners/{a['id']}"))
    assert detail["source_manager"] == {"id": pm, "name": "Pm Person"}
    assert detail["version"] == 2  # a bulk change also invalidates a stale edit


async def test_bulk_suspend_uses_the_single_action_rules(api: AsyncClient) -> None:
    active = await create(api, n=1, **complete(1))
    pending = await create(api, n=2)
    await ok(
        await call(api, "POST", f"/partners/{active['id']}/actions", json={"action": "approve"})
    )
    no_reason = await call(api, "POST", "/partners/actions",
                           json={"action": "suspend", "partner_ids": [active["id"]]})  # fmt: skip
    assert no_reason.status_code == 422
    result = await ok(await call(api, "POST", "/partners/actions", json={
        "action": "suspend", "reason": "Audit", "partner_ids": [active["id"], pending["id"]],
    }))  # fmt: skip
    assert result["changed"] == 1
    assert result["skipped_partners"][0]["reason"] == "The partner is pending; it must be active."


async def test_bulk_needs_ids_or_filters_and_the_right_permission(api: AsyncClient) -> None:
    p = await create(api)
    neither = await call(
        api, "POST", "/partners/actions", json={"action": "add_label", "label": "x"}
    )
    assert neither.status_code == 422
    denied = await call(api, "POST", "/partners/actions", VIEWER,
                        json={"action": "add_label", "label": "x", "partner_ids": [p["id"]]})  # fmt: skip
    assert denied.status_code == 403


# --- empanelment and commission rules ------------------------------------------------------------

RULE = {
    "name": "Standard 2%",
    "rate_percent": "2.00",
    "effective_from": "2026-01-01",
    "tranches": [
        {"label": "On booking", "trigger": "booking", "share_percent": "40"},
        {"label": "On registration", "trigger": "registration", "share_percent": "60"},
    ],
}


async def test_a_rule_is_saved_with_its_tranches(api: AsyncClient) -> None:
    pid = await project(api)
    rule = await ok(await call(api, "POST", f"/projects/{pid}/commission-rules", json=RULE), 201)
    assert (rule["rate_percent"], rule["basis"], rule["gst_percent"]) == (
        "2.00", "agreement_value", "0.00"
    )  # fmt: skip
    assert [(t["seq"], t["label"]) for t in rule["tranches"]] == [
        (1, "On booking"), (2, "On registration")
    ]  # fmt: skip
    listed = await ok(await call(api, "GET", f"/projects/{pid}/commission-rules"))
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == rule["id"]
    changed = await ok(await call(api, "PATCH", f"/projects/{pid}/commission-rules/{rule['id']}",
                                  json={"tranches": [{"label": "All at booking",
                                                      "trigger": "booking",
                                                      "share_percent": "100"}]}))  # fmt: skip
    assert [t["label"] for t in changed["tranches"]] == ["All at booking"]
    assert "Created commission rule" in [e["action"] for e in await audit(api)]


async def test_tranches_must_add_up_to_100(api: AsyncClient) -> None:
    pid = await project(api)
    short = {**RULE, "tranches": [{"label": "Half", "trigger": "booking", "share_percent": "50"}]}
    assert (
        await call(api, "POST", f"/projects/{pid}/commission-rules", json=short)
    ).status_code == 422
    empty = {**RULE, "tranches": []}
    assert (
        await call(api, "POST", f"/projects/{pid}/commission-rules", json=empty)
    ).status_code == 422


async def test_the_database_checks_the_tranche_total(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    pid = await project(api)
    rule = await ok(await call(api, "POST", f"/projects/{pid}/commission-rules", json=RULE), 201)
    async with superuser(session, app_role):
        # Immediate, so the commit-time check runs at the statement (the test never commits).
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        with pytest.raises(DBAPIError, match="ck_commission_rule_tranches_total"):
            async with session.begin_nested():
                await session.execute(
                    text("DELETE FROM commission_rule_tranches WHERE rule_id = :r AND seq = 2"),
                    {"r": rule["id"]},
                )


async def test_collection_percent_needs_payment_data(api: AsyncClient) -> None:
    pid = await project(api)
    rule = {**RULE, "tranches": [{"label": "At 50% paid", "trigger": "collection_percent",
                                  "trigger_value": "50", "share_percent": "100"}]}  # fmt: skip
    response = await call(api, "POST", f"/projects/{pid}/commission-rules", json=rule)
    assert response.status_code == 422
    assert "payment data" in response.json()["error"]["message"]


async def test_default_rules_never_overlap(api: AsyncClient) -> None:
    pid = await project(api)
    url = f"/projects/{pid}/commission-rules"
    first = {**RULE, "is_default": True, "effective_to": "2027-01-01"}
    await ok(await call(api, "POST", url, json=first), 201)
    overlap = {**RULE, "name": "Overlap", "is_default": True, "effective_from": "2026-06-01"}
    assert (await call(api, "POST", url, json=overlap)).status_code == 409
    after = {**RULE, "name": "Next year", "is_default": True, "effective_from": "2027-01-01"}
    await ok(await call(api, "POST", url, json=after), 201)
    # A rule that is not a default may overlap anything.
    await ok(await call(api, "POST", url, json={**RULE, "name": "Special"}), 201)
    duplicate = await call(api, "POST", url, json={**RULE, "name": "Special"})
    assert duplicate.status_code == 409


async def test_empanelment_replaces_the_set_with_rules_from_the_same_project(
    api: AsyncClient,
) -> None:
    cedar, oak = await project(api, "cedar"), await project(api, "oak")
    rule = await ok(await call(api, "POST", f"/projects/{cedar}/commission-rules", json=RULE), 201)
    p = await create(api)
    path = f"/partners/{p['id']}/projects"
    both = await ok(await call(api, "PUT", path, json={"projects": [
        {"project_id": cedar, "commission_rule_id": rule["id"]}, {"project_id": oak},
    ]}))  # fmt: skip
    assert {(e["project_id"], e["commission_rule_id"]) for e in both["projects"]} == {
        (cedar, rule["id"]), (oak, None)
    }  # fmt: skip
    only_oak = await ok(await call(api, "PUT", path, json={"projects": [{"project_id": oak}]}))
    assert [e["project_id"] for e in only_oak["projects"]] == [oak]
    wrong_rule = await call(api, "PUT", path, json={"projects": [
        {"project_id": oak, "commission_rule_id": rule["id"]},
    ]})  # fmt: skip
    assert wrong_rule.status_code == 422
    unknown = await call(api, "PUT", path, json={"projects": [{"project_id": str(uuid.uuid4())}]})
    assert unknown.status_code == 422


# --- tenancy and permissions ---------------------------------------------------------------------


async def test_another_organizations_partners_and_projects_are_not_found(api: AsyncClient) -> None:
    p = await create(api)
    pid = await project(api)
    assert (await call(api, "GET", f"/partners/{p['id']}", BETA)).status_code == 404
    assert (await call(api, "PATCH", f"/partners/{p['id']}", BETA,
                       json={"version": 1, "name": "X"})).status_code == 404  # fmt: skip
    assert (await call(api, "POST", f"/partners/{p['id']}/actions", BETA,
                       json={"action": "reveal_pan"})).status_code == 404  # fmt: skip
    assert (await ok(await call(api, "GET", "/partners", BETA)))["total"] == 0
    assert (await call(api, "GET", f"/projects/{pid}/commission-rules", BETA)).status_code == 404
    bulk = await ok(await call(api, "POST", "/partners/actions", BETA,
                               json={"action": "add_label", "label": "x",
                                     "partner_ids": [p["id"]]}))  # fmt: skip
    assert bulk["changed"] == 0
    assert bulk["skipped_partners"][0]["reason"] == "Not found."


async def test_permissions_are_checked_on_the_server(api: AsyncClient) -> None:
    p = await create(api)
    pid = await project(api)
    assert (await call(api, "GET", "/partners", None)).status_code == 401
    assert (await call(api, "GET", "/partners", VIEWER)).status_code == 200
    assert (await call(api, "GET", f"/partners/{p['id']}", VIEWER)).status_code == 200
    assert (await call(api, "POST", "/partners", VIEWER, json=body(n=2))).status_code == 403
    assert (await call(api, "PATCH", f"/partners/{p['id']}", VIEWER,
                       json={"version": 1, "name": "X"})).status_code == 403  # fmt: skip
    assert (await call(api, "POST", f"/partners/{p['id']}/actions", VIEWER,
                       json={"action": "approve"})).status_code == 403  # fmt: skip
    assert (await call(api, "PUT", f"/partners/{p['id']}/projects", VIEWER,
                       json={"projects": []})).status_code == 403  # fmt: skip
    assert (await call(api, "POST", f"/projects/{pid}/commission-rules", VIEWER,
                       json=RULE)).status_code == 403  # fmt: skip


# --- more details on a partner ------------------------------------------------------------------

AADHAAR = "234567890123"


async def test_a_partner_keeps_alternate_contacts_commission_and_personal_details(
    api: AsyncClient,
) -> None:
    p = await create(
        api,
        alternate_emails=["a@example.com", "b@example.com"],
        alternate_phones=["+919800000099"],
        commission_percent="2.50",
        existing_cp_code="CP-77",
        date_of_birth="1985-04-02",
        aadhaar=AADHAAR,
    )
    assert p["alternate_emails"] == ["a@example.com", "b@example.com"]
    assert p["alternate_phones"] == ["+919800000099"]
    assert p["commission_percent"] == "2.50"
    assert p["existing_cp_code"] == "CP-77"
    assert p["date_of_birth"] == "1985-04-02"
    # The Aadhaar number is write-only: reads carry the last four digits and never the number.
    assert p["aadhaar_last4"] == "0123"
    shown = await call(api, "GET", f"/partners/{p['id']}")
    assert AADHAAR not in shown.text and "aadhaar" not in shown.json()

    edited = await ok(
        await call(
            api,
            "PATCH",
            f"/partners/{p['id']}",
            json={
                "version": p["version"],
                "alternate_emails": [],
                "commission_percent": None,
                "date_of_birth": None,
                "aadhaar": None,
                "existing_cp_code": "CP-78",
            },
        )
    )
    assert edited["alternate_emails"] == [] and edited["alternate_phones"] == ["+919800000099"]
    assert edited["commission_percent"] is None and edited["date_of_birth"] is None
    assert edited["aadhaar_last4"] is None and edited["existing_cp_code"] == "CP-78"
    # Changing the Aadhaar number is audited without writing it down.
    log = await audit(api)
    assert any(entry["action"] == "Changed Aadhaar" for entry in log)
    assert AADHAAR not in str(log)


async def test_an_aadhaar_number_belongs_to_one_partner_and_the_new_fields_are_checked(
    api: AsyncClient,
) -> None:
    await create(api, n=1, aadhaar=AADHAAR)
    again = await call(api, "POST", "/partners", json=body(n=2, aadhaar=AADHAAR))
    assert again.status_code == 409, again.text
    assert "Aadhaar" in again.text
    bad: list[dict[str, Any]] = [
        {"aadhaar": "12345"},
        {"aadhaar": "123456789012"},  # does not start with 2 to 9
        {"alternate_emails": ["a@example.com"] * 2},
        {"alternate_emails": [f"p{i}@example.com" for i in range(4)]},
        {"alternate_phones": ["+919800000011", "+919800000011"]},
        {"date_of_birth": "2999-01-01"},
        {"commission_percent": "101"},
    ]
    for extra in bad:
        response = await call(api, "POST", "/partners", json=body(n=3, **extra))
        assert response.status_code == 422, extra


# --- the Partners Dashboard ---------------------------------------------------------------------


async def _lead_for(
    session: AsyncSession, org: str, project: str, partner: str, **cols: Any
) -> str:
    """A lead brought by ``partner``, inserted as the superuser."""
    return str(
        await session.scalar(
            text(
                "insert into leads (organization_id, project_id, lead_number, phone_e164, partner_id, "
                "site_visit_count, rating) "
                "select :o, :p, n, '+919' || lpad(n::text, 9, '0'), :partner, :v, :r "
                "from (select coalesce(max(lead_number), 0) + 1 as n from leads "
                "where organization_id = :o) next returning id::text"
            ),
            {
                "o": org,
                "p": project,
                "partner": partner,
                "v": cols.get("visits", 0),
                "r": cols.get("rating"),
            },
        )
    )


async def _book(
    session: AsyncSession, org: str, project: str, lead: str, unit: str, *, cancelled: bool = False
) -> None:
    """A booking of ``lead`` worth 50,00,000, inserted as the superuser."""
    await session.execute(
        text(
            "insert into bookings (organization_id, project_id, booking_number, unit_id, lead_id, "
            "status, booked_on, buyer_name, base_price, cancelled_at, cancel_reason) "
            "select :o, :p, coalesce(max(booking_number), 0) + 1, :u, :l, :s, current_date, "
            "'Buyer', 5000000, :cat, :why from bookings where organization_id = :o"
        ),
        {
            "o": org,
            "p": project,
            "u": unit,
            "l": lead,
            "s": "cancelled" if cancelled else "booked",
            "cat": None
            if not cancelled
            else __import__("datetime").datetime.now(__import__("datetime").UTC),
            "why": "changed their mind" if cancelled else None,
        },
    )


async def test_the_dashboard_counts_each_partners_leads_bookings_and_commission(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    inventory._TOKENS.clear()  # the inventory helpers keep their own sign-in tokens
    site = await inventory.build_site(api)
    a = await create(api, n=1, commission_percent="2.00")
    b = await create(api, name="Sita Rao", n=2)
    other_org = await create(api, who=BETA, name="Ravi Elsewhere", n=3)
    units = list(site.units.values())
    async with inventory.tamper(session, app_role):
        org = str(
            await session.scalar(
                text("select organization_id::text from projects where id = :p"),
                {"p": site.project},
            )
        )
        booked = await _lead_for(session, org, site.project, a["id"], visits=1, rating="Booked")
        again = await _lead_for(session, org, site.project, a["id"], visits=2, rating="Booked")
        await _lead_for(session, org, site.project, a["id"])
        await _lead_for(session, org, site.project, b["id"])
        await _book(session, org, site.project, booked, units[0])
        await _book(session, org, site.project, again, units[1], cancelled=True)  # not counted

    page = await ok(await call(api, "GET", "/partners/analytics"))
    rows = {r["name"]: r for r in page["items"]}
    assert page["total"] == 2 and set(rows) == {"Ravi Kumar", "Sita Rao"}  # not the other org's
    assert other_org["id"] not in {r["id"] for r in page["items"]}
    ravi, sita = rows["Ravi Kumar"], rows["Sita Rao"]
    # One of the two leads rated Booked had its booking cancelled, so it is not a booking.
    assert (ravi["leads"], ravi["site_visit_leads"], ravi["booked_leads"]) == (3, 2, 1)
    assert ravi["bookings"] == 1 and ravi["booking_value"] == "5000000.00"
    # 2% of the one live booking, from the partner's own default percentage.
    assert ravi["commission_estimate"] == "100000.00"
    assert (sita["leads"], sita["bookings"], sita["booking_value"]) == (1, 0, "0.00")
    assert sita["commission_estimate"] is None  # no rate applies and nothing is booked
    # The busiest partner comes first.
    assert [r["name"] for r in page["items"]] == ["Ravi Kumar", "Sita Rao"]

    found = await ok(await call(api, "GET", "/partners/analytics", params={"q": "sita"}))
    assert [r["name"] for r in found["items"]] == ["Sita Rao"] and found["total"] == 1
    code = await ok(await call(api, "GET", "/partners/analytics", params={"q": a["partner_code"]}))
    assert [r["name"] for r in code["items"]] == ["Ravi Kumar"]
    # Another project has none of their leads.
    elsewhere = await ok(
        await call(api, "GET", "/partners/analytics", params={"project_id": str(uuid.uuid4())})
    )
    assert {r["leads"] for r in elsewhere["items"]} == {0}
    # A search for a wildcard matches nothing rather than everything.
    wild = await ok(await call(api, "GET", "/partners/analytics", params={"q": "%"}))
    assert wild["items"] == []

    download = await call(api, "GET", "/partners/analytics/export")
    assert download.status_code == 200 and download.headers["content-type"].startswith("text/csv")
    table = list(csv.reader(io.StringIO(download.text)))
    assert table[0][:3] == ["Name", "Partner code", "Status"]
    assert [r[0] for r in table[1:]] == ["Ravi Kumar", "Sita Rao"]
    assert table[1][5:] == ["1", "5000000.00", "100000.00"]
    assert any(e["action"] == "Downloaded partner analytics" for e in await audit(api))

    assert (await call(api, "GET", "/partners/analytics", None)).status_code == 401
