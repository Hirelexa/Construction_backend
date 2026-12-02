"""Customers, KYC and PAN: the rules, and the only place that commits for them.

PAN rules (docs/OWNERS_REQUIREMENTS.md section 3): stored encrypted with a keyed hash for duplicate
detection and the last four for display. The full PAN is never returned by a normal read, never
logged and never in an audit entry. ``reveal_pan`` is rate limited and audited every time.
"""

import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.rate_limit import Rule, consume, rate_key
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.owners.common import audit
from app.modules.owners.crypto import PanError, PanVault
from app.modules.owners.errors import (
    DuplicatePanError,
    IdempotencyMismatchError,
    PossibleDuplicatesError,
    StaleVersionError,
)
from app.modules.owners.export import MAX_EXPORT_ROWS, ExportFormat, export_stream
from app.modules.owners.models import Customer
from app.modules.owners.projection import customer_out, document_out
from app.modules.owners.repository import CustomerFilters, OwnersRepository
from app.modules.owners.schemas import (
    CustomerActionRequest,
    CustomerActionResult,
    CustomerCreate,
    CustomerDetail,
    CustomerListItem,
    CustomerOut,
    CustomerStats,
    CustomerUpdate,
    KeysetPage,
    OwnedUnit,
)

# What each action needs: the customer's current KYC status and the permission.
_PERMISSION = {
    "submit_kyc": "owners:edit",
    "verify_kyc": "owners:verify_kyc",
    "reject_kyc": "owners:verify_kyc",
    "archive": "owners:edit",
    "restore": "owners:edit",
    "reveal_pan": "owners:reveal_pan",
    "erase": "owners:manage_templates",  # the manager action of the requirements
}
_FROM = {
    "submit_kyc": ("pending", "rejected"),
    "verify_kyc": ("submitted",),
    "reject_kyc": ("submitted",),
}
_AUDIT = {
    "submit_kyc": "KYC submitted",
    "verify_kyc": "KYC verified",
    "reject_kyc": "KYC rejected",
    "archive": "Customer archived",
    "restore": "Customer restored",
    "reveal_pan": "PAN revealed",
    "erase": "Customer erased",
}
ERASED_NAME = "Erased customer"
_REVEAL_WINDOW = 3600
# Changing any of these on a verified customer sends them back to KYC review.
_IDENTITY_FIELDS = ("full_name", "pan", "date_of_birth")


