"""One projection function per response shape: basic and extended.

The list, the detail and the export all choose the shape the same way, from the caller's
permission. The extended fields are **absent** from the basic shape, never empty or masked
(docs/OWNERS_REQUIREMENTS.md section 5). A new endpoint must call ``project_booking`` and so cannot
forget the rule.
"""

from typing import Any

from sqlalchemy.engine import Row

from app.modules.owners.models import Customer, Document
from app.modules.owners.repository import KYC_ORDER
from app.modules.owners.schemas import (
    CustomerOut,
    DetailsOut,
    DocumentOut,
    OwnerBookingBasic,
    OwnerBookingExtended,
    UnitRef,
)

EXTENDED_PERMISSION = "owners:view_extended"


def customer_out(customer: Customer, *, units: int = 0) -> CustomerOut:
    return CustomerOut(
        id=customer.id,
        salutation=customer.salutation,
        full_name=customer.full_name,
        relation_type=customer.relation_type,
        relative_name=customer.relative_name,
        occupation=customer.occupation,
        email=customer.email,
        phone=customer.phone_e164,
        alternate_phone=customer.alternate_phone,
        date_of_birth=customer.date_of_birth,
        address_line=customer.address_line,
        landmark=customer.landmark,
        city=customer.city,
        state=customer.state,
        postal_code=customer.postal_code,
        country_code=customer.country_code,
        is_nri=customer.is_nri,
        has_pan=customer.pan_hash is not None,
        pan_last4=customer.pan_last4,
        aadhaar_last4=customer.aadhaar_last4,
        kyc_status=customer.kyc_status,
        kyc_reviewed_by=customer.kyc_reviewed_by,
        kyc_reviewed_at=customer.kyc_reviewed_at,
        kyc_note=customer.kyc_note,
        source_lead_id=customer.source_lead_id,
        archived=customer.archived_at is not None,
        erased=customer.anonymized_at is not None,
        units_owned=units,
        version=customer.version,
        created_at=customer.created_at,
        updated_at=customer.updated_at,
    )


def document_out(doc: Document) -> DocumentOut:
    return DocumentOut(
        id=doc.id,
        customer_id=doc.customer_id,
        booking_id=doc.booking_id,
        project_id=doc.project_id,
        tower_id=doc.tower_id,
        unit_id=doc.unit_id,
        description=doc.description,
        contract_id=doc.contract_id,
        doc_type=doc.doc_type,
        file_name=doc.file_name,
        content_type=doc.content_type,
        size_bytes=doc.size_bytes,
        scan_status=doc.scan_status,
        uploaded_by=doc.uploaded_by,
        replaced=doc.replaced_by is not None,
        created_at=doc.created_at,
    )


def _basic(row: Row[Any]) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "booking_number": row.booking_number,
        "status": row.status,
        "booked_on": row.booked_on,
        "registered_on": row.registered_on,
        "aos_due_on": row.aos_due_on,
        "aos_overdue": bool(row.aos_overdue),
        "unit": UnitRef(
            id=row.unit_id,
            number=row.unit_number,
            tower_id=row.tower_id,
            tower=row.tower,
            floor=row.floor,
            unit_type=row.unit_type,
            saleable_area=row.saleable_area,
        ),
        "buyer_name": row.buyer_name,
        "buyer_phone": row.buyer_phone,
        "primary_customer_id": row.primary_id,
        "co_owners": list(row.co_owners or []),
        "agreement_value": row.agreement_value,
        "amount_paid": row.amount_paid,
        "sales_person": row.sales_person,
        "kyc_status": KYC_ORDER[int(row.kyc_rank)],
    }


def _extended_fields(row: Row[Any]) -> dict[str, Any]:
    return {
        "agreement_no": row.agreement_no,
        "agreement_date": row.agreement_date,
        "registration_no": row.registration_no,
        "stamp_duty": row.stamp_duty,
        "loan_status": row.loan_status,
        "loan_bank": row.loan_bank,
        "loan_sanctioned_amount": row.loan_sanctioned_amount,
        "corpus_fund": row.corpus_fund,
        "maintenance_deposit": row.maintenance_deposit,
        "caution_deposit": row.caution_deposit,
        "relationship_manager_id": row.relationship_manager_id,
        "relationship_manager": row.relationship_manager,
        "possession_date": row.possession_date,
        "parking_slots": list(row.parking_slots or []),
        "parking_type": row.parking_type,
        "parking_level": row.parking_level,
        "parking_size": row.parking_size,
        "parking_bays": row.parking_bays,
        "parking_amount": row.parking_amount,
        "lead_source": row.lead_source,
        "lead_sub_source": row.lead_sub_source,
        "stage": row.stage,
    }


def project_booking(row: Row[Any], *, extended: bool) -> dict[str, Any]:
    """The JSON for one booking row. ``row`` must have been selected with the same ``extended``."""
    if extended:
        return OwnerBookingExtended(**_basic(row), **_extended_fields(row)).model_dump(mode="json")
    return OwnerBookingBasic(**_basic(row)).model_dump(mode="json")


def project_details(row: Row[Any], version: int) -> DetailsOut:
    return DetailsOut(**_extended_fields(row), version=version)
