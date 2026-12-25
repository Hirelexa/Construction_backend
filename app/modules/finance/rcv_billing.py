# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Payment plan versions, the rules that tie a plan stage to a certificate, and billing batches.

One service decides what may be billed. A stage the rules govern is invoiced only through a batch:
the legacy stage, milestone and automation paths skip it (``managed_milestones``), so the same
amount can never be raised twice by two producers.

The amount to bill for one component of a booking's accepted schedule is
``max(0, eligible cumulative - prior valid net invoiced)``. An unpaid earlier invoice does not lower
it, a voided one does not count, and the same certificate sent again finds the invoice already
there and bills nothing.
"""

import hashlib
import json
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import ColumnElement, literal_column, select, text, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.wording import past
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.automations.models import CRMDomainEventOutbox
from app.modules.automations.outbox import emit_domain_event, register_outbox_handler
from app.modules.finance.interface import _CONTRACT_TRIGGER
from app.modules.finance.models import BookingMilestone
from app.modules.finance.rcv_models import (
    BillingBatch,
    BillingCertificate,
    BillingObligation,
    BillingObligationInvoice,
    BillingPreview,
    PaymentMilestoneMapping,
    PaymentPlanVersion,
)
from app.modules.planhub.actions import close_action, open_action
from app.modules.planhub.interface import (
    ApprovalUnavailableError,
    Idempotency,
    StaleVersionError,
    Stored,
    add_audit,
    has_workflow,
    project_today,
    register_applier,
    request_approval,
    require_project,
    resolve_issue,
    route_decision,
)
from app.modules.planhub.models import PlanningApprovalBinding
from app.modules.workflows.interface import SubjectType

CENT = Decimal("0.01")
SOURCE = "billing_batch"
NS = uuid.UUID("5d9c1f0e-6f7a-4c52-9b0a-0b0b5a5a0002")
STATE_ACTIONS = {
    "draft": ("submit", "reject"),
    "returned": ("submit", "reject"),
    "submitted": ("approve", "return", "reject"),
    "approved": ("issue", "reject"),
    "partial": ("issue",),
    "failed": ("issue", "reject"),
}
ACTION_PERMISSION = {
    "submit": "billing:submit",
    "approve": "billing:approve",
    "return": "billing:approve",
    "reject": "billing:approve",
    "issue": "billing:issue",
}


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def delta(eligible: Decimal, prior_net: Decimal) -> Decimal:
    """What is newly billable: never below zero, and an unpaid earlier invoice still counts as
    billed."""
    return max(Decimal(0), money(eligible) - money(prior_net))


def terms_digest(rows: list[tuple[int, str, Decimal, str, int]]) -> str:
    """The contract terms of a payment schedule: stage number, name, share, trigger and due days.
    Construction dates are not terms: moving a stage's expected date is a delay, not an amendment."""
    items = [
        [seq, name, format(percent.quantize(CENT), "f"), trigger, due]
        for seq, name, percent, trigger, due in sorted(rows)
    ]
    return hashlib.sha256(json.dumps(items, separators=(",", ":")).encode()).hexdigest()


def contract_trigger(trigger: str) -> str:
    return _CONTRACT_TRIGGER.get(trigger, "on_stage")


def obligation_id(project_id: uuid.UUID, booking_id: uuid.UUID, component: str) -> uuid.UUID:
    """The same obligation gets the same id in a preview and when it is issued."""
    return uuid.uuid5(NS, f"{project_id}:{booking_id}:{component}")


# --- plan versions -----------------------------------------------------------------------------


async def plan_terms(
    session: AsyncSession, org: uuid.UUID, plan_id: uuid.UUID
) -> list[tuple[int, str, Decimal, str, int]]:
    rows = await session.execute(
        text(
            "SELECT seq, name, percent, trigger, due_in_days FROM payment_plan_milestones"
            " WHERE plan_id = :i AND organization_id = :o ORDER BY seq"
        ),
        {"i": plan_id, "o": org},
    )
    return [(r.seq, r.name, r.percent, r.trigger, r.due_in_days) for r in rows]


async def current_plan_version(
    session: AsyncSession, org: uuid.UUID, plan_id: uuid.UUID
) -> tuple[int, str]:
    """The version of the plan's terms as they are now. The first lookup of a set of terms gives
    them the next number; looking them up again gives the same number."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 2))"),
        {"k": f"plan-version:{plan_id}"},
    )
    terms = await plan_terms(session, org, plan_id)
    digest = terms_digest(terms)
    found = await session.scalar(
        select(PaymentPlanVersion).where(
            PaymentPlanVersion.plan_id == plan_id, PaymentPlanVersion.source_digest == digest
        )
    )
    if found is not None:
        return found.version, digest
    last = await session.scalar(
        select(PaymentPlanVersion.version)
        .where(PaymentPlanVersion.plan_id == plan_id)
        .order_by(PaymentPlanVersion.version.desc())
        .limit(1)
    )
    row = PaymentPlanVersion(
        organization_id=org,
        plan_id=plan_id,
        version=(last or 0) + 1,
        source_digest=digest,
        terms=[
            {
                "seq": s,
                "name": n,
                "percent": format(p.quantize(CENT), "f"),
                "trigger": t,
                "due_in_days": d,
            }
            for s, n, p, t, d in terms
        ],
    )
    session.add(row)
    await session.flush()
    return row.version, digest


async def registered_version(
    session: AsyncSession, org: uuid.UUID, plan_id: uuid.UUID, digest: str
) -> int | None:
    """The version whose terms a booking's accepted schedule copies, if there is one. A schedule
    copied before versions existed is registered when it still equals the plan's current terms."""
    found = await session.scalar(
        select(PaymentPlanVersion.version).where(
            PaymentPlanVersion.plan_id == plan_id, PaymentPlanVersion.source_digest == digest
        )
    )
    if found is not None:
        return int(found)
    version, current = await current_plan_version(session, org, plan_id)
    return version if current == digest else None


async def release_state(
    session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID, mapping: PaymentMilestoneMapping,
    *, tower_id: uuid.UUID | None, unit_id: uuid.UUID | None, cert: BillingCertificate | None = None,
) -> tuple[bool, str]:  # fmt: skip
    """Is the rule's release condition met for one booking's tower and unit? (and why not)

    * ``as_certified``: a rule written before conditions existed: the certificate of its milestone releases it.
    * ``unit_certified``: the milestone is this booking's own unit's.
    * ``tower_certified``: a certificate **issued for the tower** (scope tower) releases it; a certificate of one
      unit or of the project does not.
    * ``all_units_certified``: every unit of the scope that has a milestone with this milestone's code is certified."""
    cond = mapping.release_condition
    if cond == "as_certified" or (mapping.milestone_id is None and cond != "tower_certified"):
        return True, ""
    if cond == "tower_certified":
        if cert is None:  # no request in hand: the latest certificate of the rule's subject decides
            subject = (
                f"unit_milestone:{mapping.milestone_id}"
                if mapping.milestone_id
                else f"wbs:{mapping.wbs_id}"
            )
            row = (
                await session.execute(
                    text(
                        "SELECT scope_kind, tower_id, status FROM billing_certificates WHERE project_id = :p"
                        " AND subject_key = :s ORDER BY version DESC LIMIT 1"
                    ),
                    {"p": project_id, "s": subject},
                )
            ).first()
            ok = (
                row is not None
                and row.status == "certified"
                and row.scope_kind == "tower"
                and row.tower_id == tower_id
            )
        else:
            ok = cert.scope_kind == "tower" and cert.tower_id == tower_id
        return ok, "Only a certificate issued for the whole tower releases this rule."
    ms = (
        await session.execute(
            text("SELECT m.unit_id AS m_unit, m.code FROM unit_milestones m WHERE m.id = :m"),
            {"m": mapping.milestone_id},
        )
    ).first()
    if ms is None:
        return False, "The milestone this rule waits for no longer exists."
    if cond == "unit_certified":
        return (ms.m_unit == unit_id), "Only this unit's own milestone releases a unit rule."
    rows = (
        await session.execute(
            text(
                "SELECT m.id, (SELECT c.status FROM billing_certificates c WHERE c.project_id = :p"
                " AND c.subject_key = 'unit_milestone:' || m.id ORDER BY c.version DESC LIMIT 1) AS st"
                " FROM unit_milestones m JOIN units u ON u.id = m.unit_id WHERE m.project_id = :p"
                " AND m.organization_id = :o AND m.code = :c"
                " AND (CAST(:t AS uuid) IS NULL OR u.tower_id = CAST(:t AS uuid))"
            ),
            {"p": project_id, "o": org, "c": ms.code, "t": tower_id if mapping.scope_kind == "tower" else None},
        )
    ).all()  # fmt: skip
    done = sum(1 for r in rows if r.st == "certified")
    return bool(rows) and done == len(
        rows
    ), f"{done} of {len(rows)} applicable units are certified."


class PlanRulesService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)

    async def _plan(self, org: uuid.UUID, project_id: uuid.UUID, plan_id: uuid.UUID) -> None:
        found = await self.session.scalar(
            text(
                "SELECT 1 FROM payment_plans WHERE id = :i AND project_id = :p AND organization_id = :o"
            ),
            {"i": plan_id, "p": project_id, "o": org},
        )
        if found is None:
            raise NotFoundError("Payment plan not found.")

    async def version(
        self, caller: ModuleCaller, project_id: uuid.UUID, plan_id: uuid.UUID
    ) -> c.PaymentPlanVersion:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        await self._plan(org, project_id, plan_id)
        version, digest = await current_plan_version(self.session, org, plan_id)
        await self.session.commit()
        return c.PaymentPlanVersion(
            payment_plan_id=plan_id, plan_version=version, source_digest=digest
        )

    # --- mappings --------------------------------------------------------------------------

    @staticmethod
    def dto(row: PaymentMilestoneMapping) -> c.Mapping:
        return c.Mapping(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            payment_plan_id=row.payment_plan_id,
            plan_version=row.plan_version,
            sequence=row.sequence,
            trigger=row.trigger,
            scope=c.Scope(kind=row.scope_kind, tower_id=row.tower_id, unit_id=row.unit_id),
            offset_days=row.offset_days,
            certificate_policy=row.certificate_policy,
            wbs_id=row.wbs_id,
            milestone_id=row.milestone_id,
            percentage=format(row.percentage, "f"),
        )

    async def _validate(self, org: uuid.UUID, project_id: uuid.UUID, d: c.MappingDraft) -> None:
        await self._plan(org, project_id, d.payment_plan_id)
        current, _ = await current_plan_version(self.session, org, d.payment_plan_id)
        if d.plan_version != current:
            raise StaleVersionError(
                f"The plan is at version {current}; this mapping was written against {d.plan_version}."
            )
        terms = {t[0]: t for t in await plan_terms(self.session, org, d.payment_plan_id)}
        stage = terms.get(d.sequence)
        if stage is None:
            raise UnprocessableError("The plan has no such stage.")
        if contract_trigger(stage[3]) != d.trigger:
            raise UnprocessableError("The trigger is not the plan stage's trigger.")
        if stage[2].quantize(CENT) != Decimal(d.percentage).quantize(CENT):
            raise UnprocessableError("The percentage is not the plan stage's percentage.")
        if stage[4] != d.offset_days:
            raise UnprocessableError("The offset days are not the plan stage's due days.")
        if d.scope.kind == "tower" and d.scope.tower_id is None:
            raise UnprocessableError("A tower scope names the tower.")
        if d.scope.kind == "unit" and d.scope.unit_id is None:
            raise UnprocessableError("A unit scope names the unit.")
        if d.scope.kind == "project" and (d.scope.tower_id or d.scope.unit_id):
            raise UnprocessableError("A project scope names no tower or unit.")
        if d.scope.tower_id is not None:
            tower = await self.session.scalar(
                text(
                    "SELECT 1 FROM towers WHERE id = :t AND project_id = :p AND organization_id = :o"
                ),
                {"t": d.scope.tower_id, "p": project_id, "o": org},
            )
            if tower is None:
                raise UnprocessableError("The tower is not in this project.")
        if d.scope.unit_id is not None:
            unit = await self.session.scalar(
                text(
                    "SELECT tower_id FROM units WHERE id = :u AND project_id = :p AND organization_id = :o"
                ),
                {"u": d.scope.unit_id, "p": project_id, "o": org},
            )
            if unit is None or (d.scope.tower_id is not None and unit != d.scope.tower_id):
                raise UnprocessableError("The unit is not in this project and tower.")
        if (
            d.certificate_policy == "required"
            and d.trigger == "on_stage"
            and not (d.milestone_id or d.wbs_id)
        ):
            raise UnprocessableError(
                "A stage that needs a certificate names the milestone or work package it waits for."
            )
        if d.milestone_id is not None:
            ms = (
                await self.session.execute(
                    text(
                        "SELECT m.tower_id AS m_tower, m.unit_id AS m_unit, u.tower_id AS u_tower"
                        " FROM unit_milestones m LEFT JOIN units u ON u.id = m.unit_id"
                        " WHERE m.id = :m AND m.project_id = :p AND m.organization_id = :o"
                    ),
                    {"m": d.milestone_id, "p": project_id, "o": org},
                )
            ).first()
            if ms is None:
                # Not a unit milestone: it may be a construction stage of the rule's tower.
                await self._tower_stage(org, project_id, d)
            else:
                # A certificate releases only the part of the project it belongs to: an unrelated unit's
                # milestone must never release a whole tower or project.
                milestone_tower = ms.m_tower or ms.u_tower
                if d.scope.kind == "tower" and milestone_tower != d.scope.tower_id:
                    raise UnprocessableError("That milestone belongs to another tower.")
                if d.scope.kind == "unit" and not (
                    ms.m_unit == d.scope.unit_id
                    or (
                        ms.m_unit is None
                        and ms.m_tower is not None
                        and ms.m_tower == milestone_tower == unit
                    )
                ):
                    raise UnprocessableError("That milestone belongs to another unit.")
        if d.wbs_id is not None:
            ok = await self.session.scalar(
                text(
                    "SELECT 1 FROM wbs_packages WHERE id = :w AND project_id = :p AND organization_id = :o"
                ),
                {"w": d.wbs_id, "p": project_id, "o": org},
            )
            if ok is None:
                raise UnprocessableError("The work package is not in this project.")

    async def _tower_stage(self, org: uuid.UUID, project_id: uuid.UUID, d: c.MappingDraft) -> None:
        """A rule for one tower may wait for a construction stage of that same tower."""
        tower_id = await self.session.scalar(
            text(
                "SELECT tower_id FROM construction_milestones WHERE id = :m AND project_id = :p"
                " AND organization_id = :o"
            ),
            {"m": d.milestone_id, "p": project_id, "o": org},
        )
        if tower_id is None:
            raise UnprocessableError("The milestone is not in this project.")
        if d.scope.kind != "tower":
            raise UnprocessableError(
                "This is a tower's construction stage. Only a rule for that tower can wait for it."
            )
        if tower_id != d.scope.tower_id:
            raise UnprocessableError("This construction stage belongs to another tower.")

    async def _default_condition(
        self, org: uuid.UUID, project_id: uuid.UUID, d: c.MappingDraft
    ) -> str:
        """What a new rule waits for, from its scope: a unit rule waits for that unit; a tower rule named to a
        unit's milestone waits for every unit of the tower (one unit never releases it alone); one named to a work
        package waits for a certificate issued for the tower. Project rules keep the earlier behaviour."""
        if d.scope.kind == "unit":
            return "unit_certified"
        if d.scope.kind != "tower":
            return "as_certified"
        if d.milestone_id is None:
            return "tower_certified" if d.wbs_id is not None else "as_certified"
        return "all_units_certified"

    async def list_rules(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        payment_plan_id: uuid.UUID | None,
    ) -> c.MappingPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(PaymentMilestoneMapping).where(
            PaymentMilestoneMapping.organization_id == org,
            PaymentMilestoneMapping.project_id == project_id,
        )
        if payment_plan_id:
            stmt = stmt.where(PaymentMilestoneMapping.payment_plan_id == payment_plan_id)
        if cursor:
            try:
                after = uuid.UUID(cursor)
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            stmt = stmt.where(PaymentMilestoneMapping.id > after)
        rows = list(
            await self.session.scalars(stmt.order_by(PaymentMilestoneMapping.id).limit(limit + 1))
        )
        page = rows[:limit]
        return c.MappingPage(
            items=[self.dto(r) for r in page],
            next_cursor=str(page[-1].id) if len(rows) > limit else None,
        )

    async def get(
        self, caller: ModuleCaller, project_id: uuid.UUID, rule_id: uuid.UUID
    ) -> c.Mapping:
        await require_project(self.session, caller.organization_id, project_id)
        return self.dto(await self._row(caller.organization_id, project_id, rule_id))

    async def _row(
        self, org: uuid.UUID, project_id: uuid.UUID, rule_id: uuid.UUID, *, lock: bool = False
    ) -> PaymentMilestoneMapping:
        stmt = select(PaymentMilestoneMapping).where(
            PaymentMilestoneMapping.id == rule_id,
            PaymentMilestoneMapping.organization_id == org,
            PaymentMilestoneMapping.project_id == project_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt)
        if row is None:
            raise NotFoundError("Payment rule not found.")
        return row

    async def create(
        self, caller: ModuleCaller, project_id: uuid.UUID, draft: c.MappingDraft, key: str | None
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Mapping]:
            await self._validate(org, project_id, draft)
            row = PaymentMilestoneMapping(
                organization_id=org,
                project_id=project_id,
                payment_plan_id=draft.payment_plan_id,
                plan_version=draft.plan_version,
                sequence=draft.sequence,
                trigger=draft.trigger,
                scope_kind=draft.scope.kind,
                tower_id=draft.scope.tower_id,
                unit_id=draft.scope.unit_id,
                offset_days=draft.offset_days,
                certificate_policy=draft.certificate_policy,
                wbs_id=draft.wbs_id,
                milestone_id=draft.milestone_id,
                percentage=Decimal(draft.percentage),
                release_condition=await self._default_condition(org, project_id, draft),
            )
            self.session.add(row)
            try:
                await self.session.flush()
            except Exception as exc:
                if "uq_payment_milestone_mappings_slot" in str(exc):
                    raise ConflictError("This stage already has a rule for this scope.") from exc
                raise
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="payment_milestone_mapping",
                source_id=row.id,
                source_version=row.version,
                action="created",
            )
            return 201, self.dto(row)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="payment_rule.create",
            key=key,
            payload=draft.model_dump(mode="json"),
            work=work,
        )

    async def update(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        rule_id: uuid.UUID,
        patch: c.MappingUpdate,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Mapping]:
            row = await self._row(org, project_id, rule_id, lock=True)
            if row.version != patch.expected_version:
                raise StaleVersionError
            now = self.dto(row)
            fields = patch.model_fields_set - {"expected_version"}
            merged = c.MappingDraft(
                **{
                    **now.model_dump(exclude={"id", "project_id", "version"}),
                    **{k: getattr(patch, k) for k in fields},
                }
            )
            await self._validate(org, project_id, merged)
            # D-03: a condition a person chose stays while what it waits for is unchanged; it is
            # derived again only when the scope or the milestone/work package changes.
            same_subject = (now.scope, now.milestone_id, now.wbs_id) == (
                merged.scope,
                merged.milestone_id,
                merged.wbs_id,
            )
            row.payment_plan_id, row.plan_version = merged.payment_plan_id, merged.plan_version
            row.sequence, row.trigger = merged.sequence, merged.trigger
            row.scope_kind, row.tower_id = merged.scope.kind, merged.scope.tower_id
            row.unit_id, row.offset_days = merged.scope.unit_id, merged.offset_days
            row.certificate_policy = merged.certificate_policy
            row.wbs_id, row.milestone_id = merged.wbs_id, merged.milestone_id
            row.percentage = Decimal(merged.percentage)
            if not same_subject:
                row.release_condition = await self._default_condition(org, project_id, merged)
            row.version += 1
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="payment_milestone_mapping",
                source_id=row.id,
                source_version=row.version,
                action="updated",
            )
            return 200, self.dto(row)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"payment_rule.update.{rule_id}",
            key=key,
            payload=patch.model_dump(mode="json"),
            work=work,
        )


# --- certificates ------------------------------------------------------------------------------


async def certify(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    subject_key: str,
    milestone_id: uuid.UUID | None,
    wbs_id: uuid.UUID | None,
    scope_kind: str,
    tower_id: uuid.UUID | None,
    unit_id: uuid.UUID | None,
    certified_on: date,
    certified_by: uuid.UUID | None,
    reference: str | None = None,
    evidence_id: uuid.UUID | None = None,
    reason: str | None = None,
    status: str = "certified",
) -> BillingCertificate:
    """A certified construction stage. Certifying the same subject again is the next version: the
    earlier certificate is never edited, so what was billed against it stays explained."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 3))"),
        {"k": f"certificate:{project_id}:{subject_key}"},
    )
    last = await session.scalar(
        select(func_max()).where(
            BillingCertificate.project_id == project_id,
            BillingCertificate.subject_key == subject_key,
        )
    )
    row = BillingCertificate(
        organization_id=organization_id,
        project_id=project_id,
        subject_key=subject_key,
        version=(last or 0) + 1,
        milestone_id=milestone_id,
        wbs_id=wbs_id,
        scope_kind=scope_kind,
        tower_id=tower_id,
        unit_id=unit_id,
        certified_on=certified_on,
        certified_by=certified_by,
        reference=reference,
        evidence_id=evidence_id,
        reason=reason,
        status=status,
    )
    session.add(row)
    await session.flush()
    await open_action(
        session,
        organization_id=organization_id,
        project_id=project_id,
        kind="certificate_review",
        source_type="billing_certificate",
        source_id=row.id,
        message=(
            "A construction stage was certified. Review what it releases for billing."
            if status == "certified"
            else "A certificate was revoked. Review the invoices it released."
        ),
        requested_by=certified_by,
        severity="warning" if status == "certified" else "blocking",
    )
    return row


def stage_subject(kind: str, ident: Any, label: Any) -> str:
    """What a certificate without a unit milestone is about, cut to the column's length."""
    return f"{kind}:{ident}:{label}"[:80]


@dataclass
class TowerStage:
    milestone_id: uuid.UUID | None
    ambiguous: bool = False


async def legacy_tower_stages(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    certs: Sequence[BillingCertificate],
) -> dict[uuid.UUID, TowerStage]:
    """The construction stage of each tower certificate written before certificates carried its id.

    Certificates are never edited, so the stage is found by building the same subject from each
    stage of the tower. When two stages give the same subject the only approved one is meant;
    otherwise it is not guessed."""
    towers: dict[uuid.UUID, uuid.UUID] = {}
    for cert in certs:
        if cert.milestone_id is None and cert.wbs_id is None:
            kind, _, rest = cert.subject_key.partition(":")
            if kind == "tower":
                try:
                    towers[cert.id] = uuid.UUID(rest.partition(":")[0])
                except ValueError:
                    continue
    if not towers:
        return {}
    by_subject: dict[str, list[Any]] = defaultdict(list)
    for r in await session.execute(
        text(
            "SELECT id, tower_id, code, name, approval_status FROM construction_milestones"
            " WHERE organization_id = :o AND project_id = :p AND tower_id = ANY(:t)"
        ),
        {"o": org, "p": project_id, "t": list(set(towers.values()))},
    ):
        by_subject[stage_subject("tower", r.tower_id, r.code or r.name)].append(r)
    out: dict[uuid.UUID, TowerStage] = {}
    for cert in certs:
        if cert.id not in towers:
            continue
        found = by_subject.get(cert.subject_key, [])
        if len(found) > 1:
            found = [r for r in found if r.approval_status == "approved"] or found
        out[cert.id] = TowerStage(
            milestone_id=found[0].id if len(found) == 1 else None, ambiguous=len(found) > 1
        )
    return out


def _tower_words(name: str) -> str:
    return name if name.lower().startswith(("tower", "block", "wing")) else f"Tower {name}"


async def certificate_labels(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    certs: Sequence[BillingCertificate],
) -> dict[uuid.UUID, str]:
    """What each certificate is about, in words: the milestone, and the tower or unit it is in."""
    if not certs:
        return {}
    legacy = await legacy_tower_stages(session, org, project_id, certs)
    stage_of = {
        x.id: x.milestone_id or (legacy[x.id].milestone_id if x.id in legacy else None)
        for x in certs
    }
    scope = {"o": org, "p": project_id}
    stages: dict[uuid.UUID, str] = {}
    ids = [i for i in stage_of.values() if i is not None]
    if ids:
        for r in await session.execute(
            text(
                "SELECT m.id, m.name, t.name AS tower, NULL AS unit FROM construction_milestones m"
                " JOIN towers t ON t.id = m.tower_id"
                " WHERE m.organization_id = :o AND m.project_id = :p AND m.id = ANY(:ids)"
                " UNION ALL SELECT m.id, m.name, NULL, u.number FROM unit_milestones m"
                " JOIN units u ON u.id = m.unit_id"
                " WHERE m.organization_id = :o AND m.project_id = :p AND m.id = ANY(:ids)"
            ),
            {**scope, "ids": ids},
        ):
            stages[r.id] = f"{r.name}, {f'Unit {r.unit}' if r.unit else _tower_words(r.tower)}"
    packages: dict[uuid.UUID, str] = {}
    wbs = [x.wbs_id for x in certs if x.wbs_id is not None]
    if wbs:
        for r in await session.execute(
            text(
                "SELECT id, name FROM wbs_packages WHERE organization_id = :o AND project_id = :p"
                " AND id = ANY(:ids)"
            ),
            {**scope, "ids": wbs},
        ):
            packages[r.id] = r.name
    out: dict[uuid.UUID, str] = {}
    for x in certs:
        stage = stage_of[x.id]
        out[x.id] = (
            (stages.get(stage) if stage else None)
            or (packages.get(x.wbs_id) if x.wbs_id else None)
            or x.reference
            or f"Certificate {str(x.id)[:8]}"
        )
    return out


def func_max() -> Any:
    from sqlalchemy import func

    return func.max(BillingCertificate.version)


# --- billing -----------------------------------------------------------------------------------


@dataclass
class Component:
    booking_id: uuid.UUID
    booking_number: int
    milestone_id: uuid.UUID
    seq: int
    name: str
    amount: Decimal
    percent: Decimal
    trigger: str
    due_in_days: int
    due_date: date | None
    expected_on: date | None
    plan_id: uuid.UUID | None
    gst_rate: Decimal | None
    aos_done: bool
    registered: bool
    terms: str  # digest of the booking's whole accepted schedule


class BillingService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)

    # --- reading the certificate and the rules ----------------------------------------------

    async def _certificate(
        self, org: uuid.UUID, project_id: uuid.UUID, certificate_id: uuid.UUID, version: int
    ) -> BillingCertificate:
        cert = await self.session.scalar(
            select(BillingCertificate).where(
                BillingCertificate.id == certificate_id,
                BillingCertificate.organization_id == org,
                BillingCertificate.project_id == project_id,
            )
        )
        if cert is None:
            raise NotFoundError("Certificate not found.")
        latest = await self.session.scalar(
            select(func_max()).where(
                BillingCertificate.project_id == project_id,
                BillingCertificate.subject_key == cert.subject_key,
            )
        )
        if cert.version != version or cert.version != latest:
            raise StaleVersionError("This certificate was re-certified. Preview again.")
        if cert.status != "certified":
            raise ConflictError("This certificate was revoked.")
        return cert

    async def _components(
        self, org: uuid.UUID, project_id: uuid.UUID, scope: c.Scope
    ) -> list[Component]:
        rows = await self.session.execute(
            text(
                "SELECT b.id AS booking_id, b.booking_number, b.gst_rate, b.registered_on,"
                " b.aos_registered_at, b.sale_deed_registered_at, m.id AS milestone_id, m.seq,"
                " m.name, m.amount, m.percent, m.trigger, m.due_in_days, m.due_date, m.expected_on,"
                " m.plan_id FROM bookings b JOIN units u ON u.id = b.unit_id"
                " JOIN booking_milestones m ON m.booking_id = b.id"
                " WHERE b.project_id = :p AND b.organization_id = :o AND b.status <> 'cancelled'"
                " AND (CAST(:t AS uuid) IS NULL OR u.tower_id = CAST(:t AS uuid))"
                " AND (CAST(:u AS uuid) IS NULL OR b.unit_id = CAST(:u AS uuid))"
                " ORDER BY b.id, m.seq"
            ),
            {"p": project_id, "o": org, "t": scope.tower_id, "u": scope.unit_id},
        )
        by_booking: dict[uuid.UUID, list[Any]] = defaultdict(list)
        for r in rows:
            by_booking[r.booking_id].append(r)
        out: list[Component] = []
        for items in by_booking.values():
            digest = terms_digest(
                [(r.seq, r.name, r.percent, r.trigger, r.due_in_days) for r in items]
            )
            for r in items:
                out.append(
                    Component(
                        booking_id=r.booking_id,
                        booking_number=r.booking_number,
                        milestone_id=r.milestone_id,
                        seq=r.seq,
                        name=r.name,
                        amount=r.amount,
                        percent=r.percent,
                        trigger=contract_trigger(r.trigger),
                        due_in_days=r.due_in_days,
                        due_date=r.due_date,
                        expected_on=r.expected_on,
                        plan_id=r.plan_id,
                        gst_rate=r.gst_rate,
                        aos_done=r.aos_registered_at is not None,
                        registered=r.sale_deed_registered_at is not None
                        or r.registered_on is not None,
                        terms=digest,
                    )
                )
        return out

    async def _prior_net(self, booking_id: uuid.UUID, milestone_id: uuid.UUID, seq: int) -> Decimal:
        """Taxable value of the live invoices of one component, each counted once: the one raised
        for its milestone and the tranches raised by earlier batches."""
        value = await self.session.scalar(
            text(
                "SELECT coalesce(sum(t.taxable_amount), 0) FROM (SELECT DISTINCT i.id, i.taxable_amount"
                " FROM invoices i WHERE i.booking_id = :b AND i.voided_at IS NULL AND"
                " (i.milestone_id = :m OR i.id IN (SELECT oi.invoice_id FROM billing_obligation_invoices oi"
                "  JOIN billing_obligations o ON o.id = oi.obligation_id"
                "  WHERE o.booking_id = :b AND o.component = :c))) t"
            ),
            {"b": booking_id, "m": milestone_id, "c": f"seq:{seq}"},
        )
        return Decimal(value or 0)

    def _eligible(self, comp: Component, mapping: PaymentMilestoneMapping, today: date) -> bool:
        trigger = comp.trigger
        if trigger == "on_booking":
            return True
        if trigger == "on_agreement":
            return comp.aos_done
        if trigger == "on_registration":
            return comp.registered
        if trigger == "on_date":
            return comp.due_date is not None and comp.due_date <= today
        # A construction stage: the certificate releases it, unless the plan bills it by its date.
        if mapping.certificate_policy == "required":
            return True  # the certificate of this request is the evidence
        return comp.expected_on is not None and comp.expected_on <= today

    async def _compute(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        cert: BillingCertificate,
        scope: c.Scope,
    ) -> tuple[list[c.BillingLine], list[c.Issue], str, Decimal]:
        today = await project_today(self.session, org, project_id)
        mappings = list(
            await self.session.scalars(
                select(PaymentMilestoneMapping).where(
                    PaymentMilestoneMapping.organization_id == org,
                    PaymentMilestoneMapping.project_id == project_id,
                )
            )
        )
        if cert.scope_kind == "tower" and scope.tower_id not in (None, cert.tower_id):
            raise UnprocessableError("The scope is outside what this certificate covers.")
        eff_scope = scope
        if cert.scope_kind == "tower" and scope.tower_id is None:
            # Asking for one unit of the tower stays that unit; it never widens to the tower.
            eff_scope = c.Scope(
                kind="unit" if scope.unit_id else "tower",
                tower_id=cert.tower_id,
                unit_id=scope.unit_id,
            )
        if cert.scope_kind == "unit":
            eff_scope = c.Scope(kind="unit", unit_id=cert.unit_id)
        comps = await self._components(org, project_id, eff_scope)
        tower_of = {
            r.booking_id: r.tower_id
            for r in await self.session.execute(
                text(
                    "SELECT b.id AS booking_id, u.tower_id, b.unit_id FROM bookings b JOIN units u"
                    " ON u.id = b.unit_id WHERE b.project_id = :p AND b.organization_id = :o"
                ),
                {"p": project_id, "o": org},
            )
        }
        unit_of = {
            r.id: r.unit_id
            for r in await self.session.execute(
                text(
                    "SELECT id, unit_id FROM bookings WHERE project_id = :p AND organization_id = :o"
                ),
                {"p": project_id, "o": org},
            )
        }
        lines: list[c.BillingLine] = []
        exclusions: list[c.Issue] = []
        # A certificate row is never edited, so an older one's stage is only looked up, not stored.
        legacy = (await legacy_tower_stages(self.session, org, project_id, [cert])).get(cert.id)
        certified = cert.milestone_id or (legacy.milestone_id if legacy else None)
        if legacy is not None and legacy.ambiguous:
            exclusions.append(
                c.Issue(
                    code="certificate_stage_unclear",
                    message=(
                        "Two construction stages of this tower share the code this certificate"
                        " names, so it is not known which one it is for. Nothing is billed from it."
                    ),
                    severity="blocking",
                    source_id=cert.id,
                )
            )
        digest_parts: list[Any] = [str(cert.id), cert.version, cert.scope_kind]
        versions: dict[tuple[uuid.UUID, str], int | None] = {}
        for comp in comps:
            if comp.plan_id is None:
                continue
            key = (comp.plan_id, comp.terms)
            if key not in versions:
                versions[key] = await registered_version(
                    self.session, org, comp.plan_id, comp.terms
                )
            accepted = versions[key]
            governing = [
                m
                for m in mappings
                if m.payment_plan_id == comp.plan_id
                and m.sequence == comp.seq
                and (m.milestone_id is not None or m.wbs_id is not None)
                and (
                    m.scope_kind == "project"
                    or (m.scope_kind == "tower" and m.tower_id == tower_of.get(comp.booking_id))
                    or (m.scope_kind == "unit" and m.unit_id == unit_of.get(comp.booking_id))
                )
            ]
            candidates = [
                m
                for m in governing
                if (certified is not None and m.milestone_id == certified)
                or (cert.wbs_id is not None and m.wbs_id == cert.wbs_id)
            ]
            if not candidates:
                continue  # this component does not wait for this certificate
            if accepted is None:
                exclusions.append(
                    c.Issue(
                        code="schedule_not_registered",
                        message=(
                            f"Booking {comp.booking_number}: its accepted schedule does not match a "
                            "registered version of its payment plan. Review the rule before billing."
                        ),
                        severity="blocking",
                        source_id=comp.booking_id,
                    )
                )
                continue
            matching = [m for m in candidates if m.plan_version == accepted]
            if not matching:
                exclusions.append(
                    c.Issue(
                        code="rule_for_other_version",
                        message=f"Booking {comp.booking_number}: the rule is for a different version of the plan.",
                        severity="warning",
                        source_id=comp.booking_id,
                    )
                )
                continue
            # The narrowest rule decides what the stage waits for, even when it names another
            # milestone: a unit with its own rule is not billed by its tower's certificate.
            rank = {"unit": 0, "tower": 1, "project": 2}
            narrowest = min(rank[m.scope_kind] for m in governing if m.plan_version == accepted)
            matching = [m for m in matching if rank[m.scope_kind] == narrowest]
            if not matching:
                continue
            mapping = min(matching, key=lambda m: str(m.id))
            met, why = await release_state(
                self.session, org, project_id, mapping,
                tower_id=tower_of.get(comp.booking_id), unit_id=unit_of.get(comp.booking_id), cert=cert,
            )  # fmt: skip
            if not met:
                exclusions.append(
                    c.Issue(
                        code="release_condition_not_met",
                        message=f"Booking {comp.booking_number}: {why}",
                        severity="warning",
                        source_id=comp.booking_id,
                    )
                )
                continue
            eligible = comp.amount if self._eligible(comp, mapping, today) else Decimal(0)
            prior = await self._prior_net(comp.booking_id, comp.milestone_id, comp.seq)
            new = delta(eligible, prior)
            existing = await self.session.scalar(
                text(
                    "SELECT id FROM invoices WHERE booking_id = :b AND voided_at IS NULL AND (milestone_id = :m"
                    " OR id IN (SELECT oi.invoice_id FROM billing_obligation_invoices oi JOIN"
                    " billing_obligations o ON o.id = oi.obligation_id WHERE o.booking_id = :b AND"
                    " o.component = :c)) ORDER BY issued_on DESC, created_at DESC LIMIT 1"
                ),
                {"b": comp.booking_id, "m": comp.milestone_id, "c": f"seq:{comp.seq}"},
            )
            lines.append(
                c.BillingLine(
                    booking_id=comp.booking_id,
                    obligation_id=obligation_id(project_id, comp.booking_id, f"seq:{comp.seq}"),
                    eligible=money(eligible),
                    prior_net_billed=money(prior),
                    delta=new,
                    credits=Decimal("0.00"),
                    invoice_id=existing,
                    letter_id=None,
                    exception=None,
                )
            )
            digest_parts.append(
                [
                    str(comp.milestone_id),
                    str(mapping.id),
                    mapping.version,
                    str(money(eligible)),
                    str(money(prior)),
                    str(new),
                ]
            )
        digest = hashlib.sha256(json.dumps(digest_parts, sort_keys=True).encode()).hexdigest()
        total = sum((ln.delta for ln in lines), Decimal(0))
        return lines, exclusions, digest, money(total)

    # --- preview and batch -------------------------------------------------------------------

    async def preview(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: c.BillingInput,
        key: str | None,
    ) -> Stored:
        """Work out what would be billed. The only thing written is the preview record itself (so
        a batch can name it); no obligation, invoice or letter exists after a preview."""
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.BillingPreview]:
            cert = await self._certificate(
                org, project_id, body.certificate_id, body.certificate_version
            )
            lines, exclusions, digest, total = await self._compute(
                org, project_id, cert, body.scope
            )
            settings_currency = (
                await self.session.scalar(
                    text(
                        "SELECT currency FROM planning_configurations WHERE project_id = :p"
                        " AND organization_id = :o"
                    ),
                    {"p": project_id, "o": org},
                )
                or "INR"
            )
            row = BillingPreview(
                organization_id=org,
                project_id=project_id,
                certificate_id=cert.id,
                certificate_version=cert.version,
                scope=body.scope.model_dump(mode="json", exclude_none=True),
                source_digest=digest,
                currency=settings_currency,
                lines=[ln.model_dump(mode="json") for ln in lines],
                exclusions=[i.model_dump(mode="json", exclude_none=True) for i in exclusions],
                total=total,
                created_by=caller.context.actor_id,
            )
            self.session.add(row)
            await self.session.flush()
            return 200, c.BillingPreview(
                preview_id=row.id,
                source_digest=digest,
                currency=row.currency,
                lines=lines,
                exclusions=exclusions,
                total=total,
            )

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="billing.preview",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    def allowed(self, row: BillingBatch, caller: ModuleCaller) -> list[str]:
        out = []
        for action in STATE_ACTIONS.get(row.status, ()):
            if not caller.can(ACTION_PERMISSION[action]):
                continue
            if action in ("approve", "return") and row.submitted_by == caller.context.actor_id:
                continue
            out.append(action)
        return out

    def dto(self, row: BillingBatch, caller: ModuleCaller) -> c.BillingBatch:
        return c.BillingBatch(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            preview_id=row.preview_id,
            source_digest=row.source_digest,
            currency=row.currency,
            lines=[c.BillingLine.model_validate(i) for i in row.lines],
            exclusions=[c.Issue.model_validate(i) for i in row.exclusions],
            total=row.total,
            status=row.status,
            allowed_actions=self.allowed(row, caller),
            approval_request_id=row.approval_request_id,
        )

    async def _batch(
        self, org: uuid.UUID, project_id: uuid.UUID, batch_id: uuid.UUID, *, lock: bool = False
    ) -> BillingBatch:
        stmt = select(BillingBatch).where(
            BillingBatch.id == batch_id,
            BillingBatch.organization_id == org,
            BillingBatch.project_id == project_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt)
        if row is None:
            raise NotFoundError("Billing batch not found.")
        return row

    async def get(
        self, caller: ModuleCaller, project_id: uuid.UUID, batch_id: uuid.UUID
    ) -> c.BillingBatch:
        await require_project(self.session, caller.organization_id, project_id)
        return self.dto(await self._batch(caller.organization_id, project_id, batch_id), caller)

    async def list_batches(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        status: str | None,
    ) -> c.BillingBatchPage:
        """The project's batches, newest first. The lines stay in the database: only how many
        bookings are billed is read, and the certificates of the page are named together."""
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        booking_count: ColumnElement[int] = literal_column(
            "(SELECT count(DISTINCT l->>'booking_id') FROM jsonb_array_elements(billing_batches.lines) l"
            " WHERE CAST(l->>'delta' AS numeric) > 0)"
        ).label("booking_count")
        stmt = (
            select(
                BillingBatch.id,
                BillingBatch.project_id,
                BillingBatch.version,
                BillingBatch.status,
                BillingBatch.currency,
                BillingBatch.total,
                BillingBatch.created_at,
                BillingBatch.created_by,
                BillingBatch.submitted_by,
                BillingBatch.approval_request_id,
                BillingPreview.certificate_id,
                booking_count,
            )
            .join(BillingPreview, BillingPreview.id == BillingBatch.preview_id)
            .where(BillingBatch.organization_id == org, BillingBatch.project_id == project_id)
        )
        if status:
            stmt = stmt.where(BillingBatch.status == status)
        after = decode_cursor(cursor, 2)
        if after:
            try:
                at, last = datetime.fromisoformat(after[0]), uuid.UUID(after[1])
                if at.tzinfo is None:
                    raise ValueError("no time zone")
                at = at.astimezone(UTC)
            except (ValueError, OverflowError) as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            stmt = stmt.where(tuple_(BillingBatch.created_at, BillingBatch.id) < tuple_(at, last))
        rows = list(
            await self.session.execute(
                stmt.order_by(BillingBatch.created_at.desc(), BillingBatch.id.desc()).limit(
                    limit + 1
                )
            )
        )
        page = rows[:limit]
        certs = list(
            await self.session.scalars(
                select(BillingCertificate).where(
                    BillingCertificate.organization_id == org,
                    BillingCertificate.project_id == project_id,
                    BillingCertificate.id.in_({r.certificate_id for r in page}),
                )
            )
        )
        labels = await certificate_labels(self.session, org, project_id, certs)
        return c.BillingBatchPage(
            items=[
                c.BillingBatchSummary(
                    id=r.id,
                    project_id=r.project_id,
                    version=r.version,
                    status=r.status,
                    currency=r.currency,
                    total=r.total,
                    booking_count=r.booking_count,
                    certificate_id=r.certificate_id,
                    certificate_label=labels.get(
                        r.certificate_id, f"Certificate {str(r.certificate_id)[:8]}"
                    ),
                    created_at=r.created_at,
                    created_by=r.created_by,
                    submitted_by=r.submitted_by,
                    approval_request_id=r.approval_request_id,
                )
                for r in page
            ],
            next_cursor=encode_cursor(page[-1].created_at.isoformat(), page[-1].id)
            if len(rows) > limit
            else None,
        )

    async def create(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: c.BatchCreate,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.BillingBatch]:
            preview = await self.session.scalar(
                select(BillingPreview)
                .where(
                    BillingPreview.id == body.preview_id,
                    BillingPreview.organization_id == org,
                    BillingPreview.project_id == project_id,
                )
                .with_for_update()
            )
            if preview is None:
                raise NotFoundError("Preview not found.")
            if preview.source_digest != body.source_digest:
                raise StaleVersionError("The preview changed. Preview again.")
            existing = await self.session.scalar(
                select(BillingBatch).where(BillingBatch.preview_id == preview.id)
            )
            if existing is not None:  # the same preview, however it is sent again
                return 201, self.dto(existing, caller)
            row = BillingBatch(
                organization_id=org,
                project_id=project_id,
                preview_id=preview.id,
                source_digest=preview.source_digest,
                currency=preview.currency,
                lines=preview.lines,
                exclusions=preview.exclusions,
                total=preview.total,
                created_by=caller.context.actor_id,
            )
            try:
                async with self.session.begin_nested():
                    self.session.add(row)
                    await self.session.flush()
            except IntegrityError:
                twin = await self.session.scalar(
                    select(BillingBatch).where(BillingBatch.preview_id == preview.id)
                )
                if twin is None:
                    raise
                return 201, self.dto(twin, caller)
            await close_action(
                self.session,
                organization_id=org,
                project_id=project_id,
                kind="certificate_review",
                source_id=preview.certificate_id,
                actor_id=caller.context.actor_id,
            )
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type=SOURCE,
                source_id=row.id,
                source_version=row.version,
                action="created",
                detail={"total": str(row.total)},
            )
            return 201, self.dto(row, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="billing.batch",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def act(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        batch_id: uuid.UUID,
        body: c.BillingAction,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.BillingBatch]:
            row = await self._batch(org, project_id, batch_id, lock=True)
            if not caller.can(ACTION_PERMISSION[body.action]) or not caller.can("finance:invoice"):
                raise ForbiddenError
            if row.version != body.expected_version:
                raise StaleVersionError
            if row.source_digest != body.source_digest:
                raise StaleVersionError("The batch does not match what you reviewed.")
            if body.action not in STATE_ACTIONS.get(row.status, ()):
                raise ConflictError(f"A {row.status} batch cannot be {past(body.action)}.")
            if body.action in ("return", "reject") and not body.reason:
                raise UnprocessableError("Give a reason for this decision.")
            await getattr(self, f"_do_{body.action}")(caller, row, body)
            return 200, self.dto(row, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"billing.act.{batch_id}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def _audit(
        self, caller: ModuleCaller, row: BillingBatch, action: str, reason: str | None = None
    ) -> None:
        add_audit(
            self.session,
            caller.context,
            caller.client,
            project_id=row.project_id,
            source_type=SOURCE,
            source_id=row.id,
            source_version=row.version,
            action=action,
            reason=reason,
            detail={"status": row.status, "total": str(row.total)},
        )

    async def _do_submit(
        self, caller: ModuleCaller, row: BillingBatch, body: c.BillingAction
    ) -> None:
        if not row.lines or all(Decimal(str(ln["delta"])) == 0 for ln in row.lines):
            raise UnprocessableError("There is nothing to bill in this batch.")
        if not await has_workflow(
            self.session, caller.organization_id, row.project_id, SubjectType.BILLING_BATCH
        ):
            raise ApprovalUnavailableError
        row.status, row.submitted_by = "submitted", caller.context.actor_id
        row.version += 1
        row.approval_request_id = await request_approval(
            self.session,
            caller.context,
            caller.client,
            row.project_id,
            subject=SubjectType.BILLING_BATCH,
            source_type=SOURCE,
            source_id=row.id,
            source_version=row.version,
            reference=f"Billing batch {str(row.id)[:8]} ({row.currency} {row.total})",
            note=body.reason,
        )
        await self.session.flush()
        await self._audit(caller, row, "submitted", body.reason)

    async def _decide(
        self, caller: ModuleCaller, row: BillingBatch, body: c.BillingAction, kind: str
    ) -> None:
        if row.approval_request_id is None:
            raise ApprovalUnavailableError
        await route_decision(
            self.session,
            caller,
            project_id=row.project_id,
            source_type=SOURCE,
            source_id=row.id,
            version=row.version,
            approval_request_id=row.approval_request_id,
            submitted_by=row.submitted_by,
            kind=kind,
            body_request_id=body.approval_request_id,
            reason=body.reason,
        )
        await self.session.refresh(row)

    async def _do_approve(
        self, caller: ModuleCaller, row: BillingBatch, body: c.BillingAction
    ) -> None:
        await self._decide(caller, row, body, "approve")

    async def _do_return(
        self, caller: ModuleCaller, row: BillingBatch, body: c.BillingAction
    ) -> None:
        await self._decide(caller, row, body, "return")

    async def _do_reject(
        self, caller: ModuleCaller, row: BillingBatch, body: c.BillingAction
    ) -> None:
        if row.status == "submitted":
            await self._decide(caller, row, body, "reject")
            return
        row.status = "rejected"
        row.version += 1
        await self.session.flush()
        await self._audit(caller, row, "rejected", body.reason)

    async def _do_issue(
        self, caller: ModuleCaller, row: BillingBatch, body: c.BillingAction
    ) -> None:
        """Raise the invoices once. Everything is re-checked under a lock: the certificate must still
        be the current one, and each line must still be owed exactly what the batch says."""
        org, project_id = row.organization_id, row.project_id
        if row.status in ("draft", "returned"):
            raise ConflictError("A batch is approved before it is issued.")
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 4))"),
            {"k": f"billing-issue:{project_id}"},
        )
        preview = await self.session.scalar(
            select(BillingPreview).where(BillingPreview.id == row.preview_id)
        )
        if preview is None:
            raise NotFoundError("Preview not found.")
        cert = await self._certificate(
            org, project_id, preview.certificate_id, preview.certificate_version
        )
        scope = c.Scope.model_validate(preview.scope)
        lines, _, digest, _ = await self._compute(org, project_id, cert, scope)
        if digest != row.source_digest:
            raise StaleVersionError("What can be billed changed since this batch was prepared.")
        billing = _legacy(self.session)
        today = await project_today(self.session, org, project_id)
        issued = 0
        for line in lines:
            if line.delta <= 0:
                continue
            comp = await self._component_of(org, project_id, line)
            booking = await billing.repo.booking(org, project_id, line.booking_id)
            if booking is None or booking.status == "cancelled" or comp is None:
                raise ConflictError("A booking in this batch is no longer billable.")
            obligation = await self._obligation(org, project_id, line, f"seq:{comp.seq}")
            tranche = obligation.tranches + 1
            share = max(
                Decimal("0.01"),
                min(
                    Decimal(100),
                    (line.delta / max(comp.amount, CENT) * comp.percent).quantize(
                        CENT, ROUND_HALF_UP
                    ),
                ),
            )
            first = await billing.repo.live_invoice_for_milestone(comp.milestone_id) is None
            milestone = (
                await self.session.get(BookingMilestone, comp.milestone_id) if first else None
            )
            if milestone is not None:
                await billing.repo.complete_milestone(milestone.id, caller.context.actor_id)
            invoice = await billing._new_invoice(
                org,
                project_id,
                booking,
                milestone=milestone,
                taxable=line.delta,
                milestone_name=f"{comp.name} (part {tranche})" if tranche > 1 else comp.name,
                share=share,
                issued_on=today,
                due_date=today + timedelta(days=comp.due_in_days),
                tax_percent=Decimal(booking.gst_rate)
                if booking.gst_rate is not None
                else Decimal(0),
                created_by=caller.context.actor_id,
            )
            self.session.add(
                BillingObligationInvoice(
                    organization_id=org,
                    obligation_id=obligation.id,
                    tranche=tranche,
                    invoice_id=invoice.id,
                    amount=line.delta,
                    batch_id=row.id,
                    certificate_id=cert.id,
                    certificate_version=cert.version,
                )
            )
            obligation.tranches = tranche
            issued += 1
            await self.session.flush()
        row.status = "issued"
        row.version += 1
        await self.session.flush()
        await self._audit(caller, row, "issued", body.reason)
        await emit_domain_event(
            self.session,
            organization_id=org,
            project_id=project_id,
            event_type="billing.batch_issued",
            entity_type="billing_batch",
            entity_id=row.id,
            payload={"version": row.version, "invoices": issued, "correlation": str(row.id)},
        )

    async def _component_of(
        self, org: uuid.UUID, project_id: uuid.UUID, line: c.BillingLine
    ) -> Component | None:
        rows = await self._components(org, project_id, c.Scope(kind="project"))
        for comp in rows:
            if (
                comp.booking_id == line.booking_id
                and obligation_id(project_id, comp.booking_id, f"seq:{comp.seq}")
                == line.obligation_id
            ):
                return comp
        return None

    async def _obligation(
        self, org: uuid.UUID, project_id: uuid.UUID, line: c.BillingLine, component: str
    ) -> BillingObligation:
        await self.session.execute(
            text(
                "INSERT INTO billing_obligations (id, organization_id, project_id, booking_id, component)"
                " VALUES (:i, :o, :p, :b, :c) ON CONFLICT (booking_id, component) DO NOTHING"
            ),
            {
                "i": line.obligation_id,
                "o": org,
                "p": project_id,
                "b": line.booking_id,
                "c": component,
            },
        )
        row = await self.session.scalar(
            select(BillingObligation)
            .where(
                BillingObligation.booking_id == line.booking_id,
                BillingObligation.component == component,
            )
            .with_for_update()
        )
        if row is None:
            raise ConflictError("The obligation could not be recorded.")
        return row


def _legacy(session: AsyncSession) -> Any:
    from app.modules.finance.billing import BillingService as Legacy

    return Legacy(session)


async def managed_milestones(
    session: AsyncSession, organization_id: uuid.UUID, milestone_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """The booking milestones that a payment rule governs: their invoices come from a billing batch
    only. The legacy stage, milestone and automation paths skip these."""
    if not milestone_ids:
        return set()
    rows = await session.execute(
        text(
            "SELECT DISTINCT m.id FROM booking_milestones m JOIN bookings b ON b.id = m.booking_id"
            " JOIN units u ON u.id = b.unit_id JOIN payment_milestone_mappings r"
            "  ON r.payment_plan_id = m.plan_id AND r.sequence = m.seq"
            "  AND r.organization_id = m.organization_id"
            " AND (r.scope_kind = 'project' OR (r.scope_kind = 'tower' AND r.tower_id = u.tower_id)"
            "      OR (r.scope_kind = 'unit' AND r.unit_id = b.unit_id))"
            " AND (r.milestone_id IS NOT NULL OR r.wbs_id IS NOT NULL)"
            " WHERE m.organization_id = :o AND m.id = ANY(:ids)"
        ),
        {"o": organization_id, "ids": milestone_ids},
    )
    return {r.id for r in rows}


async def booking_has_managed_schedule(
    session: AsyncSession, organization_id: uuid.UUID, booking_id: uuid.UUID
) -> bool:
    ids = [
        r.id
        for r in await session.execute(
            text("SELECT id FROM booking_milestones WHERE booking_id = :b"), {"b": booking_id}
        )
    ]
    return bool(await managed_milestones(session, organization_id, ids))


async def _on_milestone_approved(session: AsyncSession, event: CRMDomainEventOutbox) -> None:
    """A project milestone was approved: record the certificate it gives, and queue a review of
    what it releases for billing. Nothing is invoiced here; a person previews and issues a batch."""
    payload = dict(event.payload or {})
    raw = payload.get("unit_milestone_id")
    unit_milestone = uuid.UUID(str(raw)) if raw else None
    tower = payload.get("tower_id")
    unit = payload.get("unit_id")
    kind = "unit" if payload.get("scope") == "unit" and unit else "tower" if tower else "project"
    subject = (
        f"unit_milestone:{unit_milestone}"
        if unit_milestone
        else stage_subject(
            kind, unit or tower or event.project_id, payload.get("code") or payload.get("name")
        )
    )
    stage = payload.get("milestone_id") if kind == "tower" else None
    await certify(
        session,
        organization_id=event.organization_id,
        project_id=event.project_id,
        subject_key=subject[:80],
        milestone_id=unit_milestone or (uuid.UUID(str(stage)) if stage else None),
        wbs_id=None,
        scope_kind=kind,
        tower_id=uuid.UUID(str(tower)) if tower and kind != "project" else None,
        unit_id=uuid.UUID(str(unit)) if unit and kind == "unit" else None,
        certified_on=datetime.now(UTC).date(),
        certified_by=None,
    )


register_outbox_handler("milestone.approved", _on_milestone_approved)


async def _apply_decision(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    row = await session.scalar(
        select(BillingBatch)
        .where(
            BillingBatch.id == binding.source_id,
            BillingBatch.organization_id == binding.organization_id,
        )
        .with_for_update()
    )
    if row is None or row.status != "submitted" or row.version != binding.source_version:
        raise ConflictError("The batch changed after it was submitted for approval.")
    if row.approval_request_id != binding.approval_request_id:
        raise ConflictError("This approval request is no longer the batch's.")
    row.status = outcome
    row.version += 1
    binding.applied_at = datetime.now(UTC)
    await session.flush()
    add_audit(
        session,
        auth,
        client,
        project_id=row.project_id,
        source_type=SOURCE,
        source_id=row.id,
        source_version=row.version,
        action=f"approval_{outcome}",
        reason=comment,
    )
    await resolve_issue(
        session,
        organization_id=row.organization_id,
        project_id=row.project_id,
        dedupe_key=f"batch-review:{row.id}",
        actor_id=auth.actor_id,
    )


register_applier(SOURCE, _apply_decision)
