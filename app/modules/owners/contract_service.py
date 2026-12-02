"""Contract templates and generated contracts.

A template is plain text with fixed ``{{placeholders}}`` and is never run as a template language
(see ``contracts.py``). Editing a template creates a new version; a generated contract stores the
filled-in text and the values, so it never changes afterwards (database triggers enforce both).
"""

import contextlib
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.files import FileStorage, Upload
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.owners import aos, contracts
from app.modules.owners.common import audit
from app.modules.owners.crypto import PanError, PanVault
from app.modules.owners.document_service import DocumentService
from app.modules.owners.models import Contract, ContractTemplate, Customer
from app.modules.owners.projection import document_out
from app.modules.owners.repository import OwnersRepository
from app.modules.owners.schemas import (
    ContractDetail,
    DocumentOut,
    TemplateCreate,
    TemplateDetail,
    TemplateOut,
)

MANAGER = "owners:manage_templates"
REVEAL_PAN = "owners:reveal_pan"  # without it, a contract prints the PAN masked
COPY_LABELS = ("Company copy", "Customer copy", "Copy 3", "Copy 4", "Copy 5")


class ContractService:
    def __init__(
        self, session: AsyncSession, storage: FileStorage, vault: PanVault | None = None
    ) -> None:
        self.session = session
        self.vault = vault
        self.repo = OwnersRepository(session)
        self.documents = DocumentService(session, storage)

    # --- templates --------------------------------------------------------------------------

    async def list_templates(
        self, ctx: AuthContext, project_id: uuid.UUID, *, all_versions: bool
    ) -> list[TemplateOut]:
        await self._project(ctx, project_id)
        rows = await self.repo.list_templates(
            ctx.organization.id, project_id, all_versions=all_versions
        )
        return [TemplateOut.model_validate(r) for r in rows]

    async def get_template(self, ctx: AuthContext, template_id: uuid.UUID) -> TemplateDetail:
        template = await self.repo.get_template(ctx.organization.id, template_id)
        if template is None:
            raise NotFoundError("Template not found.")
        return TemplateDetail.model_validate(template)

    async def create_template(
        self, ctx: AuthContext, client: ClientInfo, data: TemplateCreate
    ) -> TemplateDetail:
        org = ctx.organization.id
        await self._project(ctx, data.project_id)
        unknown = contracts.unknown_placeholders(data.body)
        if unknown:
            raise UnprocessableError(
                "The template uses placeholders that do not exist: " + ", ".join(unknown) + ".",
                details=[
                    {"field": "body", "unknown": unknown, "allowed": list(contracts.PLACEHOLDERS)}
                ],
            )
        version = await self.repo.next_template_version(org, data.project_id, data.name)
        await self.repo.deactivate_templates(org, data.project_id, data.name)
        template = ContractTemplate(
            organization_id=org,
            project_id=data.project_id,
            name=data.name,
            version=version,
            body=data.body,
            created_by=ctx.user.id,
        )
        try:
            async with self.session.begin_nested():
                await self.repo.add_template(template)
        except IntegrityError as exc:  # two people saving the same name at once
            raise ConflictError(
                "Someone else just saved this template. Reload and try again."
            ) from exc
        await audit(
            self.session,
            ctx,
            client,
            "Contract template saved",
            target_type="contract_template",
            target_id=template.id,
            detail=f"{template.name} version {template.version}",
        )
        await self.session.commit()
        return TemplateDetail.model_validate(template)

    async def deactivate_template(
        self, ctx: AuthContext, client: ClientInfo, template_id: uuid.UUID
    ) -> TemplateOut:
        template = await self.repo.get_template(ctx.organization.id, template_id, lock=True)
        if template is None:
            raise NotFoundError("Template not found.")
        if template.is_active:
            template.is_active = False
            await self.session.flush()
            await audit(
                self.session,
                ctx,
                client,
                "Contract template switched off",
                target_type="contract_template",
                target_id=template.id,
                detail=f"{template.name} version {template.version}",
            )
            await self.session.commit()
        return TemplateOut.model_validate(template)

    # --- contracts --------------------------------------------------------------------------

    def _person(self, c: Customer, *, full_pan: bool) -> aos.Person:
        pan = f"XXXXXX{c.pan_last4}" if c.pan_last4 else None
        if full_pan and self.vault is not None and c.pan_encrypted and c.pan_key_id:
            # A key that cannot open it leaves the masked PAN.
            with contextlib.suppress(PanError):
                pan = self.vault.open(c.pan_encrypted, c.pan_key_id)
        address = ", ".join(
            part for part in (c.address_line, c.landmark, c.city, c.state, c.postal_code) if part
        )
        return aos.Person(
            salutation=c.salutation,
            full_name=c.full_name,
            relation_type=c.relation_type,
            relative_name=c.relative_name,
            date_of_birth=c.date_of_birth,
            occupation=c.occupation,
            pan=pan,
            address=address,
            email=c.email,
        )

    async def generate(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        booking_id: uuid.UUID,
        template_id: uuid.UUID | None,
    ) -> ContractDetail:
        org = ctx.organization.id
        booking = await self.repo.get_booking(org, project_id, booking_id, lock=True)
        if booking is None:
            raise NotFoundError("Booking not found.")
        if booking.status == "cancelled":
            raise ConflictError("A cancelled booking cannot have a contract.")

        parties = await self.repo.parties(org, booking_id)
        primary = next((p for p in parties if p.role == "primary"), None)
        if primary is None:
            raise UnprocessableError("Add a primary buyer before generating a contract.")

        if template_id is not None:
            template = await self.repo.get_template(org, template_id)
            if template is None or template.project_id != project_id:
                raise UnprocessableError("The template was not found for this project.")
            if not template.is_active:
                raise UnprocessableError("That template version is switched off.")
        else:
            template = await self.repo.active_template(org, project_id)
            if template is None:
                raise UnprocessableError("This project has no active contract template.")

        latest = await self.repo.latest_contract(org, booking_id)
        if (
            latest is not None
            and latest.signed_document_id is not None
            and MANAGER not in ctx.permissions
        ):
            raise ForbiddenError("The contract is signed. Only a manager can generate it again.")

        context = await self.repo.render_context(org, booking_id)
        if context is None:  # pragma: no cover - the booking was just locked
            raise NotFoundError("Booking not found.")
        co_owners = [p.full_name for p in parties if p.role == "co_owner"]
        values = {
            "customer_name": primary.full_name,
            "co_owner": ("and " + ", ".join(co_owners)) if co_owners else "",
            "phone": primary.phone or "",
            "unit": context.unit_number,
            "tower": context.tower,
            "floor": str(context.floor),
            "type": context.unit_type,
            "area": f"{context.saleable_area:f}".rstrip("0").rstrip("."),
            "agreement_value": contracts.inr(context.agreement_value),
            "booking_id": str(context.booking_number),
            "date": contracts.day(context.booked_on),
            "booking_date": contracts.day(context.booked_on),
            "agreement_date": contracts.day(context.agreement_date),
            "project_name": context.project_name,
        }
        # The Agreement of Sale's facts: the buyers, the area statement, the price, the money
        # received and the payment schedule.
        full_pan = REVEAL_PAN in ctx.permissions and self.vault is not None
        people = [
            self._person(c, full_pan=full_pan)
            for c in await self.repo.contract_people(org, booking_id)
        ]
        values |= aos.values(
            context=context,
            people=people,
            gst_amount=await self.repo.gst_amount(org, booking_id),
            receipt_rows=await self.repo.booking_receipts(org, booking_id),
            schedule_rows=await self.repo.booking_schedule(org, booking_id),
            today=datetime.now(UTC).date(),
        )
        values = {
            k: contracts.clean_value(v, block=k in contracts.BLOCKS) for k, v in values.items()
        }
        contract = Contract(
            organization_id=org,
            project_id=project_id,
            booking_id=booking_id,
            template_id=template.id,
            generation=(latest.generation if latest else 0) + 1,
            rendered_body=contracts.render(template.body, values),
            placeholder_values=values,
            generated_by=ctx.user.id,
        )
        await self.repo.add_contract(contract)
        await audit(
            self.session,
            ctx,
            client,
            "Contract generated",
            target_type="contract",
            target_id=contract.id,
            detail=f"Booking {booking.booking_number}, generation {contract.generation}"
            + (", full PAN printed" if full_pan else ""),
        )
        await self.session.commit()
        return self._detail(contract, template)

    async def list_for_booking(
        self, ctx: AuthContext, project_id: uuid.UUID, booking_id: uuid.UUID
    ) -> list[dict[str, Any]]:
        if await self.repo.get_booking(ctx.organization.id, project_id, booking_id) is None:
            raise NotFoundError("Booking not found.")
        rows = await self.repo.contracts_for_booking(ctx.organization.id, booking_id)
        return [
            {
                "id": c.id,
                "booking_id": c.booking_id,
                "template_id": c.template_id,
                "template_name": c.template_name,
                "template_version": c.template_version,
                "generation": c.generation,
                "signed": c.signed_document_id is not None,
                "signed_document_id": c.signed_document_id,
                "generated_by": c.generated_by,
                "generated_at": c.generated_at,
            }
            for c in rows
        ]

    async def get(self, ctx: AuthContext, contract_id: uuid.UUID) -> ContractDetail:
        contract = await self._contract(ctx, contract_id)
        label = await self.repo.template_label(ctx.organization.id, contract.template_id)
        template = ContractTemplate(
            id=contract.template_id,
            name=label.name if label else "",
            version=label.version if label else 0,
        )
        return self._detail(contract, template)

    async def pdf(self, ctx: AuthContext, contract_id: uuid.UUID, copies: int) -> bytes:
        contract = await self._contract(ctx, contract_id)
        copies = max(1, min(copies, contracts.MAX_COPIES))
        return contracts.make_pdf(contract.rendered_body, copies=copies, labels=COPY_LABELS)

    async def attach_signed_copy(
        self, ctx: AuthContext, client: ClientInfo, contract_id: uuid.UUID, upload: Upload
    ) -> DocumentOut:
        org = ctx.organization.id
        contract = await self.repo.get_contract(org, contract_id, lock=True)
        if contract is None:
            raise NotFoundError("Contract not found.")
        latest = await self.repo.latest_contract(org, contract.booking_id)
        if latest is None or latest.id != contract.id:
            raise ConflictError("The signed copy is attached to the latest generation only.")
        if contract.signed_document_id is not None:
            raise ConflictError("This contract already has its signed copy.")
        doc = await self.documents.store(
            ctx,
            upload,
            doc_type="agreement_signed",
            customer_id=None,
            booking_id=contract.booking_id,
            contract_id=contract.id,
        )
        await self.session.execute(
            update(Contract).where(Contract.id == contract.id).values(signed_document_id=doc.id)
        )
        await audit(
            self.session,
            ctx,
            client,
            "Signed copy attached",
            target_type="contract",
            target_id=contract.id,
            detail=f"Generation {contract.generation}",
        )
        await self.session.commit()
        return document_out(doc)

    # --- helpers ----------------------------------------------------------------------------

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> None:
        if await self.repo.project_name(ctx.organization.id, project_id) is None:
            raise NotFoundError("Project not found.")

    async def _contract(self, ctx: AuthContext, contract_id: uuid.UUID) -> Contract:
        contract = await self.repo.get_contract(ctx.organization.id, contract_id)
        if contract is None:
            raise NotFoundError("Contract not found.")
        return contract

    @staticmethod
    def _detail(contract: Contract, template: ContractTemplate) -> ContractDetail:
        return ContractDetail(
            id=contract.id,
            booking_id=contract.booking_id,
            template_id=contract.template_id,
            template_name=template.name,
            template_version=template.version,
            generation=contract.generation,
            signed=contract.signed_document_id is not None,
            signed_document_id=contract.signed_document_id,
            generated_by=contract.generated_by,
            generated_at=contract.generated_at,
            rendered_body=contract.rendered_body,
            placeholder_values=contract.placeholder_values,
        )
