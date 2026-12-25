"""Approval policies: an approval limit as data, evaluated on top of the existing approval workflow.

A policy says, for one kind of transaction in a band of amounts (optionally for one project or department),
who has to approve, in what order or how many, who may stand in, and when a waiting request is escalated.
The workflow engine stays the mechanism of the final decision (its assigned level, no self-approval, one
decision per level); a policy adds a gate in front of it. A request keeps the policy **version** it was sent
under (``FpnaPolicyBinding``), so editing a policy never changes a request already in flight. A transaction
no policy covers is decided exactly as before.

No amount is fixed here: bands are data entered by the business (tests use illustrative figures only).
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError
from app.modules.fpna.errors import PolicyMissingError
from app.modules.fpna.models import FpnaApprovalPolicy, FpnaPolicyBinding

# The grant that decides each kind of transaction; an approver who lacks it is not eligible.
DECIDE_KEY = {
    "budget_create": "fpna_budget:act", "budget_revise": "fpna_budget:act",
    "budget_movement": "fpna_transfer:act", "carry_forward": "fpna_transfer:act",
    "redistribution": "fpna_transfer:act", "interdepartmental_transfer": "fpna_transfer:act",
    "inter_project_transfer": "fpna_fundtransfer:act", "bank_reconciliation_exception": "fpna_bank:act",
    "loan_facility": "fpna_debt:act", "loan_drawdown": "fpna_debt:act", "prepayment": "fpna_debt:act",
    "financing_adjustment": "fpna_debt:act",
}  # fmt: skip

_ROLE_MEMBERS = (
    "SELECT u.id, u.name FROM users u JOIN module_memberships m ON m.account_id = u.account_id "
    "AND m.organization_id = u.organization_id AND m.module_id = 'crm' AND m.status = 'active' "
    "WHERE u.organization_id = :o AND u.status = 'active' AND m.role_id = :r AND EXISTS ("
    "SELECT 1 FROM module_role_permissions p WHERE p.role_id = m.role_id AND p.permission = :k)"
)
_USER = (
    "SELECT u.id, u.name FROM users u JOIN module_memberships m ON m.account_id = u.account_id "
    "AND m.organization_id = u.organization_id AND m.module_id = 'crm' AND m.status = 'active' "
    "WHERE u.organization_id = :o AND u.status = 'active' AND u.id = :u AND EXISTS ("
    "SELECT 1 FROM module_role_permissions p WHERE p.role_id = m.role_id AND p.permission = :k)"
)


async def eligible(
    session: AsyncSession, org: uuid.UUID, level: dict[str, Any], key: str, delegation: bool
) -> dict[uuid.UUID, str]:
    """Who could approve at this level: the people of its role (or the named person) who hold the
    decision grant for the transaction, and, when the policy allows delegation, the named delegates."""
    out: dict[uuid.UUID, str] = {}
    if level.get("approver_role_id"):
        for r in await session.execute(
            text(_ROLE_MEMBERS),
            {"o": org, "r": uuid.UUID(str(level["approver_role_id"])), "k": key},
        ):
            out[r.id] = r.name
    people = [level["approver_user_id"]] if level.get("approver_user_id") else []
    if delegation:
        people += list(level.get("delegates") or [])
    for u in people:
        for r in await session.execute(text(_USER), {"o": org, "u": uuid.UUID(str(u)), "k": key}):
            out[r.id] = r.name
    return out


def in_band(amount: Decimal, lo: Decimal, hi: Decimal | None) -> bool:
    """One boundary rule for preview, validation and execution. A band is "above ``lo``, up to and including
    ``hi``" (a maximum described as "up to" is inclusive, the next band begins above it); the lowest band, which
    starts at zero, also holds zero. Exact Decimal comparisons: 10,00,000.00 is in the lower band, .01 above it."""
    above = amount > lo or (lo == 0 and amount >= 0)
    return above and (hi is None or amount <= hi)


def _overlap(a_lo: Decimal, a_hi: Decimal | None, b_lo: Decimal, b_hi: Decimal | None) -> bool:
    return (a_hi is None or b_lo < a_hi) and (b_hi is None or a_lo < b_hi)


def _scope_overlap(p1: Any, d1: Any, p2: Any, d2: Any) -> bool:
    return (p1 is None or p2 is None or p1 == p2) and (d1 is None or d2 is None or d1 == d2)


def _periods(a_from: date, a_to: date | None, b_from: date, b_to: date | None) -> bool:
    return (a_to is None or b_from <= a_to) and (b_to is None or a_from <= b_to)


async def validate(
    session: AsyncSession,
    org: uuid.UUID,
    data: dict[str, Any],
    *,
    exclude_key: uuid.UUID | None = None,
) -> dict[str, list[str]]:
    """Everything wrong or doubtful about a policy before it is saved or activated. Writes nothing.

    Two saves of overlapping bands at once would each see the other's band as absent and both land, so
    the check runs under a transaction lock on the kind of transaction and currency: a second save waits,
    then sees the first one committed. The lock ends with the transaction."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 7))"),
        {"k": f"fpna.policy.bands:{org}:{data['transaction_type']}:{data['currency']}"},
    )
    issues: dict[str, list[str]] = {
        "conflicts": [],
        "gaps": [],
        "circular": [],
        "deadlocks": [],
        "notes": [],
    }
    lo = Decimal(str(data["min_amount"]))
    hi = None if data.get("max_amount") is None else Decimal(str(data["max_amount"]))
    if lo < 0 or (hi is not None and hi <= lo):
        issues["conflicts"].append(
            "The maximum must be above the minimum, and the minimum cannot be negative."
        )
    levels = sorted(data["levels"], key=lambda x: x["order"])
    if [x["order"] for x in levels] != list(range(1, len(levels) + 1)):
        issues["conflicts"].append("Levels must be numbered 1, 2, 3 ... without gaps or repeats.")
    key = DECIDE_KEY[data["transaction_type"]]
    everyone: set[uuid.UUID] = set()
    seen_people: dict[uuid.UUID, int] = {}
    for lv in levels:
        if not (lv.get("approver_role_id") or lv.get("approver_user_id")):
            issues["conflicts"].append(f"Level {lv['order']} names no role or person.")
            continue
        who = await eligible(session, org, lv, key, bool(data.get("delegation_allowed")))
        if not who:
            issues["deadlocks"].append(
                f"Level {lv['order']} has nobody who can decide a {data['transaction_type']} (the role needs {key})."
            )
        everyone |= set(who)
        if data["mode"] == "sequential":
            for person in who:
                if person in seen_people and seen_people[person] != lv["order"] and len(who) == 1:
                    issues["circular"].append(
                        f"{who[person]} is the only approver of level {lv['order']} and also of level {seen_people[person]}: "
                        "one person would approve the same request twice."
                    )
                seen_people.setdefault(person, lv["order"])
    if data["mode"] == "sequential" and data["required_count"] != len(levels):
        issues["notes"].append(
            "A sequential policy needs every level; required_count is taken as the number of levels."
        )
    if data["mode"] == "parallel" and data["required_count"] > len(everyone):
        issues["deadlocks"].append(
            f"{data['required_count']} approvals are required but only {len(everyone)} different people are eligible."
        )
    if len(everyone) < 2:
        issues["deadlocks"].append(
            "Fewer than two people could approve: the person who prepared a request can never approve it, "
            "so a single approver would block it."
        )
    rows = await session.scalars(
        select(FpnaApprovalPolicy).where(
            FpnaApprovalPolicy.organization_id == org,
            FpnaApprovalPolicy.transaction_type == data["transaction_type"],
            FpnaApprovalPolicy.currency == data["currency"],
            FpnaApprovalPolicy.status.in_(("active", "draft")),
        )
    )
    others = [r for r in rows if r.policy_key != exclude_key]
    same_scope = []
    for r in others:
        if not _scope_overlap(
            data.get("project_id"), data.get("department_id"), r.project_id, r.department_id
        ):
            continue
        if not _periods(
            data["effective_from"], data.get("expires_on"), r.effective_from, r.expires_on
        ):
            continue
        if _overlap(lo, hi, r.min_amount, r.max_amount) and (
            data.get("project_id") == r.project_id and data.get("department_id") == r.department_id
        ):
            issues["conflicts"].append(
                f"Overlaps '{r.name}' (version {r.version}, {r.status}) for the same scope: "
                f"{r.min_amount} to {r.max_amount if r.max_amount is not None else 'no limit'}."
            )
        if (
            data.get("project_id") == r.project_id
            and data.get("department_id") == r.department_id
            and r.status == "active"
        ):
            same_scope.append((r.min_amount, r.max_amount))
    bands = sorted([*same_scope, (lo, hi)], key=lambda b: b[0])
    cursor = Decimal(0)
    for b_lo, b_hi in bands:
        if b_lo > cursor:
            issues["gaps"].append(
                f"No policy covers amounts from {cursor} to {b_lo} for this scope."
            )
        cursor = max(cursor, b_hi) if b_hi is not None else cursor
        if b_hi is None:
            cursor = Decimal("1e18")
    if cursor < Decimal("1e18"):
        issues["gaps"].append(
            f"No policy covers amounts above {cursor} for this scope: such a request would be refused, not approved unchecked."
        )
    return issues


@dataclass
class Resolved:
    policy: FpnaApprovalPolicy | None
    conflict: list[FpnaApprovalPolicy]
    uncovered: bool = False


async def resolve(
    session: AsyncSession, org: uuid.UUID, *, transaction_type: str, project_id: uuid.UUID,
    department_id: uuid.UUID | None, amount: Decimal, currency: str, as_of: date,
) -> Resolved:  # fmt: skip
    """The active policy for this transaction: the most specific scope whose band holds the amount."""
    rows = list(
        await session.scalars(
            select(FpnaApprovalPolicy).where(
                FpnaApprovalPolicy.organization_id == org,
                FpnaApprovalPolicy.transaction_type == transaction_type,
                FpnaApprovalPolicy.currency == currency,
                FpnaApprovalPolicy.status == "active",
                FpnaApprovalPolicy.effective_from <= as_of,
            )
        )
    )
    fits = []
    applicable: list[FpnaApprovalPolicy] = []
    for r in rows:
        if r.expires_on is not None and r.expires_on < as_of:
            continue
        if r.project_id not in (None, project_id) or r.department_id not in (None, department_id):
            continue
        applicable.append(r)
        if not in_band(amount, r.min_amount, r.max_amount):
            continue
        fits.append(r)
    if not fits:
        # a configured policy that covers this scope but not this amount never lets the request through unchecked
        return Resolved(None, [], uncovered=bool(applicable))

    def rank(r: FpnaApprovalPolicy) -> int:
        return (r.project_id is not None) * 2 + (r.department_id is not None)

    best = max(rank(r) for r in fits)
    top = [r for r in fits if rank(r) == best]
    return Resolved(top[0] if len(top) == 1 else None, top if len(top) > 1 else [])


