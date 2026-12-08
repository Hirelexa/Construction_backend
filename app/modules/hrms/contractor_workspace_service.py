"""Rules for the contractor workspace.

Every method takes the contractors the caller is linked to and never looks beyond them, so a
contractor cannot reach another firm's workers, musters, registers or requests. Replacement
requests are decided by HR: approving one ends the old deployment and starts the new one in a
single commit.
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, distinct, exists, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.hrms.alerts import event_key, tell_hr, tell_site_managers
from app.modules.hrms.audit import Audit
from app.modules.hrms.billing_models import (
    ContractorInvoice,
    ContractorInvoiceMusterRoll,
    WageRegister,
)
from app.modules.hrms.billing_repository import BillingRepository
from app.modules.hrms.billing_schemas import WageLineRead
from app.modules.hrms.contractor_workspace_schemas import (
    BillableMuster,
    ContactPerson,
    ContactsRead,
    ContractorMuster,
    ContractorWageRegister,
    DeploymentView,
    ProjectContacts,
    ReplacementCreate,
    ReplacementDecision,
    ReplacementRead,
    SafetyTalkView,
    WorkOrderView,
    WorkspaceSummary,
)
from app.modules.hrms.labour_safety_models import LabourContractor, MusterRoll, ToolboxTalk
from app.modules.hrms.models import WorkSite
from app.modules.hrms.site_models import AttendanceCorrectionRequest
from app.modules.hrms.site_repository import SiteRepository
from app.modules.hrms.workforce_models import (
    ContractorWorker,
    ContractorWorkerDocument,
    ContractorWorkOrder,
    Trade,
    WorkerAllocation,
    WorkerReplacement,
)
from app.modules.projects.models import Project

# Muster rolls the site manager has not sent yet are not the contractor's business.
VISIBLE_MUSTER_STATUSES = ("submitted", "hr_verified", "locked", "returned")
OPEN_INVOICE = ("submitted", "manpower_verified", "records_verified", "approved")
RENEWAL_WINDOW_DAYS = 30
ZERO = Decimal(0)


def _today() -> date:
    return datetime.now(UTC).date()


def _current_allocation(on: date) -> Any:
    return and_(
        WorkerAllocation.status == "active",
        WorkerAllocation.start_date <= on,
        or_(WorkerAllocation.end_date.is_(None), WorkerAllocation.end_date >= on),
    )


class ContractorWorkspaceService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.site = SiteRepository(session)
        self.billing = BillingRepository(session)

    # ---- dashboard -----------------------------------------------------------------------------

    async def summary(
        self, org: uuid.UUID, account_id: uuid.UUID, contractors: set[uuid.UUID]
    ) -> WorkspaceSummary:
        on = _today()

        async def count(statement: Any) -> int:
            return int(await self.session.scalar(statement) or 0)

        worker = and_(
            ContractorWorker.organization_id == org, ContractorWorker.contractor_id.in_(contractors)
        )
        billable = await self.billable_musters(org, contractors)
        open_invoices = (
            await self.session.scalars(
                select(ContractorInvoice).where(
                    ContractorInvoice.organization_id == org,
                    ContractorInvoice.contractor_id.in_(contractors),
                    ContractorInvoice.status.in_(OPEN_INVOICE),
                )
            )
        ).all()
        paid = await self.billing.paid_amounts(org, [i.id for i in open_invoices])
        outstanding = sum((i.net_amount - paid.get(i.id, ZERO) for i in open_invoices), ZERO)
        return WorkspaceSummary(
            contractors=len(contractors),
            active_workers=await count(
                select(func.count())
                .select_from(ContractorWorker)
                .where(worker, ContractorWorker.status == "active")
            ),
            pending_workers=await count(
                select(func.count())
                .select_from(ContractorWorker)
                .where(worker, ContractorWorker.status == "pending_verification")
            ),
            deployed_workers=await count(
                select(func.count(distinct(WorkerAllocation.worker_id)))
                .join(
                    ContractorWorker,
                    and_(
                        ContractorWorker.id == WorkerAllocation.worker_id,
                        ContractorWorker.organization_id == WorkerAllocation.organization_id,
                    ),
                )
                .where(worker, WorkerAllocation.organization_id == org, _current_allocation(on))
            ),
            active_work_orders=await count(
                select(func.count())
                .select_from(ContractorWorkOrder)
                .where(
                    ContractorWorkOrder.organization_id == org,
                    ContractorWorkOrder.contractor_id.in_(contractors),
                    ContractorWorkOrder.status == "active",
                )
            ),
            documents_to_renew=await count(
                select(func.count())
                .select_from(ContractorWorkerDocument)
                .join(
                    ContractorWorker,
                    and_(
                        ContractorWorker.id == ContractorWorkerDocument.worker_id,
                        ContractorWorker.organization_id
                        == ContractorWorkerDocument.organization_id,
                    ),
                )
                .where(
                    worker,
                    ContractorWorker.status.in_(("active", "pending_verification")),
                    ContractorWorkerDocument.expiry_date.is_not(None),
                    ContractorWorkerDocument.expiry_date
                    <= on + timedelta(days=RENEWAL_WINDOW_DAYS),
                )
            ),
            musters_in_review=await count(
                select(func.count())
                .select_from(MusterRoll)
                .where(
                    MusterRoll.organization_id == org,
                    MusterRoll.source == "generated",
                    MusterRoll.contractor_id.in_(contractors),
                    MusterRoll.status.in_(("submitted", "hr_verified")),
                )
            ),
            billable_musters=len(billable),
            billable_amount=sum((b.total_wage for b in billable), ZERO),
            open_invoices=len(open_invoices),
            outstanding_amount=outstanding,
            open_replacements=await count(
                select(func.count())
                .select_from(WorkerReplacement)
                .where(
                    WorkerReplacement.organization_id == org,
                    WorkerReplacement.contractor_id.in_(contractors),
                    WorkerReplacement.status == "requested",
                )
            ),
            open_disputes=await count(
                select(func.count())
                .select_from(AttendanceCorrectionRequest)
                .where(
                    AttendanceCorrectionRequest.organization_id == org,
                    AttendanceCorrectionRequest.raised_by == account_id,
                    AttendanceCorrectionRequest.status == "pending",
                )
            ),
        )

    # ---- work orders, deployments, safety, contacts --------------------------------------------

    async def work_orders(
        self, org: uuid.UUID, contractors: set[uuid.UUID], status: str | None
    ) -> list[WorkOrderView]:
        allocated = (
            select(func.count())
            .where(
                WorkerAllocation.organization_id == ContractorWorkOrder.organization_id,
                WorkerAllocation.work_order_id == ContractorWorkOrder.id,
                WorkerAllocation.status == "active",
            )
            .scalar_subquery()
        )
        statement = (
            select(ContractorWorkOrder, Project.name, allocated)
            .join(Project, Project.id == ContractorWorkOrder.project_id)
            .where(
                ContractorWorkOrder.organization_id == org,
                ContractorWorkOrder.contractor_id.in_(contractors),
                ContractorWorkOrder.status != "draft",
            )
            .order_by(ContractorWorkOrder.start_date.desc(), ContractorWorkOrder.work_order_no)
            .limit(200)
        )
        if status:
            statement = statement.where(ContractorWorkOrder.status == status)
        rows = (await self.session.execute(statement)).all()
        return [
            WorkOrderView(
                id=order.id,
                work_order_no=order.work_order_no,
                contractor_id=order.contractor_id,
                project_id=order.project_id,
                project_name=project_name,
                package=order.package,
                scope=order.scope,
                authorised_manpower=order.authorised_manpower,
                allocated=int(count or 0),
                start_date=order.start_date,
                end_date=order.end_date,
                status=order.status,
            )
            for order, project_name, count in rows
        ]

    async def deployments(
        self, org: uuid.UUID, contractors: set[uuid.UUID], *, current_only: bool
    ) -> list[DeploymentView]:
        open_request = exists().where(
            WorkerReplacement.organization_id == WorkerAllocation.organization_id,
            WorkerReplacement.allocation_id == WorkerAllocation.id,
            WorkerReplacement.status == "requested",
        )
        statement = (
            select(
                WorkerAllocation,
                ContractorWorker,
                Trade.name,
                ContractorWorkOrder.work_order_no,
                Project.name,
                WorkSite.name,
                open_request,
            )
            .join(
                ContractorWorker,
                and_(
                    ContractorWorker.id == WorkerAllocation.worker_id,
                    ContractorWorker.organization_id == WorkerAllocation.organization_id,
                ),
            )
            .join(
                ContractorWorkOrder,
                and_(
                    ContractorWorkOrder.id == WorkerAllocation.work_order_id,
                    ContractorWorkOrder.organization_id == WorkerAllocation.organization_id,
                ),
            )
            .join(Project, Project.id == WorkerAllocation.project_id)
            .outerjoin(Trade, Trade.id == ContractorWorker.trade_id)
            .outerjoin(WorkSite, WorkSite.id == WorkerAllocation.work_site_id)
            .where(
                WorkerAllocation.organization_id == org,
                ContractorWorker.contractor_id.in_(contractors),
            )
            .order_by(WorkerAllocation.start_date.desc(), ContractorWorker.worker_code)
            .limit(300)
        )
        if current_only:
            statement = statement.where(_current_allocation(_today()))
        rows = (await self.session.execute(statement)).all()
        return [
            DeploymentView(
                allocation_id=a.id,
                worker_id=w.id,
                worker_code=w.worker_code,
                worker_name=w.full_name,
                trade_name=trade,
                contractor_id=w.contractor_id,
                work_order_id=a.work_order_id,
                work_order_no=order_no,
                project_id=a.project_id,
                project_name=project_name,
                work_site_id=a.work_site_id,
                work_site_name=site_name,
                start_date=a.start_date,
                end_date=a.end_date,
                status=a.status,
                replacement_open=bool(is_open),
            )
            for a, w, trade, order_no, project_name, site_name, is_open in rows
        ]

    async def _project_ids(self, org: uuid.UUID, contractors: set[uuid.UUID]) -> list[uuid.UUID]:
        rows = await self.session.scalars(
            select(ContractorWorkOrder.project_id)
            .where(
                ContractorWorkOrder.organization_id == org,
                ContractorWorkOrder.contractor_id.in_(contractors),
                ContractorWorkOrder.status.in_(("active", "closed")),
            )
            .distinct()
        )
        return list(rows.all())

    async def safety_talks(
        self, org: uuid.UUID, contractors: set[uuid.UUID], limit: int, offset: int
    ) -> tuple[list[SafetyTalkView], int]:
        """Toolbox talks held on the projects the contractor works on: the safety briefings their
        crews are expected to attend."""
        projects = await self._project_ids(org, contractors)
        if not projects:
            return [], 0
        where = (ToolboxTalk.organization_id == org, ToolboxTalk.project_id.in_(projects))
        total = int(
            await self.session.scalar(select(func.count()).select_from(ToolboxTalk).where(*where))
            or 0
        )
        rows = (
            await self.session.execute(
                select(ToolboxTalk, Project.name)
                .join(Project, Project.id == ToolboxTalk.project_id)
                .where(*where)
                .order_by(ToolboxTalk.talk_date.desc(), ToolboxTalk.id)
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return (
            [
                SafetyTalkView(
                    id=t.id,
                    project_id=t.project_id,
                    project_name=name,
                    talk_date=t.talk_date,
                    topic=t.topic,
                    conductor_name=t.conductor_name,
                    attendee_count=t.attendee_count,
                    summary=t.summary,
                )
                for t, name in rows
            ],
            total,
        )

    async def contacts(self, org: uuid.UUID, contractors: set[uuid.UUID]) -> ContactsRead:
        on = _today()
        projects = await self._project_ids(org, contractors)
        out: list[ProjectContacts] = []
        for project_id, project_name in (
            await self.session.execute(
                select(Project.id, Project.name)
                .where(Project.organization_id == org, Project.id.in_(projects))
                .order_by(Project.name)
            )
        ).all():
            people = (
                await self.session.execute(
                    text(
                        """
                        SELECT DISTINCT u.name, u.email
                          FROM site_assignments a
                          JOIN users u ON u.account_id = a.account_id
                                      AND u.organization_id = a.organization_id
                         WHERE a.organization_id = :org AND a.project_id = :project
                           AND a.status = 'active' AND u.status = 'active'
                           AND a.valid_from <= :on AND (a.valid_to IS NULL OR a.valid_to >= :on)
                         ORDER BY u.name
                        """
                    ),
                    {"org": org, "project": project_id, "on": on},
                )
            ).all()
            out.append(
                ProjectContacts(
                    project_id=project_id,
                    project_name=project_name,
                    site_managers=[
                        ContactPerson(name=n, email=e, role="Site Manager") for n, e in people
                    ],
                )
            )
        hr = (
            await self.session.execute(
                text(
                    """
                    SELECT DISTINCT u.name, u.email
                      FROM module_memberships mm
                      JOIN users u ON u.account_id = mm.account_id
                                  AND u.organization_id = mm.organization_id
                     WHERE mm.organization_id = :org AND mm.module_id = 'hrms'
                       AND mm.status = 'active' AND u.status = 'active'
                       AND EXISTS (SELECT 1 FROM module_role_permissions rp
                                    WHERE rp.role_id = mm.role_id
                                      AND rp.permission = 'hrms:worker_verify')
                     ORDER BY u.name
                    """
                ),
                {"org": org},
            )
        ).all()
        return ContactsRead(
            projects=out, hr=[ContactPerson(name=n, email=e, role="HR") for n, e in hr]
        )

    # ---- musters -------------------------------------------------------------------------------

    async def _roll_extras(
        self, org: uuid.UUID, rolls: Sequence[MusterRoll]
    ) -> tuple[dict[uuid.UUID, str], dict[uuid.UUID, str], dict[uuid.UUID, uuid.UUID]]:
        orders = {r.work_order_id for r in rolls if r.work_order_id}
        projects = {r.project_id for r in rolls}
        order_rows = await self.session.execute(
            select(ContractorWorkOrder.id, ContractorWorkOrder.work_order_no).where(
                ContractorWorkOrder.organization_id == org, ContractorWorkOrder.id.in_(orders)
            )
        )
        project_rows = await self.session.execute(
            select(Project.id, Project.name).where(
                Project.organization_id == org, Project.id.in_(projects)
            )
        )
        invoice_rows = await self.session.execute(
            select(
                ContractorInvoiceMusterRoll.muster_roll_id, ContractorInvoiceMusterRoll.invoice_id
            ).where(
                ContractorInvoiceMusterRoll.organization_id == org,
                ContractorInvoiceMusterRoll.muster_roll_id.in_([r.id for r in rolls]),
            )
        )
        return (
            {i: n for i, n in order_rows},
            {i: n for i, n in project_rows},
            {i: n for i, n in invoice_rows},
        )

    async def list_musters(
        self,
        org: uuid.UUID,
        contractors: set[uuid.UUID],
        *,
        status: str | None,
        work_order_id: uuid.UUID | None,
        limit: int,
        offset: int,
    ) -> tuple[list[ContractorMuster], int]:
        filters = [
            MusterRoll.organization_id == org,
            MusterRoll.source == "generated",
            MusterRoll.contractor_id.in_(contractors),
            MusterRoll.status.in_(VISIBLE_MUSTER_STATUSES),
        ]
        if status:
            filters.append(MusterRoll.status == status)
        if work_order_id:
            filters.append(MusterRoll.work_order_id == work_order_id)
        total = int(
            await self.session.scalar(select(func.count()).select_from(MusterRoll).where(*filters))
            or 0
        )
        rolls = (
            await self.session.scalars(
                select(MusterRoll)
                .where(*filters)
                .order_by(MusterRoll.work_date.desc(), MusterRoll.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()
        orders, projects, invoices = await self._roll_extras(org, rolls)
        return [self._muster(r, orders, projects, invoices) for r in rolls], total

    @staticmethod
    def _muster(
        roll: MusterRoll,
        orders: dict[uuid.UUID, str],
        projects: dict[uuid.UUID, str],
        invoices: dict[uuid.UUID, uuid.UUID],
    ) -> ContractorMuster:
        return ContractorMuster.model_validate(roll).model_copy(
            update={
                "work_order_no": orders.get(roll.work_order_id) if roll.work_order_id else None,
                "project_name": projects.get(roll.project_id),
                "invoice_id": invoices.get(roll.id),
            }
        )

    async def get_muster(
        self, org: uuid.UUID, contractors: set[uuid.UUID], muster_id: uuid.UUID
    ) -> tuple[ContractorMuster, list[Any]]:
        roll = await self.site.muster(org, muster_id)
        if (
            roll is None
            or roll.contractor_id not in contractors
            or roll.status not in VISIBLE_MUSTER_STATUSES
        ):
            raise NotFoundError("Muster roll not found.")
        orders, projects, invoices = await self._roll_extras(org, [roll])
        lines = list(await self.site.lines(org, roll.id))
        return self._muster(roll, orders, projects, invoices), lines

    async def billable_musters(
        self, org: uuid.UUID, contractors: set[uuid.UUID]
    ) -> list[BillableMuster]:
        """Locked muster rolls no invoice bills yet: exactly what the contractor may invoice."""
        billed = exists().where(
            ContractorInvoiceMusterRoll.organization_id == MusterRoll.organization_id,
            ContractorInvoiceMusterRoll.muster_roll_id == MusterRoll.id,
        )
        rows = (
            await self.session.execute(
                select(MusterRoll, ContractorWorkOrder.work_order_no, Project.name)
                .join(
                    ContractorWorkOrder,
                    and_(
                        ContractorWorkOrder.id == MusterRoll.work_order_id,
                        ContractorWorkOrder.organization_id == MusterRoll.organization_id,
                    ),
                )
                .join(Project, Project.id == MusterRoll.project_id)
                .where(
                    MusterRoll.organization_id == org,
                    MusterRoll.source == "generated",
                    MusterRoll.status == "locked",
                    MusterRoll.contractor_id.in_(contractors),
                    ~billed,
                )
                .order_by(ContractorWorkOrder.work_order_no, MusterRoll.work_date)
                .limit(500)
            )
        ).all()
        return [
            BillableMuster(
                id=r.id,
                work_order_id=r.work_order_id,
                work_order_no=order_no,
                project_name=project_name,
                work_date=r.work_date,
                worker_count=r.worker_count,
                total_wage=r.total_wage,
            )
            for r, order_no, project_name in rows
        ]

    # ---- wage registers ------------------------------------------------------------------------

    async def wage_registers(
        self, org: uuid.UUID, contractors: set[uuid.UUID], limit: int, offset: int
    ) -> tuple[list[ContractorWageRegister], int]:
        """Only approved or paid registers: a draft is HR's working copy."""
        filters = (
            WageRegister.organization_id == org,
            WageRegister.contractor_id.in_(contractors),
            WageRegister.status.in_(("approved", "paid")),
        )
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(WageRegister).where(*filters)
            )
            or 0
        )
        rows = (
            await self.session.execute(
                select(WageRegister, Project.name)
                .join(Project, Project.id == WageRegister.project_id)
                .where(*filters)
                .order_by(WageRegister.period_start.desc(), WageRegister.id)
                .limit(limit)
                .offset(offset)
            )
        ).all()
        totals = await self.billing.register_totals(org, [r.id for r, _ in rows])
        items = []
        for register, project_name in rows:
            count, gross, overtime, deductions, net = totals.get(
                register.id, (0, ZERO, ZERO, ZERO, ZERO)
            )
            items.append(
                ContractorWageRegister.model_validate(register).model_copy(
                    update={
                        "project_name": project_name,
                        "worker_count": count,
                        "gross_wages": gross,
                        "overtime_amount": overtime,
                        "lawful_deductions": deductions,
                        "net_wages": net,
                    }
                )
            )
        return items, total

    async def wage_register(
        self,
        org: uuid.UUID,
        contractors: set[uuid.UUID],
        register_id: uuid.UUID,
        *,
        show_rates: bool,
    ) -> ContractorWageRegister:
        row = await self.session.execute(
            select(WageRegister, Project.name)
            .join(Project, Project.id == WageRegister.project_id)
            .where(
                WageRegister.organization_id == org,
                WageRegister.id == register_id,
                WageRegister.contractor_id.in_(contractors),
                WageRegister.status.in_(("approved", "paid")),
            )
        )
        found = row.first()
        if found is None:
            raise NotFoundError("Wage register not found.")
        register, project_name = found
        count, gross, overtime, deductions, net = (
            await self.billing.register_totals(org, [register.id])
        ).get(register.id, (0, ZERO, ZERO, ZERO, ZERO))
        lines = [
            WageLineRead.model_validate(line).model_copy(
                update={
                    "worker_code": worker.worker_code,
                    "worker_name": worker.full_name,
                    **({} if show_rates else {"daily_rate": None}),
                }
            )
            for line, worker in await self.billing.register_lines(org, register.id)
        ]
        return ContractorWageRegister.model_validate(register).model_copy(
            update={
                "project_name": project_name,
                "worker_count": count,
                "gross_wages": gross,
                "overtime_amount": overtime,
                "lawful_deductions": deductions,
                "net_wages": net,
                "lines": lines,
            }
        )

    # ---- replacement requests ------------------------------------------------------------------

    def _replacement_select(self) -> Any:
        substitute = aliased(ContractorWorker)
        statement = (
            select(
                WorkerReplacement,
                LabourContractor.name,
                Project.name,
                ContractorWorkOrder.work_order_no,
                ContractorWorker.worker_code,
                ContractorWorker.full_name,
                substitute.worker_code,
                substitute.full_name,
            )
            .join(
                LabourContractor,
                and_(
                    LabourContractor.id == WorkerReplacement.contractor_id,
                    LabourContractor.organization_id == WorkerReplacement.organization_id,
                ),
            )
            .join(Project, Project.id == WorkerReplacement.project_id)
            .join(
                ContractorWorkOrder,
                and_(
                    ContractorWorkOrder.id == WorkerReplacement.work_order_id,
                    ContractorWorkOrder.organization_id == WorkerReplacement.organization_id,
                ),
            )
            .join(
                ContractorWorker,
                and_(
                    ContractorWorker.id == WorkerReplacement.worker_id,
                    ContractorWorker.organization_id == WorkerReplacement.organization_id,
                ),
            )
            .outerjoin(
                substitute,
                and_(
                    substitute.id == WorkerReplacement.substitute_worker_id,
                    substitute.organization_id == WorkerReplacement.organization_id,
                ),
            )
        )
        return statement

    @staticmethod
    def _replacement_read(row: Any) -> ReplacementRead:
        r, contractor, project, order_no, code, name, sub_code, sub_name = row
        return ReplacementRead(
            id=r.id,
            contractor_id=r.contractor_id,
            contractor_name=contractor,
            project_id=r.project_id,
            project_name=project,
            work_order_id=r.work_order_id,
            work_order_no=order_no,
            allocation_id=r.allocation_id,
            worker_id=r.worker_id,
            worker_code=code,
            worker_name=name,
            substitute_worker_id=r.substitute_worker_id,
            substitute_worker_code=sub_code,
            substitute_worker_name=sub_name,
            reason_code=r.reason_code,
            reason=r.reason,
            needed_from=r.needed_from,
            status=r.status,
            created_at=r.created_at,
            decided_at=r.decided_at,
            decision_note=r.decision_note,
        )

    async def replacement(self, org: uuid.UUID, replacement_id: uuid.UUID) -> ReplacementRead:
        row = (
            await self.session.execute(
                self._replacement_select().where(
                    WorkerReplacement.organization_id == org, WorkerReplacement.id == replacement_id
                )
            )
        ).first()
        if row is None:
            raise NotFoundError("Replacement request not found.")
        return self._replacement_read(row)

    async def list_replacements(
        self,
        org: uuid.UUID,
        *,
        contractors: set[uuid.UUID] | None,
        projects: set[uuid.UUID] | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[ReplacementRead], int]:
        filters: list[Any] = [WorkerReplacement.organization_id == org]
        if contractors is not None:
            filters.append(WorkerReplacement.contractor_id.in_(contractors))
        if projects is not None:
            filters.append(WorkerReplacement.project_id.in_(projects))
        if status:
            filters.append(WorkerReplacement.status == status)
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(WorkerReplacement).where(*filters)
            )
            or 0
        )
        rows = (
            await self.session.execute(
                self._replacement_select()
                .where(*filters)
                .order_by(WorkerReplacement.created_at.desc(), WorkerReplacement.id)
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return [self._replacement_read(r) for r in rows], total

    async def request_replacement(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        contractors: set[uuid.UUID],
        data: ReplacementCreate,
        audit: Audit,
    ) -> ReplacementRead:
        allocation = await self.session.scalar(
            select(WorkerAllocation).where(
                WorkerAllocation.organization_id == org, WorkerAllocation.id == data.allocation_id
            )
        )
        worker = (
            await self.session.scalar(
                select(ContractorWorker).where(
                    ContractorWorker.organization_id == org,
                    ContractorWorker.id == allocation.worker_id,
                )
            )
            if allocation is not None
            else None
        )
        if allocation is None or worker is None or worker.contractor_id not in contractors:
            raise NotFoundError("Deployment not found.")
        if allocation.status != "active":
            raise ConflictError("This worker is no longer deployed.")
        on = _today()
        needed_from = data.needed_from or on
        if needed_from < on:
            raise UnprocessableError("The replacement cannot start in the past.")
        if allocation.end_date is not None and needed_from > allocation.end_date:
            raise UnprocessableError("The deployment ends before that date.")
        if data.substitute_worker_id is not None:
            await self._check_substitute(org, worker, data.substitute_worker_id, needed_from)
        row = WorkerReplacement(
            organization_id=org,
            contractor_id=worker.contractor_id,
            project_id=allocation.project_id,
            work_order_id=allocation.work_order_id,
            allocation_id=allocation.id,
            worker_id=worker.id,
            substitute_worker_id=data.substitute_worker_id,
            reason_code=data.reason_code,
            reason=data.reason,
            needed_from=needed_from,
            status="requested",
            requested_by_account=account_id,
        )
        try:
            self.session.add(row)
            await self.session.flush()
            await audit(
                "Worker replacement requested",
                f"{worker.worker_code}: {data.reason_code}",
                row.id,
                "worker_replacement",
            )
            await tell_hr(
                self.session,
                org,
                "hrms:worker_verify",
                kind="replacement_requested",
                title="Worker replacement requested",
                body=f"{worker.worker_code}: {data.reason_code}",
                link="/hrms/workforce",
                key=event_key("replacement-requested", row.id),
                project_id=row.project_id,
                actor=account_id,
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A replacement request is already open for this worker.") from exc
        return await self.replacement(org, row.id)

    async def _tell_decision(self, org: uuid.UUID, row: WorkerReplacement, outcome: str) -> None:
        await tell_site_managers(
            self.session,
            org,
            row.project_id,
            kind=f"replacement_{outcome}",
            title=f"Worker replacement {outcome}",
            body=row.decision_note,
            link="/hrms/site/workforce",
            key=event_key(f"replacement-{outcome}", row.id),
        )

    async def _check_substitute(
        self, org: uuid.UUID, worker: ContractorWorker, substitute_id: uuid.UUID, start: date
    ) -> ContractorWorker:
        substitute = await self.session.scalar(
            select(ContractorWorker).where(
                ContractorWorker.organization_id == org, ContractorWorker.id == substitute_id
            )
        )
        if substitute is None or substitute.contractor_id != worker.contractor_id:
            raise NotFoundError("Replacement worker not found.")
        if substitute.id == worker.id:
            raise UnprocessableError("The replacement must be a different worker.")
        if substitute.status != "active":
            raise UnprocessableError("The replacement worker must be verified and active.")
        busy = await self.session.scalar(
            select(func.count())
            .select_from(WorkerAllocation)
            .where(
                WorkerAllocation.organization_id == org,
                WorkerAllocation.worker_id == substitute.id,
                WorkerAllocation.status == "active",
                or_(WorkerAllocation.end_date.is_(None), WorkerAllocation.end_date >= start),
            )
        )
        if busy:
            raise ConflictError("The replacement worker is already deployed.")
        return substitute

    async def cancel_replacement(
        self,
        org: uuid.UUID,
        contractors: set[uuid.UUID],
        replacement_id: uuid.UUID,
        audit: Audit,
    ) -> ReplacementRead:
        row = await self._open_request(org, replacement_id)
        if row.contractor_id not in contractors:
            raise NotFoundError("Replacement request not found.")
        row.status = "cancelled"
        await audit("Worker replacement cancelled", "", row.id, "worker_replacement")
        await self.session.commit()
        return await self.replacement(org, row.id)

    async def _open_request(self, org: uuid.UUID, replacement_id: uuid.UUID) -> WorkerReplacement:
        row = await self.session.scalar(
            select(WorkerReplacement)
            .where(WorkerReplacement.organization_id == org, WorkerReplacement.id == replacement_id)
            .with_for_update()
        )
        if row is None:
            raise NotFoundError("Replacement request not found.")
        if row.status != "requested":
            raise ConflictError(f"This request was already {row.status}.")
        return row

    async def decide_replacement(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        replacement_id: uuid.UUID,
        data: ReplacementDecision,
        audit: Audit,
    ) -> ReplacementRead:
        row = await self._open_request(org, replacement_id)
        row.decided_by_account = account_id
        row.decided_at = datetime.now(UTC)
        row.decision_note = data.note
        if not data.approve:
            row.status = "rejected"
            await audit(
                "Worker replacement rejected", data.note or "", row.id, "worker_replacement"
            )
            await self._tell_decision(org, row, "rejected")
            await self.session.commit()
            return await self.replacement(org, row.id)

        allocation = await self.session.scalar(
            select(WorkerAllocation)
            .where(
                WorkerAllocation.organization_id == org, WorkerAllocation.id == row.allocation_id
            )
            .with_for_update()
        )
        if allocation is None or allocation.status != "active":
            raise ConflictError(
                "This worker is no longer deployed, so there is nothing to replace."
            )
        work_order = await self.session.scalar(
            select(ContractorWorkOrder).where(
                ContractorWorkOrder.organization_id == org,
                ContractorWorkOrder.id == allocation.work_order_id,
            )
        )
        if work_order is None or work_order.status != "active":
            raise UnprocessableError("The work order is no longer active.")
        # The old worker leaves the day before the new one starts, but never before they began.
        allocation.end_date = max(allocation.start_date, row.needed_from - timedelta(days=1))
        allocation.status = "ended"
        if row.substitute_worker_id is not None:
            outgoing = await self.session.scalar(
                select(ContractorWorker).where(
                    ContractorWorker.organization_id == org, ContractorWorker.id == row.worker_id
                )
            )
            if outgoing is None:
                raise NotFoundError("Worker not found.")
            await self._check_substitute(org, outgoing, row.substitute_worker_id, row.needed_from)
            start = max(row.needed_from, work_order.start_date)
            if work_order.end_date is not None and start > work_order.end_date:
                raise UnprocessableError("The work order ends before the replacement can start.")
            self.session.add(
                WorkerAllocation(
                    organization_id=org,
                    project_id=allocation.project_id,
                    worker_id=row.substitute_worker_id,
                    work_order_id=allocation.work_order_id,
                    work_site_id=allocation.work_site_id,
                    shift_id=allocation.shift_id,
                    start_date=start,
                    end_date=None,
                    status="active",
                )
            )
        row.status = "approved"
        try:
            await self.session.flush()
            await audit(
                "Worker replacement approved",
                data.note or "",
                row.id,
                "worker_replacement",
            )
            await self._tell_decision(org, row, "approved")
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "The replacement worker is already deployed for those dates."
            ) from exc
        return await self.replacement(org, row.id)


def require_contractors(contractors: set[uuid.UUID] | None) -> set[uuid.UUID]:
    """The contractors a contractor login acts for. HR (``None``) and unlinked logins get no
    contractor view; the portal is for the firm's own people."""
    if contractors is None:
        raise ForbiddenError("This view is for contractor logins.")
    if not contractors:
        raise ForbiddenError("This login is not linked to an active contractor.")
    return contractors
