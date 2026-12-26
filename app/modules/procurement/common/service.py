# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""The shared RC5 reads and files: context, lookups, the generic document register, the dashboard and
evidence upload/read/download (P01 and every screen's frame).

Every generic read goes through the owning domain's view grant (the kind's ``view_key``), the project
and the caller's departments before any filter, count or total: a limited reader sees a document only
if every department it holds is theirs, and totals are recomputed from the visible rows only.
"""

import hashlib
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from fastapi import UploadFile
from fastapi.responses import Response
from sqlalchemy import Select, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.files import FileStorage
from app.modules.planhub.models import PlanningException, PlanningFile
from app.modules.procurement.common import files as rc5_files
from app.modules.procurement.common import rc4, registry
from app.modules.procurement.common.base import Rc5Base, Stored
from app.modules.procurement.common.caller import Rc5Caller, today
from app.modules.procurement.common.errors import ActionForbiddenError, HiddenError
from app.modules.procurement.common.models import (
    ProcurementApproval,
    ProcurementDocument,
    ProcurementObligationEvent,
)
from app.modules.procurement.common.money import ZERO, m, m_or_none
from app.modules.procurement.contract import (
    Rc5Context,
    Rc5Dashboard,
    Rc5Department,
    Rc5Evidence,
    Rc5Feed,
    Rc5Option,
    Rc5OptionPage,
    Rc5Summary,
    Rc5SummaryPage,
)

# Lookups the shared layer answers from existing registers (id and label only). Each needs a grant.
SHARED_OPTIONS: dict[str, tuple[tuple[str, ...], str]] = {
    "department": (
        ("procurement_access:view",),
        "SELECT id, name AS label, name AS code, 1 AS version, is_active AS active FROM departments"
        " WHERE organization_id = :o",
    ),
    "cost_center": (
        (
            "procurement_request:edit",
            "procurement_order:edit",
            "procurement_invoice:edit",
            "procurement_setup:view",
        ),
        "SELECT id, (code || ' ' || name) AS label, code, 1 AS version, true AS active FROM cost_codes"
        " WHERE organization_id = :o AND project_id = :p AND parent_id IS NULL",
    ),
    "cost_code": (
        (
            "procurement_request:edit",
            "procurement_order:edit",
            "procurement_invoice:edit",
            "procurement_setup:view",
        ),
        "SELECT id, (code || ' ' || name) AS label, code, 1 AS version, true AS active FROM cost_codes"
        " WHERE organization_id = :o AND project_id = :p AND parent_id IS NOT NULL",
    ),
    "wbs": (
        ("procurement_request:edit", "procurement_order:edit", "procurement_setup:view"),
        "SELECT id, (wbs_code || ' ' || name) AS label, wbs_code AS code, 1 AS version,"
        " (status <> 'cancelled') AS active FROM wbs_packages WHERE organization_id = :o AND project_id = :p",
    ),
    "budget_plan": (
        (
            "procurement_request:edit",
            "procurement_order:edit",
            "procurement_invoice:edit",
            "procurement_setup:view",
        ),
        "SELECT id, name AS label, to_char(fiscal_start, 'YYYY-MM') AS code, version,"
        " (status = 'active') AS active FROM fpna_plans WHERE organization_id = :o AND project_id = :p"
        " AND status IN ('active', 'approved')",
    ),
    "budget_line": (
        (
            "procurement_request:edit",
            "procurement_order:edit",
            "procurement_invoice:edit",
            "procurement_setup:view",
        ),
        "SELECT l.key AS id, (c.code || ' ' || c.name) AS label, c.code, p.version, (p.status = 'active') AS active,"
        " l.department_id FROM fpna_plan_lines l JOIN fpna_plans p ON p.id = l.plan_id"
        " JOIN cost_codes c ON c.id = l.category_id AND c.organization_id = l.organization_id"
        " WHERE l.organization_id = :o AND l.project_id = :p AND p.status IN ('active', 'approved')",
    ),
    "bank_account": (
        ("procurement_payment:edit", "procurement_settle:edit"),
        "SELECT id, (name || ' ****' || account_last4) AS label, account_last4 AS code, 1 AS version,"
        " is_active AS active FROM bank_accounts WHERE organization_id = :o AND project_id = :p",
    ),
    "workflow": (
        ("procurement_setup:view",),
        "SELECT id, name AS label, subject_type AS code, 1 AS version, (status = 'active') AS active"
        " FROM approval_workflows WHERE organization_id = :o AND project_id = :p"
        " AND subject_type LIKE 'procurement_%'",
    ),
    "user": (
        (
            "procurement_setup:edit",
            "procurement_exception:act",
            "procurement_order:edit",
            "procurement_catalogue:edit",
        ),
        "SELECT u.id, u.name AS label, u.name AS code, 1 AS version, (u.status = 'active') AS active"
        " FROM users u JOIN project_memberships pm ON pm.account_id = u.account_id"
        " AND pm.organization_id = u.organization_id AND pm.project_id = :p AND pm.status = 'active'"
        " WHERE u.organization_id = :o",
    ),
}
# No BOQ line register exists in this ERP: the lookup answers empty rather than inventing lines.
UNAVAILABLE_OPTIONS = frozenset({"boq_line"})


def _end_of(day: date) -> datetime:
    from datetime import UTC

    return datetime.combine(day + timedelta(days=1), time.min, tzinfo=UTC)


class CommonService(Rc5Base):
    def __init__(self, session: AsyncSession, storage: FileStorage) -> None:
        super().__init__(session)
        self.storage = storage

    # --- context ----------------------------------------------------------------------------------

    async def _departments(self, rc: Rc5Caller) -> list[Rc5Department]:
        if rc.departments is not None and not rc.departments:
            return []
        stmt = "SELECT id, name FROM departments WHERE organization_id = :o AND is_active"
        params: dict[str, Any] = {"o": rc.organization_id}
        if rc.departments is not None:
            stmt += " AND id = ANY(:ids)"
            params["ids"] = list(rc.departments)
        rows = await self.session.execute(text(stmt + " ORDER BY name, id LIMIT 500"), params)
        return [Rc5Department(id=r.id, label=r.name) for r in rows]

    async def _feeds(self, rc: Rc5Caller) -> list[Rc5Feed]:
        feeds = [Rc5Feed(name="documents", state="complete", reason=None, updated_at=None)]
        last = await self.session.scalar(
            select(func.max(ProcurementObligationEvent.created_at)).where(
                ProcurementObligationEvent.project_id == rc.project_id
            )
        )
        feeds.append(Rc5Feed(name="obligations", state="complete", reason=None, updated_at=last))
        if rc.can("fpna_cash:view") or rc.can("procurement_settle:view"):
            feeds.append(
                Rc5Feed(name="bank_matches", state="complete", reason=None, updated_at=None)
            )
        else:
            feeds.append(
                Rc5Feed(
                    name="bank_matches",
                    state="unavailable",
                    reason="Bank history needs the settlement or cash view grant.",
                    updated_at=None,
                )
            )
        stale = await self.session.scalar(
            text(
                "SELECT max(created_at) FROM fpna_jobs WHERE project_id = :p AND organization_id = :o"
                " AND status IN ('queued', 'running')"
            ),
            {"p": rc.project_id, "o": rc.organization_id},
        )
        feeds.append(
            Rc5Feed(
                name="forecast",
                state="stale" if stale is not None else "complete",
                reason="A forecast run is queued for newer procurement figures." if stale else None,
                updated_at=stale,
            )
        )
        return feeds

    async def get_context(self, rc: Rc5Caller) -> Rc5Context:
        zone = await self.session.scalar(
            text("SELECT timezone FROM projects WHERE id = :p AND organization_id = :o"),
            {"p": rc.project_id, "o": rc.organization_id},
        )
        policy_id = None
        if rc.can("procurement_setup:view"):
            from app.modules.procurement.sourcing.interface import effective_policy

            found = await effective_policy(
                self.session, rc.organization_id, rc.project_id, await today(self.session, rc)
            )
            policy_id = found.id if found else None
        keys = sorted(k for k in rc.caller.permissions if k.startswith("procurement_"))
        return Rc5Context(
            project_id=rc.project_id,
            currency="INR",
            timezone=str(zone or "Asia/Kolkata"),
            permissions=keys,
            locked_through=await rc4.locked_through(self.session, rc.project_id),
            policy_id=policy_id,
            feeds=await self._feeds(rc),
            department_scope=rc.scope_state,
            departments=await self._departments(rc),
            can_view_automation=any(
                rc.can(k)
                for k in ("fpna_automation:view", "fpna_automation:run", "fpna_automation:manage")
            ),
            can_run_automation=any(
                rc.can(k) for k in ("fpna_automation:run", "fpna_automation:manage")
            ),
        )

    # --- lookups ----------------------------------------------------------------------------------

    async def list_options(
        self,
        rc: Rc5Caller,
        *,
        kind: str,
        search: str | None = None,
        parent_id: uuid.UUID | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc5OptionPage:
        if kind in registry.OPTIONS:
            view_key, source = registry.OPTIONS[kind]
            rc.require(view_key)
            items, nxt = await source(self.session, rc, search, parent_id, cursor, limit)
            return Rc5OptionPage(items=items, next_cursor=nxt)
        if kind in UNAVAILABLE_OPTIONS:
            return Rc5OptionPage(items=[], next_cursor=None)
        if kind not in SHARED_OPTIONS:
            raise HiddenError
        keys, sql = SHARED_OPTIONS[kind]
        if not any(rc.can(k) for k in keys):
            raise ActionForbiddenError
        params: dict[str, Any] = {"o": rc.organization_id, "p": rc.project_id, "n": limit + 1}
        where = []
        if kind in ("department", "budget_line") and rc.departments is not None:
            where.append(("id" if kind == "department" else "department_id") + " = ANY(:ds)")
            params["ds"] = list(rc.departments)
        if kind == "budget_line" and parent_id is not None:
            where.append("plan_id = :parent")
            sql = sql.replace("SELECT l.key AS id", "SELECT l.key AS id, l.plan_id")
            params["parent"] = parent_id
        if search:
            where.append("lower(label) LIKE :s")
            params["s"] = f"%{search.lower()}%"
        after = self.after(cursor, rc, f"opt:{kind}")
        if after:
            where.append("(label, id) > (:al, :ai)")
            params["al"], params["ai"] = after
        # Only fixed fragments from SHARED_OPTIONS and this method are joined; values are bound.
        stmt = f"SELECT * FROM ({sql}) x" + (" WHERE " + " AND ".join(where) if where else "")  # noqa: S608
        rows = (
            await self.session.execute(text(stmt + " ORDER BY label, id LIMIT :n"), params)
        ).all()
        items = [
            Rc5Option(
                id=r.id,
                label=(r.label or "-")[:500],
                code=(r.code or "-")[:500],
                version=max(1, int(r.version or 1)),
                active=bool(r.active),
            )
            for r in rows[:limit]
        ]
        nxt = (
            self.cursor(rc, f"opt:{kind}", rows[limit - 1].label, rows[limit - 1].id)
            if len(rows) > limit
            else None
        )
        return Rc5OptionPage(items=items, next_cursor=nxt)

    # --- documents --------------------------------------------------------------------------------

    def visible_documents(self, rc: Rc5Caller, kind: str) -> Select[Any]:
        """The index rows of one kind a caller may see: the kind's own view grant first, then the
        project and the departments (a row is visible only if all its departments are the caller's)."""
        spec = registry.KINDS.get(kind)
        if spec is None:
            raise HiddenError
        rc.require(spec.view_key)
        stmt = select(ProcurementDocument).where(
            ProcurementDocument.organization_id == rc.organization_id,
            ProcurementDocument.project_id == rc.project_id,
            ProcurementDocument.kind == kind,
        )
        if rc.departments is not None:
            stmt = stmt.where(
                ProcurementDocument.department_ids.contained_by(sorted(rc.departments))
            )
        return stmt

    def summary(self, rc: Rc5Caller, d: ProcurementDocument) -> Rc5Summary:
        return Rc5Summary(
            reference=d.reference,
            kind=d.kind,
            id=d.id,
            version=d.version,
            status=d.status,
            label=d.label,
            event_on=d.event_on,
            vendor_id=d.vendor_id,
            amount=m_or_none(d.amount),
            open=m_or_none(d.open_amount),
            due_on=d.due_on,
            actions=self.actions_for(
                rc, d.kind, d.status, created_by=d.created_by, submitted_by=d.submitted_by
            ),
        )

    async def list_documents(
        self,
        rc: Rc5Caller,
        *,
        kind: str,
        status: str | None = None,
        search: str | None = None,
        start: date | None = None,
        end: date | None = None,
        vendor_id: uuid.UUID | None = None,
        source_id: uuid.UUID | None = None,
        item_id: uuid.UUID | None = None,
        store_id: uuid.UUID | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc5SummaryPage:
        stmt = self.visible_documents(rc, kind)
        if status:
            stmt = stmt.where(ProcurementDocument.status == status)
        if search:
            needle = f"%{search.lower()}%"
            stmt = stmt.where(
                or_(
                    ProcurementDocument.search_text.like(needle),
                    func.lower(ProcurementDocument.reference).like(needle),
                    func.lower(ProcurementDocument.label).like(needle),
                )
            )
        if start:
            stmt = stmt.where(ProcurementDocument.event_on >= start)
        if end:
            stmt = stmt.where(ProcurementDocument.event_on <= end)
        if vendor_id:
            stmt = stmt.where(ProcurementDocument.vendor_id == vendor_id)
        if source_id:
            stmt = stmt.where(
                or_(
                    ProcurementDocument.source_ids.contains([source_id]),
                    ProcurementDocument.id == source_id,
                )
            )
        if item_id:
            stmt = stmt.where(ProcurementDocument.item_ids.contains([item_id]))
        if store_id:
            stmt = stmt.where(ProcurementDocument.store_ids.contains([store_id]))
        after = self.after(cursor, rc, f"doc:{kind}")
        parsed = (date.fromisoformat(after[0]), after[1]) if after else None
        stmt = self.newest_first(
            stmt, ProcurementDocument.event_on, ProcurementDocument.id, parsed, limit
        )
        rows = list(await self.session.scalars(stmt))
        nxt = (
            self.cursor(rc, f"doc:{kind}", rows[limit - 1].event_on.isoformat(), rows[limit - 1].id)
            if len(rows) > limit
            else None
        )
        return Rc5SummaryPage(items=[self.summary(rc, d) for d in rows[:limit]], next_cursor=nxt)

    # --- dashboard --------------------------------------------------------------------------------

    async def _obligation_totals(
        self, rc: Rc5Caller, as_of: date, vendor_id: uuid.UUID | None
    ) -> dict[str, Decimal]:
        """Each obligation portion as it stood at the end of ``as_of`` (its last event by then),
        restricted to the visible departments; summed once per portion."""
        params: dict[str, Any] = {
            "p": rc.project_id,
            "o": rc.organization_id,
            "cut": _end_of(as_of),
        }
        where = ["e.project_id = :p", "e.organization_id = :o", "e.created_at < :cut"]
        if vendor_id is not None:
            where.append("ob.vendor_id = :v")
            params["v"] = vendor_id
        if rc.departments is not None:
            where.append("ob.department_id = ANY(:ds)")
            params["ds"] = list(rc.departments)
        rows = await self.session.execute(
            text(
                # fixed fragments only (built above); every value is a bound parameter
                "SELECT DISTINCT ON (e.obligation_id) e.after FROM procurement_obligation_events e"  # noqa: S608
                " JOIN procurement_obligations ob ON ob.id = e.obligation_id"
                f" WHERE {' AND '.join(where)} ORDER BY e.obligation_id, e.version DESC"
            ),
            params,
        )
        totals = {k: ZERO for k in ("earmarked", "committed", "unbilled")}
        for (after,) in rows:
            if after.get("closed"):
                continue
            for k in totals:
                totals[k] += Decimal(after.get(k) or 0)
        return totals

    async def get_dashboard(
        self, rc: Rc5Caller, *, as_of: date, vendor_id: uuid.UUID | None = None
    ) -> Rc5Dashboard:
        feeds = await self._feeds(rc)
        if rc.scope_state == "none":
            feeds.append(
                Rc5Feed(
                    name="departments",
                    state="unavailable",
                    reason="No department is assigned to you on this project.",
                    updated_at=None,
                )
            )
        totals = await self._obligation_totals(rc, as_of, vendor_id)
        outstanding = overdue = advances = retention = ZERO
        if rc.can("procurement_ap:view") and registry.domain_present("payables"):
            from app.modules.procurement.payables.interface import ap_position  # type: ignore[import-not-found]  # isolated until that domain lands

            pos = await ap_position(
                self.session,
                rc.organization_id,
                rc.project_id,
                as_of,
                vendor_id=vendor_id,
                departments=rc.departments,
            )
            outstanding, overdue, advances, retention = (
                pos.outstanding,
                pos.overdue,
                pos.advances,
                pos.retention,
            )
            feeds += [Rc5Feed(name=n, state=s, reason=r, updated_at=None) for n, s, r in pos.feeds]
        else:
            feeds.append(
                Rc5Feed(
                    name="payables",
                    state="unavailable",
                    reason=(
                        "Payables need the AP view grant."
                        if not rc.can("procurement_ap:view")
                        else "The payables domain is not available in this build yet."
                    ),
                    updated_at=None,
                )
            )
        pending = 0
        if rc.can("procurement_approval:view"):
            pending = int(
                await self.session.scalar(
                    select(func.count(ProcurementApproval.id)).where(
                        ProcurementApproval.project_id == rc.project_id,
                        ProcurementApproval.organization_id == rc.organization_id,
                        ProcurementApproval.state == "pending",
                        ProcurementApproval.created_at < _end_of(as_of),
                        *(
                            ()
                            if rc.departments is None
                            else (
                                or_(
                                    ProcurementApproval.department_id.is_(None),
                                    ProcurementApproval.department_id.in_(sorted(rc.departments)),
                                ),
                            )
                        ),
                    )
                )
                or 0
            )
        issues = 0
        if rc.can("procurement_exception:view"):
            issues = int(
                await self.session.scalar(
                    select(func.count(PlanningException.id)).where(
                        PlanningException.project_id == rc.project_id,
                        PlanningException.organization_id == rc.organization_id,
                        PlanningException.source_type.like("procurement_%"),
                        PlanningException.status != "resolved",
                    )
                )
                or 0
            )
        return Rc5Dashboard(
            as_of=as_of,
            requested=m(totals["earmarked"]),
            committed=m(totals["committed"]),
            received_unbilled=m(totals["unbilled"]),
            overdue=m(overdue),
            outstanding=m(outstanding),
            advances=m(advances),
            retention=m(retention),
            pending_approvals=pending,
            exceptions=issues,
            feeds=feeds,
        )

    # --- files ------------------------------------------------------------------------------------

    async def upload_file(self, rc: Rc5Caller, purpose: str, file: UploadFile, key: str) -> Stored:
        raw, media = await rc5_files.read_upload(file)
        payload = {
            "purpose": purpose,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "name": file.filename,
        }

        async def work() -> Rc5Evidence:
            row = await rc5_files.save(
                self.session, self.storage, rc, raw, media, file.filename, purpose
            )
            return rc5_files.evidence(row)

        return await self.keyed(rc, key, payload, work, status=201)

    async def _readable(self, rc: Rc5Caller, row: PlanningFile) -> None:
        """The uploader until the file is attached; afterwards whoever may read the record. A saved
        report is judged by its export task, again on every read (scope, grant, expiry)."""
        if row.purpose == "rc5_export":
            if not registry.domain_present("insight"):
                raise HiddenError
            from app.modules.procurement.insight.interface import export_file_readable  # type: ignore[import-not-found]  # isolated until that domain lands

            if not await export_file_readable(self.session, rc, row.id):
                raise HiddenError
            return
        if row.resource_id is None:
            if row.uploaded_by != rc.actor_id:
                raise HiddenError
            return
        kind = (row.resource_type or "").removeprefix("procurement_")
        if kind not in registry.KINDS:
            raise HiddenError
        doc = await self.session.scalar(
            self.visible_documents(rc, kind).where(ProcurementDocument.id == row.resource_id)
        )
        if doc is None:
            raise HiddenError

    async def get_file(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5Evidence:
        row = await rc5_files.load(self.session, rc, id)
        await self._readable(rc, row)
        return rc5_files.evidence(row)

    async def download_file(self, rc: Rc5Caller, id: uuid.UUID) -> Response:
        row = await rc5_files.load(self.session, rc, id)
        await self._readable(rc, row)
        if row.scan_status != "clean":
            from app.core.errors import ConflictError

            raise ConflictError("The file has not passed the virus scan.")
        buffer = bytearray()
        async for chunk in self.storage.stream(row.storage_key):
            buffer += chunk
        return rc5_files.download(row, bytes(buffer))


__all__ = ["CommonService"]
