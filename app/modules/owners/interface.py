"""The owners module's public interface for the booking form (sales).

Sales never reaches into owners' models, repository or services. It calls these functions, which
keep the rules in one place: a customer is created (or an existing one chosen) with the same PAN and
duplicate checks as the customer API, the buyers of the booking are set with the same share rules,
and the deposits go to the booking's details. **Nothing here commits**: the caller's transaction
decides, so a booking, its buyers, its deposits and its payment are saved together or not at all.

The caller checks the permission (``owners:edit``) before calling.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, Decimal

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.owners.booking_service import BookingOwnersService
from app.modules.owners.crypto import PanVault
from app.modules.owners.models import Customer
from app.modules.owners.repository import CustomerFilters, apply_customer_filters
from app.modules.owners.schemas import CustomerCreate, DetailsUpdate, PartiesReplace, PartyIn
from app.modules.owners.service import CustomerService
from app.modules.search.helpers import join_detail, mask_email, mask_phone, prefix_rank, words
from app.modules.search.types import SearchHit

CENT = Decimal("0.01")


@dataclass(frozen=True)
class ApplicantData:
    """One applicant of the booking form. Give ``customer_id`` to use an existing customer (nothing
    on that customer is changed); otherwise a customer is created from the rest."""

    full_name: str
    customer_id: uuid.UUID | None = None
    phone: str | None = None
    email: str | None = None
    salutation: str | None = None
    relation_type: str | None = None
    relative_name: str | None = None
    occupation: str | None = None
    date_of_birth: date | None = None
    pan: str | None = None
    aadhaar_last4: str | None = None
    address_line: str | None = None
    landmark: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None


def _customers(session: AsyncSession, settings: Settings) -> CustomerService:
    vault = PanVault(settings.pan_keys, settings.owners_pan_hash_key.get_secret_value().encode())
    return CustomerService(
        session,
        vault,
        reveals_per_hour=settings.owners_pan_reveals_per_hour,
        two_person_kyc=settings.kyc_two_person,
        erasure_retention_days=settings.owners_erasure_retention_days,
    )


def shares(count: int) -> list[Decimal]:
    """Equal shares that add up to exactly 100; the first (primary) buyer takes the remainder."""
    each = (Decimal(100) / count).quantize(CENT, rounding=ROUND_DOWN)
    return [Decimal(100) - each * (count - 1)] + [each] * (count - 1)


async def save_applicants(
    session: AsyncSession,
    settings: Settings,
    ctx: AuthContext,
    client: ClientInfo,
    *,
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    lead_id: uuid.UUID,
    applicants: Sequence[ApplicantData],
) -> list[uuid.UUID]:
    """Make the customers and set them as the booking's buyers: the first is the primary buyer, the
    others co-owners, with equal shares. Returns the customer ids in the same order.

    A person who matches an existing customer by phone or email is refused with the same
    ``possible_duplicates`` conflict as the customer API, naming the matches; the caller sends the
    chosen customer's id instead."""
    customers = _customers(session, settings)
    org = ctx.organization.id
    ids: list[uuid.UUID] = []
    for position, person in enumerate(applicants):
        if person.customer_id is not None:
            existing = await customers.repo.get_customer(org, person.customer_id)
            if existing is None:
                raise NotFoundError("Customer not found.")
            if existing.archived_at is not None or existing.anonymized_at is not None:
                raise ConflictError(f"{existing.full_name} is archived or erased.")
            ids.append(existing.id)
            continue
        try:
            details = CustomerCreate(
                full_name=person.full_name,
                phone=person.phone,
                email=person.email,
                salutation=person.salutation,
                relation_type=person.relation_type,
                relative_name=person.relative_name,
                occupation=person.occupation,
                date_of_birth=person.date_of_birth,
                pan=person.pan,
                aadhaar_last4=person.aadhaar_last4,
                address_line=person.address_line,
                landmark=person.landmark,
                city=person.city,
                state=person.state,
                postal_code=person.postal_code,
                source_lead_id=lead_id if position == 0 else None,
            )
        except ValidationError as exc:
            raise UnprocessableError(
                f"Applicant {position + 1}: " + "; ".join(e["msg"] for e in exc.errors()),
                details=[
                    {"applicant": position + 1, "field": ".".join(str(p) for p in e["loc"])}
                    for e in exc.errors()
                ],
            ) from exc
        made = await customers.create_in_transaction(ctx, client, details)
        ids.append(made.id)

    portions = shares(len(ids))
    await BookingOwnersService(session).replace_parties(
        ctx,
        client,
        project_id,
        booking_id,
        PartiesReplace(
            parties=[
                PartyIn(
                    customer_id=customer_id,
                    role="primary" if position == 0 else "co_owner",
                    share_percent=portions[position],
                )
                for position, customer_id in enumerate(ids)
            ]
        ),
        commit=False,
    )
    return ids


async def save_deposits(
    session: AsyncSession,
    ctx: AuthContext,
    client: ClientInfo,
    *,
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    corpus_fund: Decimal | None,
    caution_deposit: Decimal | None,
) -> None:
    """Record the corpus fund and caution deposit (payable apart from the agreement value) in the
    booking's details. Does nothing when neither is given."""
    if corpus_fund is None and caution_deposit is None:
        return
    fields: dict[str, Decimal] = {}
    if corpus_fund is not None:
        fields["corpus_fund"] = corpus_fund
    if caution_deposit is not None:
        fields["caution_deposit"] = caution_deposit
    await BookingOwnersService(session).update_details(
        ctx,
        client,
        project_id,
        booking_id,
        DetailsUpdate(version=0, **fields),
        commit=False,
    )


async def search_customers(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID | None,
    text: str,
    limit: int,
) -> list[SearchHit]:
    """The owners (buyers) matching ``text`` as the owner directory's filter does: name, email,
    phone digits; archived customers hidden. ``project_id`` keeps those with a live booking in that
    project. Erased customers are left out. Prefix matches on the name first, then the newest.
    A customer belongs to the organization, so the hit has no project. The caller checks
    ``owners:view``. Phone and email are masked; the PAN and Aadhaar are never read."""
    statement = select(
        Customer.id, Customer.full_name, Customer.phone_e164, Customer.email, Customer.kyc_status
    ).where(Customer.anonymized_at.is_(None))
    statement = apply_customer_filters(
        statement, organization_id, CustomerFilters(project_id=project_id, q=text), None
    )
    statement = statement.order_by(
        prefix_rank(Customer.full_name, text), Customer.created_at.desc(), Customer.id.desc()
    ).limit(limit)
    rows = (await session.execute(statement)).all()
    return [
        SearchHit(
            id=row.id,
            title=row.full_name,
            detail=join_detail(
                mask_phone(row.phone_e164) or mask_email(row.email), f"KYC {words(row.kyc_status)}"
            ),
            project_id=None,
        )
        for row in rows
    ]


__all__ = ["ApplicantData", "save_applicants", "save_deposits", "search_customers", "shares"]
