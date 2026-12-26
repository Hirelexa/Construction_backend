# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Small sourcing helpers shared by the services and the interface: normalization, issue and
amount builders, the effective policy resolver, budget authority checks and the field cipher."""

import importlib
import re
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.modules.procurement.common import rc4
from app.modules.procurement.common.errors import (
    BlockingIssuesError,
    DependencyUnavailableError,
    PolicyMissingError,
)
from app.modules.procurement.common.models import KINDS
from app.modules.procurement.common.money import ZERO, m, q2
from app.modules.procurement.common.registry import ResolvedPolicy
from app.modules.procurement.contract import Rc5Amounts, Rc5BudgetSlice, Rc5Impact, Rc5Variance
from app.modules.procurement.sourcing import repository as repo
from app.modules.procurement.sourcing.models import ProcurementPolicy
from app.modules.workflows.choices import SubjectType
from app.modules.workflows.interface import usable_workflow_id_for

# kinds whose submission carries an amount: no active policy refuses them (never the fallback)
AMOUNT_KINDS = frozenset(
    {"requisition", "award", "order", "invoice", "payment", "advance", "adjustment", "settlement"}
)
NIL = uuid.UUID(int=0)  # only where a deleted account left no author on an old record


# --- normalization --------------------------------------------------------------------------------


def code_key(value: str) -> str:
    """Codes and registrations compare without case, spaces or punctuation."""
    key = re.sub(r"[^0-9a-z]+", "", value.casefold())
    return key or value.strip().casefold()


def name_key(value: str) -> str:
    return (
        " ".join(re.sub(r"[^0-9a-z]+", " ", value.casefold()).split()) or value.strip().casefold()
    )


def clean(value: str | None) -> str | None:
    if value is None:
        return None
    out = " ".join(value.split())
    return out or None


def month_start(value: str) -> date:
    try:
        year, month = value.split("-")
        return date(int(year), int(month), 1)
    except ValueError as exc:
        raise UnprocessableError("The budget month must look like YYYY-MM.") from exc


def month_text(value: date) -> str:
    return f"{value.year:04d}-{value.month:02d}"


def fraction(value: Decimal | None) -> str:
    """A fractional rate on the wire: ``0``, ``1`` or ``0.`` followed by up to eight digits."""
    v = Decimal(value or 0)
    if v == 0:
        return "0"
    if v == 1:
        return "1"
    text = f"{v.quantize(Decimal('0.00000001')):.8f}".rstrip("0")
    return text if not text.endswith(".") else text + "0"


def share(total: Decimal, part: Decimal, whole: Decimal) -> Decimal:
    """``total`` pro rata for ``part`` of ``whole``, rounded half-up to money."""
    if whole <= 0:
        return ZERO
    return q2(total * part / whole)


# --- issues and amounts ---------------------------------------------------------------------------


def issue(
    code: str,
    message: str,
    *,
    block: bool = True,
    line_key: uuid.UUID | None = None,
    expected: Any = None,
    observed: Any = None,
) -> Rc5Variance:
    return Rc5Variance(
        code=code[:500],
        severity="block" if block else "review",
        line_key=line_key,
        expected=None if expected is None else str(expected)[:500],
        observed=None if observed is None else str(observed)[:500],
        message=message[:500],
    )


def blocking(issues: list[Rc5Variance]) -> list[Rc5Variance]:
    return [i for i in issues if i.severity == "block"]


def refuse_blocking(issues: list[Rc5Variance]) -> None:
    hard = blocking(issues)
    if hard:
        raise BlockingIssuesError(
            hard[0].message, details=[i.model_dump(mode="json") for i in hard]
        )


def amounts(
    base: Decimal = ZERO,
    tax: Decimal = ZERO,
    charges: Decimal = ZERO,
    *,
    committed: Decimal = ZERO,
    consumed: Decimal = ZERO,
    open_amount: Decimal | None = None,
) -> Rc5Amounts:
    gross = base + tax + charges
    return Rc5Amounts(
        base=m(base),
        tax=m(tax),
        charges=m(charges),
        gross=m(gross),
        retention=m(ZERO),
        withheld=m(ZERO),
        advance_used=m(ZERO),
        net=m(gross),
        committed=m(committed),
        consumed=m(consumed),
        cleared=m(ZERO),
        open=m(gross if open_amount is None else open_amount),
    )


# --- policy ---------------------------------------------------------------------------------------


def subject_of(kind: str) -> SubjectType | None:
    """The approval subject of a procurement kind, when the workflow engine knows it."""
    try:
        return SubjectType(f"procurement_{kind}")
    except ValueError:
        return None


async def project_workflows(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> dict[uuid.UUID, str]:
    """This project's usable procurement workflows: workflow id -> procurement kind."""
    out: dict[uuid.UUID, str] = {}
    for kind in KINDS:
        subject = subject_of(kind)
        if subject is None:
            continue
        wf = await usable_workflow_id_for(session, organization_id, project_id, subject)
        if wf is not None:
            out[wf] = kind
    return out


async def workflow_issues(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, ids: list[uuid.UUID]
) -> list[Rc5Variance]:
    """A policy may bind only this project's active procurement workflows, each once. Anything else
    (another project's, a draft, an unrelated subject) is refused, never silently ignored."""
    out: list[Rc5Variance] = []
    if len(set(ids)) != len(ids):
        out.append(issue("workflow_repeated", "A workflow is listed more than once."))
    known = await project_workflows(session, organization_id, project_id)
    for wf in dict.fromkeys(ids):
        if wf not in known:
            out.append(
                issue(
                    "workflow_foreign",
                    "This workflow is not an active procurement workflow of this project.",
                    observed=wf,
                )
            )
    bound = {known[w] for w in ids if w in known}
    # while this policy governs, a kind it binds no workflow for is refused at submission
    for kind in sorted(set(KINDS) - {"policy"} - bound):
        out.append(
            issue(
                "workflow_uncovered",
                f"No workflow is bound for {kind}: such submissions will be refused.",
                block=False,
            )
        )
    return out


def band(amount: Decimal | None, threshold: Decimal) -> tuple[Decimal | None, Decimal | None]:
    """First band up to and including the threshold, then everything above it (RC4 rule: an amount
    exactly on the limit belongs to the lower band)."""
    if amount is None:
        return None, None
    if amount <= threshold:
        return ZERO, threshold
    return threshold, None


async def resolve(
    session: AsyncSession,
    rc: Any,
    kind: str,
    amount: Decimal | None,
    department_id: uuid.UUID | None,
    on: date,
) -> ResolvedPolicy | None:
    """The shared layer's policy resolver. None only when the project has no active policy at all
    and the kind carries no amount (the project workflow then applies)."""
    if kind == "policy":
        return None  # a policy is approved by the project's policy workflow itself
    pol = await repo.effective_policy(session, rc.organization_id, rc.project_id, on)
    if pol is None:
        if kind in AMOUNT_KINDS:
            raise PolicyMissingError
        return None
    if pol.status != "active":
        raise PolicyMissingError(f"Policy {pol.reference} is suspended; nothing was sent.")
    return await bind_policy(session, rc.organization_id, rc.project_id, pol, kind, amount)


async def bind_policy(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    pol: ProcurementPolicy,
    kind: str,
    amount: Decimal | None,
) -> ResolvedPolicy:
    if pol.organization_id != organization_id or pol.project_id != project_id:
        raise PolicyMissingError("The effective policy belongs to another project.")
    if amount is not None and amount < 0:
        raise UnprocessableError("The amount cannot be negative.")
    subject = subject_of(kind)
    wf = (
        await usable_workflow_id_for(session, organization_id, project_id, subject)
        if subject is not None
        else None
    )
    if wf is None or wf not in pol.workflow_ids:
        raise PolicyMissingError(
            f"Policy {pol.reference} binds no active workflow of this project for {kind}; nothing was sent."
        )
    floor, ceiling = band(amount, Decimal(pol.min_approval))
    return ResolvedPolicy(pol.id, pol.version, wf, floor, ceiling)


# --- budget authority -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Need:
    """One line's proposed earmark on one budget month."""

    line_key: uuid.UUID
    department_id: uuid.UUID
    budget_plan_id: uuid.UUID
    budget_line_key: uuid.UUID
    month: date
    amount: Decimal


@dataclass(frozen=True)
class Authority:
    slices: list[Rc5BudgetSlice]
    impact: list[Rc5Impact]
    issues: list[Rc5Variance]


async def authority(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    needs: list[Need],
    *,
    exclude_prefix: str | None = None,
) -> Authority:
    """RC4 headroom of each line, less open RC5 obligations, less these earmarks (cumulatively per
    line). Blocks a frozen or unusable line, a department that does not own the line, and any
    shortfall: no overdraft without an approved RC4 budget change."""
    keys = {(n.budget_plan_id, n.budget_line_key, n.month) for n in needs}
    try:
        room = await rc4.headroom(
            session,
            organization_id,
            project_id,
            [rc4.LineKey(p, k, mo) for p, k, mo in sorted(keys)],
        )
    except (AttributeError, ImportError, NotImplementedError) as exc:
        raise DependencyUnavailableError("Budget authority cannot be read right now.") from exc
    held = await repo.open_obligations(session, project_id, keys, exclude_prefix=exclude_prefix)
    used: dict[tuple[uuid.UUID, uuid.UUID, date], Decimal] = {}
    slices: list[Rc5BudgetSlice] = []
    impact: list[Rc5Impact] = []
    issues: list[Rc5Variance] = []
    for n in needs:
        key = (n.budget_plan_id, n.budget_line_key, n.month)
        h = room.get(rc4.LineKey(*key))
        warnings: list[Rc5Variance] = []
        if h is None or h.available is None:
            reason = (
                h.reason if h is not None else None
            ) or "The budget line or month is not usable."
            warnings.append(issue("budget_unusable", reason, line_key=n.line_key))
            impact.append(
                Rc5Impact(
                    line_key=n.line_key,
                    budget_available=None,
                    proposed=m(n.amount),
                    resulting_available=None,
                    warnings=warnings,
                )
            )
            issues.extend(warnings)
            continue
        before = Decimal(h.available) - held.get(key, ZERO) - used.get(key, ZERO)
        after = before - n.amount
        used[key] = used.get(key, ZERO) + n.amount
        if h.frozen:
            warnings.append(
                issue("budget_frozen", "The budget line is frozen.", line_key=n.line_key)
            )
        if h.department_id is not None and h.department_id != n.department_id:
            warnings.append(
                issue(
                    "budget_department",
                    "The budget line belongs to another department.",
                    line_key=n.line_key,
                    expected=h.department_id,
                    observed=n.department_id,
                )
            )
        if after < 0:
            warnings.append(
                issue(
                    "budget_shortfall",
                    "Open budget authority does not cover this need.",
                    line_key=n.line_key,
                    expected=m(before),
                    observed=m(n.amount),
                )
            )
        slices.append(
            Rc5BudgetSlice(
                department_id=n.department_id,
                budget_line_key=n.budget_line_key,
                available_before=m(before),
                earmark_delta=m(n.amount),
                commitment_delta=m(ZERO),
                consumption_delta=m(ZERO),
                available_after=m(after),
                cash_delta=m(ZERO),
            )
        )
        impact.append(
            Rc5Impact(
                line_key=n.line_key,
                budget_available=m(before),
                proposed=m(n.amount),
                resulting_available=m(after),
                warnings=warnings,
            )
        )
        issues.extend(warnings)
    return Authority(slices, impact, issues)


async def preview_authority(session: AsyncSession, rc: Any, needs: list[Need]) -> Authority:
    """For previews: the lead's shared budget helper when it is installed (same arithmetic for every
    domain), else the local computation above."""
    own = await authority(session, rc.organization_id, rc.project_id, needs)
    try:
        budget: Any = importlib.import_module("app.modules.procurement.common.budget")
    except ImportError:
        return own
    effects = [
        budget.Effect(
            department_id=n.department_id,
            budget_plan_id=n.budget_plan_id,
            budget_line_key=n.budget_line_key,
            month=n.month,
            earmark_delta=n.amount,
            commitment_delta=ZERO,
            consumption_delta=ZERO,
        )
        for n in needs
    ]
    slices = list(await budget.authority_changes(session, rc, effects))
    variances = list(await budget.check_authority(session, rc, effects))
    return Authority(slices, own.impact, variances)


# --- secure storage of bank details ---------------------------------------------------------------


def field_cipher() -> Any:
    """The existing field cipher (AES-GCM, rotating keys, keyed fingerprints), built from the
    validated settings. No safe backend: refuse to store anything."""
    try:
        from app.core.config import get_settings
        from app.core.security.encryption import FieldCipher

        return FieldCipher.from_settings(get_settings())
    except Exception as exc:  # misconfigured keys: never fall back to storing plaintext
        raise DependencyUnavailableError(
            "Secure storage for bank details is not available; nothing was stored."
        ) from exc
