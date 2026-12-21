# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Payment plan versions, rules that tie a plan stage to a certificate, and billing batches:
the preview that changes nothing, the amount that is newly billable, approval and exactly-once
issuing."""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.finance.rcv_billing import certify, delta
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import (
    ADMIN,
    PM,
    VIEWER,
    approval_workflow,
    call,
    key,
    ok,
)

TODAY = fs.TODAY
PLAN = [
    ("Booking", "10", "on_booking", 0),
    ("Agreement", "10", "on_agreement", 30),
    ("Plinth", "25", "on_stage", 7),
    ("Slab", "30", "on_stage", 7),
    ("Possession", "25", "on_registration", 7),
]


async def plan(api: AsyncClient, fin: fs.Fin) -> dict[str, Any]:
    body = {
        "name": "Construction linked",
        "is_default": True,
        "milestones": [
            {"name": n, "percent": p, "trigger": t, "due_in_days": d} for n, p, t, d in PLAN
        ],
    }
    return dict(
        await ok(await call(api, "POST", fin.path("/payment-plans"), ADMIN, json=body), 201)
    )


async def unit_milestone(session: AsyncSession, app_role: AppRole, fin: fs.Fin) -> str:
    mid = str(uuid.uuid4())
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "insert into unit_milestones (id, organization_id, project_id, tower_id, unit_id, seq, code,"
                " name, trigger_type, status) select :i, :o, :p, u.tower_id, u.id, 1, 'M1', 'Slab', "
                "'tower_construction', 'approved' from units u "
                "where u.id = :u"
            ),
            {"i": mid, "o": fin.org, "p": fin.project, "u": fin.units["A-0101"]},
        )
    return mid


@pytest.fixture
async def rig(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> dict[str, Any]:
    fin = await fs.build(api, session, app_role)
    p = await plan(api, fin)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="15000000.00")
    await fs.apply_plan(api, fin, booking)
    return {"fin": fin, "plan": p, "booking": booking}


async def rule(
    api: AsyncClient, rig: dict[str, Any], seq: int, milestone: str, **over: Any
) -> dict[str, Any]:
    fin = rig["fin"]
    version = await ok(
        await call(api, "GET", fin.path(f"/payment-plans/{rig['plan']['id']}/version"), ADMIN)
    )
    stage = PLAN[seq - 1]
    body = {
        "payment_plan_id": rig["plan"]["id"],
        "plan_version": version["plan_version"],
        "sequence": seq,
        "trigger": stage[2],
        "scope": {"kind": "project"},
        "offset_days": stage[3],
        "certificate_policy": "required",
        "milestone_id": milestone,
        "percentage": f"{Decimal(stage[1]):.2f}",
        **over,
    }
    return dict(
        await ok(
            await call(
                api,
                "POST",
                fin.path("/payment-milestone-mappings"),
                ADMIN,
                json=body,
                headers=key(),
            ),
            201,
        )
    )


def test_the_delta_never_goes_below_zero_and_unpaid_earlier_invoices_still_count() -> None:
    assert delta(Decimal("11250000"), Decimal("3000000")) == Decimal("8250000.00")
    assert delta(Decimal("1000"), Decimal("1500")) == Decimal("0.00")
    assert delta(Decimal("0"), Decimal("0")) == Decimal("0.00")


async def test_the_plan_version_follows_the_terms_not_the_dates(
    api: AsyncClient, rig: dict[str, Any]
) -> None:
    fin, p = rig["fin"], rig["plan"]
    first = await ok(await call(api, "GET", fin.path(f"/payment-plans/{p['id']}/version"), VIEWER))
    again = await ok(await call(api, "GET", fin.path(f"/payment-plans/{p['id']}/version"), VIEWER))
    assert first == again
    assert first["plan_version"] == 1
    assert len(first["source_digest"]) == 64
    # Moving a construction stage's expected date is a delay, not an amendment.
    body = {
        "name": p["name"],
        "is_default": True,
        "milestones": [
            {
                "name": n,
                "percent": pc,
                "trigger": t,
                "due_in_days": d,
                **({"expected_on": str(TODAY + timedelta(days=60))} if n == "Plinth" else {}),
            }
            for n, pc, t, d in PLAN
        ],
    }
    await ok(await call(api, "PATCH", fin.path(f"/payment-plans/{p['id']}"), ADMIN, json=body))
    assert (
        await ok(await call(api, "GET", fin.path(f"/payment-plans/{p['id']}/version"), VIEWER))
    )["plan_version"] == 1
    # Changing a share is an amendment: a new version.
    body["milestones"][2]["percent"] = "20"
    body["milestones"][3]["percent"] = "35"
    await ok(await call(api, "PATCH", fin.path(f"/payment-plans/{p['id']}"), ADMIN, json=body))
    assert (
        await ok(await call(api, "GET", fin.path(f"/payment-plans/{p['id']}/version"), VIEWER))
    )["plan_version"] == 2
    assert (
        await call(api, "GET", fin.path(f"/payment-plans/{uuid.uuid4()}/version"), ADMIN)
    ).status_code == 404


async def test_rules_must_agree_with_the_plan_and_are_versioned(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    ms = await unit_milestone(session, app_role, fin)
    made = await rule(api, rig, 3, ms)
    assert made["version"] == 1
    assert made["percentage"] == "25.00"
    again = await call(
        api,
        "POST",
        fin.path("/payment-milestone-mappings"),
        ADMIN,
        json={
            **{
                k: made[k]
                for k in (
                    "payment_plan_id",
                    "plan_version",
                    "sequence",
                    "trigger",
                    "scope",
                    "offset_days",
                    "certificate_policy",
                    "milestone_id",
                    "percentage",
                )
            }
        },
        headers=key(),
    )
    assert again.status_code == 409  # one rule for a stage and scope
    wrong = await call(
        api, "POST", fin.path("/payment-milestone-mappings"), ADMIN,
        json={**{k: made[k] for k in ("payment_plan_id", "plan_version", "trigger", "scope", "offset_days", "certificate_policy", "milestone_id")}, "sequence": 4, "percentage": "99.00"},
        headers=key(),
    )  # fmt: skip
    assert wrong.status_code == 422
    stale = await call(
        api, "POST", fin.path("/payment-milestone-mappings"), ADMIN,
        json={**{k: made[k] for k in ("payment_plan_id", "trigger", "scope", "offset_days", "certificate_policy", "milestone_id")}, "plan_version": 9, "sequence": 3, "percentage": "25.00"},
        headers=key(),
    )  # fmt: skip
    assert stale.status_code == 409
    patched = await ok(
        await call(
            api, "PATCH", fin.path(f"/payment-milestone-mappings/{made['id']}"), ADMIN,
            json={"scope": {"kind": "tower", "tower_id": fin.site.towers["A"]}, "expected_version": 1},
            headers=key(),
        )
    )  # fmt: skip
    assert patched["version"] == 2
    assert patched["scope"]["kind"] == "tower"
    assert (
        await call(api, "PATCH", fin.path(f"/payment-milestone-mappings/{made['id']}"), ADMIN,
                   json={"offset_days": 8, "expected_version": 1}, headers=key())
    ).status_code == 409  # fmt: skip
    listed = await ok(await call(api, "GET", fin.path("/payment-milestone-mappings"), VIEWER))
    assert len(listed["items"]) == 1
    assert (
        await call(api, "GET", fin.path("/payment-milestone-mappings"), inv.BETA)
    ).status_code == 404


async def issue_batch(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    rig: dict[str, Any],
    *,
    workflow: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    fin = rig["fin"]
    ms = await unit_milestone(session, app_role, fin)
    await rule(api, rig, 3, ms)
    await rule(api, rig, 4, ms)
    async with inv.tamper(session, app_role):
        cert = await certify(
            session,
            organization_id=uuid.UUID(fin.org),
            project_id=uuid.UUID(fin.project),
            subject_key=f"unit_milestone:{ms}",
            milestone_id=uuid.UUID(ms),
            wbs_id=None,
            scope_kind="project",
            tower_id=None,
            unit_id=None,
            certified_on=TODAY,
            certified_by=None,
        )
        cert_id = str(cert.id)
    if workflow:
        await approval_workflow(api, session, app_role, fin, "billing_batch", PM)
    return {"certificate_id": cert_id, "certificate_version": 1, "scope": {"kind": "project"}}, rig


async def test_preview_bills_the_newly_eligible_amount_and_changes_nothing(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    body, _ = await issue_batch(api, session, app_role, rig)
    async with inv.tamper(session, app_role):
        before = await session.scalar(text("select count(*) from invoices"))
        owed = await session.scalar(text("select count(*) from billing_obligations"))
    out = await ok(
        await call(
            api, "POST", fin.path("/billing-batches/preview"), ADMIN, json=body, headers=key()
        )
    )
    # Plinth 25% and slab 30% of 15,000,000: 3,750,000 + 4,500,000 = 8,250,000, whatever is unpaid.
    assert out["total"] == "8250000.00"
    assert sorted(ln["delta"] for ln in out["lines"]) == ["3750000.00", "4500000.00"]
    assert all(ln["prior_net_billed"] == "0.00" and ln["credits"] == "0.00" for ln in out["lines"])
    assert len(out["source_digest"]) == 64
    async with inv.tamper(session, app_role):
        assert await session.scalar(text("select count(*) from invoices")) == before
        assert await session.scalar(text("select count(*) from billing_obligations")) == owed
    # The same preview request twice gives the same digest: nothing hidden changes between.
    again = await ok(
        await call(
            api, "POST", fin.path("/billing-batches/preview"), ADMIN, json=body, headers=key()
        )
    )
    assert again["source_digest"] == out["source_digest"]


async def test_a_stale_certificate_is_refused_and_a_foreign_one_is_not_found(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    body, _ = await issue_batch(api, session, app_role, rig)
    ms = body["certificate_id"]
    async with inv.tamper(session, app_role):
        sub = await session.scalar(
            text("select subject_key from billing_certificates where id = :i"), {"i": ms}
        )
        await certify(
            session, organization_id=uuid.UUID(fin.org), project_id=uuid.UUID(fin.project),
            subject_key=sub, milestone_id=None, wbs_id=None, scope_kind="project", tower_id=None,
            unit_id=None, certified_on=TODAY, certified_by=None,
        )  # fmt: skip
    stale = await call(
        api, "POST", fin.path("/billing-batches/preview"), ADMIN, json=body, headers=key()
    )
    assert stale.status_code == 409
    gone = await call(api, "POST", fin.path("/billing-batches/preview"), ADMIN,
                      json={**body, "certificate_id": str(uuid.uuid4())}, headers=key())  # fmt: skip
    assert gone.status_code == 404
    assert (
        await call(
            api, "POST", fin.path("/billing-batches/preview"), VIEWER, json=body, headers=key()
        )
    ).status_code == 403


async def drive(
    api: AsyncClient, fin: fs.Fin, batch: dict[str, Any], action: str, who: str, **extra: Any
) -> Any:
    return await call(
        api, "POST", fin.path(f"/billing-batches/{batch['id']}/actions"), who,
        json={"action": action, "expected_version": batch["version"], "source_digest": batch["source_digest"], **extra},
        headers=key(),
    )  # fmt: skip


async def test_approval_then_issue_raises_each_invoice_once_even_when_sent_twice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    body, _ = await issue_batch(api, session, app_role, rig)
    preview = await ok(
        await call(
            api, "POST", fin.path("/billing-batches/preview"), ADMIN, json=body, headers=key()
        )
    )
    batch = await ok(
        await call(api, "POST", fin.path("/billing-batches"), ADMIN,
                   json={"preview_id": preview["preview_id"], "source_digest": preview["source_digest"]}, headers=key()),
        201,
    )  # fmt: skip
    same = await ok(
        await call(api, "POST", fin.path("/billing-batches"), ADMIN,
                   json={"preview_id": preview["preview_id"], "source_digest": preview["source_digest"]}, headers=key()),
        201,
    )  # fmt: skip
    assert same["id"] == batch["id"]  # one batch per preview
    # Issuing needs the batch to be approved first.
    assert (await drive(api, fin, batch, "issue", ADMIN)).status_code == 409
    sent = await ok(await drive(api, fin, batch, "submit", ADMIN))
    assert sent["status"] == "submitted"
    assert sent["approval_request_id"]
    # The person who submitted cannot approve, and the approval must be named.
    assert (
        await drive(
            api, fin, sent, "approve", ADMIN, approval_request_id=sent["approval_request_id"]
        )
    ).status_code == 403
    assert (await drive(api, fin, sent, "approve", PM)).status_code == 422
    approved = await ok(
        await drive(api, fin, sent, "approve", PM, approval_request_id=sent["approval_request_id"])
    )
    assert approved["status"] == "approved"
    issued = await ok(await drive(api, fin, approved, "issue", ADMIN))
    assert issued["status"] == "issued"
    async with inv.tamper(session, app_role):
        rows = (
            await session.execute(
                text(
                    "select taxable_amount from invoices where booking_id = :b and voided_at is null order by taxable_amount"
                ),
                {"b": rig["booking"]},
            )
        ).all()
        tranches = await session.scalar(text("select count(*) from billing_obligation_invoices"))
    assert [Decimal(r.taxable_amount) for r in rows][-2:] == [
        Decimal("3750000.00"),
        Decimal("4500000.00"),
    ]
    assert tranches == 2
    # Sending the same certificate again finds the invoices already there: nothing more to bill.
    again = await ok(
        await call(
            api, "POST", fin.path("/billing-batches/preview"), ADMIN, json=body, headers=key()
        )
    )
    assert again["total"] == "0.00"
    assert all(ln["invoice_id"] for ln in again["lines"])
    # A replay of the issue action returns the first answer; the invoices are not doubled.
    replay = await call(
        api, "POST", fin.path(f"/billing-batches/{batch['id']}/actions"), ADMIN,
        json={"action": "issue", "expected_version": approved["version"], "source_digest": approved["source_digest"]},
        headers={"Idempotency-Key": "issue-replay-key-1"},
    )  # fmt: skip
    assert replay.status_code in (200, 409)
    async with inv.tamper(session, app_role):
        assert await session.scalar(text("select count(*) from billing_obligation_invoices")) == 2


async def test_without_an_approval_workflow_issuing_fails_closed(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    body, _ = await issue_batch(api, session, app_role, rig, workflow=False)
    preview = await ok(
        await call(
            api, "POST", fin.path("/billing-batches/preview"), ADMIN, json=body, headers=key()
        )
    )
    batch = await ok(
        await call(api, "POST", fin.path("/billing-batches"), ADMIN,
                   json={"preview_id": preview["preview_id"], "source_digest": preview["source_digest"]}, headers=key()),
        201,
    )  # fmt: skip
    blocked = await drive(api, fin, batch, "submit", ADMIN)
    assert blocked.status_code == 503
    assert blocked.json()["error"]["code"] == "approval_unavailable"
    async with inv.tamper(session, app_role):
        assert await session.scalar(text("select count(*) from billing_obligation_invoices")) == 0
