"""Planning hub reads and small writes: what the caller may use, the approval and audit views, the
exception queue and the project's planning configuration."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.auth.permissions import MODULE_PERMISSIONS
from app.modules.planhub.audit import add_audit
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.idempotency import Idempotency, Stored
from app.modules.planhub.models import (
    PlanningAudit,
    PlanningConfiguration,
    PlanningException,
)
from app.modules.planhub.settings import load_settings
from app.modules.planhub.support import require_project
from app.modules.workflows.interface import SubjectType, workflow_id_for

PLANNING_PREFIXES = (
    "sales_planning:",
    "marketing_planning:",
    "billing_rules:",
    "billing:",
    "payment_evidence:",
    "collections:",
    "loans:",
    "refunds:",
    "forecast:",
    "certification:",
    "planning:",
    "fpna_",
)
FEATURES = {
    "sales_plans": "sales_planning:view",
    "marketing_plans": "marketing_planning:view",
    "payment_rules": "billing_rules:view",
    "billing": "finance:invoice",
    "payment_evidence": "payment_evidence:view",
    "collections": "collections:view",
    "loans": "loans:view",
    "refunds": "refunds:view",
    "forecasts": "forecast:view",
    "certification": "certification:view",
    "imports": "planning:import",
    "exports": "planning:export",
}
SUBJECT_FEATURES = {
    SubjectType.SALES_PLAN: "approval_sales_plan",
    SubjectType.MARKETING_PLAN: "approval_marketing_plan",
    SubjectType.BILLING_BATCH: "approval_billing_batch",
    SubjectType.REFUND_REQUEST: "approval_refund",
}


class PlanHubService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)

    async def access(self, caller: ModuleCaller, project_id: uuid.UUID) -> c.Access:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        held = sorted(
            p
            for p in caller.permissions
            if p.startswith(PLANNING_PREFIXES) and p in MODULE_PERMISSIONS
        )
        features = [name for name, needed in FEATURES.items() if caller.can(needed)]
        for subject, feature in SUBJECT_FEATURES.items():
            if await workflow_id_for(self.session, org, project_id, subject) is not None:
                features.append(feature)
        return c.Access(project_id=project_id, permissions=held, available_features=features)

    # --- approvals and audit -------------------------------------------------------------------

    async def approvals(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        source_id: uuid.UUID | None,
    ) -> c.ApprovalPage:
        """A read-only view of the approvals of planning records: which record and version, who
        asked, where it stands. Deciding stays with the approval screens."""
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        after = decode_cursor(cursor, 2)
        rows = await self.session.execute(
            text(
                "SELECT b.id, b.source_type, b.source_id, b.source_version, b.approval_request_id,"
                " r.status, r.submitted_by, b.created_at FROM planning_approval_bindings b"
                " JOIN approval_requests r ON r.id = b.approval_request_id"
                " AND r.organization_id = b.organization_id"
                " WHERE b.organization_id = :o AND b.project_id = :p"
                " AND (CAST(:src AS uuid) IS NULL OR b.source_id = CAST(:src AS uuid))"
                " AND (CAST(:at AS timestamptz) IS NULL OR (b.created_at, b.id) <"
                "      (CAST(:at AS timestamptz), CAST(:aid AS uuid)))"
                " ORDER BY b.created_at DESC, b.id DESC LIMIT :n"
            ),
            {
                "o": org,
                "p": project_id,
                "src": source_id,
                "at": after[0] if after else None,
                "aid": after[1] if after else None,
                "n": limit + 1,
            },
        )
        found = list(rows)
        page = found[:limit]
        items = [
            c.Approval(
                id=r.id,
                source_type=r.source_type,
                source_id=r.source_id,
                version=r.source_version,
                owner_id=r.submitted_by,
                status=r.status,
                allowed_actions=(
                    ["approve", "return", "reject"]
                    if r.status == "pending" and r.submitted_by != caller.context.actor_id
                    else []
                ),
                approval_request_id=r.approval_request_id,
            )
            for r in page
        ]
        nxt = (
            encode_cursor(page[-1].created_at.isoformat(), page[-1].id)
            if len(found) > limit
            else None
        )
        return c.ApprovalPage(items=items, next_cursor=nxt)

    async def audit(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        source_id: uuid.UUID,
    ) -> c.AuditPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(PlanningAudit).where(
            PlanningAudit.organization_id == org, PlanningAudit.project_id == project_id
        )
        if source_id:
            stmt = stmt.where(PlanningAudit.source_id == source_id)
        after = decode_cursor(cursor, 2)
        if after:
            try:
                key = (datetime.fromisoformat(after[0]), uuid.UUID(after[1]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            stmt = stmt.where(
                (PlanningAudit.occurred_at < key[0])
                | ((PlanningAudit.occurred_at == key[0]) & (PlanningAudit.id < key[1]))
            )
        rows = list(
            await self.session.scalars(
                stmt.order_by(PlanningAudit.occurred_at.desc(), PlanningAudit.id.desc()).limit(
                    limit + 1
                )
            )
        )
        page = rows[:limit]
        nxt = (
            encode_cursor(page[-1].occurred_at.isoformat(), page[-1].id)
            if len(rows) > limit
            else None
        )
        return c.AuditPage(
            items=[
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
                for r in page
            ],
            next_cursor=nxt,
        )

    # --- exceptions ------------------------------------------------------------------------

    @staticmethod
    def _exception_dto(r: PlanningException) -> c.ExceptionItem:
        return c.ExceptionItem(
            id=r.id,
            project_id=r.project_id,
            version=r.version,
            issue=c.Issue(
                code=r.code,
                message=r.message,
                severity=r.severity,
                field=r.field,
                source_id=r.source_id,
            ),
            owner_id=r.owner_id,
            due_on=r.due_on,
            source_id=r.source_id,
            status=r.status,
        )

    async def exceptions(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        owner_id: uuid.UUID | None,
    ) -> c.ExceptionItemPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(PlanningException).where(
            PlanningException.organization_id == org, PlanningException.project_id == project_id
        )
        if owner_id:
            stmt = stmt.where(PlanningException.owner_id == owner_id)
        after = decode_cursor(cursor, 2)
        if after:
            try:
                key = (datetime.fromisoformat(after[0]), uuid.UUID(after[1]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            stmt = stmt.where(
                (PlanningException.created_at < key[0])
                | ((PlanningException.created_at == key[0]) & (PlanningException.id < key[1]))
            )
        rows = list(
            await self.session.scalars(
                stmt.order_by(
                    PlanningException.created_at.desc(), PlanningException.id.desc()
                ).limit(limit + 1)
            )
        )
        page = rows[:limit]
        nxt = (
            encode_cursor(page[-1].created_at.isoformat(), page[-1].id)
            if len(rows) > limit
            else None
        )
        return c.ExceptionItemPage(items=[self._exception_dto(r) for r in page], next_cursor=nxt)

    async def act_exception(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        exception_id: uuid.UUID,
        body: c.ExceptionAction,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.ExceptionItem]:
            row = await self.session.scalar(
                select(PlanningException)
                .where(
                    PlanningException.id == exception_id,
                    PlanningException.organization_id == org,
                    PlanningException.project_id == project_id,
                )
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("Exception not found.")
            if row.version != body.expected_version:
                raise StaleVersionError
            if body.action == "assign":
                if body.owner_id is None:
                    raise UnprocessableError("Choose who owns this.")
                known = await self.session.scalar(
                    text("SELECT 1 FROM users WHERE id = :u AND organization_id = :o"),
                    {"u": body.owner_id, "o": org},
                )
                if known is None:
                    raise UnprocessableError("The owner is not in this organization.")
                if row.status == "resolved":
                    raise ConflictError("A resolved item is reopened before it is assigned.")
                row.owner_id, row.status = body.owner_id, "assigned"
            elif body.action == "resolve":
                if row.status == "resolved":
                    raise ConflictError("Already resolved.")
                if not body.reason:
                    raise UnprocessableError("Say how this was resolved.")
                row.status, row.resolved_at = "resolved", datetime.now(UTC)
                row.resolved_by = caller.context.actor_id
            else:  # reopen
                if row.status != "resolved":
                    raise ConflictError("Only a resolved item can be reopened.")
                row.status = "assigned" if row.owner_id else "open"
                row.resolved_at = row.resolved_by = None
            row.version += 1
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="planning_exception",
                source_id=row.id,
                source_version=row.version,
                action=body.action,
                reason=body.reason,
                detail={"code": row.code},
            )
            return 200, self._exception_dto(row)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"planning_exception.act.{exception_id}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    # --- configuration -----------------------------------------------------------------------

    async def configuration(self, caller: ModuleCaller, project_id: uuid.UUID) -> c.Configuration:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        row = await self.session.scalar(
            select(PlanningConfiguration).where(
                PlanningConfiguration.organization_id == org,
                PlanningConfiguration.project_id == project_id,
            )
        )
        s = await load_settings(self.session, org, project_id)
        return c.Configuration(
            id=row.id
            if row
            else uuid.uuid5(uuid.NAMESPACE_URL, f"planning-configuration/{project_id}"),
            project_id=project_id,
            version=s.version,
            currency=s.currency,
            reserve=s.reserve,
            default_plan_id=s.default_plan_id,
            due_days=s.due_days,
            grace_days=s.grace_days,
            reminder_rules=[c.Reminder.model_validate(r) for r in s.reminder_rules],
        )

    async def update_configuration(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: c.ConfigurationUpdate,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Configuration]:
            row = await self.session.scalar(
                select(PlanningConfiguration)
                .where(
                    PlanningConfiguration.organization_id == org,
                    PlanningConfiguration.project_id == project_id,
                )
                .with_for_update()
            )
            current = await load_settings(self.session, org, project_id)
            if body.expected_version != current.version:
                raise StaleVersionError
            fields = body.model_fields_set - {"expected_version"}
            plan_id = (
                body.default_plan_id if "default_plan_id" in fields else current.default_plan_id
            )
            if plan_id is not None:
                found = await self.session.scalar(
                    text(
                        "SELECT 1 FROM payment_plans WHERE id = :i AND project_id = :p"
                        " AND organization_id = :o"
                    ),
                    {"i": plan_id, "p": project_id, "o": org},
                )
                if found is None:
                    raise UnprocessableError("The payment plan is not in this project.")
            if row is None:
                row = PlanningConfiguration(organization_id=org, project_id=project_id, version=0)
                self.session.add(row)
            row.currency = body.currency or current.currency
            row.reserve = body.reserve if body.reserve is not None else current.reserve
            row.default_plan_id = plan_id
            row.due_days = body.due_days if body.due_days is not None else current.due_days
            row.grace_days = body.grace_days if body.grace_days is not None else current.grace_days
            row.reminder_rules = (
                [r.model_dump(mode="json") for r in body.reminder_rules]
                if body.reminder_rules is not None
                else current.reminder_rules
            )
            row.version = current.version + 1 if current.saved else 1
            row.updated_by = caller.context.actor_id
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="planning_configuration",
                source_id=row.id,
                source_version=row.version,
                action="updated",
                detail={"currency": row.currency},
            )
            return 200, await self.configuration(caller, project_id)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="planning_configuration.update",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )
