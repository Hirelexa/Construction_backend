# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Approval races on independent sessions: two overlapping bands saved at once leave exactly one; two bindings of
the same request version leave exactly one and the loser gets a clean error, not a 500; an access request approved
and rejected at once is decided exactly once. All figures are illustrative test data."""

import asyncio
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ConflictError
from app.core.security.passwords import PasswordService
from app.modules.auth.service import IdentityService
from app.modules.fpna import policy as pol
from tests.sp_support import ADMIN, PM
from tests.support import GOOD_PASSWORD, SYSTEM
from tests.test_fpna_concurrency import fpna, setup
from tests.test_planning_concurrency import api, conc, key, scalar, sql  # noqa: F401

pytestmark = pytest.mark.concurrency

GRANTS = (
    "fpna_fundtransfer:act",
    "fpna_fundtransfer:view",
    "fpna_policy:manage",
    "fpna_setup:manage",
    "fpna_setup:view",
    "fpna_access:all_departments",
)
DECIDER = "decider@acme.test"
SUBJECT = "subject@acme.test"


async def role_of(conc: dict[str, Any], email: str) -> Any:
    return await scalar(
        conc,
        "select m.role_id from module_memberships m join accounts a on a.id = m.account_id"
        " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o",
        e=email,
        o=conc["org"],
    )


async def ready(conc: dict[str, Any]) -> dict[str, Any]:
    """The FP&A world, two more people, and every grant these races need on each role involved."""
    ids = await setup(conc)
    if conc.get("approval_race"):
        return dict(conc["approval_race"])
    async with AsyncSession(conc["engine"], expire_on_commit=False) as s:
        identity = IdentityService(s, PasswordService(time_cost=1, memory_kib=1024, parallelism=1))
        for email in (DECIDER, SUBJECT):
            await identity.create_user(
                uuid.UUID(conc["org"]), role_name="Administrator", email=email,
                name=email.split("@")[0].title() + " Person", password=GOOD_PASSWORD, context=SYSTEM,
            )  # fmt: skip
    roles = {e: await role_of(conc, e) for e in (ADMIN, PM, DECIDER)}
    for role in set(roles.values()):
        for k in GRANTS:
            await sql(
                conc,
                "insert into module_role_permissions (role_id, permission) values (:r, :k) on conflict do nothing",
                r=role,
                k=k,
            )
    ids["roles"] = {e: str(r) for e, r in roles.items()}
    for email in (PM, DECIDER, SUBJECT):
        ids[email] = str(await scalar(conc, "select id from users where email = :e", e=email))
    conc["approval_race"] = ids
    return dict(ids)


def band(ids: dict[str, Any], lo: str, hi: str | None, name: str, project: str) -> dict[str, Any]:
    """A two-level policy scoped to ``project`` so each test owns its bands on the shared database."""
    return {
        "name": name, "transaction_type": "inter_project_transfer", "project_id": project, "currency": "INR",
        "min_amount": lo, "max_amount": hi, "mode": "sequential", "required_count": 2,
        "levels": [
            {"order": 1, "name": "Level 1", "approver_role_id": ids["roles"][PM]},
            {"order": 2, "name": "Level 2", "approver_role_id": ids["roles"][DECIDER]},
        ],
        "delegation_allowed": False, "effective_from": str(date(2020, 1, 1)), "reason": "Illustrative race band",
    }  # fmt: skip


async def real_project(conc: dict[str, Any]) -> str:
    """A real project of the organization, so each test owns its bands: a policy's project must be one of the
    organization's, and a binding's project is a foreign key (migration 0138)."""
    project = str(uuid.uuid4())
    await sql(
        conc,
        "insert into projects (id, organization_id, code, name, project_number) select :p, :o, :c, 'Bind race',"
        " coalesce(max(project_number), 0) + 1 from projects where organization_id = :o",
        p=project, o=conc["org"], c=f"BR{project[:6].upper()}",
    )  # fmt: skip
    return project


async def test_two_overlapping_bands_saved_at_once_leave_exactly_one(conc: dict[str, Any]) -> None:
    ids = await ready(conc)
    project = await real_project(conc)
    a = band(ids, "0.00", "1000000.00", "Race A", project)
    b = band(ids, "500000.00", "2000000.00", "Race B", project)
    results = await asyncio.gather(
        fpna(conc, "POST", "/approval-policies", json=a, headers=key()),
        fpna(conc, "POST", "/approval-policies", json=b, headers=key()),
    )
    codes = sorted(r.status_code for r in results)
    assert codes == [201, 422], [r.text for r in results]
    saved = await scalar(
        conc,
        "select count(*) from fpna_approval_policies where project_id = :p and status in ('draft', 'active')",
        p=project,
    )
    assert saved == 1
    # the survivor is activated by a second person; the loser can be saved again only without the overlap
    won = next(r.json() for r in results if r.status_code == 201)
    act = await fpna(
        conc, "POST", f"/approval-policies/{won['id']}/actions", PM, headers=key(),
        json={"expected_version": won["version"], "action": "activate", "reason": "Second person"},
    )  # fmt: skip
    assert act.status_code == 200, act.text


async def test_two_drafts_widened_into_each_other_at_once_leave_no_overlap(
    conc: dict[str, Any],
) -> None:
    ids = await ready(conc)
    project = await real_project(conc)
    low = (
        await fpna(
            conc,
            "POST",
            "/approval-policies",
            json=band(ids, "0.00", "1000000.00", "Low", project),
            headers=key(),
        )
    ).json()
    high = (
        await fpna(
            conc,
            "POST",
            "/approval-policies",
            json=band(ids, "2000000.00", None, "High", project),
            headers=key(),
        )
    ).json()
    # each widening alone is valid, together they overlap: exactly one of the two edits may land
    wide_low = band(ids, "0.00", "1600000.00", "Low", project)
    wide_high = band(ids, "1400000.00", None, "High", project)
    edits = await asyncio.gather(
        fpna(conc, "PUT", f"/approval-policies/{low['id']}", json=wide_low, headers=key()),
        fpna(conc, "PUT", f"/approval-policies/{high['id']}", json=wide_high, headers=key()),
    )
    assert sorted(r.status_code for r in edits) == [200, 422], [r.text for r in edits]
    # and the two (now non-overlapping) drafts activated together both land, with no overlap among the active
    rows = await sql(
        conc,
        "select id, version from fpna_approval_policies where project_id = :p and status = 'draft'",
        p=project,
    )

    async def activate(r: Any) -> Any:
        return await fpna(
            conc, "POST", f"/approval-policies/{r.id}/actions", PM, headers=key(),
            json={"expected_version": r.version, "action": "activate", "reason": "Second person"},
        )  # fmt: skip

    acts = await asyncio.gather(*(activate(r) for r in rows))
    assert all(r.status_code == 200 for r in acts), [r.text for r in acts]
    active = await sql(
        conc,
        "select min_amount, max_amount from fpna_approval_policies where project_id = :p and status = 'active'"
        " order by min_amount",
        p=project,
    )
    assert len(active) == 2
    assert active[0].max_amount is not None
    assert active[0].max_amount <= active[1].min_amount


async def test_two_bindings_of_the_same_request_version_leave_one_and_a_clean_error(
    conc: dict[str, Any],
) -> None:
    ids = await ready(conc)
    project = await real_project(conc)
    made = await fpna(
        conc,
        "POST",
        "/approval-policies",
        json=band(ids, "0.00", None, "Bind race", project),
        headers=key(),
    )
    assert made.status_code == 201, made.text
    p = made.json()
    act = await fpna(
        conc, "POST", f"/approval-policies/{p['id']}/actions", PM, headers=key(),
        json={"expected_version": p["version"], "action": "activate", "reason": "Second person"},
    )  # fmt: skip
    assert act.status_code == 200, act.text
    org, source, submitter = uuid.UUID(conc["org"]), uuid.uuid4(), uuid.UUID(ids["admin"])

    async def bind(s: AsyncSession) -> Any:
        return await pol.bind_on_submit(
            s, org, project_id=uuid.UUID(project), source_type="fpna_transfer", source_id=source,
            source_version=2, transaction_type="inter_project_transfer", department_id=None,
            amount=Decimal("250000.00"), submitter=submitter, today=date(2026, 6, 15),
        )  # fmt: skip

    async with (
        AsyncSession(conc["engine"], expire_on_commit=False) as first,
        AsyncSession(conc["engine"], expire_on_commit=False) as second,
    ):
        # inserted, not yet committed: the unique index entry is held by the first transaction
        assert await bind(first) is not None
        racing = asyncio.create_task(bind(second))
        await asyncio.sleep(0.3)  # the second insert is now waiting on the first transaction
        assert not racing.done()
        await first.commit()
        with pytest.raises(AppError) as err:
            await racing
        assert isinstance(err.value, ConflictError)
        await second.rollback()
    count = await scalar(
        conc, "select count(*) from fpna_policy_bindings where source_id = :s", s=source
    )
    assert count == 1
    # sent again later, the same version is refused the same clean way
    async with AsyncSession(conc["engine"], expire_on_commit=False) as third:
        with pytest.raises(ConflictError):
            await bind(third)


async def test_an_access_request_approved_and_rejected_at_once_is_decided_once(
    conc: dict[str, Any],
) -> None:
    ids = await ready(conc)
    made = await fpna(
        conc,
        "POST",
        "/access-requests",
        json={"user_id": ids[SUBJECT], "department_id": ids["dept"], "reason": "Needs Marketing"},
        headers=key(),
    )
    assert made.status_code == 201, made.text
    req = made.json()

    async def decide(who: str, action: str) -> Any:
        return await fpna(
            conc, "POST", f"/access-requests/{req['id']}/actions", who, headers=key(),
            json={"expected_version": req["version"], "action": action, "reason": f"{action} it"},
        )  # fmt: skip

    results = await asyncio.gather(decide(PM, "approve"), decide(DECIDER, "reject"))
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409], [r.text for r in results]
    loser = next(r for r in results if r.status_code == 409)
    assert loser.json()["error"]["code"] in ("conflict", "stale_version"), loser.text
    row = (
        await sql(
            conc,
            "select status, version, decided_by from fpna_access_requests where id = :i",
            i=req["id"],
        )
    )[0]
    winner = next(r for r in results if r.status_code == 200).json()
    assert row.status == winner["status"]
    assert row.version == req["version"] + 1
    scopes = await scalar(
        conc,
        "select count(*) from fpna_department_scopes where user_id = :u and department_id = :d",
        u=ids[SUBJECT],
        d=ids["dept"],
    )
    assert scopes == (1 if row.status == "approved" else 0)
