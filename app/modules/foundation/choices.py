"""The fixed choices of the Project foundation registers. One list each, used by the database
checks (migration 0103) and by the request and response schemas, so they cannot drift apart."""

from enum import StrEnum


class AcquisitionType(StrEnum):
    PURCHASE = "purchase"
    JOINT_DEVELOPMENT = "joint_development"
    LEASE = "lease"
    INHERITANCE = "inheritance"
    OTHER = "other"


class ReviewStatus(StrEnum):
    """Where a title, a land document or a legal record is in its review."""

    VERIFIED = "verified"
    APPROVED = "approved"
    UNDER_REVIEW = "under_review"
    PENDING = "pending"
    CORRECTION_REQUIRED = "correction_required"


class EncumbranceStatus(StrEnum):
    CLEAR = "clear"
    RESTRICTED = "restricted"
    UNDER_REVIEW = "under_review"


class ConversionStatus(StrEnum):
    APPROVED = "approved"
    PENDING = "pending"
    NOT_APPLICABLE = "not_applicable"


class OwnershipType(StrEnum):
    INDIVIDUAL = "individual"
    JOINT = "joint"
    CORPORATE = "corporate"


class SettlementStatus(StrEnum):
    PENDING = "pending"
    SETTLED = "settled"


class ConsiderationType(StrEnum):
    CASH = "cash"
    AREA_SHARE = "area_share"
    REVENUE_SHARE = "revenue_share"
    HYBRID = "hybrid"


class LandDocumentCategory(StrEnum):
    TITLE_DEED = "title_deed"
    SALE_DEED = "sale_deed"
    ENCUMBRANCE_CERTIFICATE = "encumbrance_certificate"
    SURVEY_PLAN = "survey_plan"
    MUTATION_RECORD = "mutation_record"
    DEVELOPMENT_AGREEMENT = "development_agreement"
    POWER_OF_ATTORNEY = "power_of_attorney"
    LAND_CONVERSION_APPROVAL = "land_conversion_approval"
    PROPERTY_TAX = "property_tax"
    LEGAL_OPINION = "legal_opinion"


class Confidentiality(StrEnum):
    INTERNAL = "internal"
    RESTRICTED = "restricted"
    CONFIDENTIAL = "confidential"


class RiskType(StrEnum):
    ENCUMBRANCE = "encumbrance"
    MORTGAGE = "mortgage"
    LITIGATION = "litigation"
    BOUNDARY_QUERY = "boundary_query"
    OTHER = "other"


class Level(StrEnum):
    """The risk of a case and the priority of an obligation."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class RiskStatus(StrEnum):
    OPEN = "open"
    UNDER_REVIEW = "under_review"
    RESOLVED = "resolved"
    CLOSED = "closed"


class ObligationStatus(StrEnum):
    OPEN = "open"
    PENDING = "pending"
    UNDER_REVIEW = "under_review"
    COMPLETED = "completed"


class ApprovalCategory(StrEnum):
    LAND = "land"
    BUILDING = "building"
    ENVIRONMENT = "environment"
    FIRE_SAFETY = "fire_safety"
    AVIATION = "aviation"
    RERA = "rera"
    UTILITIES = "utilities"
    OCCUPANCY = "occupancy"


class Applicability(StrEnum):
    REQUIRED = "required"
    NOT_REQUIRED = "not_required"
    UNDER_ASSESSMENT = "under_assessment"


class ApprovalStatus(StrEnum):
    NOT_STARTED = "not_started"
    PENDING = "pending"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    CORRECTION_REQUIRED = "correction_required"


class FollowUpStatus(StrEnum):
    OPEN = "open"
    PENDING = "pending"
    DONE = "done"


def values(choice: type[StrEnum]) -> str:
    """``'a', 'b'`` for an SQL ``IN (...)`` check."""
    return ", ".join(f"'{member.value}'" for member in choice)


class AreaStatus(StrEnum):
    DRAFT = "draft"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"


class FloorType(StrEnum):
    RESIDENTIAL = "residential"
    PARKING = "parking"
    PODIUM = "podium"
    COMMERCIAL = "commercial"
    SERVICE = "service"
    REFUGE = "refuge"
    AMENITY = "amenity"
    TERRACE = "terrace"


class OpeningType(StrEnum):
    DOOR = "door"
    WINDOW = "window"
    VENTILATOR = "ventilator"


class BoqLinkStatus(StrEnum):
    PENDING = "pending"
    LINKED = "linked"


class TeamMemberStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"