class CustomerService:
    def __init__(
        self,
        session: AsyncSession,
        vault: PanVault,
        *,
        reveals_per_hour: int,
        two_person_kyc: bool,
        erasure_retention_days: int = 2920,
    ) -> None:
        self.session = session
        self.repo = OwnersRepository(session)
        self.vault = vault
        self.reveals_per_hour = reveals_per_hour
        self.two_person_kyc = two_person_kyc
        self.erasure_retention = timedelta(days=erasure_retention_days)

    # --- reads ------------------------------------------------------------------------------

    async def list_customers(
        self, ctx: AuthContext, f: CustomerFilters, *, cursor: str | None, limit: int
    ) -> KeysetPage[CustomerListItem]:
        await self._check_scope(ctx, f)
        rows, next_cursor = await self.repo.list_customers(
            ctx.organization.id, f, cursor=cursor, limit=limit
        )
        items = [
            CustomerListItem(
                **customer_out(row[0], units=int(row.units)).model_dump(),
                document_count=int(row.docs),
                unit_numbers=sorted(row.numbers or []),
            )
            for row in rows
        ]
        return KeysetPage[CustomerListItem](items=items, next_cursor=next_cursor)

    async def stats(self, ctx: AuthContext, f: CustomerFilters) -> CustomerStats:
        await self._check_scope(ctx, f)
        row = await self.repo.customer_stats(ctx.organization.id, f)
        return CustomerStats(
            total=row.total,
            kyc_pending=row.pending,
            kyc_submitted=row.submitted,
            kyc_verified=row.verified,
            kyc_rejected=row.rejected,
            nri=row.nri,
            multi_unit=row.multi,
        )

    async def export(
        self, ctx: AuthContext, client: ClientInfo, f: CustomerFilters, fmt: ExportFormat
    ) -> AsyncIterator[bytes]:
        """The same projection as the directory list. Audited with the row count."""
        await self._check_scope(ctx, f)
        stats = await self.repo.customer_stats(ctx.organization.id, f)
        await audit(
            self.session,
            ctx,
            client,
            "Customers exported",
            target_type="customer",
            target_id=None,
            detail=f"{min(int(stats.total), MAX_EXPORT_ROWS)} rows, {fmt}",
        )
        await self.session.commit()
        header = [
            "Name",
            "Phone",
            "Email",
            "City",
            "State",
            "NRI",
            "KYC",
            "PAN (last 4)",
            "Units owned",
            "Units",
            "Documents",
            "Created",
        ]
        return export_stream(fmt, header, self._export_rows(ctx, f))

    async def _export_rows(self, ctx: AuthContext, f: CustomerFilters) -> AsyncIterator[list[Any]]:
        async for row in self.repo.stream_customers(ctx.organization.id, f):
            c: Customer = row[0]
            yield [
                c.full_name,
                c.phone_e164,
                c.email,
                c.city,
                c.state,
                c.is_nri,
                c.kyc_status,
                c.pan_last4,
                int(row.units),
                ", ".join(sorted(row.numbers or [])),
                int(row.docs),
                c.created_at,
            ]

    async def detail(self, ctx: AuthContext, customer_id: uuid.UUID) -> CustomerDetail:
        org = ctx.organization.id
        customer = await self._get(org, customer_id)
        units = await self.repo.owned_units(org, customer_id)
        documents = await self.repo.list_documents(
            org, customer_id=customer_id, booking_id=None, history=False
        )
        live = sum(1 for u in units if u.booking_status != "cancelled")
        return CustomerDetail(
            **customer_out(customer, units=live).model_dump(),
            units=[OwnedUnit.model_validate(u, from_attributes=True) for u in units],
            documents=[document_out(d) for d in documents],
        )

    async def _check_scope(self, ctx: AuthContext, f: CustomerFilters) -> None:
        if f.project_id is not None and not await self.repo.project_name(
            ctx.organization.id, f.project_id
        ):
            raise NotFoundError("Project not found.")

    async def _get(self, org: uuid.UUID, customer_id: uuid.UUID, *, lock: bool = False) -> Customer:
        customer = await self.repo.get_customer(org, customer_id, lock=lock)
        if customer is None:
            raise NotFoundError("Customer not found.")
        return customer

    # --- create -----------------------------------------------------------------------------

    async def create(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        data: CustomerCreate,
        *,
        idempotency_key: str | None,
    ) -> tuple[int, dict[str, Any]]:
        org = ctx.organization.id
        stored_key = None
        request_hash = hashlib.sha256(
            data.model_dump_json(exclude={"allow_duplicates"}).encode()
        ).hexdigest()
        if idempotency_key:
            stored_key = f"owners-customer:{org}:{idempotency_key}"
            previous = await self.repo.get_idempotent(stored_key)
            if previous is not None:
                if previous.request_hash != request_hash:
                    raise IdempotencyMismatchError
                stored = previous.response_body
                if isinstance(stored, str):
                    stored = json.loads(stored)
                return int(previous.response_code), dict(stored)

        customer = await self.create_in_transaction(ctx, client, data)
        body = customer_out(customer).model_dump(mode="json")
        if stored_key:
            await self.repo.put_idempotent(stored_key, request_hash, 201, body)
        await self.session.commit()
        return 201, body

    async def create_in_transaction(
        self, ctx: AuthContext, client: ClientInfo, data: CustomerCreate
    ) -> Customer:
        """Check and add the customer and write the audit entry, without committing. ``create``
        commits after it; the booking form calls it inside its own transaction, so the booking, its
        buyers and its payment are saved together or not at all."""
        org = ctx.organization.id
        if not data.phone and not data.email:
            raise UnprocessableError("Give a phone number or an email address.")
        sealed = None
        if data.pan:
            sealed = self._seal(data.pan)
            existing = await self.repo.customer_by_pan(org, sealed.digest)
            if existing is not None:
                raise self._duplicate_pan(existing)
        if not data.allow_duplicates:
            matches = await self.repo.soft_matches(org, phone=data.phone, email=data.email)
            if matches:
                raise PossibleDuplicatesError(
                    details=[self._match(m, data.phone, data.email) for m in matches]
                )
        if data.source_lead_id and not await self.repo.lead_exists(org, data.source_lead_id):
            raise UnprocessableError("The lead was not found.")

        customer = Customer(
            organization_id=org,
            salutation=data.salutation,
            full_name=data.full_name,
            relation_type=data.relation_type,
            relative_name=data.relative_name,
            occupation=data.occupation,
            email=data.email,
            phone_e164=data.phone,
            alternate_phone=data.alternate_phone,
            date_of_birth=data.date_of_birth,
            address_line=data.address_line,
            landmark=data.landmark,
            city=data.city,
            state=data.state,
            postal_code=data.postal_code,
            country_code=(data.country_code or "IN").upper(),
            is_nri=bool(data.is_nri),
            aadhaar_last4=data.aadhaar_last4,
            source_lead_id=data.source_lead_id,
            created_by=ctx.user.id,
        )
        if sealed is not None:
            customer.pan_encrypted = sealed.encrypted
            customer.pan_key_id = sealed.key_id
            customer.pan_hash = sealed.digest
            customer.pan_last4 = sealed.last4
        try:
            async with self.session.begin_nested():
                await self.repo.add_customer(customer)
        except IntegrityError as exc:
            # Two people saving the same PAN at once: one wins, the other gets the existing one.
            if "uq_customers_pan" in str(exc.orig) and sealed is not None:
                winner = await self.repo.customer_by_pan(org, sealed.digest)
                if winner is not None:
                    raise self._duplicate_pan(winner) from exc
            raise
        await audit(
            self.session,
            ctx,
            client,
            "Customer created",
            target_type="customer",
            target_id=customer.id,
            detail="Customer created",
        )
        return customer

    # --- edit -------------------------------------------------------------------------------

    async def update(
        self, ctx: AuthContext, client: ClientInfo, customer_id: uuid.UUID, data: CustomerUpdate
    ) -> CustomerOut:
        org = ctx.organization.id
        customer = await self._get(org, customer_id, lock=True)
        if customer.version != data.version:
            raise StaleVersionError
        if customer.anonymized_at is not None:
            raise ConflictError("An erased customer cannot be edited.")
        if customer.archived_at is not None:
            raise ConflictError("An archived customer cannot be edited. Restore it first.")

        provided = data.model_fields_set - {"version"}
        changed: list[str] = []

        def set_field(attr: str, field_name: str, value: Any) -> None:
            if getattr(customer, attr) != value:
                setattr(customer, attr, value)
                changed.append(field_name)

        simple = {
            "salutation": "salutation",
            "full_name": "full_name",
            "relation_type": "relation_type",
            "relative_name": "relative_name",
            "occupation": "occupation",
            "email": "email",
            "phone": "phone_e164",
            "alternate_phone": "alternate_phone",
            "date_of_birth": "date_of_birth",
            "address_line": "address_line",
            "landmark": "landmark",
            "city": "city",
            "state": "state",
            "postal_code": "postal_code",
            "is_nri": "is_nri",
            "aadhaar_last4": "aadhaar_last4",
        }
        for name, attr in simple.items():
            if name in provided:
                value = getattr(data, name)
                if name == "full_name" and not value:
                    raise UnprocessableError("The name cannot be empty.")
                if name == "is_nri" and value is None:
                    continue
                set_field(attr, name, value)
        if "country_code" in provided and data.country_code:
            set_field("country_code", "country_code", data.country_code.upper())
        if "pan" in provided:
            self._edit_pan(customer, data.pan, changed, org)
            if "pan" in changed and customer.pan_hash:
                # No autoflush: flushing the edit first would hit the unique index (a 500)
                # before this friendly check (a 409 naming the existing customer) could run.
                with self.session.no_autoflush:
                    clash = await self.repo.customer_by_pan(org, customer.pan_hash)
                if clash is not None and clash.id != customer.id:
                    raise self._duplicate_pan(clash)
        if not customer.phone_e164 and not customer.email:
            raise UnprocessableError("Keep a phone number or an email address.")
        if not changed:
            return await self._out(customer)

        if customer.kyc_status == "verified" and any(f in changed for f in _IDENTITY_FIELDS):
            customer.kyc_status = "pending"
            customer.kyc_reviewed_by = None
            customer.kyc_reviewed_at = None
            customer.kyc_note = None
            changed.append("kyc_reset")
        customer.version += 1
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            if "uq_customers_pan" in str(exc.orig) and customer.pan_hash:
                winner = await self.repo.customer_by_pan(org, customer.pan_hash)
                if winner is not None and winner.id != customer.id:
                    raise self._duplicate_pan(winner) from exc
            raise
        await audit(
            self.session,
            ctx,
            client,
            "Customer edited",
            target_type="customer",
            target_id=customer.id,
            detail="Changed: " + ", ".join(changed),
        )
        await self.session.commit()
        await self.session.refresh(customer)
        return await self._out(customer)

    def _edit_pan(
        self, customer: Customer, pan: str | None, changed: list[str], org: uuid.UUID
    ) -> None:
        if pan is None:
            if customer.pan_hash is not None:
                customer.pan_encrypted = None
                customer.pan_key_id = None
                customer.pan_hash = None
                customer.pan_last4 = None
                changed.append("pan")
            return
        sealed = self._seal(pan)
        if sealed.digest == customer.pan_hash:
            return
        customer.pan_encrypted = sealed.encrypted
        customer.pan_key_id = sealed.key_id
        customer.pan_hash = sealed.digest
        customer.pan_last4 = sealed.last4
        changed.append("pan")

    # --- actions ----------------------------------------------------------------------------

    async def act(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        customer_id: uuid.UUID,
        request: CustomerActionRequest,
    ) -> CustomerActionResult:
        action = request.action
        if _PERMISSION[action] not in ctx.permissions:
            raise ForbiddenError
        org = ctx.organization.id
        if action == "reveal_pan":
            return await self._reveal_pan(ctx, client, customer_id)

        customer = await self._get(org, customer_id, lock=True)
        if request.version is not None and customer.version != request.version:
            raise StaleVersionError
        if customer.anonymized_at is not None:
            raise ConflictError("This customer was erased.")
        now = datetime.now(UTC)
        note = (request.note or "").strip() or None

        if action in _FROM:
            if customer.kyc_status not in _FROM[action]:
                raise ConflictError(
                    f"KYC is {customer.kyc_status}; it must be {' or '.join(_FROM[action])}."
                )
            if customer.archived_at is not None:
                raise ConflictError("The customer is archived.")
        if action == "submit_kyc":
            customer.kyc_status = "submitted"
            customer.kyc_reviewed_by = None
            customer.kyc_reviewed_at = None
            customer.kyc_note = note
        elif action == "verify_kyc":
            if self.two_person_kyc and ctx.user.id in await self.repo.kyc_uploaders(
                org, customer.id
            ):
                raise ForbiddenError(
                    "The person who uploaded the KYC documents cannot be the one who verifies them."
                )
            customer.kyc_status = "verified"
            customer.kyc_reviewed_by = ctx.user.id
            customer.kyc_reviewed_at = now
            customer.kyc_note = note
        elif action == "reject_kyc":
            if not note:
                raise UnprocessableError("A note is needed to reject KYC.")
            customer.kyc_status = "rejected"
            customer.kyc_reviewed_by = ctx.user.id
            customer.kyc_reviewed_at = now
            customer.kyc_note = note
        elif action == "archive":
            if customer.archived_at is not None:
                raise ConflictError("The customer is already archived.")
            if await self.repo.customer_has_live_booking(org, customer.id):
                raise ConflictError(
                    "The customer is on a booking that is not cancelled, so cannot be archived."
                )
            customer.archived_at = now
        elif action == "restore":
            if customer.archived_at is None:
                raise ConflictError("The customer is not archived.")
            customer.archived_at = None
        else:  # erase
            await self._erase(org, customer, now)
        customer.version += 1
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            if "uq_customers_pan" in str(exc.orig):
                raise ConflictError(
                    "Another customer now has this PAN, so this one cannot be restored."
                ) from exc
            raise
        await audit(
            self.session,
            ctx,
            client,
            _AUDIT[action],
            target_type="customer",
            target_id=customer.id,
            detail=_AUDIT[action],
        )
        await self.session.commit()
        await self.session.refresh(customer)
        return CustomerActionResult(customer=await self._out(customer))

    async def _reveal_pan(
        self, ctx: AuthContext, client: ClientInfo, customer_id: uuid.UUID
    ) -> CustomerActionResult:
        org = ctx.organization.id
        # Rate limited per user, before anything else (this call commits the counter).
        await consume(
            self.session,
            rate_key("owners-pan-reveal", str(ctx.user.id)),
            [Rule(limit=self.reveals_per_hour, window_seconds=_REVEAL_WINDOW)],
        )
        customer = await self._get(org, customer_id)
        if customer.pan_encrypted is None or customer.pan_key_id is None:
            raise UnprocessableError("This customer has no PAN on file.")
        try:
            pan = self.vault.open(customer.pan_encrypted, customer.pan_key_id)
        except PanError as exc:
            raise ConflictError(
                "The PAN could not be decrypted. Check the encryption keys."
            ) from exc
        await audit(
            self.session,
            ctx,
            client,
            "PAN revealed",
            target_type="customer",
            target_id=customer.id,
            detail="PAN revealed",  # who: the actor; which customer: the target
        )
        await self.session.commit()
        return CustomerActionResult(customer=await self._out(customer), pan=pan)

    async def _erase(self, org: uuid.UUID, customer: Customer, now: datetime) -> None:
        """Anonymise a customer for an erasure request (docs/OWNERS_REQUIREMENTS.md section 3).

        Only an archived customer (so with no live booking), and only after the retention period
        the legal adviser sets (OWNERS_ERASURE_RETENTION_DAYS, counted from the archive date).
        The row stays, because cancelled bookings and the audit log point at it; the personal
        fields are blanked and the customer's documents are deleted (the purge job removes the
        files).
        """
        if customer.archived_at is None:
            raise ConflictError("Archive the customer first; only archived customers are erased.")
        if await self.repo.customer_has_live_booking(org, customer.id):
            raise ConflictError("The customer is on a booking that is not cancelled.")
        allowed_from = customer.archived_at + self.erasure_retention
        if now < allowed_from:
            raise ConflictError(
                "The retention period has not ended; erasure is possible from "
                f"{allowed_from:%d %b %Y}."
            )
        for name in (
            "email",
            "phone_e164",
            "alternate_phone",
            "date_of_birth",
            "address_line",
            "city",
            "state",
            "postal_code",
            "pan_encrypted",
            "pan_key_id",
            "pan_hash",
            "pan_last4",
            "aadhaar_last4",
            "occupation",
            "kyc_note",
        ):
            setattr(customer, name, None)
        customer.full_name = ERASED_NAME
        customer.anonymized_at = now
        await self.repo.delete_customer_documents(org, customer.id, now)

    # --- helpers ----------------------------------------------------------------------------

    async def _out(self, customer: Customer) -> CustomerOut:
        units = await self.repo.units_owned(customer.organization_id, customer.id)
        return customer_out(customer, units=units)

    def _seal(self, pan: str) -> Any:
        try:
            return self.vault.seal(pan)
        except PanError as exc:
            raise UnprocessableError(str(exc), details=[{"field": "pan"}]) from exc

    @staticmethod
    def _duplicate_pan(existing: Customer) -> DuplicatePanError:
        return DuplicatePanError(
            details=[
                {
                    "customer_id": str(existing.id),
                    "full_name": existing.full_name,
                    "pan_last4": existing.pan_last4,
                }
            ]
        )

    @staticmethod
    def _match(c: Customer, phone: str | None, email: str | None) -> dict[str, Any]:
        matched = []
        if phone and c.phone_e164 == phone:
            matched.append("phone")
        if email and c.email and c.email.lower() == email:
            matched.append("email")
        return {
            "customer_id": str(c.id),
            "full_name": c.full_name,
            "phone": c.phone_e164,
            "email": c.email,
            "kyc_status": c.kyc_status,
            "matched_on": matched,
        }
