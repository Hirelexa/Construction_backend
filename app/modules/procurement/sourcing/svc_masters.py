# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""P02 to P04 masters: purchasing policy, suppliers, reference data, items and stores.

Suppliers: the organization-wide party (normalized code and registration unique per organization)
is reused when the same supplier serves another project, through this project's own link record.
Every master is prepared, submitted, decided by someone independent, then activated by someone
other than its preparer; a revision of an approved or active master sends it back through review
(nothing downstream can use it meanwhile). A revision of an active policy is a new record that
supersedes it on activation, so the dated history of policies stays intact.
"""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.procurement.common.base import Rc5Base, dumped
from app.modules.procurement.common.caller import Rc5Caller
from app.modules.procurement.common.errors import (
    DuplicateError,
    HiddenError,
    InvalidTransitionError,
)
from app.modules.procurement.common.money import dec, m, qty
from app.modules.procurement.contract import (
    Rc5Item,
    Rc5ItemAction,
    Rc5ItemCheck,
    Rc5ItemCreate,
    Rc5ItemEdit,
    Rc5ItemRecord,
    Rc5Policy,
    Rc5PolicyAction,
    Rc5PolicyCheck,
    Rc5PolicyCreate,
    Rc5PolicyEdit,
    Rc5PolicyRecord,
    Rc5Preview,
    Rc5Register,
    Rc5RegisterRow,
    Rc5RegisterRowPage,
    Rc5RegisterUpdate,
    Rc5Store,
    Rc5StoreAction,
    Rc5StoreCheck,
    Rc5StoreCreate,
    Rc5StoreEdit,
    Rc5StoreRecord,
    Rc5Variance,
    Rc5Vendor,
    Rc5VendorAction,
    Rc5VendorCheck,
    Rc5VendorCreate,
    Rc5VendorEdit,
    Rc5VendorRecord,
)
from app.modules.procurement.sourcing import repository as repo
from app.modules.procurement.sourcing import support as sup
from app.modules.procurement.sourcing.models import (
    ProcurementItem,
    ProcurementPolicy,
    ProcurementReference,
    ProcurementReferenceVersion,
    ProcurementStore,
    ProcurementVendor,
    ProcurementVendorAlias,
    ProcurementVendorParty,
)
from app.modules.procurement.sourcing.svc_base import SourcingBase
from app.modules.projects.interface import accounts_with_access

EDITABLE = ("draft", "returned")
REOPENABLE = ("approved", "active", "suspended")
VENDOR_PURPOSES = ("vendor",)


def _policy_data(row: ProcurementPolicy) -> Rc5Policy:
    return Rc5Policy(
        effective_on=row.effective_on,
        quote_minimum=row.quote_minimum,
        require_qc=row.require_qc,
        allow_direct=row.allow_direct,
        allow_non_po=row.allow_non_po,
        price_tolerance=sup.fraction(row.price_tolerance),
        quantity_tolerance=sup.fraction(row.quantity_tolerance),
        min_approval=m(row.min_approval),
        reminder_days=row.reminder_days,
        workflow_ids=list(row.workflow_ids),
        currency="INR",
    )


def _vendor_data(row: ProcurementVendor) -> Rc5Vendor:
    return Rc5Vendor(
        legal_name=row.legal_name,
        code=row.code,
        classification=row.classification,
        contact=row.contact,
        email=row.email,
        phone=row.phone,
        address=row.address,
        tax_registration=row.tax_registration,
        payment_days=row.payment_days,
        beneficiary_token=row.beneficiary_id,
        evidence=list(row.evidence or []),
    )


def _item_data(row: ProcurementItem) -> Rc5Item:
    return Rc5Item(
        code=row.code,
        name=row.name,
        kind=row.nature,
        category_id=row.category_id,
        unit=row.unit,
        specification=row.specification,
        reorder_level=qty(row.reorder_level),
        inspection_required=row.inspection_required,
        tax_code=row.tax_code,
    )


def _store_data(row: ProcurementStore) -> Rc5Store:
    return Rc5Store(
        code=row.code, name=row.name, location=row.location, custodian_id=row.custodian_id
    )


def _vendor_clean(d: Rc5Vendor) -> Rc5Vendor:
    return d.model_copy(
        update={
            "legal_name": sup.clean(d.legal_name) or d.legal_name,
            "code": sup.clean(d.code) or d.code,
            "tax_registration": sup.clean(d.tax_registration),
            "email": d.email.strip().lower(),
            "evidence": list(dict.fromkeys(d.evidence)),
        }
    )


def _register_row(row: ProcurementReference) -> Rc5RegisterRow:
    return Rc5RegisterRow(
        id=row.id,
        version=row.version,
        active=row.active,
        data=Rc5Register(
            kind=row.kind,
            code=row.code,
            label=row.label,
            external_reference=row.external_reference,
            rate=None if row.rate is None else sup.fraction(row.rate),
        ),
    )


class MastersService(SourcingBase):
    # ==== P02 policy ==============================================================================

    async def _policy(
        self, rc: Rc5Caller, id: uuid.UUID, *, lock: bool = False
    ) -> ProcurementPolicy:
        row = await repo.one(
            self.session, ProcurementPolicy, rc.organization_id, rc.project_id, id, lock=lock
        )
        if row is None:
            raise HiddenError
        return row

    async def _policy_checks(
        self, rc: Rc5Caller, data: Rc5Policy, row: ProcurementPolicy | None
    ) -> tuple[list[Rc5Variance], dict[str, Any]]:
        issues: list[Rc5Variance] = []
        if dec(data.min_approval) < 0:
            issues.append(sup.issue("min_approval", "The approval threshold cannot be negative."))
        if data.effective_on < await self.today(rc):
            issues.append(
                sup.issue(
                    "backdated",
                    "A policy cannot take effect before today; decisions already made "
                    "keep the policy they were made under.",
                )
            )
        issues += await sup.workflow_issues(
            self.session, rc.organization_id, rc.project_id, list(data.workflow_ids)
        )
        if row is not None and row.status not in (*EDITABLE, *REOPENABLE):
            issues.append(sup.issue("not_editable", f"A {row.status} policy cannot be revised."))
        return issues, {"previous": None if row is None else [str(row.id), row.version]}

    async def _policy_record(
        self, rc: Rc5Caller, row: ProcurementPolicy, issues: list[Rc5Variance] | None = None
    ) -> Rc5PolicyRecord:
        await self.session.flush()
        return Rc5PolicyRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=_policy_data(row),
            created_by=self.author(row),
            updated_at=self.stamp(row),
            amounts=None,
            actions=self.actions(rc, "policy", row),
            issues=issues or [],
            previous_id=row.previous_id,
        )

    async def _index_policy(self, rc: Rc5Caller | None, row: ProcurementPolicy) -> None:
        await self.index(
            rc,
            kind="policy",
            id=row.id,
            organization_id=row.organization_id,
            project_id=row.project_id,
            reference=row.reference,
            label=f"Purchasing policy from {row.effective_on.isoformat()}",
            status=row.status,
            version=row.version,
            event_on=row.effective_on,
            search=[row.reference],
            created_by=row.created_by,
            submitted_by=row.submitted_by,
            approval_id=row.approval_id,
            previous_id=row.previous_id,
        )

    @staticmethod
    def _apply_policy(row: ProcurementPolicy, d: Rc5Policy) -> None:
        row.effective_on, row.quote_minimum = d.effective_on, d.quote_minimum
        row.require_qc, row.allow_direct, row.allow_non_po = (
            d.require_qc,
            d.allow_direct,
            d.allow_non_po,
        )
        row.price_tolerance, row.quantity_tolerance = (
            dec(d.price_tolerance),
            dec(d.quantity_tolerance),
        )
        row.min_approval, row.reminder_days = dec(d.min_approval), d.reminder_days
        row.workflow_ids = list(dict.fromkeys(d.workflow_ids))

    async def preview_policy(self, rc: Rc5Caller, body: Rc5PolicyCheck, key: str) -> Any:
        async def work() -> Rc5Preview:
            existing = self.existing_of(body.existing, "policy")
            row = None
            if existing is not None:
                row = await self._policy(rc, existing[0])
                self.check_version(row, existing[1])
            issues, bind = await self._policy_checks(rc, body.data, row)
            digest, expires = await self.new_preview(
                rc, "policy", self.payload(body.data, existing), bind
            )
            return Rc5Preview(
                digest=digest,
                expires_at=expires,
                amounts=None,
                impact=[],
                issues=issues,
                authority_changes=[],
            )

        return await self.keyed(rc, key, dumped(body), work)

    async def create_policy(self, rc: Rc5Caller, body: Rc5PolicyCreate, key: str) -> Any:
        async def work() -> Rc5PolicyRecord:
            issues, bind = await self._policy_checks(rc, body.data, None)
            await self.use_preview(rc, "policy", self.payload(body.data, None), body.digest, bind)
            sup.refuse_blocking(issues)
            row = ProcurementPolicy(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                reference=await self.next_reference(rc, "policy", "POL"),
                status="draft",
                version=1,
                created_by=rc.actor_id,
            )
            self._apply_policy(row, body.data)
            self.session.add(row)
            await self.session.flush()
            await self._after_policy(rc, row, "create", None)
            return await self._policy_record(rc, row, issues)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def _after_policy(
        self, rc: Rc5Caller, row: ProcurementPolicy, event: str, reason: str | None
    ) -> None:
        self.snapshot(
            rc,
            organization_id=row.organization_id,
            project_id=row.project_id,
            kind="policy",
            record_id=row.id,
            version=row.version,
            event=event,
            data=_policy_data(row),
            reason=reason,
        )
        await self._index_policy(rc, row)
        self.audit(rc, "policy", row.id, row.version, event, reason, [("status", None, row.status)])

    async def get_policy(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5PolicyRecord:
        return await self._policy_record(rc, await self._policy(rc, id))

    async def revise_policy(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5PolicyEdit, key: str
    ) -> Any:
        async def work() -> Rc5PolicyRecord:
            row = await self._policy(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            issues, bind = await self._policy_checks(rc, body.data, row)
            await self.use_preview(
                rc,
                "policy",
                self.payload(body.data, (row.id, body.expected_version)),
                body.digest,
                bind,
            )
            sup.refuse_blocking(issues)
            if row.status in EDITABLE:
                self._apply_policy(row, body.data)
                row.status, row.version = "draft", row.version + 1
                await self.session.flush()
                await self._after_policy(rc, row, "revise", body.reason)
                return await self._policy_record(rc, row, issues)
            # an approved, active or suspended policy stays as it was: the revision is a new record
            new = ProcurementPolicy(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                reference=await self.next_reference(rc, "policy", "POL"),
                status="draft",
                version=1,
                created_by=rc.actor_id,
                previous_id=row.id,
            )
            self._apply_policy(new, body.data)
            self.session.add(new)
            await self.session.flush()
            await self._after_policy(rc, new, "revise", body.reason)
            return await self._policy_record(rc, new, issues)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def _refuse_foreign_workflows(self, rc: Rc5Caller, row: ProcurementPolicy) -> None:
        bad = sup.blocking(
            await sup.workflow_issues(
                self.session, rc.organization_id, rc.project_id, list(row.workflow_ids)
            )
        )
        if bad:
            raise UnprocessableError(
                bad[0].message, details=[b.model_dump(mode="json") for b in bad]
            )

    async def act_policy(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5PolicyAction, key: str
    ) -> Any:
        rc.require_action("rc5ActPolicy", body.action)

        async def work() -> Rc5PolicyRecord:
            row = await self._policy(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            self.allowed("policy", row, body.action)
            if body.action == "activate":
                await repo.advisory(self.session, f"procurement.policy:{rc.project_id}")
                await self._refuse_foreign_workflows(rc, row)
                same_day = await repo.active_policy_on_day(
                    self.session, rc.project_id, row.effective_on
                )
                for other in same_day:
                    if other.id == row.previous_id:
                        continue
                    raise InvalidTransitionError(
                        f"Policy {other.reference} already takes effect on {row.effective_on.isoformat()}."
                    )
                if row.previous_id is not None:
                    prev = await self._policy(rc, row.previous_id, lock=True)
                    if (
                        prev.status in ("active", "suspended")
                        and prev.effective_on >= row.effective_on
                    ):
                        before = prev.status
                        prev.status, prev.version = "superseded", prev.version + 1
                        await self.session.flush()
                        self.audit(
                            rc,
                            "policy",
                            prev.id,
                            prev.version,
                            "supersede",
                            body.reason,
                            [("status", before, "superseded")],
                        )
                        await self._index_policy(rc, prev)
                self.activate(rc, row, "policy", body.reason)
            elif body.action == "suspend":
                self.suspend(rc, row, "policy", body.reason)
            else:

                async def recheck() -> None:
                    await self._refuse_foreign_workflows(rc, row)

                await self.lifecycle(
                    rc,
                    row,
                    "policy",
                    body.action,
                    body.reason,
                    body.approval_id,
                    before_submit=recheck,
                )
            await self.session.flush()
            self.snapshot(
                rc,
                organization_id=row.organization_id,
                project_id=row.project_id,
                kind="policy",
                record_id=row.id,
                version=row.version,
                event=body.action,
                data=_policy_data(row),
                reason=body.reason,
            )
            await self._index_policy(rc, row)
            return await self._policy_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    # ==== P03 suppliers ===========================================================================

    async def _vendor(
        self, rc: Rc5Caller, id: uuid.UUID, *, lock: bool = False
    ) -> ProcurementVendor:
        row = await repo.one(
            self.session, ProcurementVendor, rc.organization_id, rc.project_id, id, lock=lock
        )
        if row is None:
            raise HiddenError
        return row

    async def _vendor_checks(
        self, rc: Rc5Caller, data: Rc5Vendor, row: ProcurementVendor | None, *, lock: bool = False
    ) -> tuple[list[Rc5Variance], dict[str, Any], ProcurementVendorParty | None]:
        """Identity within the organization: a code or registration already used by another
        supplier is a duplicate; the same supplier (same code and registration) is linked, not
        copied. Bank details never travel on the supplier: only the approved beneficiary token."""
        issues: list[Rc5Variance] = []
        ck = sup.code_key(data.code)
        rk = sup.code_key(data.tax_registration) if data.tax_registration else None
        if lock:
            await repo.advisory(self.session, f"procurement.vendor:{rc.organization_id}:{ck}")
            if rk:
                await repo.advisory(
                    self.session, f"procurement.vendor.reg:{rc.organization_id}:{rk}"
                )
        by_code = await repo.party_by_code(self.session, rc.organization_id, ck)
        by_reg = await repo.party_by_registration(self.session, rc.organization_id, rk)
        target: ProcurementVendorParty | None = None
        if row is not None:
            if row.status not in (*EDITABLE, *REOPENABLE):
                issues.append(
                    sup.issue("not_editable", f"A {row.status} supplier cannot be revised.")
                )
            for found, what in ((by_code, "code"), (by_reg, "tax registration")):
                if found is not None and found.id != row.party_id:
                    issues.append(
                        sup.issue(
                            "duplicate", f"Another supplier of the organization has this {what}."
                        )
                    )
            target = await repo.party(self.session, rc.organization_id, row.party_id)
        else:
            if by_code is not None and by_reg is not None and by_code.id != by_reg.id:
                issues.append(
                    sup.issue(
                        "duplicate", "The code and the registration belong to different suppliers."
                    )
                )
            target = by_code or by_reg
            if target is not None:
                if by_code is None:
                    issues.append(
                        sup.issue(
                            "duplicate",
                            "This registration is already used under another supplier code.",
                        )
                    )
                elif rk and target.registration_key and target.registration_key != rk:
                    issues.append(
                        sup.issue(
                            "duplicate",
                            "This code is already used by a supplier with another registration.",
                        )
                    )
                elif await repo.link_of_party(self.session, rc.project_id, target.id) is not None:
                    issues.append(
                        sup.issue(
                            "duplicate", "This supplier is already registered for the project."
                        )
                    )
                else:
                    issues.append(
                        sup.issue(
                            "shared_supplier",
                            "The organization already knows this supplier: the project "
                            "will be linked to it, not given a copy.",
                            block=False,
                        )
                    )
        if data.beneficiary_token is not None:
            approved = (
                None
                if row is None
                else await repo.approved_beneficiary_of(self.session, rc.project_id, row.id)
            )
            if approved is None or approved.id != data.beneficiary_token:
                issues.append(
                    sup.issue(
                        "beneficiary_token",
                        "Only the supplier's currently approved beneficiary can be "
                        "referenced; propose bank details through a beneficiary change.",
                    )
                )
        issues += await self.evidence_issues(
            rc,
            list(data.evidence),
            VENDOR_PURPOSES,
            kind="vendor",
            record_id=None if row is None else row.id,
            required=True,
            what="supplier documents",
        )
        bind = {
            "party": None if target is None else str(target.id),
            "row": None if row is None else [str(row.id), row.version],
        }
        return issues, bind, target

    async def _vendor_record(
        self, rc: Rc5Caller, row: ProcurementVendor, issues: list[Rc5Variance] | None = None
    ) -> Rc5VendorRecord:
        await self.session.flush()
        return Rc5VendorRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=_vendor_data(row),
            created_by=self.author(row),
            updated_at=self.stamp(row),
            amounts=None,
            actions=self.actions(rc, "vendor", row),
            issues=issues or [],
            previous_id=row.previous_id,
        )

    async def _index_vendor(self, rc: Rc5Caller | None, row: ProcurementVendor) -> None:
        await self.index(
            rc,
            kind="vendor",
            id=row.id,
            organization_id=row.organization_id,
            project_id=row.project_id,
            reference=row.reference,
            label=row.legal_name,
            status=row.status,
            version=row.version,
            event_on=row.created_at.date(),
            vendor_id=row.id,
            search=[row.reference, row.legal_name, row.code, row.tax_registration, row.contact],
            created_by=row.created_by,
            submitted_by=row.submitted_by,
            approval_id=row.approval_id,
            previous_id=row.previous_id,
        )

    @staticmethod
    def _apply_vendor(row: ProcurementVendor, d: Rc5Vendor) -> None:
        row.legal_name, row.code, row.tax_registration = d.legal_name, d.code, d.tax_registration
        row.classification, row.contact, row.email = d.classification, d.contact, d.email
        row.phone, row.address, row.payment_days = d.phone, d.address, d.payment_days
        row.evidence = list(d.evidence)

    async def _new_party(self, rc: Rc5Caller, d: Rc5Vendor) -> ProcurementVendorParty:
        party = ProcurementVendorParty(
            organization_id=rc.organization_id,
            code=d.code,
            code_key=sup.code_key(d.code),
            legal_name=d.legal_name,
            name_key=sup.name_key(d.legal_name),
            tax_registration=d.tax_registration,
            registration_key=sup.code_key(d.tax_registration) if d.tax_registration else None,
            created_by=rc.actor_id,
        )
        self.session.add(party)
        await self.session.flush()
        await add_aliases(self.session, party)
        return party

    async def preview_vendor(self, rc: Rc5Caller, body: Rc5VendorCheck, key: str) -> Any:
        async def work() -> Rc5Preview:
            data = _vendor_clean(body.data)
            existing = self.existing_of(body.existing, "vendor")
            row = None
            if existing is not None:
                row = await self._vendor(rc, existing[0])
                self.check_version(row, existing[1])
            issues, bind, _ = await self._vendor_checks(rc, data, row)
            digest, expires = await self.new_preview(
                rc, "vendor", self.payload(data, existing), bind
            )
            return Rc5Preview(
                digest=digest,
                expires_at=expires,
                amounts=None,
                impact=[],
                issues=issues,
                authority_changes=[],
            )

        return await self.keyed(rc, key, dumped(body), work)

    async def create_vendor(self, rc: Rc5Caller, body: Rc5VendorCreate, key: str) -> Any:
        async def work() -> Rc5VendorRecord:
            data = _vendor_clean(body.data)
            issues, bind, target = await self._vendor_checks(rc, data, None, lock=True)
            await self.use_preview(rc, "vendor", self.payload(data, None), body.digest, bind)
            sup.refuse_blocking(issues)
            party = target or await self._new_party(rc, data)
            row = ProcurementVendor(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                party_id=party.id,
                reference=await self.next_reference(rc, "vendor", "VEN"),
                status="draft",
                version=1,
                created_by=rc.actor_id,
            )
            self._apply_vendor(row, data)
            self.session.add(row)
            await self.session.flush()
            await self.claim(rc, list(data.evidence), VENDOR_PURPOSES, "vendor", row.id)
            await self._after_vendor(rc, row, "create", None)
            return await self._vendor_record(rc, row, issues)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def _after_vendor(
        self, rc: Rc5Caller, row: ProcurementVendor, event: str, reason: str | None
    ) -> None:
        self.snapshot(
            rc,
            organization_id=row.organization_id,
            project_id=row.project_id,
            kind="vendor",
            record_id=row.id,
            version=row.version,
            event=event,
            data=_vendor_data(row),
            reason=reason,
        )
        await self._index_vendor(rc, row)
        self.audit(rc, "vendor", row.id, row.version, event, reason, [("status", None, row.status)])

    async def get_vendor(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5VendorRecord:
        return await self._vendor_record(rc, await self._vendor(rc, id))

    async def revise_vendor(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5VendorEdit, key: str
    ) -> Any:
        async def work() -> Rc5VendorRecord:
            data = _vendor_clean(body.data)
            row = await self._vendor(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            issues, bind, _ = await self._vendor_checks(rc, data, row, lock=True)
            await self.use_preview(
                rc, "vendor", self.payload(data, (row.id, body.expected_version)), body.digest, bind
            )
            sup.refuse_blocking(issues)
            changes = [
                (f, getattr(row, f), getattr(data, f))
                for f in (
                    "legal_name",
                    "code",
                    "tax_registration",
                    "classification",
                    "contact",
                    "email",
                    "phone",
                    "address",
                    "payment_days",
                )
                if getattr(row, f) != getattr(data, f)
            ]
            self._apply_vendor(row, data)
            row.status, row.version = "draft", row.version + 1
            await self.session.flush()
            await self.claim(rc, list(data.evidence), VENDOR_PURPOSES, "vendor", row.id)
            self.snapshot(
                rc,
                organization_id=row.organization_id,
                project_id=row.project_id,
                kind="vendor",
                record_id=row.id,
                version=row.version,
                event="revise",
                data=_vendor_data(row),
                reason=body.reason,
            )
            await self._index_vendor(rc, row)
            self.audit(rc, "vendor", row.id, row.version, "revise", body.reason, changes)
            return await self._vendor_record(rc, row, issues)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def act_vendor(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5VendorAction, key: str
    ) -> Any:
        rc.require_action("rc5ActVendor", body.action)

        async def work() -> Rc5VendorRecord:
            row = await self._vendor(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            self.allowed("vendor", row, body.action)
            if body.action == "activate":
                self.activate(rc, row, "vendor", body.reason)
            elif body.action == "suspend":
                self.suspend(rc, row, "vendor", body.reason)
            else:

                async def recheck() -> None:
                    issues, _, _ = await self._vendor_checks(rc, _vendor_data(row), row, lock=True)
                    sup.refuse_blocking([i for i in issues if i.code != "beneficiary_token"])

                await self.lifecycle(
                    rc,
                    row,
                    "vendor",
                    body.action,
                    body.reason,
                    body.approval_id,
                    before_submit=recheck,
                )
            await self.session.flush()
            self.snapshot(
                rc,
                organization_id=row.organization_id,
                project_id=row.project_id,
                kind="vendor",
                record_id=row.id,
                version=row.version,
                event=body.action,
                data=_vendor_data(row),
                reason=body.reason,
            )
            await self._index_vendor(rc, row)
            return await self._vendor_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    # ==== P02/P04 reference data ==================================================================

    async def _reference_checks(self, rc: Rc5Caller, data: Rc5Register) -> None:
        if data.kind == "tax_code" and data.rate is None:
            raise UnprocessableError("A tax code needs its configured fractional rate.")
        if data.kind != "tax_code" and data.rate is not None:
            raise UnprocessableError("Only a tax code carries a rate.")

    async def create_reference(self, rc: Rc5Caller, body: Rc5Register, key: str) -> Any:
        async def work() -> Rc5RegisterRow:
            await self._reference_checks(rc, body)
            ck = sup.code_key(body.code)
            await repo.advisory(
                self.session, f"procurement.reference:{rc.project_id}:{body.kind}:{ck}"
            )
            if await repo.reference_by_code(self.session, rc.project_id, body.kind, ck) is not None:
                raise DuplicateError("This code already exists for this kind of reference value.")
            code = sup.clean(body.code) or body.code
            label = sup.clean(body.label) or body.label
            row = ProcurementReference(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                kind=body.kind,
                code=code,
                code_key=ck,
                label=label,
                external_reference=sup.clean(body.external_reference),
                rate=None if body.rate is None else dec(body.rate),
                active=True,
                version=1,
                created_by=rc.actor_id,
            )
            self.session.add(row)
            await self.session.flush()
            self._reference_version(rc, row, await self.today(rc), None)
            self.audit(
                rc,
                "policy",
                row.id,
                1,
                f"reference_{body.kind}",
                None,
                [("code", None, code), ("rate", None, body.rate)],
            )
            return _register_row(row)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    def _reference_version(
        self, rc: Rc5Caller, row: ProcurementReference, on: date, reason: str | None
    ) -> None:
        self.session.add(
            ProcurementReferenceVersion(
                organization_id=row.organization_id,
                project_id=row.project_id,
                reference_id=row.id,
                version=row.version,
                code=row.code,
                label=row.label,
                external_reference=row.external_reference,
                rate=row.rate,
                active=row.active,
                effective_from=on,
                reason=reason,
                actor_id=rc.actor_id,
            )
        )

    async def update_reference(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5RegisterUpdate, key: str
    ) -> Any:
        async def work() -> Rc5RegisterRow:
            row = await repo.one(
                self.session, ProcurementReference, rc.organization_id, rc.project_id, id, lock=True
            )
            if row is None:
                raise HiddenError
            self.check_version(row, body.expected_version)
            data = body.data
            if data.kind != row.kind:
                raise UnprocessableError("The kind of a reference value cannot change.")
            if sup.code_key(data.code) != row.code_key:
                raise UnprocessableError(
                    "The code of a reference value cannot change; add a new one instead."
                )
            await self._reference_checks(rc, data)
            if (
                row.active
                and not body.active
                and await repo.reference_in_use(self.session, rc.project_id, row.id)
            ):
                raise InvalidTransitionError("Items still use this value; withdraw them first.")
            before = (row.label, row.external_reference, row.rate, row.active)
            row.label = sup.clean(data.label) or data.label
            row.external_reference = sup.clean(data.external_reference)
            row.rate = None if data.rate is None else dec(data.rate)
            row.active = body.active
            row.version += 1
            await self.session.flush()
            # a new dated version: documents already priced keep the rate they were priced with
            self._reference_version(rc, row, await self.today(rc), body.reason)
            self.audit(
                rc,
                "policy",
                row.id,
                row.version,
                f"reference_{row.kind}",
                body.reason,
                [
                    ("label", before[0], row.label),
                    ("external_reference", before[1], row.external_reference),
                    ("rate", before[2], row.rate),
                    ("active", before[3], row.active),
                ],
            )
            return _register_row(row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def list_references(
        self,
        rc: Rc5Caller,
        kind: str | None = None,
        cursor: str | None = None,
        limit: int | None = 50,
    ) -> Rc5RegisterRowPage:
        size = max(1, min(limit or 50, 100))
        after = self.after(cursor, rc, "ref")
        point = None
        if after is not None:
            try:
                point = (datetime.fromisoformat(after[0]), after[1])
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
        rows = await repo.reference_page(
            self.session, rc.organization_id, rc.project_id, kind, point, size
        )
        more = len(rows) > size
        rows = rows[:size]
        nxt = (
            self.cursor(rc, "ref", rows[-1].created_at.isoformat(), rows[-1].id)
            if more and rows
            else None
        )
        return Rc5RegisterRowPage(items=[_register_row(r) for r in rows], next_cursor=nxt)

    # ==== P04 items ===============================================================================

    async def _item(self, rc: Rc5Caller, id: uuid.UUID, *, lock: bool = False) -> ProcurementItem:
        row = await repo.one(
            self.session, ProcurementItem, rc.organization_id, rc.project_id, id, lock=lock
        )
        if row is None:
            raise HiddenError
        return row

    async def _item_checks(
        self, rc: Rc5Caller, d: Rc5Item, row: ProcurementItem | None
    ) -> tuple[list[Rc5Variance], dict[str, Any], dict[str, ProcurementReference | None]]:
        issues: list[Rc5Variance] = []
        if row is not None and row.status not in (*EDITABLE, *REOPENABLE):
            issues.append(sup.issue("not_editable", f"A {row.status} item cannot be revised."))
        if await repo.code_taken(
            self.session,
            ProcurementItem,
            rc.project_id,
            sup.code_key(d.code),
            None if row is None else row.id,
        ):
            issues.append(sup.issue("duplicate", "Another item of the project has this code."))
        cat = await repo.one(
            self.session, ProcurementReference, rc.organization_id, rc.project_id, d.category_id
        )
        if cat is None or cat.kind != "category" or not cat.active:
            issues.append(
                sup.issue(
                    "category", "Choose an active category of this project.", observed=d.category_id
                )
            )
            cat = None
        unit = await repo.reference_by_code(
            self.session, rc.project_id, "unit", sup.code_key(d.unit)
        )
        if unit is None or not unit.active:
            issues.append(
                sup.issue(
                    "unit", "The base unit must be an active unit of this project.", observed=d.unit
                )
            )
            unit = None
        tax = None
        if d.tax_code is not None:
            tax = await repo.reference_by_code(
                self.session, rc.project_id, "tax_code", sup.code_key(d.tax_code)
            )
            if tax is None or not tax.active:
                issues.append(
                    sup.issue(
                        "tax_code",
                        "The tax code is not an active tax code of this project.",
                        observed=d.tax_code,
                    )
                )
                tax = None
        if d.kind == "service" and dec(d.reorder_level) > 0:
            issues.append(
                sup.issue(
                    "service_stock",
                    "Services hold no stock; the reorder level is ignored.",
                    block=False,
                )
            )
        bind = {
            name: None if ref is None else [str(ref.id), ref.version]
            for name, ref in (("category", cat), ("unit", unit), ("tax", tax))
        }
        return issues, bind, {"category": cat, "unit": unit, "tax": tax}

    async def _item_record(
        self, rc: Rc5Caller, row: ProcurementItem, issues: list[Rc5Variance] | None = None
    ) -> Rc5ItemRecord:
        await self.session.flush()
        return Rc5ItemRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=_item_data(row),
            created_by=self.author(row),
            updated_at=self.stamp(row),
            amounts=None,
            actions=self.actions(rc, "item", row),
            issues=issues or [],
            previous_id=row.previous_id,
        )

    async def _index_item(self, rc: Rc5Caller | None, row: ProcurementItem) -> None:
        await self.index(
            rc,
            kind="item",
            id=row.id,
            organization_id=row.organization_id,
            project_id=row.project_id,
            reference=row.reference,
            label=row.name,
            status=row.status,
            version=row.version,
            event_on=row.created_at.date(),
            item_ids=[row.id],
            search=[row.reference, row.code, row.name],
            created_by=row.created_by,
            submitted_by=row.submitted_by,
            approval_id=row.approval_id,
            previous_id=row.previous_id,
        )

    @staticmethod
    def _apply_item(
        row: ProcurementItem, d: Rc5Item, refs: dict[str, ProcurementReference | None]
    ) -> None:
        unit, tax, cat = refs["unit"], refs["tax"], refs["category"]
        if unit is None or cat is None:  # refused by the checks before any write
            raise UnprocessableError("The item needs an active category and base unit.")
        row.code, row.code_key, row.name = sup.clean(d.code) or d.code, sup.code_key(d.code), d.name
        row.nature, row.category_id = d.kind, cat.id
        row.unit, row.unit_id = unit.code, unit.id
        row.specification, row.reorder_level = d.specification, dec(d.reorder_level)
        row.inspection_required = d.inspection_required
        row.tax_code, row.tax_code_id = (None, None) if tax is None else (tax.code, tax.id)

    async def preview_item(self, rc: Rc5Caller, body: Rc5ItemCheck, key: str) -> Any:
        async def work() -> Rc5Preview:
            existing = self.existing_of(body.existing, "item")
            row = None
            if existing is not None:
                row = await self._item(rc, existing[0])
                self.check_version(row, existing[1])
            issues, bind, _ = await self._item_checks(rc, body.data, row)
            digest, expires = await self.new_preview(
                rc, "item", self.payload(body.data, existing), bind
            )
            return Rc5Preview(
                digest=digest,
                expires_at=expires,
                amounts=None,
                impact=[],
                issues=issues,
                authority_changes=[],
            )

        return await self.keyed(rc, key, dumped(body), work)

    async def create_item(self, rc: Rc5Caller, body: Rc5ItemCreate, key: str) -> Any:
        async def work() -> Rc5ItemRecord:
            await repo.advisory(
                self.session, f"procurement.item:{rc.project_id}:{sup.code_key(body.data.code)}"
            )
            issues, bind, refs = await self._item_checks(rc, body.data, None)
            await self.use_preview(rc, "item", self.payload(body.data, None), body.digest, bind)
            sup.refuse_blocking(issues)
            row = ProcurementItem(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                reference=await self.next_reference(rc, "item", "ITM"),
                status="draft",
                version=1,
                created_by=rc.actor_id,
            )
            self._apply_item(row, body.data, refs)
            self.session.add(row)
            await self.session.flush()
            await self._after_master(rc, "item", row, _item_data(row), "create", None)
            await self._index_item(rc, row)
            return await self._item_record(rc, row, issues)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def _after_master(
        self, rc: Rc5Caller, kind: str, row: Any, data: Any, event: str, reason: str | None
    ) -> None:
        self.snapshot(
            rc,
            organization_id=row.organization_id,
            project_id=row.project_id,
            kind=kind,
            record_id=row.id,
            version=row.version,
            event=event,
            data=data,
            reason=reason,
        )
        self.audit(rc, kind, row.id, row.version, event, reason, [("status", None, row.status)])

    async def get_item(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5ItemRecord:
        return await self._item_record(rc, await self._item(rc, id))

    async def revise_item(self, rc: Rc5Caller, id: uuid.UUID, body: Rc5ItemEdit, key: str) -> Any:
        async def work() -> Rc5ItemRecord:
            row = await self._item(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            await repo.advisory(
                self.session, f"procurement.item:{rc.project_id}:{sup.code_key(body.data.code)}"
            )
            issues, bind, refs = await self._item_checks(rc, body.data, row)
            await self.use_preview(
                rc,
                "item",
                self.payload(body.data, (row.id, body.expected_version)),
                body.digest,
                bind,
            )
            sup.refuse_blocking(issues)
            if (
                row.status in REOPENABLE
                and row.nature != body.data.kind
                and await repo.open_demand_uses(self.session, rc.project_id, item_id=row.id)
            ):
                raise InvalidTransitionError(
                    "Open requisitions use this item; its nature cannot change."
                )
            self._apply_item(row, body.data, refs)
            row.status, row.version = "draft", row.version + 1
            await self.session.flush()
            await self._after_master(rc, "item", row, _item_data(row), "revise", body.reason)
            await self._index_item(rc, row)
            return await self._item_record(rc, row, issues)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def act_item(self, rc: Rc5Caller, id: uuid.UUID, body: Rc5ItemAction, key: str) -> Any:
        rc.require_action("rc5ActItem", body.action)

        async def work() -> Rc5ItemRecord:
            row = await self._item(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            self.allowed("item", row, body.action)
            if body.action == "activate":
                self.activate(rc, row, "item", body.reason)
            elif body.action == "suspend":
                if await repo.open_demand_uses(self.session, rc.project_id, item_id=row.id):
                    raise InvalidTransitionError("Open requisitions still need this item.")
                self.suspend(rc, row, "item", body.reason)
            else:

                async def recheck() -> None:
                    issues, _, _ = await self._item_checks(rc, _item_data(row), row)
                    sup.refuse_blocking(issues)

                await self.lifecycle(
                    rc,
                    row,
                    "item",
                    body.action,
                    body.reason,
                    body.approval_id,
                    before_submit=recheck,
                )
            await self.session.flush()
            self.snapshot(
                rc,
                organization_id=row.organization_id,
                project_id=row.project_id,
                kind="item",
                record_id=row.id,
                version=row.version,
                event=body.action,
                data=_item_data(row),
                reason=body.reason,
            )
            await self._index_item(rc, row)
            return await self._item_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    # ==== P04 stores ==============================================================================

    async def _store(self, rc: Rc5Caller, id: uuid.UUID, *, lock: bool = False) -> ProcurementStore:
        row = await repo.one(
            self.session, ProcurementStore, rc.organization_id, rc.project_id, id, lock=lock
        )
        if row is None:
            raise HiddenError
        return row

    async def _store_checks(
        self, rc: Rc5Caller, d: Rc5Store, row: ProcurementStore | None
    ) -> tuple[list[Rc5Variance], dict[str, Any]]:
        issues: list[Rc5Variance] = []
        if row is not None and row.status not in (*EDITABLE, *REOPENABLE):
            issues.append(sup.issue("not_editable", f"A {row.status} store cannot be revised."))
        if await repo.code_taken(
            self.session,
            ProcurementStore,
            rc.project_id,
            sup.code_key(d.code),
            None if row is None else row.id,
        ):
            issues.append(sup.issue("duplicate", "Another store of the project has this code."))
        account = await repo.active_user_account(self.session, rc.organization_id, d.custodian_id)
        if account is None or not await accounts_with_access(
            self.session, rc.organization_id, rc.project_id, {account}
        ):
            issues.append(
                sup.issue(
                    "custodian",
                    "The custodian must be an active member of this project.",
                    observed=d.custodian_id,
                )
            )
        return issues, {"row": None if row is None else [str(row.id), row.version]}

    async def _store_record(
        self, rc: Rc5Caller, row: ProcurementStore, issues: list[Rc5Variance] | None = None
    ) -> Rc5StoreRecord:
        await self.session.flush()
        return Rc5StoreRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=_store_data(row),
            created_by=self.author(row),
            updated_at=self.stamp(row),
            amounts=None,
            actions=self.actions(rc, "store", row),
            issues=issues or [],
            previous_id=row.previous_id,
        )

    async def _index_store(self, rc: Rc5Caller | None, row: ProcurementStore) -> None:
        await self.index(
            rc,
            kind="store",
            id=row.id,
            organization_id=row.organization_id,
            project_id=row.project_id,
            reference=row.reference,
            label=row.name,
            status=row.status,
            version=row.version,
            event_on=row.created_at.date(),
            store_ids=[row.id],
            search=[row.reference, row.code, row.name, row.location],
            created_by=row.created_by,
            submitted_by=row.submitted_by,
            approval_id=row.approval_id,
            previous_id=row.previous_id,
        )

    @staticmethod
    def _apply_store(row: ProcurementStore, d: Rc5Store) -> None:
        row.code, row.code_key = sup.clean(d.code) or d.code, sup.code_key(d.code)
        row.name, row.location, row.custodian_id = d.name, d.location, d.custodian_id

    async def preview_store(self, rc: Rc5Caller, body: Rc5StoreCheck, key: str) -> Any:
        async def work() -> Rc5Preview:
            existing = self.existing_of(body.existing, "store")
            row = None
            if existing is not None:
                row = await self._store(rc, existing[0])
                self.check_version(row, existing[1])
            issues, bind = await self._store_checks(rc, body.data, row)
            digest, expires = await self.new_preview(
                rc, "store", self.payload(body.data, existing), bind
            )
            return Rc5Preview(
                digest=digest,
                expires_at=expires,
                amounts=None,
                impact=[],
                issues=issues,
                authority_changes=[],
            )

        return await self.keyed(rc, key, dumped(body), work)

    async def create_store(self, rc: Rc5Caller, body: Rc5StoreCreate, key: str) -> Any:
        async def work() -> Rc5StoreRecord:
            await repo.advisory(
                self.session, f"procurement.store:{rc.project_id}:{sup.code_key(body.data.code)}"
            )
            issues, bind = await self._store_checks(rc, body.data, None)
            await self.use_preview(rc, "store", self.payload(body.data, None), body.digest, bind)
            sup.refuse_blocking(issues)
            row = ProcurementStore(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                reference=await self.next_reference(rc, "store", "STR"),
                status="draft",
                version=1,
                created_by=rc.actor_id,
            )
            self._apply_store(row, body.data)
            self.session.add(row)
            await self.session.flush()
            await self._after_master(rc, "store", row, _store_data(row), "create", None)
            await self._index_store(rc, row)
            return await self._store_record(rc, row, issues)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def get_store(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5StoreRecord:
        return await self._store_record(rc, await self._store(rc, id))

    async def revise_store(self, rc: Rc5Caller, id: uuid.UUID, body: Rc5StoreEdit, key: str) -> Any:
        async def work() -> Rc5StoreRecord:
            row = await self._store(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            await repo.advisory(
                self.session, f"procurement.store:{rc.project_id}:{sup.code_key(body.data.code)}"
            )
            issues, bind = await self._store_checks(rc, body.data, row)
            await self.use_preview(
                rc,
                "store",
                self.payload(body.data, (row.id, body.expected_version)),
                body.digest,
                bind,
            )
            sup.refuse_blocking(issues)
            self._apply_store(row, body.data)
            row.status, row.version = "draft", row.version + 1
            await self.session.flush()
            await self._after_master(rc, "store", row, _store_data(row), "revise", body.reason)
            await self._index_store(rc, row)
            return await self._store_record(rc, row, issues)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def act_store(self, rc: Rc5Caller, id: uuid.UUID, body: Rc5StoreAction, key: str) -> Any:
        rc.require_action("rc5ActStore", body.action)

        async def work() -> Rc5StoreRecord:
            row = await self._store(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            self.allowed("store", row, body.action)
            if body.action == "activate":
                self.activate(rc, row, "store", body.reason)
            elif body.action == "suspend":
                if await repo.open_demand_uses(self.session, rc.project_id, store_id=row.id):
                    raise InvalidTransitionError("Open requisitions still deliver to this store.")
                self.suspend(rc, row, "store", body.reason)
            else:

                async def recheck() -> None:
                    issues, _ = await self._store_checks(rc, _store_data(row), row)
                    sup.refuse_blocking(issues)

                await self.lifecycle(
                    rc,
                    row,
                    "store",
                    body.action,
                    body.reason,
                    body.approval_id,
                    before_submit=recheck,
                )
            await self.session.flush()
            self.snapshot(
                rc,
                organization_id=row.organization_id,
                project_id=row.project_id,
                kind="store",
                record_id=row.id,
                version=row.version,
                event=body.action,
                data=_store_data(row),
                reason=body.reason,
            )
            await self._index_store(rc, row)
            return await self._store_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)


# --- shared by the service and the approval applier -----------------------------------------------


async def add_aliases(session: AsyncSession, party: ProcurementVendorParty) -> None:
    """The normalized names an invoice may use for this party; a name another party already uses
    is left to that party (codes and registrations were refused as duplicates beforehand)."""
    pairs = [(party.code_key, "code"), (party.name_key, "name")]
    if party.registration_key:
        pairs.append((party.registration_key, "registration"))
    for alias, source in pairs:
        await session.execute(
            insert(ProcurementVendorAlias)
            .values(
                organization_id=party.organization_id,
                party_id=party.id,
                alias_key=alias,
                source=source,
            )
            .on_conflict_do_nothing(constraint="uq_procurement_vendor_aliases_key")
        )


async def vendor_outcome(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    row: Any,
    outcome: str,
    comment: str | None,
) -> None:
    """An approved supplier revision becomes the party's identity (rechecked under the identity
    locks: another supplier may have taken the code meanwhile)."""
    if outcome != "approve:approved":
        return
    vendor: ProcurementVendor = row
    party = await repo.party(session, vendor.organization_id, vendor.party_id, lock=True)
    if party is None:
        raise HiddenError
    ck = sup.code_key(vendor.code)
    rk = sup.code_key(vendor.tax_registration) if vendor.tax_registration else None
    await repo.advisory(session, f"procurement.vendor:{vendor.organization_id}:{ck}")
    for found in (
        await repo.party_by_code(session, vendor.organization_id, ck),
        await repo.party_by_registration(session, vendor.organization_id, rk),
    ):
        if found is not None and found.id != party.id:
            raise DuplicateError(
                "Another supplier of the organization now has this code or registration."
            )
    if (party.code_key, party.registration_key, party.legal_name) != (ck, rk, vendor.legal_name):
        party.code, party.code_key = vendor.code, ck
        party.legal_name, party.name_key = vendor.legal_name, sup.name_key(vendor.legal_name)
        party.tax_registration, party.registration_key = vendor.tax_registration, rk
        await session.flush()
        await add_aliases(session, party)
    base = Rc5Base(session)
    await base.index(
        None,
        kind="vendor",
        id=vendor.id,
        organization_id=vendor.organization_id,
        project_id=vendor.project_id,
        reference=vendor.reference,
        label=vendor.legal_name,
        status=vendor.status,
        version=vendor.version,
        event_on=vendor.created_at.date(),
        vendor_id=vendor.id,
        search=[vendor.reference, vendor.legal_name, vendor.code],
        created_by=vendor.created_by,
        submitted_by=vendor.submitted_by,
        approval_id=vendor.approval_id,
        previous_id=vendor.previous_id,
    )


__all__ = ["MastersService", "add_aliases", "vendor_outcome"]
