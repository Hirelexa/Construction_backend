"""Business rules and transaction boundaries (commit happens here, once per use case).

The rules that matter most:
- A partner's status changes only through ``_move``, a conditional UPDATE shared by the single and
  the bulk action, so two people acting at once cannot both win and both paths follow one rule.
- The PAN and the bank account number are encrypted here, bound to the partner's id, and never
  leave in a response (last four only), a log line or an audit entry. Revealing one is audited.
- Partner codes come from an atomic per-organization counter and are never edited.
"""

import csv
import io
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.security.encryption import FieldCipher, Sealed
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.auth.interface import module_permissions
from app.modules.notifications.interface import format_rupees, notify
from app.modules.partners.models import CommissionRule, CommissionRuleTranche, Partner
from app.modules.partners.repository import PartnerFilters, PartnersRepository
from app.modules.partners.schemas import (
    MAX_BULK,
    MAX_LABELS,
    BankDetails,
    BankOut,
    BulkAction,
    BulkResult,
    EmpanelmentOut,
    EmpanelmentSet,
    Facets,
    PartnerAction,
    PartnerAnalyticsPage,
    PartnerAnalyticsRow,
    PartnerCreate,
    PartnerDetail,
    PartnerFilterBody,
    PartnerPage,
    PartnerRef,
    PartnerRow,
    PartnerUpdate,
    PersonRef,
    PortalInvitationOut,
    RevealOut,
    RuleCreate,
    RuleOut,
    RuleUpdate,
    SkippedPartner,
    TrancheIn,
    TrancheOut,
)

EXPORT_MAX_ROWS = 50_000
CATEGORY = "Partners"

# action -> (statuses it may start from, status it leads to). One table for single and bulk.
_MOVES: dict[str, tuple[tuple[str, ...], str]] = {
    "approve": (("pending",), "active"),
    "suspend": (("active",), "suspended"),
    "reactivate": (("suspended",), "active"),
    "terminate": (("pending", "active", "suspended"), "terminated"),
}
_EXPECTED = {
    "approve": "pending",
    "suspend": "active",
    "reactivate": "suspended",
    "terminate": "not terminated",
}
_AUDIT = {
    "approve": "Approved partner",
    "suspend": "Suspended partner",
    "reactivate": "Reactivated partner",
    "terminate": "Terminated partner",
    "add_label": "Added partner label",
    "remove_label": "Removed partner label",
    "assign_source_manager": "Assigned source manager",
}
_PERMISSION = {
    "approve": "partners:approve",
    "suspend": "partners:approve",
    "reactivate": "partners:approve",
    "terminate": "partners:approve",
    "reveal_pan": "partners:reveal_bank",
    "reveal_bank": "partners:reveal_bank",
    "add_label": "partners:manage",
    "remove_label": "partners:manage",
    "assign_source_manager": "partners:manage",
}
_KNOWN_CONFLICTS = {
    "uq_partners_pan": "Another partner already has this PAN.",
    "uq_partners_aadhaar": "Another partner already has this Aadhaar number.",
    "uq_partners_rera": "Another partner already has this RERA number.",
    "uq_partners_organization_id_partner_code": "That partner code was just taken. Try again.",
    "ck_partners_active_complete": "An active or suspended partner needs a PAN and bank details.",
    "uq_commission_rules_project_id_name": "A commission rule with this name already exists.",
    "ex_commission_rules_default_overlap": "Another default rule already covers these dates.",
    "fk_partner_projects_commission_rule_id": "The commission rule is not one of this project's.",
    "uq_partners_portal_user": "That login is already linked to another partner.",
}


def _conflict_from(exc: IntegrityError) -> Exception:
    """A database rule the pre-checks did not catch, in words a person can act on."""
    text = str(exc.orig)
    for name, message in _KNOWN_CONFLICTS.items():
        if name in text:
            return ConflictError(message)
    if "ck_commission_rule_tranches_total" in text:
        return UnprocessableError("The tranche shares must add up to exactly 100.")
    raise exc


def _require(ctx: AuthContext, action: str) -> None:
    if _PERMISSION[action] not in ctx.permissions:
        raise ForbiddenError


def to_filters(body: PartnerFilterBody | None) -> PartnerFilters:
    if body is None:
        return PartnerFilters()
    return PartnerFilters(
        status=tuple(body.status),
        label=tuple(body.label),
        source_manager_id=tuple(body.source_manager_id),
        locality=tuple(body.locality),
        postal_code=tuple(body.postal_code),
        q=body.q,
    )


def _analytics_row(r: Any) -> PartnerAnalyticsRow:
    return PartnerAnalyticsRow(
        id=r.id,
        partner_code=r.partner_code,
        name=r.name,
        status=r.status,
        company_name=r.company_name,
        leads=r.leads,
        site_visit_leads=r.site_visit_leads,
        booked_leads=r.booked_leads,
        bookings=r.bookings,
        booking_value=Decimal(r.booking_value).quantize(Decimal("0.01")),
        commission_estimate=None
        if r.commission is None
        else Decimal(r.commission).quantize(Decimal("0.01")),
    )


def _pan_context(partner_id: uuid.UUID) -> str:
    return f"partners.pan:{partner_id}"


def _aadhaar_context(partner_id: uuid.UUID) -> str:
    return f"partners.aadhaar:{partner_id}"


def _bank_context(partner_id: uuid.UUID) -> str:
    return f"partners.bank_account:{partner_id}"


class PartnersService:
    def __init__(
        self,
        session: AsyncSession,
        cipher: FieldCipher,
        *,
        code_prefix: str,
        require_rera: bool,
    ) -> None:
        self.session = session
        self.repo = PartnersRepository(session)
        self.cipher = cipher
        self.code_prefix = code_prefix
        self.require_rera = require_rera

    async def _audit(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        action: str,
        detail: str = "",
        target: uuid.UUID | None = None,
        target_type: str = "partner",
    ) -> None:
        await record_audit(
            self.session,
            ctx,
            client,
            category=CATEGORY,
            action=action,
            detail=detail,
            target_type=target_type if target else None,
            target_id=target,
        )

    async def _partner(self, ctx: AuthContext, partner_id: uuid.UUID) -> Partner:
        partner = await self.repo.get_partner(ctx.organization.id, partner_id)
        if partner is None:
            raise NotFoundError("Partner not found.")
        return partner

    async def _check_manager(self, ctx: AuthContext, manager_id: uuid.UUID | None) -> None:
        if manager_id is None:
            return
        if manager_id not in await self.repo.user_names(ctx.organization.id, [manager_id]):
            raise UnprocessableError("The source manager is not a user of this organization.")

    def _sensitive_values(
        self, partner_id: uuid.UUID, values: dict[str, Any], data: PartnerCreate | PartnerUpdate
    ) -> None:
        """Replace ``pan``, ``aadhaar`` and ``bank`` in ``values`` with their encrypted columns."""
        fields = data.model_fields_set
        if "pan" in fields:
            values.pop("pan", None)
            pan = data.pan
            if pan is None:
                values.update(pan_encrypted=None, pan_key_id=None, pan_hash=None, pan_last4=None)
            else:
                sealed = self.cipher.encrypt(pan, _pan_context(partner_id))
                values.update(
                    pan_encrypted=sealed.data,
                    pan_key_id=sealed.key_id,
                    pan_hash=self.cipher.fingerprint(pan, "pan"),
                    pan_last4=pan[-4:],
                )
        if "aadhaar" in fields:
            values.pop("aadhaar", None)
            aadhaar = data.aadhaar
            if aadhaar is None:
                values.update(
                    aadhaar_encrypted=None,
                    aadhaar_key_id=None,
                    aadhaar_hash=None,
                    aadhaar_last4=None,
                )
            else:
                sealed = self.cipher.encrypt(aadhaar, _aadhaar_context(partner_id))
                values.update(
                    aadhaar_encrypted=sealed.data,
                    aadhaar_key_id=sealed.key_id,
                    aadhaar_hash=self.cipher.fingerprint(aadhaar, "aadhaar"),
                    aadhaar_last4=aadhaar[-4:],
                )
        if "bank" in fields:
            values.pop("bank", None)
            bank: BankDetails | None = data.bank
            if bank is None:
                values.update(
                    bank_name=None,
                    bank_account_holder=None,
                    bank_account_encrypted=None,
                    bank_key_id=None,
                    bank_account_last4=None,
                    bank_ifsc=None,
                )
            else:
                sealed = self.cipher.encrypt(bank.account_number, _bank_context(partner_id))
                values.update(
                    bank_name=bank.bank_name,
                    bank_account_holder=bank.account_holder,
                    bank_account_encrypted=sealed.data,
                    bank_key_id=sealed.key_id,
                    bank_account_last4=bank.account_number[-4:],
                    bank_ifsc=bank.ifsc,
                )

    # --- reads -------------------------------------------------------------------------------

    async def list_partners(
        self, ctx: AuthContext, f: PartnerFilters, page: int, rows: int
    ) -> PartnerPage:
        found, total = await self.repo.list_partners(
            ctx.organization.id, f, limit=rows, offset=(page - 1) * rows
        )
        return PartnerPage(
            items=[PartnerRow.model_validate(r, from_attributes=True) for r in found],
            total=total,
            page=page,
            rows=rows,
        )

    async def analytics(
        self,
        ctx: AuthContext,
        *,
        q: str | None,
        project_id: uuid.UUID | None,
        page: int,
        rows: int,
    ) -> PartnerAnalyticsPage:
        found, total = await self.repo.analytics(
            ctx.organization.id, q=q, project_id=project_id, limit=rows, offset=(page - 1) * rows
        )
        return PartnerAnalyticsPage(
            items=[_analytics_row(r) for r in found], total=total, page=page, rows=rows
        )

    async def export_analytics(
        self, ctx: AuthContext, *, q: str | None, project_id: uuid.UUID | None, client: ClientInfo
    ) -> list[PartnerAnalyticsRow]:
        found, total = await self.repo.analytics(
            ctx.organization.id, q=q, project_id=project_id, limit=EXPORT_MAX_ROWS + 1, offset=0
        )
        if total > EXPORT_MAX_ROWS:
            raise UnprocessableError(f"That is more than {EXPORT_MAX_ROWS} partners. Search first.")
        await self._audit(ctx, client, "Downloaded partner analytics", f"{len(found)} rows")
        await self.session.commit()
        return [_analytics_row(r) for r in found]

    async def facets(self, ctx: AuthContext) -> Facets:
        org = ctx.organization.id
        row = await self.repo.facets(org)
        names = await self.repo.user_names(org, list(row.source_managers))
        managers = sorted(
            (PersonRef(id=uid, name=name) for uid, name in names.items()),
            key=lambda p: p.name.lower(),
        )
        return Facets(
            labels=list(row.labels),
            source_managers=managers,
            localities=list(row.localities),
            postal_codes=list(row.postal_codes),
        )

    async def export_rows(
        self, ctx: AuthContext, f: PartnerFilters, client: ClientInfo
    ) -> list[PartnerRow]:
        found = await self.repo.export_rows(ctx.organization.id, f, EXPORT_MAX_ROWS + 1)
        if len(found) > EXPORT_MAX_ROWS:
            raise UnprocessableError(
                f"That is more than {EXPORT_MAX_ROWS} partners. Narrow the filters."
            )
        await self._audit(ctx, client, "Downloaded partner list", f"{len(found)} rows")
        await self.session.commit()
        return [PartnerRow.model_validate(r, from_attributes=True) for r in found]

    async def detail(self, ctx: AuthContext, partner_id: uuid.UUID) -> PartnerDetail:
        partner = await self._partner(ctx, partner_id)
        return await self._detail(ctx, partner)

    async def _detail(self, ctx: AuthContext, p: Partner) -> PartnerDetail:
        org = ctx.organization.id
        manager = None
        if p.source_manager_id is not None:
            names = await self.repo.user_names(org, [p.source_manager_id])
            if p.source_manager_id in names:
                manager = PersonRef(id=p.source_manager_id, name=names[p.source_manager_id])
        portal_user = None
        if p.portal_user_id is not None:
            names = await self.repo.user_names(org, [p.portal_user_id])
            if p.portal_user_id in names:
                portal_user = PersonRef(id=p.portal_user_id, name=names[p.portal_user_id])
        invite = await self.repo.open_portal_invitation(org, p.id) if portal_user is None else None
        invitation = (
            PortalInvitationOut(email=invite.email, expires_at=invite.expires_at)
            if invite
            else None
        )
        bank = None
        if p.bank_account_last4 is not None and p.bank_ifsc and p.bank_account_holder:
            bank = BankOut(
                bank_name=p.bank_name,
                account_holder=p.bank_account_holder,
                account_last4=p.bank_account_last4,
                ifsc=p.bank_ifsc,
            )
        projects = [
            EmpanelmentOut(project_id=r[0], commission_rule_id=r[1], is_active=r[2])
            for r in await self.repo.empanelments(org, p.id)
        ]
        return PartnerDetail(
            id=p.id,
            partner_code=p.partner_code,
            name=p.name,
            company_name=p.company_name,
            phone_e164=p.phone_e164,
            email=p.email,
            alternate_emails=list(p.alternate_emails),
            alternate_phones=list(p.alternate_phones),
            labels=list(p.labels),
            source_manager=manager,
            portal_user=portal_user,
            portal_invitation=invitation,
            commission_percent=p.commission_percent,
            existing_cp_code=p.existing_cp_code,
            date_of_birth=p.date_of_birth,
            address_line=p.address_line,
            locality=p.locality,
            city=p.city,
            state=p.state,
            postal_code=p.postal_code,
            rera_number=p.rera_number,
            gst_number=p.gst_number,
            pan_last4=p.pan_last4,
            aadhaar_last4=p.aadhaar_last4,
            tds_percent=p.tds_percent,
            bank=bank,
            status=p.status,
            status_reason=p.status_reason,
            approved_at=p.approved_at,
            version=p.version,
            created_at=p.created_at,
            updated_at=p.updated_at,
            projects=projects,
        )

    # --- the partner portal login ------------------------------------------------------------

    async def set_portal_user(
        self,
        ctx: AuthContext,
        partner_id: uuid.UUID,
        user_id: uuid.UUID | None,
        client: ClientInfo,
    ) -> PartnerDetail:
        """Link the partner to the login that uses the portal as them, or clear the link.

        The person must be an active user of this organization who already holds the Channel
        Partner role in CRM (``partners:portal``): the link says who they are, the role says what
        they may open. One login belongs to one partner.
        """
        org = ctx.organization.id
        partner = await self._partner(ctx, partner_id)
        if user_id is not None:
            person = await self.repo.user_for_portal(org, user_id)
            if person is None:
                raise NotFoundError("User not found.")
            if person.status != "active" or person.account_id is None:
                raise UnprocessableError("That person is not an active user.")
            held = await module_permissions(self.session, org, person.account_id, "crm")
            if "partners:portal" not in held:
                raise UnprocessableError(
                    "Give that person the Channel Partner role in CRM module access first."
                )
        try:
            await self.repo.set_portal_user(org, partner.id, user_id)
            await self._audit(
                ctx,
                client,
                "Linked partner portal login" if user_id else "Cleared partner portal login",
                partner.partner_code,
                partner.id,
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        self.session.expire(partner)
        return await self.detail(ctx, partner_id)

    async def notify_portal(
        self,
        ctx: AuthContext,
        commission_id: uuid.UUID,
        partner_id: uuid.UUID,
        status: str,
        net_payable: Decimal,
    ) -> None:
        """Tell the partner's portal login a commission was approved or paid. Does not commit."""
        partner = await self.repo.get_partner(ctx.organization.id, partner_id)
        if partner is None or partner.portal_user_id is None:
            return
        await notify(
            self.session,
            organization_id=ctx.organization.id,
            user_id=partner.portal_user_id,
            kind=f"partner_commission_{status}",
            title=f"Commission {status}",
            body=f"{format_rupees(net_payable)} net payable.",
            link="/crm/partner/commissions",
            dedupe_key=f"commission:{commission_id}:{status}",
            actor_id=ctx.user.id,
        )

    # --- create and edit ---------------------------------------------------------------------

    async def create(
        self, ctx: AuthContext, data: PartnerCreate, client: ClientInfo
    ) -> PartnerDetail:
        if "tds_percent" in data.model_fields_set and "finance:payments" not in ctx.permissions:
            raise ForbiddenError("Only the finance team sets a partner's TDS percentage.")
        await self._check_manager(ctx, data.source_manager_id)
        org = ctx.organization.id
        partner_id = uuid.uuid4()
        values = data.model_dump(exclude={"pan", "aadhaar", "bank"})
        self._sensitive_values(partner_id, values, data)
        try:
            number = await self.repo.next_partner_number(org)
            partner = Partner(
                id=partner_id,
                organization_id=org,
                partner_code=f"{self.code_prefix}{number:03d}",
                created_by=ctx.user.id,
                **values,
            )
            await self.repo.add_partner(partner)
            await self._audit(
                ctx, client, "Created partner", f"{partner.partner_code} {partner.name}", partner_id
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        return await self.detail(ctx, partner_id)

    async def update(
        self, ctx: AuthContext, partner_id: uuid.UUID, data: PartnerUpdate, client: ClientInfo
    ) -> PartnerDetail:
        fields = data.model_fields_set - {"version"}
        if "tds_percent" in fields and "finance:payments" not in ctx.permissions:
            raise ForbiddenError("Only the finance team sets a partner's TDS percentage.")
        partner = await self._partner(ctx, partner_id)
        if partner.status == "terminated":
            raise ConflictError("A terminated partner cannot be edited.")
        if "source_manager_id" in fields:
            await self._check_manager(ctx, data.source_manager_id)
        code = partner.partner_code
        values = data.model_dump(include=fields - {"pan", "aadhaar", "bank"})
        self._sensitive_values(partner_id, values, data)
        try:
            updated = await self.repo.update_partner(
                ctx.organization.id, partner_id, data.version, values
            )
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        if not updated:
            await self.session.rollback()
            raise ConflictError("This partner was changed by someone else. Reload and try again.")
        # Changed payment details are a common route for fraud, so they get their own entry
        # (the payout approval check reads it). The values themselves are never written here.
        if "bank" in fields:
            await self._audit(ctx, client, "Changed bank details", code, partner_id)
        if "pan" in fields:
            await self._audit(ctx, client, "Changed PAN", code, partner_id)
        if "aadhaar" in fields:
            await self._audit(ctx, client, "Changed Aadhaar", code, partner_id)
        if fields - {"bank", "pan", "aadhaar"}:
            changed = ", ".join(sorted(fields - {"bank", "pan", "aadhaar"}))
            await self._audit(ctx, client, "Edited partner", f"{code}: {changed}", partner_id)
        await self.session.commit()
        self.session.expire(partner)
        return await self.detail(ctx, partner_id)

    # --- status actions ----------------------------------------------------------------------

    def _missing_for_approval(self, p: Partner) -> list[str]:
        missing = []
        if p.pan_hash is None:
            missing.append("PAN")
        if p.bank_ifsc is None:
            missing.append("bank details")
        if self.require_rera and not p.rera_number:
            missing.append("RERA number")
        return missing

    async def _move(
        self, ctx: AuthContext, ids: Sequence[uuid.UUID], action: str, reason: str | None
    ) -> list[tuple[uuid.UUID, str]]:
        """The only way a partner's status changes, for one partner or many."""
        from_statuses, to_status = _MOVES[action]
        values: dict[str, Any] = {"status": to_status}
        if action in ("suspend", "terminate"):
            values["status_reason"] = reason
        elif action == "reactivate":
            values["status_reason"] = None
        else:  # approve
            values.update(
                status_reason=None, approved_by=ctx.user.id, approved_at=datetime.now(UTC)
            )
        return await self.repo.move_status(ctx.organization.id, ids, from_statuses, values)

    async def act(
        self, ctx: AuthContext, partner_id: uuid.UUID, body: PartnerAction, client: ClientInfo
    ) -> PartnerDetail | RevealOut:
        _require(ctx, body.action)
        partner = await self._partner(ctx, partner_id)
        if body.action in ("reveal_pan", "reveal_bank"):
            return await self._reveal(ctx, partner, body.action, client)
        if body.action == "approve" and partner.status == "pending":
            missing = self._missing_for_approval(partner)
            if missing:
                raise ConflictError("Before approval, add: " + ", ".join(missing) + ".")
        code, current = partner.partner_code, partner.status  # a rollback expires the object
        try:
            changed = await self._move(ctx, [partner_id], body.action, body.reason)
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        if not changed:
            await self.session.rollback()
            raise ConflictError(f"The partner is {current}; it must be {_EXPECTED[body.action]}.")
        note = f" ({body.reason})" if body.reason else ""
        await self._audit(ctx, client, _AUDIT[body.action], f"{code}{note}", partner_id)
        await self.session.commit()
        self.session.expire(partner)
        return await self.detail(ctx, partner_id)

    async def _reveal(
        self, ctx: AuthContext, p: Partner, action: str, client: ClientInfo
    ) -> RevealOut:
        if action == "reveal_pan":
            if p.pan_encrypted is None or p.pan_key_id is None:
                raise NotFoundError("No PAN is on record for this partner.")
            value = self.cipher.decrypt(Sealed(p.pan_key_id, p.pan_encrypted), _pan_context(p.id))
            out = RevealOut(field="pan", value=value)
            label = "Revealed PAN"
        else:
            if p.bank_account_encrypted is None or p.bank_key_id is None:
                raise NotFoundError("No bank account is on record for this partner.")
            value = self.cipher.decrypt(
                Sealed(p.bank_key_id, p.bank_account_encrypted), _bank_context(p.id)
            )
            out = RevealOut(field="bank_account", value=value)
            label = "Revealed bank account"
        await self._audit(ctx, client, label, p.partner_code, p.id)
        await self.session.commit()
        return out

    # --- bulk actions ------------------------------------------------------------------------

    async def bulk(self, ctx: AuthContext, body: BulkAction, client: ClientInfo) -> BulkResult:
        _require(ctx, body.action)
        org = ctx.organization.id
        if body.partner_ids is not None:
            ids = list(dict.fromkeys(body.partner_ids))
        else:
            ids = await self.repo.partner_ids(org, to_filters(body.filters), MAX_BULK + 1)
        if len(ids) > MAX_BULK:
            raise UnprocessableError(f"That is more than {MAX_BULK} partners. Narrow the filters.")
        if body.action == "assign_source_manager":
            await self._check_manager(ctx, body.source_manager_id)

        before = await self.repo.summaries(org, ids)
        changed: list[tuple[uuid.UUID, str]] = []
        if ids:
            try:
                changed = await self._bulk_run(ctx, body, ids)
            except IntegrityError as exc:
                await self.session.rollback()
                raise _conflict_from(exc) from exc
        done = {uid for uid, _ in changed}
        skipped = [
            SkippedPartner(
                id=uid,
                partner_code=before[uid][0] if uid in before else None,
                reason=self._skip_reason(body, before.get(uid)),
            )
            for uid in ids
            if uid not in done
        ]
        if changed:
            what = body.label or body.reason or ""
            note = f" ({what})" if what else ""
            await self._audit(
                ctx,
                client,
                _AUDIT[body.action],
                f"{len(changed)} changed, {len(skipped)} skipped{note}",
            )
        await self.session.commit()
        return BulkResult(
            action=body.action,
            changed=len(changed),
            skipped=len(skipped),
            changed_partners=[PartnerRef(id=uid, partner_code=c) for uid, c in changed],
            skipped_partners=skipped,
        )

    async def _bulk_run(
        self, ctx: AuthContext, body: BulkAction, ids: list[uuid.UUID]
    ) -> list[tuple[uuid.UUID, str]]:
        org = ctx.organization.id
        label = body.label or ""  # the schema requires a label for both label actions
        if body.action == "add_label":
            return await self.repo.add_label(org, ids, label, MAX_LABELS)
        if body.action == "remove_label":
            return await self.repo.remove_label(org, ids, label)
        if body.action == "assign_source_manager":
            return await self.repo.assign_source_manager(org, ids, body.source_manager_id)
        return await self._move(ctx, ids, body.action, body.reason)

    @staticmethod
    def _skip_reason(
        body: BulkAction, known: tuple[str, str, list[str], uuid.UUID | None] | None
    ) -> str:
        if known is None:
            return "Not found."
        _, status, labels, manager = known
        if body.action == "add_label":
            if body.label in labels:
                return "Already has this label."
            return f"Already has {MAX_LABELS} labels."
        if body.action == "remove_label":
            return "Does not have this label."
        if body.action == "assign_source_manager":
            if manager == body.source_manager_id:
                return "Already has this source manager."
            return "Changed by someone else at the same time."
        return f"The partner is {status}; it must be {_EXPECTED[body.action]}."

    # --- empanelment -------------------------------------------------------------------------

    async def set_projects(
        self, ctx: AuthContext, partner_id: uuid.UUID, body: EmpanelmentSet, client: ClientInfo
    ) -> PartnerDetail:
        org = ctx.organization.id
        partner = await self._partner(ctx, partner_id)
        if partner.status == "terminated" and body.projects:
            raise ConflictError("A terminated partner cannot be empanelled.")
        wanted = [p.project_id for p in body.projects]
        missing = set(wanted) - await self.repo.existing_projects(org, wanted)
        if missing:
            raise UnprocessableError(
                "Unknown project(s).", details=[{"project_id": str(m)} for m in sorted(missing)]
            )
        rule_ids = [p.commission_rule_id for p in body.projects if p.commission_rule_id]
        owners = await self.repo.rule_projects(org, rule_ids)
        wrong = [
            {"project_id": str(p.project_id), "commission_rule_id": str(p.commission_rule_id)}
            for p in body.projects
            if p.commission_rule_id and owners.get(p.commission_rule_id) != p.project_id
        ]
        if wrong:
            raise UnprocessableError(
                "A commission rule is not one of its project's rules.", details=wrong
            )
        rows = [
            {
                "partner_id": partner_id,
                "project_id": item.project_id,
                "organization_id": org,
                "commission_rule_id": item.commission_rule_id,
                "is_active": item.is_active,
                "created_by": ctx.user.id,
            }
            for item in body.projects
        ]
        code = partner.partner_code
        try:
            await self.repo.replace_empanelments(org, partner_id, rows)
            await self._audit(
                ctx, client, "Changed empanelment", f"{code}: {len(rows)} project(s)", partner_id
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        return await self.detail(ctx, partner_id)

    # --- commission rules --------------------------------------------------------------------

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> uuid.UUID:
        org = ctx.organization.id
        if not await self.repo.existing_projects(org, [project_id]):
            raise NotFoundError("Project not found.")
        return org

    @staticmethod
    def _check_triggers(tranches: list[TrancheIn]) -> None:
        if any(t.trigger == "collection_percent" for t in tranches):
            # Evaluating it needs the buyer's payments, which the finance module will provide.
            raise UnprocessableError(
                "collection_percent tranches need payment data, which is not available yet."
            )

    @staticmethod
    def _tranche_rows(
        org: uuid.UUID, rule_id: uuid.UUID, tranches: list[TrancheIn]
    ) -> list[dict[str, Any]]:
        return [
            {
                "id": uuid.uuid4(),
                "organization_id": org,
                "rule_id": rule_id,
                "seq": seq,
                "label": t.label,
                "trigger": t.trigger,
                "trigger_value": t.trigger_value,
                "share_percent": t.share_percent,
            }
            for seq, t in enumerate(tranches, start=1)
        ]

    @staticmethod
    def _rule_out(rule: CommissionRule, tranches: list[CommissionRuleTranche]) -> RuleOut:
        return RuleOut(
            id=rule.id,
            project_id=rule.project_id,
            name=rule.name,
            rate_percent=rule.rate_percent,
            basis=rule.basis,
            gst_percent=rule.gst_percent,
            is_default=rule.is_default,
            effective_from=rule.effective_from,
            effective_to=rule.effective_to,
            tranches=[
                TrancheOut(
                    seq=t.seq,
                    label=t.label,
                    trigger=t.trigger,
                    trigger_value=t.trigger_value,
                    share_percent=t.share_percent,
                )
                for t in tranches
            ],
            created_at=rule.created_at,
            updated_at=rule.updated_at,
        )

    async def list_rules(
        self, ctx: AuthContext, project_id: uuid.UUID, limit: int, offset: int
    ) -> tuple[list[RuleOut], int]:
        org = await self._project(ctx, project_id)
        rules, total = await self.repo.list_rules(org, project_id, limit, offset)
        tranches = await self.repo.tranches(org, [r.id for r in rules])
        return [self._rule_out(r, tranches[r.id]) for r in rules], total

    async def _rule_detail(
        self, org: uuid.UUID, project_id: uuid.UUID, rule_id: uuid.UUID
    ) -> RuleOut:
        rule = await self.repo.get_rule(org, project_id, rule_id)
        if rule is None:
            raise NotFoundError("Commission rule not found.")
        return self._rule_out(rule, (await self.repo.tranches(org, [rule_id]))[rule_id])

    async def create_rule(
        self, ctx: AuthContext, project_id: uuid.UUID, data: RuleCreate, client: ClientInfo
    ) -> RuleOut:
        org = await self._project(ctx, project_id)
        self._check_triggers(data.tranches)
        rule_id = uuid.uuid4()
        rule = CommissionRule(
            id=rule_id,
            organization_id=org,
            project_id=project_id,
            created_by=ctx.user.id,
            **data.model_dump(exclude={"tranches"}),
        )
        try:
            await self.repo.add_rule(rule)
            await self.repo.replace_tranches(
                org, rule_id, self._tranche_rows(org, rule_id, data.tranches)
            )
            await self.repo.check_deferred_rules()
            await self._audit(
                ctx, client, "Created commission rule", rule.name, rule_id, "commission_rule"
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        self.session.expire(rule)
        return await self._rule_detail(org, project_id, rule_id)

    async def update_rule(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        rule_id: uuid.UUID,
        data: RuleUpdate,
        client: ClientInfo,
    ) -> RuleOut:
        """Commissions copy a rule's numbers when created, so an edit never changes past ones."""
        org = await self._project(ctx, project_id)
        rule = await self.repo.get_rule(org, project_id, rule_id)
        if rule is None:
            raise NotFoundError("Commission rule not found.")
        if data.tranches is not None:
            self._check_triggers(data.tranches)
        values = data.model_dump(include=data.model_fields_set - {"tranches"})
        start = values.get("effective_from", rule.effective_from)
        end = values.get("effective_to", rule.effective_to)
        if end is not None and end <= start:
            raise UnprocessableError("effective_to must be after effective_from.")
        name = values.get("name", rule.name)
        try:
            for key, value in values.items():
                setattr(rule, key, value)
            await self.session.flush()
            if data.tranches is not None:
                await self.repo.replace_tranches(
                    org, rule_id, self._tranche_rows(org, rule_id, data.tranches)
                )
            await self.repo.check_deferred_rules()
            await self._audit(
                ctx, client, "Edited commission rule", name, rule_id, "commission_rule"
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        self.session.expire(rule)
        return await self._rule_detail(org, project_id, rule_id)


# --- download --------------------------------------------------------------------------------

EXPORT_COLUMNS = ("Name", "Partner code", "Status", "Company or firm", "Email", "Mobile")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _safe_cell(value: str | None) -> str:
    """Spreadsheet formula injection guard: a cell never starts with a formula character."""
    text = value or ""
    return f"'{text}" if text.startswith(_FORMULA_START) else text


ANALYTICS_COLUMNS = (
    "Name",
    "Partner code",
    "Status",
    "Leads",
    "Site visits",
    "Bookings",
    "Booking value",
    "Estimated commission",
)


def analytics_csv_chunks(rows: Sequence[PartnerAnalyticsRow]) -> Iterator[str]:
    """The partner analytics as CSV. Spreadsheets get text for names, numbers as they are."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(ANALYTICS_COLUMNS)
    for r in rows:
        writer.writerow(
            [
                _safe_cell(r.name),
                _safe_cell(r.partner_code),
                r.status,
                r.leads,
                r.site_visit_leads,
                r.bookings,
                r.booking_value,
                "" if r.commission_estimate is None else r.commission_estimate,
            ]
        )
    yield buffer.getvalue()


def csv_chunks(rows: Sequence[PartnerRow], batch: int = 500) -> Iterator[str]:
    """The CSV, encoded a batch of rows at a time, so the text is never all in memory at once."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(EXPORT_COLUMNS)
    for start in range(0, len(rows), batch):
        for r in rows[start : start + batch]:
            writer.writerow(
                [
                    _safe_cell(cell)
                    for cell in (r.name, r.partner_code, r.status, r.company_name, r.email,
                                 r.phone_e164)
                ]
            )  # fmt: skip
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)
    if buffer.tell():
        yield buffer.getvalue()


async def accrue_partner_commission(
    session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID, booking_id: uuid.UUID
) -> None:
    """Create an accrued partner_commissions row for a partner booking if not already created."""
    from sqlalchemy import text as sa_text

    existing = (
        await session.execute(
            sa_text(
                "SELECT 1 FROM partner_commissions "
                "WHERE organization_id = :oid AND booking_id = :bid LIMIT 1"
            ),
            {"oid": org, "bid": booking_id},
        )
    ).first()
    if existing is not None:
        return

    row = (
        await session.execute(
            sa_text(
                "SELECT b.status, b.agreement_value, b.base_price, l.partner_id, "
                "       p.commission_percent, p.tds_percent "
                "FROM bookings b "
                "JOIN leads l ON l.id = b.lead_id AND l.organization_id = b.organization_id "
                "JOIN partners p ON p.id = l.partner_id AND p.organization_id = b.organization_id "
                "WHERE b.organization_id = :oid AND b.project_id = :pid AND b.id = :bid"
            ),
            {"oid": org, "pid": project_id, "bid": booking_id},
        )
    ).first()
    if row is None or row[0] == "cancelled" or row[3] is None:
        return

    _, agreement_value, base_price, partner_id, partner_rate, partner_tds = row
    rule = (
        await session.execute(
            sa_text(
                "SELECT id, rate_percent, basis, gst_percent "
                "FROM commission_rules "
                "WHERE organization_id = :oid AND project_id = :pid "
                "  AND effective_from <= CURRENT_DATE "
                "  AND (effective_to IS NULL OR effective_to >= CURRENT_DATE) "
                "ORDER BY is_default DESC, created_at DESC LIMIT 1"
            ),
            {"oid": org, "pid": project_id},
        )
    ).first()

    rule_id = rule[0] if rule else None
    rate = (
        Decimal(str(rule[1]))
        if rule
        else (Decimal(str(partner_rate)) if partner_rate else Decimal("0"))
    )
    if rate <= 0:
        return
    basis = rule[2] if rule else "agreement_value"
    gst_pct = Decimal(str(rule[3])) if rule and rule[3] is not None else Decimal("0")
    tds_pct = Decimal(str(partner_tds)) if partner_tds is not None else Decimal("0")

    base_amt = Decimal(str(base_price if basis == "base_price" else agreement_value))
    gross = (base_amt * rate / Decimal("100")).quantize(Decimal("0.01"))
    tds = (gross * tds_pct / Decimal("100")).quantize(Decimal("0.01"))
    gst = (gross * gst_pct / Decimal("100")).quantize(Decimal("0.01"))
    net = max(Decimal("0.00"), gross + gst - tds)

    await session.execute(
        sa_text(
            "INSERT INTO partner_commissions "
            "(id, organization_id, project_id, partner_id, booking_id, rule_id, "
            " gross_amount, tds_amount, gst_amount, net_payable, status) "
            "VALUES (:id, :oid, :pid, :part, :bid, :rid, :gross, :tds, :gst, :net, 'accrued')"
        ),
        {
            "id": uuid.uuid4(),
            "oid": org,
            "pid": project_id,
            "part": partner_id,
            "bid": booking_id,
            "rid": rule_id,
            "gross": gross,
            "tds": tds,
            "gst": gst,
            "net": net,
        },
    )
