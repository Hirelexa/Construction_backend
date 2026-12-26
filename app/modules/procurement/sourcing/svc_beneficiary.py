# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""P03 bank beneficiaries: a change is a separate proposal with a clean proof, submitted, verified
by someone independent with evidence, and approved by a third person. The account number and
routing code are sealed with the existing field cipher (AES-GCM, rotating keys); a keyed
fingerprint finds the same account elsewhere without revealing it. Nothing readable is stored,
echoed, logged, audited, put in an event or kept in the idempotency record: reads show the
masked label. The previous beneficiary stays approved until the new one is, then it is superseded;
a proposed change is announced so dependent payment proposals are held and stale previews die."""

import re
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.procurement.common.base import Rc5Base, dumped, now
from app.modules.procurement.common.caller import Rc5Caller
from app.modules.procurement.common.errors import (
    ActionForbiddenError,
    DuplicateError,
    HiddenError,
    InvalidTransitionError,
    SelfDecisionError,
)
from app.modules.procurement.common.issues import raise_rc5
from app.modules.procurement.contract import (
    Rc5Beneficiary,
    Rc5BeneficiaryAction,
    Rc5BeneficiaryInput,
)
from app.modules.procurement.sourcing import repository as repo
from app.modules.procurement.sourcing import support as sup
from app.modules.procurement.sourcing.models import ProcurementBeneficiary, ProcurementVendor
from app.modules.procurement.sourcing.svc_base import SourcingBase

PROOF_PURPOSES = ("vendor", "payment")
ACCOUNT_PURPOSE = "procurement.beneficiary.account"
ROUTING_PURPOSE = "procurement.beneficiary.routing"
LINKABLE_VENDOR = ("draft", "submitted", "returned", "approved", "active", "suspended")


def _account(value: str) -> str:
    out = re.sub(r"[\s-]+", "", value).upper()
    if not re.fullmatch(r"[0-9A-Z]{6,34}", out):
        raise UnprocessableError("The account number must be 6 to 34 letters or digits.")
    return out


def _routing(value: str) -> str:
    out = re.sub(r"\s+", "", value).upper()
    if not re.fullmatch(r"[0-9A-Z]{4,20}", out):
        raise UnprocessableError("The routing code must be 4 to 20 letters or digits.")
    return out


def masked(row: ProcurementBeneficiary) -> str:
    return f"****{row.account_last4 or ''}"


def _context(kind: str, row_id: uuid.UUID) -> str:
    return f"{kind}:{row_id}"


class BeneficiaryService(SourcingBase):
    async def _beneficiary(
        self, rc: Rc5Caller, id: uuid.UUID, *, lock: bool = False
    ) -> ProcurementBeneficiary:
        row = await repo.one(
            self.session, ProcurementBeneficiary, rc.organization_id, rc.project_id, id, lock=lock
        )
        if row is None:
            raise HiddenError
        return row

    def _beneficiary_record(self, rc: Rc5Caller, row: ProcurementBeneficiary) -> Rc5Beneficiary:
        return Rc5Beneficiary(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            vendor_id=row.vendor_id,
            masked_account=masked(row),
            bank_name=row.bank_name,
            holder=row.holder,
            proof_id=row.proof_id,
            verified=row.verified,
            actions=self.actions(rc, "beneficiary", row),
        )

    async def _index(
        self, rc: Rc5Caller | None, row: ProcurementBeneficiary, vendor_label: str
    ) -> None:
        await self.index(
            rc,
            kind="beneficiary",
            id=row.id,
            organization_id=row.organization_id,
            project_id=row.project_id,
            reference=row.reference,
            label=f"{vendor_label} {row.bank_name} {masked(row)}",
            status=row.status,
            version=row.version,
            event_on=row.created_at.date(),
            vendor_id=row.vendor_id,
            search=[row.reference, row.holder, row.bank_name, vendor_label],
            created_by=row.created_by,
            submitted_by=row.submitted_by,
            approval_id=row.approval_id,
            previous_id=row.replaces_id,
        )

    async def propose_beneficiary(self, rc: Rc5Caller, body: Rc5BeneficiaryInput, key: str) -> Any:
        cipher = sup.field_cipher()  # refuse before anything is stored when no safe backend exists
        account = _account(body.account_number)
        routing = _routing(body.routing_code)
        fingerprint = cipher.fingerprint(account, ACCOUNT_PURPOSE)
        # the idempotency record keeps a hash of this payload: keyed fingerprints, never the values
        payload = {
            **dumped(body),
            "account_number": fingerprint,
            "routing_code": cipher.fingerprint(routing, ROUTING_PURPOSE),
        }

        async def work() -> Rc5Beneficiary:
            vendor = await repo.one(
                self.session,
                ProcurementVendor,
                rc.organization_id,
                rc.project_id,
                body.vendor_id,
                lock=True,
            )
            if vendor is None:
                raise HiddenError
            if vendor.status not in LINKABLE_VENDOR:
                raise InvalidTransitionError(
                    f"A {vendor.status} supplier cannot take bank details."
                )
            if await repo.open_beneficiary_of(self.session, rc.project_id, vendor.id) is not None:
                raise DuplicateError("A beneficiary change for this supplier is already in review.")
            current = await repo.approved_beneficiary_of(
                self.session, rc.project_id, vendor.id, lock=True
            )
            if (current.id if current else None) != body.replaces_id:
                raise UnprocessableError(
                    "Name the supplier's current approved beneficiary as the one this replaces "
                    "(or none when it has none): a bank target is never replaced silently."
                )
            row_id = uuid.uuid4()
            acc = cipher.encrypt(account, _context(ACCOUNT_PURPOSE, row_id))
            rte = cipher.encrypt(routing, _context(ROUTING_PURPOSE, row_id))
            row = ProcurementBeneficiary(
                id=row_id,
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                vendor_id=vendor.id,
                reference=await self.next_reference(rc, "beneficiary", "BEN"),
                version=1,
                status="draft",
                created_by=rc.actor_id,
                holder=" ".join(body.holder.split()),
                bank_name=" ".join(body.bank_name.split()),
                account_encrypted=acc.data,
                account_key_id=acc.key_id,
                account_fingerprint=fingerprint,
                account_last4=account[-4:],
                routing_encrypted=rte.data,
                routing_key_id=rte.key_id,
                proof_id=body.proof_id,
                replaces_id=body.replaces_id,
                reason=body.reason,
            )
            self.session.add(row)
            await self.session.flush()
            await self.claim(rc, [body.proof_id], PROOF_PURPOSES, "beneficiary", row.id)
            if await repo.shared_account(self.session, rc.organization_id, fingerprint, vendor.id):
                await raise_rc5(
                    self.session,
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    kind="beneficiary",
                    record_id=row.id,
                    code="beneficiary_shared",
                    message="The proposed account is already approved for another supplier.",
                    blocking=False,
                )
            self.audit(
                rc,
                "beneficiary",
                row.id,
                row.version,
                "propose",
                body.reason,
                [
                    ("holder", None, row.holder),
                    ("bank_name", None, row.bank_name),
                    ("account", None, masked(row)),
                ],
            )
            await self._index(rc, row, vendor.legal_name)
            if current is not None:
                await self.emit(
                    rc,
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    event="beneficiary.changed",
                    kind="beneficiary",
                    id=row.id,
                    version=row.version,
                    payload={
                        "vendor_id": str(vendor.id),
                        "beneficiary_id": str(row.id),
                        "replaces_id": str(current.id),
                    },
                )
            return self._beneficiary_record(rc, row)

        return await self.keyed(rc, key, payload, work, status=201)

    async def get_beneficiary(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5Beneficiary:
        return self._beneficiary_record(rc, await self._beneficiary(rc, id))

    async def act_beneficiary(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5BeneficiaryAction, key: str
    ) -> Any:
        rc.require_action("rc5ActBeneficiary", body.action)

        async def work() -> Rc5Beneficiary:
            row = await self._beneficiary(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            self.allowed("beneficiary", row, body.action)
            vendor = await repo.one(
                self.session,
                ProcurementVendor,
                rc.organization_id,
                rc.project_id,
                row.vendor_id,
                lock=True,
            )
            if vendor is None:
                raise HiddenError
            if body.action == "submit":
                if rc.actor_id != row.created_by:
                    raise ActionForbiddenError("Only the person who proposed it can submit it.")
                await self.submit(
                    rc, row, "beneficiary", reference=row.reference, reason=body.reason
                )
                self.audit(
                    rc,
                    "beneficiary",
                    row.id,
                    row.version,
                    "submit",
                    body.reason,
                    [("status", "draft", "submitted")],
                )
            elif body.action == "verify":
                if rc.actor_id in (row.created_by, row.submitted_by):
                    raise SelfDecisionError("The proposer cannot verify their own bank details.")
                if row.verified:
                    raise InvalidTransitionError("These bank details are already verified.")
                if body.verification_evidence_id is None:
                    raise UnprocessableError("Attach the verification evidence.")
                await self.claim(
                    rc, [body.verification_evidence_id], PROOF_PURPOSES, "beneficiary", row.id
                )
                # the version stays: the open approval request is bound to it
                row.verified, row.verified_by, row.verified_at = True, rc.actor_id, now()
                row.verification_evidence_id = body.verification_evidence_id
                self.audit(
                    rc,
                    "beneficiary",
                    row.id,
                    row.version,
                    "verify",
                    body.reason,
                    [("verified", False, True)],
                )
            elif body.action == "approve":
                if not row.verified:
                    raise InvalidTransitionError(
                        "Bank details must be independently verified before approval."
                    )
                if rc.actor_id == row.verified_by:
                    raise SelfDecisionError("The verifier cannot also approve.")
                await self.decide(rc, row, "beneficiary", "approve", body.approval_id, body.reason)
            elif body.action == "reject":
                await self.decide(rc, row, "beneficiary", "reject", body.approval_id, body.reason)
            elif body.action == "suspend":
                row.status, row.version = "suspended", row.version + 1
                if vendor.beneficiary_id == row.id:
                    vendor.beneficiary_id = None
                self.audit(
                    rc,
                    "beneficiary",
                    row.id,
                    row.version,
                    "suspend",
                    body.reason,
                    [("status", "approved", "suspended")],
                )
                await self.emit(
                    rc,
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    event="beneficiary.changed",
                    kind="beneficiary",
                    id=row.id,
                    version=row.version,
                    payload={
                        "vendor_id": str(vendor.id),
                        "beneficiary_id": str(row.id),
                        "suspended": True,
                    },
                )
                await raise_rc5(
                    self.session,
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    kind="beneficiary",
                    record_id=row.id,
                    code="beneficiary_suspended",
                    message="The supplier's bank beneficiary was suspended; payments need a newly approved one.",
                    blocking=True,
                )
            await self.session.flush()
            await self._index(rc, row, vendor.legal_name)
            return self._beneficiary_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)


async def beneficiary_outcome(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    row: Any,
    outcome: str,
    comment: str | None,
) -> None:
    """The final approval of a beneficiary (also when decided from the Action Center): still only
    verified details, never by the verifier; the one it replaces is superseded and the supplier
    now points at the new token."""
    if outcome != "approve:approved":
        return
    b: ProcurementBeneficiary = row
    if not b.verified:
        raise InvalidTransitionError("Bank details must be independently verified before approval.")
    if auth.actor_id is not None and auth.actor_id in (b.verified_by, b.created_by, b.submitted_by):
        raise SelfDecisionError("The proposer and the verifier cannot approve.")
    vendor = await repo.one(
        session, ProcurementVendor, b.organization_id, b.project_id, b.vendor_id, lock=True
    )
    if vendor is None:
        raise HiddenError
    others = [
        x
        for x in await repo.approved_beneficiaries_of(session, b.project_id, b.vendor_id)
        if x.id != b.id
    ]
    for old in others:
        if old.id != b.replaces_id:
            raise InvalidTransitionError(
                "Another beneficiary was approved meanwhile; propose the change again."
            )
        old.status, old.version = "superseded", old.version + 1
    await session.flush()
    b.approved_by, b.approved_at = auth.actor_id, now()
    vendor.beneficiary_id = b.id
    await session.flush()
    base = Rc5Base(session)
    base.write_audit(
        auth, client, b.project_id, "beneficiary", b.id, b.version, "approved", comment
    )
    await base.index(
        None,
        kind="beneficiary",
        id=b.id,
        organization_id=b.organization_id,
        project_id=b.project_id,
        reference=b.reference,
        label=f"{vendor.legal_name} {b.bank_name} {masked(b)}",
        status=b.status,
        version=b.version,
        event_on=b.created_at.date(),
        vendor_id=b.vendor_id,
        search=[b.reference, b.holder, b.bank_name, vendor.legal_name],
        created_by=b.created_by,
        submitted_by=b.submitted_by,
        approval_id=b.approval_id,
        previous_id=b.replaces_id,
    )
    await base.emit(
        None,
        organization_id=b.organization_id,
        project_id=b.project_id,
        event="beneficiary.approved",
        kind="beneficiary",
        id=b.id,
        version=b.version,
        payload={
            "vendor_id": str(b.vendor_id),
            "beneficiary_id": str(b.id),
            "replaces_id": None if b.replaces_id is None else str(b.replaces_id),
        },
    )


__all__ = ["BeneficiaryService", "beneficiary_outcome", "masked"]
