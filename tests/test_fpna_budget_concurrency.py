# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Budget movement races on independent sessions (D-05): a month's authority is reserved under a row lock taken
in one order (plan, then adjustment), so racing requests either both apply in order or one is refused; nothing
deadlocks, nothing is taken twice, and a rejected or cancelled movement gives its reservation back."""

import asyncio
import itertools
import uuid
from typing import Any

import pytest

from tests.sp_support import ADMIN, PM
from tests.test_fpna_concurrency import FY, fpna, setup, submit
from tests.test_planning_concurrency import api, conc, key  # noqa: F401

pytestmark = pytest.mark.concurrency


def move(plan: dict[str, Any], kind: str, to: int, amount: str = "800000.00") -> dict[str, Any]:
    line, months = plan["data"]["lines"][0]["key"], plan["data"]["lines"][0]["months"]
    legs = [{"plan_id": plan["id"], "line_key": line, "month": months[0]["month"], "delta": f"-{amount}", "expected_version": plan["version"]}]  # fmt: skip
    if kind != "lapse":
        legs.append({"plan_id": plan["id"], "line_key": line, "month": months[to]["month"], "delta": amount, "expected_version": plan["version"]})  # fmt: skip
    return {
        "kind": kind,
        "reason": "Race",
        "reserve_delta": "0.00",
        "authority_delta": f"-{amount}" if kind == "lapse" else "0.00",
        "legs": legs,
    }


async def create(conc: dict[str, Any], data: dict[str, Any], k: str | None = None) -> Any:
    pv = await fpna(conc, "POST", "/adjustments/preview", json=data, headers=key())
    if pv.status_code != 200:
        return pv  # the held authority is already refused at preview
    return await fpna(
        conc,
        "POST",
        "/adjustments",
        json={"data": data, "digest": pv.json()["digest"]},
        headers={"Idempotency-Key": k} if k else key(),
    )


_YEARS = itertools.count(
    4
)  # each test gets its own fiscal year: the database is shared by the module


async def ready(conc: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    ids = await setup(conc)
    body = {
        "name": "FY", "fiscal_start": str(FY.replace(year=FY.year + next(_YEARS))), "owner_id": ids["admin"], "currency": "INR", "policy": "approval",
        "lines": [{"key": str(uuid.uuid4()), "dimensions": {"department_id": ids["dept"], "cost_center_id": ids["centre"], "category_id": ids["cat"]}, "annual": "12000000.00", "method": "equal", "months": []}],
    }  # fmt: skip
    pv = (await fpna(conc, "POST", "/budgets/preview", json=body, headers=key())).json()
    plan = (
        await fpna(
            conc,
            "POST",
            "/budgets",
            json={"data": pv["normalized"], "digest": pv["digest"]},
            headers=key(),
        )
    ).json()
    for action in ("submit", "approve", "activate"):
        payload = {"expected_version": plan["version"], "action": action, "reason": action + " it"}
        if action == "approve":
            payload["approval_id"] = plan["approval_id"]
        plan = (
            await fpna(
                conc,
                "POST",
                f"/budgets/{plan['id']}/actions",
                ADMIN if action == "submit" else PM,
                json=payload,
                headers=key(),
            )
        ).json()
    assert plan["status"] == "active", plan
    return ids, dict(plan)


async def test_a_carry_and_a_lapse_of_the_same_authority_cannot_both_be_created(
    conc: dict[str, Any],
) -> None:
    _, plan = await ready(conc)
    both = await asyncio.gather(
        create(conc, move(plan, "carry_next", 1)), create(conc, move(plan, "lapse", 0))
    )
    assert sorted(r.status_code for r in both) == [201, 409], [r.text for r in both]


async def test_the_same_request_retried_together_makes_one_movement(conc: dict[str, Any]) -> None:
    _, plan = await ready(conc)
    data = move(plan, "carry_next", 1)
    pv = (await fpna(conc, "POST", "/adjustments/preview", json=data, headers=key())).json()
    k = key()["Idempotency-Key"]
    body = {"data": data, "digest": pv["digest"]}
    rs = await asyncio.gather(
        *[
            fpna(conc, "POST", "/adjustments", json=body, headers={"Idempotency-Key": k})
            for _ in range(4)
        ]
    )
    ok = [r for r in rs if r.status_code in (200, 201)]
    assert ok, [r.text for r in rs]
    assert {r.json()["id"] for r in ok} == {
        ok[0].json()["id"]
    }  # one movement, however often it is sent


async def test_a_cancelled_movement_gives_its_reservation_back(conc: dict[str, Any]) -> None:
    _, plan = await ready(conc)
    first = await create(conc, move(plan, "carry_next", 1))
    assert first.status_code == 201
    blocked = await create(conc, move(plan, "carry_next", 2))
    assert blocked.status_code == 409  # the first still holds the ₹8 lakh
    rec = first.json()
    gone = await fpna(
        conc,
        "POST",
        f"/adjustments/{rec['id']}/actions",
        json={"expected_version": rec["version"], "action": "cancel", "reason": "Not needed"},
        headers=key(),
    )
    assert gone.status_code == 200, gone.text
    assert (
        await create(conc, move(plan, "carry_next", 2))
    ).status_code == 201  # the authority is free again


async def test_a_rejected_movement_gives_its_reservation_back(conc: dict[str, Any]) -> None:
    _, plan = await ready(conc)
    rec = await submit(
        conc, "/adjustments", (await create(conc, move(plan, "carry_next", 1))).json()
    )
    assert (await create(conc, move(plan, "carry_next", 2))).status_code == 409
    no = await fpna(
        conc, "POST", f"/adjustments/{rec['id']}/actions", PM,
        json={"expected_version": rec["version"], "action": "reject", "reason": "Not wanted", "approval_id": rec["approval_id"]},
        headers=key(),
    )  # fmt: skip
    assert no.status_code == 200, no.text
    assert (await create(conc, move(plan, "carry_next", 2))).status_code == 201


async def test_approving_one_movement_while_another_is_created_never_takes_the_month_twice(
    conc: dict[str, Any],
) -> None:
    _, plan = await ready(conc)
    other = move(plan, "carry_next", 2)
    pv = (
        await fpna(conc, "POST", "/adjustments/preview", json=other, headers=key())
    ).json()  # fine: nothing held yet
    rec = await submit(
        conc, "/adjustments", (await create(conc, move(plan, "carry_next", 1))).json()
    )

    async def approve() -> Any:
        return await fpna(
            conc, "POST", f"/adjustments/{rec['id']}/actions", PM,
            json={"expected_version": rec["version"], "action": "approve", "reason": "Approved together", "approval_id": rec["approval_id"]},
            headers=key(),
        )  # fmt: skip

    async def make() -> Any:
        return await fpna(
            conc,
            "POST",
            "/adjustments",
            json={"data": other, "digest": pv["digest"]},
            headers=key(),
        )

    ok, made = await asyncio.gather(approve(), make())
    assert ok.status_code == 200, ok.text
    assert made.status_code == 409, (
        made.text
    )  # the ₹8 lakh is taken once, whichever request arrives first