def snapshot_of(p: FpnaApprovalPolicy) -> dict[str, Any]:
    return {
        "policy_id": str(p.id), "name": p.name, "version": p.version, "mode": p.mode,
        "required_count": p.required_count, "levels": p.levels, "escalation": p.escalation,
        "delegation_allowed": p.delegation_allowed, "transaction_type": p.transaction_type,
    }  # fmt: skip


async def bind_on_submit(
    session: AsyncSession, org: uuid.UUID, *, project_id: uuid.UUID, source_type: str,
    source_id: uuid.UUID, source_version: int, transaction_type: str, department_id: uuid.UUID | None,
    amount: Decimal, submitter: uuid.UUID, today: date,
) -> FpnaPolicyBinding | None:  # fmt: skip
    """Pin the policy version to a request being sent. Refuses when nobody independent could approve."""
    res = await resolve(
        session, org, transaction_type=transaction_type, project_id=project_id,
        department_id=department_id, amount=amount, currency="INR", as_of=today,
    )  # fmt: skip
    if res.conflict:
        raise PolicyMissingError(
            "More than one approval policy fits this transaction equally; an administrator must resolve it."
        )
    if res.policy is None and res.uncovered:
        raise PolicyMissingError(
            "Approval policies are configured for this kind of transaction, but none covers this amount. "
            "Nothing was sent; an administrator must close the gap in the bands."
        )
    if res.policy is None:
        return None
    pol = res.policy
    key = DECIDE_KEY[transaction_type]
    pool: set[uuid.UUID] = set()
    empty_level = False
    for lv in pol.levels:
        who = set(await eligible(session, org, lv, key, pol.delegation_allowed))
        who.discard(submitter)
        empty_level = empty_level or not who
        pool |= who
    if (
        not pool
        or (pol.mode == "sequential" and empty_level)
        or (pol.mode == "parallel" and len(pool) < pol.required_count)
    ):
        raise PolicyMissingError(
            f"Approval policy '{pol.name}' applies, but no independent approver is eligible for it. Nothing was sent."
        )
    already = ConflictError("This request version was already sent under an approval policy.")
    if await binding_for(session, source_type, source_id, source_version) is not None:
        raise already
    binding = FpnaPolicyBinding(
        organization_id=org, project_id=project_id, source_type=source_type, source_id=source_id,
        source_version=source_version, policy_id=pol.id, policy_version=pol.version, amount=amount,
        snapshot=snapshot_of(pol), approvals=[],
    )  # fmt: skip
    try:  # a racing send of the same version loses cleanly, not as a 500
        async with session.begin_nested():
            session.add(binding)
            await session.flush()
    except IntegrityError as exc:
        # only the one-binding-per-version key means "already sent"; any other violation is a real error
        if "uq_fpna_policy_bindings_source" not in str(exc.orig):
            raise
        raise already from exc
    return binding


async def binding_for(
    session: AsyncSession, source_type: str, source_id: uuid.UUID, source_version: int
) -> FpnaPolicyBinding | None:
    return await session.scalar(
        select(FpnaPolicyBinding).where(
            FpnaPolicyBinding.source_type == source_type,
            FpnaPolicyBinding.source_id == source_id,
            FpnaPolicyBinding.source_version == source_version,
        )
    )


async def record_approval(
    session: AsyncSession,
    org: uuid.UUID,
    b: FpnaPolicyBinding,
    approver: uuid.UUID,
    submitter: uuid.UUID | None,
) -> bool:
    """Count this person's approval under the pinned policy. True when the policy is satisfied.
    Raises when the person is not an eligible approver for the next step."""
    snap = b.snapshot
    key = DECIDE_KEY[snap["transaction_type"]]
    levels = sorted(snap["levels"], key=lambda x: x["order"])
    done = {a["user_id"] for a in b.approvals}
    if str(approver) in done:
        return len(done) >= (
            len(levels) if snap["mode"] == "sequential" else snap["required_count"]
        )
    if submitter is not None and approver == submitter:
        raise ForbiddenError("You cannot approve something you submitted.")
    if snap["mode"] == "sequential":
        step = len(b.approvals)
        if step >= len(levels):
            return True
        who = await eligible(session, org, levels[step], key, bool(snap["delegation_allowed"]))
        if approver not in who:
            raise ForbiddenError(
                f"Level {levels[step]['order']} of the approval policy '{snap['name']}' is waiting for someone else."
            )
        b.approvals = [
            *b.approvals,
            {
                "user_id": str(approver),
                "level": levels[step]["order"],
                "at": datetime.now(UTC).isoformat(),
            },
        ]
        await session.flush()
        return len(b.approvals) >= len(levels)
    for lv in levels:
        who = await eligible(session, org, lv, key, bool(snap["delegation_allowed"]))
        if approver in who:
            b.approvals = [
                *b.approvals,
                {
                    "user_id": str(approver),
                    "level": lv["order"],
                    "at": datetime.now(UTC).isoformat(),
                },
            ]
            await session.flush()
            return bool(len(b.approvals) >= snap["required_count"])
    raise ForbiddenError(f"You are not an approver under the approval policy '{snap['name']}'.")


def satisfied(b: FpnaPolicyBinding) -> bool:
    snap = b.snapshot
    need = len(snap["levels"]) if snap["mode"] == "sequential" else snap["required_count"]
    return len(b.approvals) >= need


# --- what each lifecycle sends to the policy: the transaction kind, the amount, the department ---------


async def for_plan(session: AsyncSession, row: Any) -> tuple[str, Decimal, uuid.UUID | None]:
    from app.modules.fpna.models import FpnaPlanLine

    depts = set(
        await session.scalars(
            select(FpnaPlanLine.department_id).where(FpnaPlanLine.plan_id == row.id)
        )
    )
    return (
        "budget_revise" if row.revision > 1 else "budget_create",
        Decimal(row.total),
        next(iter(depts)) if len(depts) == 1 else None,
    )


async def for_move(session: AsyncSession, row: Any) -> tuple[str, Decimal, uuid.UUID | None]:
    from app.modules.fpna.models import FpnaAdjustmentLeg, FpnaPlanLine

    legs = list(
        await session.scalars(
            select(FpnaAdjustmentLeg).where(FpnaAdjustmentLeg.adjustment_id == row.id)
        )
    )
    amount = sum((x.delta for x in legs if x.delta > 0), Decimal(0)) or sum(
        (-x.delta for x in legs), Decimal(0)
    )
    depts = set()
    for leg in legs:
        depts.add(
            await session.scalar(
                select(FpnaPlanLine.department_id).where(
                    FpnaPlanLine.plan_id == leg.plan_id, FpnaPlanLine.key == leg.line_key
                )
            )
        )
    kind = {
        "carry_next": "carry_forward",
        "spread": "redistribution",
        "transfer": "interdepartmental_transfer",
    }.get(row.kind, "budget_movement")
    if kind == "interdepartmental_transfer" and len(depts) < 2:
        kind = "budget_movement"
    return kind, Decimal(amount), next(iter(depts)) if len(depts) == 1 else None


def for_facility(row: Any) -> tuple[str, Decimal, uuid.UUID | None]:
    return "loan_facility", Decimal(row.sanctioned), None


def for_event(row: Any) -> tuple[str, Decimal, uuid.UUID | None]:
    kind = {"draw": "loan_drawdown", "prepayment": "prepayment"}.get(
        row.kind, "financing_adjustment"
    )
    return kind, Decimal(row.principal) + Decimal(row.interest) + Decimal(row.fees), None


def for_transfer(row: Any) -> tuple[str, Decimal, uuid.UUID | None]:
    return "inter_project_transfer", Decimal(row.amount), None


async def for_match(session: AsyncSession, row: Any) -> tuple[str, Decimal, uuid.UUID | None]:
    from app.modules.fpna.models import FpnaMatchPart

    total = await session.scalar(
        select(func.coalesce(func.sum(FpnaMatchPart.amount), 0)).where(
            FpnaMatchPart.match_id == row.id
        )
    )
    return "bank_reconciliation_exception", Decimal(total or 0), None
