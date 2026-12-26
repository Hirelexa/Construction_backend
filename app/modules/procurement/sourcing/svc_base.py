"""What every sourcing service shares on top of ``Rc5Base``: the immutable revision snapshot, the
preview/create binding, evidence checks, the master lifecycle (submit, decide, cancel, activate,
suspend) and record framing."""

import uuid
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel

from app.core.errors import UnprocessableError
from app.modules.procurement.common import files
from app.modules.procurement.common.base import Rc5Base, now
from app.modules.procurement.common.caller import Rc5Caller, today
from app.modules.procurement.common.errors import (
    ActionForbiddenError,
    HiddenError,
    InvalidTransitionError,
)
from app.modules.procurement.common.registry import KINDS
from app.modules.procurement.contract import Rc5Ref, Rc5Variance
from app.modules.procurement.sourcing.models import ProcurementSourcingRevision
from app.modules.procurement.sourcing.support import NIL, issue

PRIMARY = ("submit", "approve", "return", "reject", "cancel")


class SourcingBase(Rc5Base):
    async def today(self, rc: Rc5Caller) -> date:
        return await today(self.session, rc)

    # --- previews ---------------------------------------------------------------------------------

    @staticmethod
    def payload(
        data: BaseModel | dict[str, Any], existing: tuple[uuid.UUID, int] | None
    ) -> dict[str, Any]:
        """The normalized input a digest binds: the same for the preview and the create/revise."""
        body = data.model_dump(mode="json") if isinstance(data, BaseModel) else data
        return {
            "data": body,
            "existing": None
            if existing is None
            else {"id": str(existing[0]), "version": existing[1]},
        }

    @staticmethod
    def existing_of(ref: Rc5Ref | None, kind: str) -> tuple[uuid.UUID, int] | None:
        if ref is None:
            return None
        if ref.kind != kind:
            raise UnprocessableError(f"The existing reference must be a {kind}.")
        return ref.id, ref.version

    # --- history ----------------------------------------------------------------------------------

    def snapshot(
        self,
        rc: Rc5Caller | None,
        *,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        kind: str,
        record_id: uuid.UUID,
        version: int,
        event: str,
        data: BaseModel | dict[str, Any],
        reason: str | None = None,
        actor_id: uuid.UUID | None = None,
    ) -> None:
        body = data.model_dump(mode="json") if isinstance(data, BaseModel) else data
        self.session.add(
            ProcurementSourcingRevision(
                organization_id=organization_id,
                project_id=project_id,
                kind=kind,
                record_id=record_id,
                version=version,
                event=event[:16],
                data=body,
                reason=(reason or None) and reason[:1000],
                actor_id=actor_id or (rc.actor_id if rc else None),
            )
        )

    # --- evidence ---------------------------------------------------------------------------------

    async def evidence_issues(
        self,
        rc: Rc5Caller,
        file_ids: list[uuid.UUID],
        purposes: tuple[str, ...],
        *,
        kind: str,
        record_id: uuid.UUID | None,
        required: bool = False,
        what: str = "evidence",
    ) -> list[Rc5Variance]:
        """Read-only checks for a preview (the create claims the files under lock)."""
        out: list[Rc5Variance] = []
        if required and not file_ids:
            out.append(issue("evidence_required", f"Attach clean {what}."))
        if len(set(file_ids)) != len(file_ids):
            out.append(issue("evidence_repeated", "A file is attached twice."))
        allowed = {files.stored_purpose(p) for p in purposes}
        for fid in dict.fromkeys(file_ids):
            try:
                row = await files.load(self.session, rc, fid)
            except HiddenError:
                out.append(issue("evidence_missing", "A file is not available here.", observed=fid))
                continue
            if row.purpose not in allowed:
                out.append(
                    issue(
                        "evidence_purpose", "A file was uploaded for another purpose.", observed=fid
                    )
                )
            elif row.scan_status != "clean":
                out.append(
                    issue(
                        "evidence_unscanned", "A file has not passed the virus scan.", observed=fid
                    )
                )
            elif row.resource_id is not None and (row.resource_type, row.resource_id) != (
                f"procurement_{kind}",
                record_id,
            ):
                out.append(
                    issue(
                        "evidence_attached", "A file is attached to another record.", observed=fid
                    )
                )
        return out

    async def claim(
        self,
        rc: Rc5Caller,
        file_ids: list[uuid.UUID],
        purposes: tuple[str, ...],
        kind: str,
        record_id: uuid.UUID,
    ) -> None:
        await files.claim_evidence(
            self.session, rc, file_ids, purposes=purposes, kind=kind, record_id=record_id
        )

    # --- lifecycle --------------------------------------------------------------------------------

    @staticmethod
    def author(row: Any) -> uuid.UUID:
        """Records always name their author; a removed account leaves the nil id, never a guess."""
        return row.created_by or NIL

    def actions(self, rc: Rc5Caller, kind: str, row: Any) -> list[str]:
        return self.actions_for(
            rc,
            kind,
            row.status,
            created_by=row.created_by,
            submitted_by=getattr(row, "submitted_by", None),
        )

    @staticmethod
    def allowed(kind: str, row: Any, action: str) -> None:
        if action not in KINDS[kind].transitions.get(row.status, ()):
            raise InvalidTransitionError(f"A {row.status} record cannot be sent '{action}'.")

    @staticmethod
    def independent(rc: Rc5Caller, row: Any, what: str) -> None:
        """Preparation and activation (or issue) are kept apart."""
        if rc.actor_id in (row.created_by, getattr(row, "submitted_by", None)):
            raise ActionForbiddenError(f"Someone other than its preparer must {what} it.")

    async def lifecycle(
        self,
        rc: Rc5Caller,
        row: Any,
        kind: str,
        action: str,
        reason: str,
        approval_id: uuid.UUID | None,
        *,
        amount: Any = None,
        department_id: uuid.UUID | None = None,
        before_submit: Callable[[], Awaitable[None]] | None = None,
    ) -> str:
        """submit / approve / return / reject / cancel through the shared approval layer. Returns
        the outcome (``submitted``, ``approved``, ``pending``, ``returned``, ``rejected``,
        ``cancelled``)."""
        if action == "submit":
            if before_submit is not None:
                await before_submit()
            await self.submit(
                rc,
                row,
                kind,
                reference=row.reference,
                reason=reason,
                amount=amount,
                department_id=department_id,
            )
            self.audit(
                rc,
                kind,
                row.id,
                row.version,
                "submit",
                reason,
                [("status", None, "submitted")],
                amount=amount,
            )
            return "submitted"
        if action in ("approve", "return", "reject"):
            return await self.decide(rc, row, kind, action, approval_id, reason)
        if action == "cancel":
            await self.cancel_draft(rc, row, kind, reason)
            return "cancelled"
        raise InvalidTransitionError

    def activate(self, rc: Rc5Caller, row: Any, kind: str, reason: str) -> None:
        before = row.status
        self.independent(rc, row, "activate")
        row.status = "active"
        row.version += 1
        if hasattr(row, "activated_by"):
            row.activated_by = rc.actor_id
        if hasattr(row, "activated_at"):
            row.activated_at = now()
        self.audit(
            rc, kind, row.id, row.version, "activate", reason, [("status", before, "active")]
        )

    def suspend(self, rc: Rc5Caller, row: Any, kind: str, reason: str) -> None:
        before = row.status
        row.status = "suspended"
        row.version += 1
        self.audit(
            rc, kind, row.id, row.version, "suspend", reason, [("status", before, "suspended")]
        )

    @staticmethod
    def stamp(row: Any) -> datetime:
        return row.updated_at or now()


__all__ = ["PRIMARY", "SourcingBase"]
