# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Construction certificates, their revision and revocation, what they affect, and the proposals that
correct invoices a changed certificate had released (supplement 1 to the RC2 contract).

A certificate is never edited: a revision or a revocation is the next version, so what was billed
against an earlier version stays explained. Invoices already issued are never changed or deleted
here; when a revoked or narrowed certificate leaves some of them over-billed, a **proposal** is made
for a person with the finance authority to correct them through the existing invoice process, and a
proposal is closed only when that has really happened.
"""

import uuid
from decimal import Decimal
from typing import Literal, Self

from pydantic import model_validator
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.finance.rcv_billing import (
    BillingService,
    certify,
    func_max,
    legacy_tower_stages,
)
from app.modules.finance.rcv_models import BillingAdjustment, BillingCertificate
from app.modules.planhub.files import claim_file
from app.modules.planhub.interface import (
    Idempotency,
    StaleVersionError,
    Stored,
    add_audit,
    raise_issue,
    require_project,
)
from app.modules.planhub.models import PlanningAudit

SOURCE = "billing_certificate"
ADJUSTMENT = "billing_adjustment"


class CertificateDraft(c.Wire):
    milestone_id: c.Id | None = None
    wbs_id: c.Id | None = None
    scope: c.Scope
    reference: c.Name
    evidence_id: c.Id | None = None
    certified_on: c.Date
    reason: c.Text | None = None

    @model_validator(mode="after")
    def _names_what_is_certified(self) -> Self:
        if self.milestone_id is None and self.wbs_id is None:
            raise ValueError("name the milestone or work package that is certified")
        return self


class Certificate(c.Wire):
    id: c.Id
    project_id: c.Id
    version: c.Version
    subject_key: c.Name
    status: Literal["certified", "revoked"]
    milestone_id: c.Id | None = None
    wbs_id: c.Id | None = None
    scope: c.Scope
    reference: c.Name | None = None
    evidence_id: c.Id | None = None
    certified_on: c.Date
    reason: c.Text | None = None
    allowed_actions: list[c.Name]
    history: list[c.Audit]


class CertificateAction(c.Wire):
    action: Literal["revise", "revoke"]
    expected_version: c.Version
    reason: str  # why; at least 3 characters
    reference: c.Name | None = None
    evidence_id: c.Id | None = None
    certified_on: c.Date | None = None
    scope: c.Scope | None = None

    @model_validator(mode="after")
    def _reason(self) -> Self:
        if len(self.reason.strip()) < 3 or len(self.reason) > 300:
            raise ValueError("give a reason of 3 to 300 characters")
        return self


class CertificatePage(c.Wire):
    items: list[Certificate]
    next_cursor: c.Text | None


class AffectedComponent(c.Wire):
    obligation_id: c.Id
    eligible: c.Amount
    prior_net_billed: c.Amount
    newly_billable: c.Amount


class AffectedAgreement(c.Wire):
    booking_id: c.Id
    components: list[AffectedComponent]


class AffectedInvoice(c.Wire):
    invoice_id: c.Id
    invoice_number: c.Name
    taxable_amount: c.Amount
    received_amount: c.Amount
    certificate_version: c.Version


class ImpactTotals(c.Wire):
    agreements: c.Count
    components: c.Count
    newly_billable: c.Amount
    already_billed: c.Amount
    over_billed_if_revoked: c.Amount


class CertificateImpact(c.Wire):
    certificate_id: c.Id | None
    version: c.Version
    currency: c.Currency
    agreements: list[AffectedAgreement]
    invoices: list[AffectedInvoice]
    totals: ImpactTotals
    issues: list[c.Issue]


class Adjustment(c.Wire):
    id: c.Id
    project_id: c.Id
    version: c.Version
    certificate_id: c.Id
    certificate_version: c.Version
    invoice_id: c.Id
    amount: c.PositiveAmount
    reason: c.Text
    status: Literal["proposed", "applied", "dismissed"]
    allowed_actions: list[c.Name]


class AdjustmentPage(c.Wire):
    items: list[Adjustment]
    next_cursor: c.Text | None


class AdjustmentAction(c.Wire):
    action: Literal["dismiss", "mark_applied"]
    expected_version: c.Version
    reason: str

    @model_validator(mode="after")
    def _reason(self) -> Self:
        if len(self.reason.strip()) < 3 or len(self.reason) > 300:
            raise ValueError("give a reason of 3 to 300 characters")
        return self


def _scope(row: BillingCertificate) -> c.Scope:
    return c.Scope(kind=row.scope_kind, tower_id=row.tower_id, unit_id=row.unit_id)


class CertificateService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)
        self.billing = BillingService(session)

    # --- reading ---------------------------------------------------------------------------

    async def _latest(self, project_id: uuid.UUID, subject: str) -> int:
        return int(
            await self.session.scalar(
                select(func_max()).where(
                    BillingCertificate.project_id == project_id,
                    BillingCertificate.subject_key == subject,
                )
            )
            or 0
        )

    async def _row(
        self, org: uuid.UUID, project_id: uuid.UUID, cid: uuid.UUID
    ) -> BillingCertificate:
        row = await self.session.scalar(
            select(BillingCertificate).where(
                BillingCertificate.id == cid,
                BillingCertificate.organization_id == org,
                BillingCertificate.project_id == project_id,
            )
        )
        if row is None:
            raise NotFoundError("Certificate not found.")
        return row

    async def _history(self, project_id: uuid.UUID, subject_ids: list[uuid.UUID]) -> list[c.Audit]:
        rows = await self.session.scalars(
            select(PlanningAudit)
            .where(PlanningAudit.project_id == project_id, PlanningAudit.source_id.in_(subject_ids))
            .order_by(PlanningAudit.occurred_at, PlanningAudit.id)
            .limit(200)
        )
        return [
            c.Audit(
                id=r.id,
                actor_id=r.actor_id,
                source_type=r.source_type,
                source_id=r.source_id,
                source_version=r.source_version,
                action=r.action,
                occurred_at=r.occurred_at,
                reason=r.reason,
            )
            for r in rows
        ]

    async def _stage(self, row: BillingCertificate) -> uuid.UUID | None:
        """The milestone certified, also for a tower certificate written before it carried the id."""
        found = await legacy_tower_stages(self.session, row.organization_id, row.project_id, [row])
        return row.milestone_id or (found[row.id].milestone_id if row.id in found else None)

    async def dto(self, row: BillingCertificate, caller: ModuleCaller) -> Certificate:
        versions = list(
            await self.session.scalars(
                select(BillingCertificate.id).where(
                    BillingCertificate.project_id == row.project_id,
                    BillingCertificate.subject_key == row.subject_key,
                )
            )
        )
        latest = await self._latest(row.project_id, row.subject_key)
        actions: list[str] = []
        if row.version == latest and row.status == "certified":
            if caller.can("certification:certify"):
                actions.append("revise")
            if caller.can("certification:revoke"):
                actions.append("revoke")
        return Certificate(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            subject_key=row.subject_key,
            status=row.status,
            milestone_id=await self._stage(row),
            wbs_id=row.wbs_id,
            scope=_scope(row),
            reference=row.reference,
            evidence_id=row.evidence_id,
            certified_on=row.certified_on,
            reason=row.reason,
            allowed_actions=actions,
            history=await self._history(row.project_id, versions),
        )

    async def list_certificates(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, cursor: str | None, limit: int
    ) -> CertificatePage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(BillingCertificate).where(
            BillingCertificate.organization_id == org, BillingCertificate.project_id == project_id
        )
        after = decode_cursor(cursor, 1)
        if after:
            try:
                stmt = stmt.where(BillingCertificate.id > uuid.UUID(after[0]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
        rows = list(
            await self.session.scalars(stmt.order_by(BillingCertificate.id).limit(limit + 1))
        )
        page = rows[:limit]
        return CertificatePage(
            items=[await self.dto(r, caller) for r in page],
            next_cursor=encode_cursor(page[-1].id) if len(rows) > limit else None,
        )

    async def get(self, caller: ModuleCaller, project_id: uuid.UUID, cid: uuid.UUID) -> Certificate:
        await require_project(self.session, caller.organization_id, project_id)
        return await self.dto(await self._row(caller.organization_id, project_id, cid), caller)

    # --- impact ------------------------------------------------------------------------------

    async def _impact(
        self, org: uuid.UUID, project_id: uuid.UUID, cert: BillingCertificate
    ) -> CertificateImpact:
        scope = _scope(cert)
        lines, exclusions, _, _ = await self.billing._compute(org, project_id, cert, scope)
        by_booking: dict[uuid.UUID, list[AffectedComponent]] = {}
        for ln in lines:
            by_booking.setdefault(ln.booking_id, []).append(
                AffectedComponent(
                    obligation_id=ln.obligation_id,
                    eligible=ln.eligible,
                    prior_net_billed=ln.prior_net_billed,
                    newly_billable=ln.delta,
                )
            )
        rows = await self.session.execute(
            text(
                "SELECT i.id, i.invoice_number, i.taxable_amount, i.received_amount, oi.certificate_version"
                " FROM billing_obligation_invoices oi JOIN invoices i ON i.id = oi.invoice_id"
                " JOIN billing_certificates bc ON bc.id = oi.certificate_id"
                " WHERE bc.project_id = :p AND bc.subject_key = :s AND bc.organization_id = :o"
                " AND i.voided_at IS NULL ORDER BY i.issued_on, i.id"
            ),
            {"p": project_id, "s": cert.subject_key, "o": org},
        )
        invoices = [
            AffectedInvoice(
                invoice_id=r.id,
                invoice_number=r.invoice_number,
                taxable_amount=r.taxable_amount,
                received_amount=r.received_amount,
                certificate_version=r.certificate_version,
            )
            for r in rows
        ]
        zero = Decimal("0.00")
        return CertificateImpact(
            certificate_id=cert.id if cert.id is not None and cert.version else None,
            version=max(1, cert.version or 1),
            currency=(
                await self.session.scalar(
                    text(
                        "SELECT currency FROM planning_configurations WHERE project_id = :p"
                        " AND organization_id = :o"
                    ),
                    {"p": project_id, "o": org},
                )
                or "INR"
            ),
            agreements=[
                AffectedAgreement(booking_id=b, components=comps) for b, comps in by_booking.items()
            ],
            invoices=invoices,
            totals=ImpactTotals(
                agreements=len(by_booking),
                components=len(lines),
                newly_billable=sum((ln.delta for ln in lines), zero),
                already_billed=sum((i.taxable_amount for i in invoices), zero),
                over_billed_if_revoked=sum((i.taxable_amount for i in invoices), zero),
            ),
            issues=exclusions,
        )

    async def impact(
        self, caller: ModuleCaller, project_id: uuid.UUID, cid: uuid.UUID
    ) -> CertificateImpact:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        return await self._impact(org, project_id, await self._row(org, project_id, cid))

    def _transient(
        self, org: uuid.UUID, project_id: uuid.UUID, d: CertificateDraft
    ) -> BillingCertificate:
        return BillingCertificate(
            id=uuid.uuid5(uuid.NAMESPACE_URL, "preview"),
            organization_id=org,
            project_id=project_id,
            subject_key=self._subject(d),
            version=1,
            milestone_id=d.milestone_id,
            wbs_id=d.wbs_id,
            scope_kind=d.scope.kind,
            tower_id=d.scope.tower_id,
            unit_id=d.scope.unit_id,
            certified_on=d.certified_on,
        )

    @staticmethod
    def _subject(d: CertificateDraft) -> str:
        return f"unit_milestone:{d.milestone_id}" if d.milestone_id else f"wbs:{d.wbs_id}"

    async def preview(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: CertificateDraft,
        key: str | None,
    ) -> Stored:
        """What certifying this would affect, before anything is certified: no row is written."""
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, CertificateImpact]:
            await self._check_refs(org, project_id, body)
            impact = await self._impact(org, project_id, self._transient(org, project_id, body))
            return 200, impact.model_copy(update={"certificate_id": None})

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="certificate.preview",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def _check_refs(self, org: uuid.UUID, project_id: uuid.UUID, d: CertificateDraft) -> None:
        if d.milestone_id is not None:
            ok = await self.session.scalar(
                text(
                    "SELECT 1 FROM unit_milestones WHERE id = :m AND project_id = :p AND organization_id = :o"
                ),
                {"m": d.milestone_id, "p": project_id, "o": org},
            )
            if ok is None:
                stage = await self.session.scalar(
                    text(
                        "SELECT 1 FROM construction_milestones WHERE id = :m AND project_id = :p"
                        " AND organization_id = :o"
                    ),
                    {"m": d.milestone_id, "p": project_id, "o": org},
                )
                raise UnprocessableError(
                    "This is a tower's construction stage. It is certified by approving the stage."
                    if stage
                    else "The milestone is not in this project."
                )
        if d.wbs_id is not None:
            ok = await self.session.scalar(
                text(
                    "SELECT 1 FROM wbs_packages WHERE id = :w AND project_id = :p AND organization_id = :o"
                ),
                {"w": d.wbs_id, "p": project_id, "o": org},
            )
            if ok is None:
                raise UnprocessableError("The work package is not in this project.")
        s = d.scope
        if (s.kind == "tower") != (
            s.tower_id is not None and s.unit_id is None
        ) and s.kind != "unit":
            raise UnprocessableError("The scope does not match its kind.")
        if s.kind == "unit" and s.unit_id is None:
            raise UnprocessableError("A unit scope names the unit.")

    # --- writing -----------------------------------------------------------------------------

    async def create(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: CertificateDraft, key: str | None
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, Certificate]:
            await self._check_refs(org, project_id, body)
            if body.evidence_id is not None:
                await claim_file(
                    self.session, org, project_id, body.evidence_id, ("settlement_evidence",),
                    resource_type=SOURCE, resource_id=uuid.uuid4(),
                )  # fmt: skip
            row = await certify(
                self.session,
                organization_id=org,
                project_id=project_id,
                subject_key=self._subject(body),
                milestone_id=body.milestone_id,
                wbs_id=body.wbs_id,
                scope_kind=body.scope.kind,
                tower_id=body.scope.tower_id,
                unit_id=body.scope.unit_id,
                certified_on=body.certified_on,
                certified_by=caller.context.actor_id,
                reference=body.reference,
                evidence_id=body.evidence_id,
                reason=body.reason,
            )
            add_audit(
                self.session, caller.context, caller.client, project_id=project_id,
                source_type=SOURCE, source_id=row.id, source_version=row.version,
                action="certified" if row.version == 1 else "recertified", reason=body.reason,
            )  # fmt: skip
            if row.version > 1:
                await self._propose(caller, project_id, row, narrowed_only=True)
            return 201, await self.dto(row, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="certificate.create",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def act(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        cid: uuid.UUID,
        body: CertificateAction,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, Certificate]:
            row = await self._row(org, project_id, cid)
            needed = "certification:revoke" if body.action == "revoke" else "certification:certify"
            if not caller.can(needed):
                raise ForbiddenError
            latest = await self._latest(project_id, row.subject_key)
            if row.version != body.expected_version or row.version != latest:
                raise StaleVersionError
            if row.status != "certified":
                raise ConflictError("This certificate is already revoked.")
            scope = body.scope or _scope(row)
            evidence = body.evidence_id
            if evidence is not None:
                await claim_file(
                    self.session, org, project_id, evidence, ("settlement_evidence",),
                    resource_type=SOURCE, resource_id=uuid.uuid4(),
                )  # fmt: skip
            new = await certify(
                self.session,
                organization_id=org,
                project_id=project_id,
                subject_key=row.subject_key,
                milestone_id=await self._stage(row),
                wbs_id=row.wbs_id,
                scope_kind=scope.kind,
                tower_id=scope.tower_id,
                unit_id=scope.unit_id,
                certified_on=body.certified_on or row.certified_on,
                certified_by=caller.context.actor_id,
                reference=body.reference or row.reference,
                evidence_id=evidence or row.evidence_id,
                reason=body.reason,
                status="revoked" if body.action == "revoke" else "certified",
            )
            add_audit(
                self.session, caller.context, caller.client, project_id=project_id,
                source_type=SOURCE, source_id=new.id, source_version=new.version,
                action="revoked" if body.action == "revoke" else "revised", reason=body.reason,
            )  # fmt: skip
            await self._propose(caller, project_id, new, narrowed_only=body.action == "revise")
            return 200, await self.dto(new, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"certificate.act.{cid}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def _propose(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        new: BillingCertificate,
        *,
        narrowed_only: bool,
    ) -> int:
        """Propose a correction for each live invoice that an earlier version released and this one
        no longer does: every one when revoked, those outside the new scope when revised. The
        invoices themselves are not touched."""
        org = new.organization_id
        rows = await self.session.execute(
            text(
                "SELECT i.id, i.taxable_amount, i.invoice_number, u.tower_id, b.unit_id"
                " FROM billing_obligation_invoices oi JOIN invoices i ON i.id = oi.invoice_id"
                " JOIN billing_certificates bc ON bc.id = oi.certificate_id JOIN bookings b ON b.id = i.booking_id"
                " JOIN units u ON u.id = b.unit_id WHERE bc.project_id = :p AND bc.organization_id = :o"
                " AND bc.subject_key = :s AND bc.version < :v AND i.voided_at IS NULL"
            ),
            {"p": project_id, "o": org, "s": new.subject_key, "v": new.version},
        )
        made = 0
        for r in rows:
            outside = (new.scope_kind == "tower" and r.tower_id != new.tower_id) or (
                new.scope_kind == "unit" and r.unit_id != new.unit_id
            )
            if narrowed_only and not outside:
                continue
            exists = await self.session.scalar(
                select(BillingAdjustment.id).where(
                    BillingAdjustment.invoice_id == r.id,
                    BillingAdjustment.certificate_version == new.version,
                )
            )
            if exists is not None:
                continue
            self.session.add(
                BillingAdjustment(
                    organization_id=org,
                    project_id=project_id,
                    certificate_id=new.id,
                    certificate_version=new.version,
                    invoice_id=r.id,
                    amount=r.taxable_amount,
                    reason=(
                        f"Certificate {new.status} (version {new.version}): invoice {r.invoice_number}"
                    )[:300],
                )
            )
            made += 1
        if made:
            await self.session.flush()
            await raise_issue(
                self.session,
                organization_id=org,
                project_id=project_id,
                dedupe_key=f"certificate-adjust:{new.subject_key}:{new.version}",
                code="invoice_adjustment_proposed",
                message=f"{made} invoice(s) were released by a certificate that changed. Review the proposals.",
                severity="blocking",
                source_type=ADJUSTMENT,
                source_id=new.id,
            )
        return made

    # --- adjustments -------------------------------------------------------------------------

    def _adjustment_dto(self, a: BillingAdjustment, caller: ModuleCaller) -> Adjustment:
        actions = (
            ["dismiss", "mark_applied"]
            if a.status == "proposed" and caller.can("certification:adjust")
            else []
        )
        return Adjustment(
            id=a.id,
            project_id=a.project_id,
            version=a.version,
            certificate_id=a.certificate_id,
            certificate_version=a.certificate_version,
            invoice_id=a.invoice_id,
            amount=a.amount,
            reason=a.reason,
            status=a.status,
            allowed_actions=actions,
        )

    async def list_adjustments(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        status: str | None,
    ) -> AdjustmentPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(BillingAdjustment).where(
            BillingAdjustment.organization_id == org, BillingAdjustment.project_id == project_id
        )
        if status:
            stmt = stmt.where(BillingAdjustment.status == status)
        after = decode_cursor(cursor, 1)
        if after:
            try:
                stmt = stmt.where(BillingAdjustment.id > uuid.UUID(after[0]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
        rows = list(
            await self.session.scalars(stmt.order_by(BillingAdjustment.id).limit(limit + 1))
        )
        page = rows[:limit]
        return AdjustmentPage(
            items=[self._adjustment_dto(a, caller) for a in page],
            next_cursor=encode_cursor(page[-1].id) if len(rows) > limit else None,
        )

    async def act_adjustment(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        aid: uuid.UUID,
        body: AdjustmentAction,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, Adjustment]:
            row = await self.session.scalar(
                select(BillingAdjustment)
                .where(
                    BillingAdjustment.id == aid,
                    BillingAdjustment.organization_id == org,
                    BillingAdjustment.project_id == project_id,
                )
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("Adjustment not found.")
            if not caller.can("certification:adjust"):
                raise ForbiddenError
            if row.version != body.expected_version:
                raise StaleVersionError
            if row.status != "proposed":
                raise ConflictError("This proposal is already closed.")
            if body.action == "mark_applied":
                voided = await self.session.scalar(
                    text(
                        "SELECT voided_at IS NOT NULL FROM invoices WHERE id = :i AND organization_id = :o"
                    ),
                    {"i": row.invoice_id, "o": org},
                )
                if not voided:
                    raise ConflictError(
                        "The invoice has not been corrected yet. Void or credit it through the invoice "
                        "process first; this only records that it was done."
                    )
                row.status = "applied"
            else:
                row.status = "dismissed"
            row.decided_by, row.decision_note = caller.context.actor_id, body.reason
            row.version += 1
            await self.session.flush()
            add_audit(
                self.session, caller.context, caller.client, project_id=project_id,
                source_type=ADJUSTMENT, source_id=row.id, source_version=row.version,
                action=body.action, reason=body.reason,
            )  # fmt: skip
            return 200, self._adjustment_dto(row, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"billing_adjustment.act.{aid}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )
