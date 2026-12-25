# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Payment evidence, a buyer's position, ageing, follow-ups, loans and refunds."""

import io
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.files import TrustAllScanner
from app.core.storage import document_storage
from app.db.tenancy import clear_bindings
from app.modules.planhub.files import scan_pending
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, world  # noqa: F401  (fixtures)
from tests.sp_support import ADMIN, PM, VIEWER, approval_workflow, call, key, ok, user_id

TODAY = fs.TODAY
PDF = b"%PDF-1.4\n" + b"proof" * 40


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
    accounts: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncClient:
    inv._TOKENS.clear()
    monkeypatch.setattr(get_settings(), "storage_dir", str(tmp_path))
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


async def proof(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    fin: fs.Fin,
    purpose: str = "payment_proof",
) -> str:
    made = await call(
        api,
        "POST",
        fin.path("/planning-files"),
        ADMIN,
        data={"purpose": purpose},
        files={"file": ("p.pdf", io.BytesIO(PDF + uuid.uuid4().bytes), "application/pdf")},
        headers=key(),
    )
    assert made.status_code == 201, made.text
    async with inv.tamper(session, app_role):
        await scan_pending(session, document_storage(get_settings()), TrustAllScanner())
    return str(made.json()["document_id"])


async def with_invoice(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    amount: str = "100000.00",
    days: int = 30,
) -> tuple[fs.Fin, str, dict[str, Any]]:
    fin = await fs.build(api, session, app_role)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    invoice = await fs.raise_invoice(api, fin, booking, amount, days=days)
    return fin, booking, invoice


def proof_body(booking: str, proof_id: str, **over: Any) -> dict[str, Any]:
    body = {
        "booking_id": booking,
        "amount": "40000.00",
        "mode": "bank_transfer",
        "reference": f"UTR{uuid.uuid4().hex[:10]}",
        "received_on": str(TODAY),
        "proof_id": proof_id,
        "auto_allocate": True,
    }
    body.update(over)
    return body


async def test_a_proof_becomes_one_receipt_only_when_verified_and_is_cleared_by_the_bank_evidence(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, booking, invoice = await with_invoice(api, session, app_role)
    p = await proof(api, session, app_role, fin)
    made = await ok(
        await call(
            api,
            "POST",
            fin.path("/payment-submissions"),
            ADMIN,
            json=proof_body(booking, p),
            headers=key(),
        ),
        201,
    )
    assert (made["verification"], made["settlement"], made["payment_id"]) == (
        "submitted",
        "pending",
        None,
    )
    assert made["allocated"] == "0.00"
    # No receipt exists yet.
    async with inv.tamper(session, app_role):
        assert await session.scalar(text("select count(*) from payments")) == 0
    # The same proof cannot be used twice.
    assert (
        await call(
            api,
            "POST",
            fin.path("/payment-submissions"),
            ADMIN,
            json=proof_body(booking, p),
            headers=key(),
        )
    ).status_code == 409

    def act(sub: dict[str, Any], action: str, who: str, **extra: Any) -> Any:
        return call(
            api, "POST", fin.path(f"/payment-submissions/{sub['id']}/actions"), who,
            json={"action": action, "expected_version": sub["version"], **extra}, headers=key(),
        )  # fmt: skip

    # The person who submitted it does not verify it.
    assert (await act(made, "verify", ADMIN)).status_code == 403
    verified = await ok(await act(made, "verify", PM))
    assert verified["verification"] == "verified"
    assert verified["payment_id"]
    assert verified["payment_status"] == "recorded"
    assert verified["allocated"] == "40000.00"
    assert verified["unallocated"] == "0.00"
    assert verified["reconciliation"] == "unmatched"  # recorded is not cleared
    assert verified["settlement"] == "pending"
    async with inv.tamper(session, app_role):
        assert await session.scalar(text("select count(*) from payments")) == 1
    # The bank's confirmation needs evidence; nothing is inferred.
    assert (await act(verified, "confirm_clearance", PM)).status_code == 422
    statement = await proof(api, session, app_role, fin, "settlement_evidence")
    cleared = await ok(await act(verified, "confirm_clearance", PM, evidence_id=statement))
    assert cleared["settlement"] == "cleared"
    assert cleared["bank_evidence_id"] == statement
    got = await ok(
        await call(api, "GET", fin.path(f"/payment-submissions/{made['id']}/evidence"), VIEWER)
    )
    assert got["document_id"] == p
    # The invoice shows what was allocated, once.
    pos = await ok(
        await call(
            api,
            "GET",
            fin.path(f"/bookings/{booking}/financial-position"),
            VIEWER,
            params={"as_of": str(TODAY)},
        )
    )
    assert pos["allocated"] == "40000.00"
    assert pos["cleared"] == "40000.00"
    assert pos["outstanding"] == "60000.00"
    _ = invoice


async def test_a_submission_can_link_an_existing_receipt_and_never_makes_another(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, booking, _ = await with_invoice(api, session, app_role)
    paid = await fs.pay(api, fin, booking, "25000.00")
    linked = await ok(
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
    assert linked["payment_id"] == paid["id"]
    assert linked["payment_status"] == "recorded"
    assert linked["amount"] == "25000.00"
    assert linked["unallocated"] == "25000.00"  # recorded but not applied to an invoice
    again = await call(
        api,
        "POST",
        fin.path("/payment-submissions"),
        ADMIN,
        json={"payment_id": paid["id"]},
        headers=key(),
    )
    assert again.status_code == 409
    verified = await ok(
        await call(api, "POST", fin.path(f"/payment-submissions/{linked['id']}/actions"), PM,
                   json={"action": "verify", "expected_version": linked["version"]}, headers=key())
    )  # fmt: skip
    assert verified["payment_id"] == paid["id"]
    async with inv.tamper(session, app_role):
        assert await session.scalar(text("select count(*) from payments")) == 1


async def _verified_receipt(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, **over: Any
) -> tuple[fs.Fin, str, dict[str, Any], dict[str, Any]]:
    fin, booking, _ = await with_invoice(api, session, app_role)
    p = await proof(api, session, app_role, fin)
    made = await ok(
        await call(
            api,
            "POST",
            fin.path("/payment-submissions"),
            ADMIN,
            json=proof_body(booking, p, **over),
            headers=key(),
        ),
        201,
    )
    verified = await ok(
        await call(api, "POST", fin.path(f"/payment-submissions/{made['id']}/actions"), PM,
                   json={"action": "verify", "expected_version": 1}, headers=key())
    )  # fmt: skip
    return fin, booking, made, verified


async def _position(api: AsyncClient, fin: fs.Fin, booking: str) -> Any:
    return await ok(
        await call(
            api,
            "GET",
            fin.path(f"/bookings/{booking}/financial-position"),
            VIEWER,
            params={"as_of": str(TODAY)},
        )
    )


async def test_a_bounced_receipt_is_mirrored_not_remapped(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """The original bank-transfer case. Only a cheque or a demand draft can bounce (1ec680b,
    d427d8d), so bouncing a transfer is refused and changes nothing; the transfer is voided
    instead, and that status is mirrored too. The cheque bounce is its own test below."""
    fin, booking, made, verified = await _verified_receipt(api, session, app_role)
    refused = await call(api, "POST", fin.path("/payments/actions"), ADMIN,
                         json={"action": "bounce", "payment_id": verified["payment_id"],
                               "reason": "transfer recalled"})  # fmt: skip
    assert refused.status_code == 422, refused.text
    assert "Only a cheque or a demand draft can bounce" in refused.text
    # the refusal changed nothing: the receipt is still recorded and still pays the invoice
    got = await ok(await call(api, "GET", fin.path(f"/payment-submissions/{made['id']}"), VIEWER))
    assert (got["payment_status"], got["allocated"]) == ("recorded", "40000.00")
    pos = await _position(api, fin, booking)
    assert (pos["allocated"], pos["outstanding"]) == ("40000.00", "60000.00")
    await ok(
        await call(api, "POST", fin.path("/payments/actions"), ADMIN,
                   json={"action": "void", "payment_id": verified["payment_id"],
                         "reason": "transfer recalled"})
    )  # fmt: skip
    got = await ok(await call(api, "GET", fin.path(f"/payment-submissions/{made['id']}"), VIEWER))
    assert (got["payment_status"], got["settlement"]) == ("void", "reversed")
    pos = await _position(api, fin, booking)
    assert (pos["allocated"], pos["outstanding"]) == ("0.00", "100000.00")  # the receivable is back


async def test_a_bounced_cheque_receipt_is_mirrored_not_remapped(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, booking, made, verified = await _verified_receipt(
        api, session, app_role, mode="cheque", instrument_date=str(TODAY)
    )
    await ok(
        await call(api, "POST", fin.path("/payments/actions"), ADMIN,
                   json={"action": "bounce", "payment_id": verified["payment_id"], "reason": "cheque bounced"})
    )  # fmt: skip
    got = await ok(await call(api, "GET", fin.path(f"/payment-submissions/{made['id']}"), VIEWER))
    assert (got["payment_status"], got["settlement"]) == ("bounced", "bounced")
    pos = await _position(api, fin, booking)
    assert (pos["allocated"], pos["outstanding"]) == ("0.00", "100000.00")  # the receivable is back


async def test_position_ageing_and_followups(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, booking, invoice = await with_invoice(api, session, app_role, days=1)
    far = await fs.raise_invoice(api, fin, booking, "50000.00", days=40)
    pos = await ok(
        await call(
            api,
            "GET",
            fin.path(f"/bookings/{booking}/financial-position"),
            VIEWER,
            params={"as_of": str(TODAY)},
        )
    )
    assert pos["demanded"] == "150000.00"
    assert pos["future"] == "4850000.00"
    assert pos["next_due"] == str(TODAY + timedelta(days=1))
    later = str(TODAY + timedelta(days=45))
    assert (
        await ok(
            await call(api, "GET", fin.path("/receivables/ageing"), VIEWER, params={"as_of": later})
        )
    )["items"][0]["bucket"] == "31-60"
    ageing = await ok(
        await call(
            api, "GET", fin.path("/receivables/ageing"), VIEWER, params={"as_of": str(TODAY)}
        )
    )
    by = {r["invoice_id"]: r for r in ageing["items"]}
    assert by[invoice["id"]]["bucket"] == "future"
    assert by[far["id"]]["outstanding"] == "50000.00"
    statement = await ok(
        await call(
            api,
            "GET",
            fin.path(f"/bookings/{booking}/financial-statement"),
            VIEWER,
            params={"as_of": str(TODAY)},
        )
    )
    assert statement["media_type"] == "application/pdf"
    again = await ok(
        await call(
            api,
            "GET",
            fin.path(f"/bookings/{booking}/financial-statement"),
            VIEWER,
            params={"as_of": str(TODAY)},
        )
    )
    assert again["document_id"] == statement["document_id"]  # the same statement is stored once

    me = await user_id(session, app_role, ADMIN)
    body = {
        "invoice_id": invoice["id"],
        "owner_id": me,
        "next_on": str(TODAY + timedelta(days=3)),
        "reason": "Call the buyer",
    }
    made = await ok(
        await call(api, "POST", fin.path("/collection-followups"), ADMIN, json=body, headers=key()),
        201,
    )
    assert made["status"] == "open"
    assert len(made["history"]) == 1
    assert (
        await call(api, "POST", fin.path("/collection-followups"), ADMIN, json=body, headers=key())
    ).status_code == 409  # one in progress per invoice

    def act(f: dict[str, Any], action: str, **extra: Any) -> Any:
        return call(api, "POST", fin.path(f"/collection-followups/{f['id']}/actions"), ADMIN,
                    json={"action": action, "expected_version": f["version"], **extra}, headers=key())  # fmt: skip

    promised = await ok(await act(made, "promise", promise_on=str(TODAY + timedelta(days=5))))
    assert promised["promise_on"] == str(TODAY + timedelta(days=5))
    assert (
        await act(promised, "snooze", next_on=str(TODAY + timedelta(days=9)))
    ).status_code == 422  # a reason
    disputed = await ok(await act(promised, "dispute", reason="Buyer disputes the amount"))
    assert disputed["status"] == "disputed"
    held = await ok(
        await call(
            api,
            "GET",
            fin.path("/receivables/ageing"),
            VIEWER,
            params={"as_of": str(TODAY), "disputed": "true"},
        )
    )
    assert [r["invoice_id"] for r in held["items"]] == [invoice["id"]]
    assert held["items"][0]["disputed"] is True
    resolved = await ok(await act(disputed, "resolve", reason="Agreed"))
    assert resolved["status"] == "resolved"
    assert [h["action"] for h in resolved["history"]][-1] == "resolve"
    assert (await act(disputed, "resolve", reason="again")).status_code == 409  # stale


async def test_a_loan_sanction_is_not_a_receipt_and_disbursements_are_bounded(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, booking, invoice = await with_invoice(api, session, app_role, "400000.00")
    loan = await ok(
        await call(api, "POST", fin.path("/customer-loans"), ADMIN,
                   json={"booking_id": booking, "bank": "State Bank", "currency": "INR", "application_reference": "APP-1"}, headers=key()),
        201,
    )  # fmt: skip
    assert loan["status"] == "applied"
    assert loan["remaining"] is None
    # No money before a sanction.
    split = {
        "expected_version": loan["version"],
        "amount": "100000.00",
        "expected_on": str(TODAY + timedelta(days=10)),
        "splits": [{"invoice_id": invoice["id"], "amount": "100000.00"}],
    }
    assert (
        await call(
            api,
            "POST",
            fin.path(f"/customer-loans/{loan['id']}/disbursements"),
            ADMIN,
            json=split,
            headers=key(),
        )
    ).status_code == 409
    reviewed = await ok(
        await call(
            api,
            "POST",
            fin.path(f"/customer-loans/{loan['id']}/actions"),
            ADMIN,
            json={"action": "review", "expected_version": 1},
            headers=key(),
        )
    )
    sanction_letter = await proof(api, session, app_role, fin, "settlement_evidence")
    sanctioned = await ok(
        await call(api, "POST", fin.path(f"/customer-loans/{loan['id']}/actions"), ADMIN,
                   json={"action": "sanction", "expected_version": reviewed["version"], "sanction_amount": "300000.00", "sanction_on": str(TODAY), "evidence_id": sanction_letter}, headers=key())
    )  # fmt: skip
    assert (sanctioned["status"], sanctioned["remaining"], sanctioned["disbursed"]) == (
        "sanctioned",
        "300000.00",
        "0.00",
    )
    async with inv.tamper(session, app_role):
        assert (
            await session.scalar(text("select count(*) from payments")) == 0
        )  # a sanction is no receipt
    ask = {**split, "expected_version": sanctioned["version"]}
    asked = await ok(
        await call(
            api,
            "POST",
            fin.path(f"/customer-loans/{loan['id']}/disbursements"),
            ADMIN,
            json=ask,
            headers=key(),
        ),
        201,
    )
    assert asked["status"] == "requested"
    too_much = {
        **ask,
        "expected_version": sanctioned["version"] + 1,
        "amount": "250000.00",
        "splits": [{"invoice_id": invoice["id"], "amount": "250000.00"}],
    }
    assert (
        await call(
            api,
            "POST",
            fin.path(f"/customer-loans/{loan['id']}/disbursements"),
            ADMIN,
            json=too_much,
            headers=key(),
        )
    ).status_code == 422  # more than the sanction with the first request
    mismatch = {
        **ask,
        "expected_version": sanctioned["version"] + 1,
        "splits": [{"invoice_id": invoice["id"], "amount": "1.00"}],
    }
    assert (
        await call(
            api,
            "POST",
            fin.path(f"/customer-loans/{loan['id']}/disbursements"),
            ADMIN,
            json=mismatch,
            headers=key(),
        )
    ).status_code == 422
    got = await ok(await call(api, "GET", fin.path(f"/customer-loans/{loan['id']}"), VIEWER))
    assert (got["status"], len(got["requests"]), got["disbursed"]) == ("requested", 1, "0.00")
    # A recorded bank receipt of that amount is what makes it received.
    paid = await fs.pay(api, fin, booking, "100000.00", mode="home_loan", reference="BANKREF1")
    again = {**ask, "expected_version": got["version"], "payment_id": paid["id"]}
    received = await ok(
        await call(
            api,
            "POST",
            fin.path(f"/customer-loans/{loan['id']}/disbursements"),
            ADMIN,
            json=again,
            headers=key(),
        ),
        201,
    )
    assert received["status"] == "received"
    final = await ok(await call(api, "GET", fin.path(f"/customer-loans/{loan['id']}"), VIEWER))
    assert (final["status"], final["disbursed"], final["remaining"]) == (
        "partial",
        "100000.00",
        "200000.00",
    )


async def test_a_refund_is_a_separate_approved_outflow_and_fails_closed_without_a_workflow(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    await fs.raise_invoice(api, fin, booking, "100000.00")
    paid = await fs.pay(api, fin, booking, "100000.00", auto_allocate=True)
    async with inv.tamper(session, app_role):  # the buyer withdraws (Sales owns the cancellation)
        await session.execute(
            text(
                "update bookings set status = 'cancelled', cancelled_at = now(), cancel_reason = 'x' where id = :b"
            ),
            {"b": booking},
        )
    settlement = await ok(
        await call(api, "POST", fin.path(f"/bookings/{booking}/settlement"), ADMIN,
                   json={"forfeited_amount": "20000.00", "reason": "Cancellation charge"}),
        201,
    )  # fmt: skip
    body = {
        "settlement_id": settlement["id"],
        "payment_id": paid["id"],
        "currency": "INR",
        "amount": "80000.00",
        "reason": "Refund after cancellation",
    }
    made = await ok(
        await call(api, "POST", fin.path("/refund-requests"), ADMIN, json=body, headers=key()), 201
    )
    assert made["status"] == "requested"
    assert made.get("approval_request_id") is None
    over = await call(
        api,
        "POST",
        fin.path("/refund-requests"),
        ADMIN,
        json={**body, "amount": "1.00"},
        headers=key(),
    )
    assert over.status_code == 422  # the settlement owes 80,000 and it is already requested
    blocked = await call(
        api, "POST", fin.path(f"/refund-requests/{made['id']}/actions"), PM,
        json={"action": "approve", "expected_version": 1, "approval_request_id": str(uuid.uuid4())}, headers=key(),
    )  # fmt: skip
    assert blocked.status_code == 503
    assert blocked.json()["error"]["code"] == "approval_unavailable"


async def test_an_approved_refund_is_settled_with_evidence_through_the_engine(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    await fs.raise_invoice(api, fin, booking, "100000.00")
    paid = await fs.pay(api, fin, booking, "100000.00", auto_allocate=True)
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "update bookings set status = 'cancelled', cancelled_at = now(), cancel_reason = 'x' where id = :b"
            ),
            {"b": booking},
        )
    settlement = await ok(
        await call(api, "POST", fin.path(f"/bookings/{booking}/settlement"), ADMIN,
                   json={"forfeited_amount": "20000.00", "reason": "Cancellation charge"}),
        201,
    )  # fmt: skip
    await approval_workflow(api, session, app_role, fin, "refund_request", PM)
    body = {
        "settlement_id": settlement["id"],
        "payment_id": paid["id"],
        "currency": "INR",
        "amount": "80000.00",
        "reason": "Refund",
    }
    made = await ok(
        await call(api, "POST", fin.path("/refund-requests"), ADMIN, json=body, headers=key()), 201
    )
    assert made["approval_request_id"]

    def act(r: dict[str, Any], action: str, who: str, **extra: Any) -> Any:
        return call(api, "POST", fin.path(f"/refund-requests/{r['id']}/actions"), who,
                    json={"action": action, "expected_version": r["version"], **extra}, headers=key())  # fmt: skip

    # The person who asked cannot approve; the approver must name the request.
    assert (
        await act(made, "approve", ADMIN, approval_request_id=made["approval_request_id"])
    ).status_code == 403
    assert (await act(made, "approve", PM)).status_code == 422
    approved = await ok(
        await act(made, "approve", PM, approval_request_id=made["approval_request_id"])
    )
    assert approved["status"] == "approved"
    # Paying it needs evidence, and an approved refund is not approved twice.
    assert (await act(approved, "record_settlement", PM)).status_code == 422
    assert (
        await act(approved, "approve", PM, approval_request_id=made["approval_request_id"])
    ).status_code == 409
    evidence = await proof(api, session, app_role, fin, "settlement_evidence")
    settled = await ok(await act(approved, "record_settlement", PM, evidence_id=evidence))
    assert (settled["status"], settled["evidence_id"]) == ("settled", evidence)
    # Nothing was posted to the receipt it refunds.
    async with inv.tamper(session, app_role):
        assert (
            await session.scalar(
                text("select count(*) from payments where booking_id = :b"), {"b": booking}
            )
            == 1
        )
