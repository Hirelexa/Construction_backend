# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Supplement 1: certificates, impact previews, adjustment proposals, the cash reconciliation, the
owner lookup and the permission catalogue."""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, VIEWER, approval_workflow, call, key, ok
from tests.test_billing_batches_api import rig, rule, unit_milestone  # noqa: F401

TODAY = fs.TODAY


async def certificate_body(milestone: str, **over: Any) -> dict[str, Any]:
    body = {
        "milestone_id": milestone,
        "scope": {"kind": "project"},
        "reference": "CERT-001",
        "certified_on": str(TODAY),
    }
    body.update(over)
    return body


async def issued_batch(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """Two stages ruled by a milestone, a certificate made through the API, and an issued batch."""
    fin = rig["fin"]
    ms = await unit_milestone(session, app_role, fin)
    await rule(api, rig, 3, ms)
    await rule(api, rig, 4, ms)
    await approval_workflow(api, session, app_role, fin, "billing_batch", PM)
    preview_impact = await ok(
        await call(
            api,
            "POST",
            fin.path("/billing-certificates/preview"),
            ADMIN,
            json=await certificate_body(ms),
            headers=key(),
        )
    )
    assert (
        preview_impact["totals"]["newly_billable"] == "8250000.00"
    )  # nothing exists yet, and it says so
    assert preview_impact["certificate_id"] is None
    cert = await ok(
        await call(
            api,
            "POST",
            fin.path("/billing-certificates"),
            ADMIN,
            json=await certificate_body(ms),
            headers=key(),
        ),
        201,
    )
    body = {"certificate_id": cert["id"], "certificate_version": 1, "scope": {"kind": "project"}}
    preview = await ok(
        await call(
            api, "POST", fin.path("/billing-batches/preview"), ADMIN, json=body, headers=key()
        )
    )
    batch = await ok(
        await call(api, "POST", fin.path("/billing-batches"), ADMIN,
                   json={"preview_id": preview["preview_id"], "source_digest": preview["source_digest"]}, headers=key()), 201
    )  # fmt: skip

    async def drive(b: dict[str, Any], action: str, who: str, **extra: Any) -> dict[str, Any]:
        return dict(
            await ok(
                await call(api, "POST", fin.path(f"/billing-batches/{b['id']}/actions"), who,
                           json={"action": action, "expected_version": b["version"], "source_digest": b["source_digest"], **extra}, headers=key())
            )
        )  # fmt: skip

    sent = await drive(batch, "submit", ADMIN)
    approved = await drive(sent, "approve", PM, approval_request_id=sent["approval_request_id"])
    await drive(approved, "issue", ADMIN)
    return {**cert, "batch_id": batch["id"]}, ms


async def test_a_certificate_has_a_reference_versions_history_and_an_impact(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    cert, ms = await issued_batch(api, session, app_role, rig)
    assert (cert["version"], cert["status"], cert["reference"]) == (1, "certified", "CERT-001")
    assert set(cert["allowed_actions"]) == {"revise", "revoke"}
    impact = await ok(
        await call(api, "GET", fin.path(f"/billing-certificates/{cert['id']}/impact"), VIEWER)
    )
    assert impact["totals"]["agreements"] == 1
    assert (
        impact["totals"]["newly_billable"] == "0.00"
    )  # already billed: the same certificate bills nothing more
    assert impact["totals"]["already_billed"] == "8250000.00"
    assert len(impact["invoices"]) == 2
    got = await ok(await call(api, "GET", fin.path(f"/billing-certificates/{cert['id']}"), VIEWER))
    assert next(h["action"] for h in got["history"]) == "certified"
    # A permission-less caller creates nothing; a replay of the create returns the same certificate.
    other = await call(
        api,
        "POST",
        fin.path("/billing-certificates"),
        VIEWER,
        json=await certificate_body(ms),
        headers=key(),
    )
    assert other.status_code == 403
    listed = await ok(await call(api, "GET", fin.path("/billing-certificates"), VIEWER))
    assert [i["id"] for i in listed["items"]] == [cert["id"]]
    assert (await call(api, "GET", fin.path("/billing-certificates"), inv.BETA)).status_code == 404


async def test_revoking_proposes_corrections_and_never_touches_the_invoices(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    cert, _ = await issued_batch(api, session, app_role, rig)

    def act(c: dict[str, Any], action: str, **extra: Any) -> Any:
        return call(api, "POST", fin.path(f"/billing-certificates/{c['id']}/actions"), ADMIN,
                    json={"action": action, "expected_version": c["version"], **extra}, headers=key())  # fmt: skip

    assert (await act(cert, "revoke")).status_code == 422  # a reason is needed
    revoked = await ok(await act(cert, "revoke", reason="Inspection failed"))
    assert (revoked["version"], revoked["status"], revoked["allowed_actions"]) == (2, "revoked", [])
    assert (await act(cert, "revoke", reason="again")).status_code == 409  # stale
    # The revoked certificate bills nothing.
    body = {"certificate_id": revoked["id"], "certificate_version": 2, "scope": {"kind": "project"}}
    assert (
        await call(
            api, "POST", fin.path("/billing-batches/preview"), ADMIN, json=body, headers=key()
        )
    ).status_code == 409
    async with inv.tamper(session, app_role):
        live = await session.scalar(
            text("select count(*) from invoices where voided_at is null and booking_id = :b"),
            {"b": rig["booking"]},
        )
    props = (
        await ok(
            await call(
                api, "GET", fin.path("/billing-adjustments"), VIEWER, params={"status": "proposed"}
            )
        )
    )["items"]
    assert len(props) == 2
    assert sorted(p["amount"] for p in props) == ["3750000.00", "4500000.00"]
    async with inv.tamper(session, app_role):
        assert (
            await session.scalar(
                text("select count(*) from invoices where voided_at is null and booking_id = :b"),
                {"b": rig["booking"]},
            )
            == live
        )
    # Closing a proposal as "applied" needs the invoice to have really been corrected.
    first = props[0]

    def decide(p: dict[str, Any], action: str, **extra: Any) -> Any:
        return call(api, "POST", fin.path(f"/billing-adjustments/{p['id']}/actions"), ADMIN,
                    json={"action": action, "expected_version": p["version"], "reason": "Reviewed by finance", **extra}, headers=key())  # fmt: skip

    assert (await decide(first, "mark_applied")).status_code == 409
    await ok(
        await call(api, "POST", fin.path("/invoices/actions"), ADMIN,
                   json={"action": "void", "invoice_ids": [first["invoice_id"]], "reason": "Certificate revoked"})
    )  # fmt: skip
    applied = await ok(await decide(first, "mark_applied"))
    assert applied["status"] == "applied"
    dismissed = await ok(await decide(props[1], "dismiss"))
    assert dismissed["status"] == "dismissed"
    assert (await decide(first, "dismiss")).status_code == 409
    # The actions went to someone and left a trail.
    items = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"]
    assert any(i["issue"]["code"] == "invoice_adjustment_proposed" for i in items)


async def test_cash_reconciliation_accounts_for_the_whole_difference_once(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    await fs.raise_invoice(api, fin, booking, "100000.00")
    paid = await fs.pay(api, fin, booking, "60000.00", auto_allocate=True)
    await fs.pay(api, fin, booking, "15000.00")  # recorded, never applied to an invoice
    params = {
        "date_from": str(TODAY - timedelta(days=10)),
        "date_to": str(TODAY + timedelta(days=1)),
    }
    out = await ok(await call(api, "GET", fin.path("/cash-reconciliation"), VIEWER, params=params))
    m = {x["key"]: x["amount"] for x in out["measures"]}
    assert m["recorded_receipts"] == "75000.00"
    assert (m["bank_cleared_receipts"], m["unreconciled_receipts"]) == ("0.00", "75000.00")
    assert m["allocated_payments"] == "60000.00"
    assert m["unallocated_payments"] == "15000.00"
    assert m["available_cash"] is None  # no opening source was given
    assert out["legacy_cash_inflow"] == "75000.00"
    assert out["forecast_actual_inflow"] == "0.00"
    assert out["difference"] == "75000.00"
    assert out["unexplained"] == "0.00"
    # The same payment is cleared by evidence: it moves from unreconciled to cleared, never both.
    submission = await ok(
        await call(
            api,
            "POST",
            fin.path("/payment-submissions"),
            ADMIN,
            json={"payment_id": paid["id"]},
            headers=key(),
        ),
        201,
    )
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "update payment_submissions set verification = 'verified', settlement = 'cleared' where id = :i"
            ),
            {"i": submission["id"]},
        )
    after = await ok(
        await call(api, "GET", fin.path("/cash-reconciliation"), VIEWER, params=params)
    )
    m2 = {x["key"]: Decimal(x["amount"]) for x in after["measures"] if x["amount"] is not None}
    assert m2["bank_cleared_receipts"] == Decimal("60000.00")
    assert m2["bank_cleared_receipts"] + m2["unreconciled_receipts"] == m2["recorded_receipts"]
    assert after["unexplained"] == "0.00"
    # Legacy compatibility: the older page still answers as before.
    legacy = await call(api, "GET", fin.path("/cash-flow"), VIEWER)
    assert legacy.status_code == 200
    bad = await call(
        api,
        "GET",
        fin.path("/cash-reconciliation"),
        VIEWER,
        params={"date_from": params["date_to"], "date_to": params["date_from"]},
    )
    assert bad.status_code == 422


async def test_lookups_the_catalogue_and_booking_ids_the_screens_need(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    people = await ok(
        await call(api, "GET", fin.path("/planning-lookups/users"), VIEWER, params={"limit": 2})
    )
    assert len(people["items"]) == 2
    assert people["next_cursor"]
    admin = await ok(
        await call(api, "GET", fin.path("/planning-lookups/users"), VIEWER, params={"q": "Admin"})
    )
    assert [p["name"] for p in admin["items"]] == ["Admin Person"]
    page2 = await ok(
        await call(
            api,
            "GET",
            fin.path("/planning-lookups/users"),
            VIEWER,
            params={"limit": 2, "cursor": people["next_cursor"]},
        )
    )
    assert {p["id"] for p in page2["items"]}.isdisjoint({p["id"] for p in people["items"]})
    assert (
        await call(api, "GET", fin.path("/planning-lookups/users"), inv.BETA)
    ).status_code == 404
    mine = await ok(await call(api, "GET", fin.path("/planning-permission-catalogue"), VIEWER))
    by = {p["key"]: p for p in mine["permissions"]}
    assert by["sales_planning:view"]["held"] is True
    assert by["billing:issue"]["held"] is False
    assert by["billing:issue"]["sensitive"] is True
    assert by["certification:certify"]["description"].startswith("Certify")
    full = await ok(await call(api, "GET", fin.path("/planning-permission-catalogue"), ADMIN))
    assert all(p["held"] for p in full["permissions"])  # the Administrator holds every key
    # The id Sales lists for a booking is the id Finance's screens take.
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    listed = await ok(await call(api, "GET", fin.path("/bookings"), ADMIN))
    assert booking in {b["id"] for b in listed["items"]}
    pos = await ok(
        await call(
            api,
            "GET",
            fin.path(f"/bookings/{booking}/financial-position"),
            ADMIN,
            params={"as_of": str(TODAY)},
        )
    )
    assert pos["booking_id"] == booking
    assert (
        await call(
            api,
            "GET",
            fin.path(f"/bookings/{uuid.uuid4()}/financial-position"),
            ADMIN,
            params={"as_of": str(TODAY)},
        )
    ).status_code == 404
