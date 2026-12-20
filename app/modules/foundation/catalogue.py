"""The registers of the Project foundation, one entry each. The router, the repository and the
service work from this list, so a register is described once."""

from dataclasses import dataclass

from pydantic import BaseModel

from app.modules.foundation import models as m
from app.modules.foundation import schemas as s


@dataclass(frozen=True)
class Register:
    path: str  # the URL segment: /projects/{id}/<path>
    label: str  # for messages
    model: type[m.FoundationRow]
    data_in: type[s.RegisterIn]
    data_out: type[BaseModel]
    search: tuple[str, ...]  # the text columns the search box looks in
    status: str | None  # the column the status filter uses
    numbered: bool = True


PARCELS = Register(
    "land-parcels",
    "land parcel",
    m.LandParcel,
    s.LandParcelIn,
    s.LandParcelOut,
    ("survey_number", "village", "registration_number"),
    "title_status",
)
OWNERS = Register(
    "land-owners",
    "owner",
    m.LandOwner,
    s.LandOwnerIn,
    s.LandOwnerOut,
    ("name", "contact"),
    "settlement_status",
)
LAND_DOCUMENTS = Register(
    "land-documents",
    "land document",
    m.LandDocument,
    s.LandDocumentIn,
    s.LandDocumentOut,
    ("title", "file_reference", "responsible_person"),
    "status",
    numbered=False,
)
LEGAL_RECORDS = Register(
    "legal-records",
    "legal record",
    m.LegalRecord,
    s.LegalRecordIn,
    s.LegalRecordOut,
    ("title", "category", "owner"),
    "status",
)
LEGAL_RISKS = Register(
    "legal-risks",
    "litigation or encumbrance",
    m.LegalRisk,
    s.LegalRiskIn,
    s.LegalRiskOut,
    ("title", "reference", "case_authority"),
    "status",
)
OBLIGATIONS = Register(
    "legal-obligations",
    "contract obligation",
    m.LegalObligation,
    s.LegalObligationIn,
    s.LegalObligationOut,
    ("title", "related_agreement", "responsible_person"),
    "status",
)
APPROVALS = Register(
    "approvals",
    "approval",
    m.Approval,
    s.ApprovalIn,
    s.ApprovalOut,
    ("name", "authority", "application_number"),
    "status",
)
FOLLOW_UPS = Register(
    "approval-follow-ups",
    "follow-up",
    m.ApprovalFollowUp,
    s.ApprovalFollowUpIn,
    s.ApprovalFollowUpOut,
    ("title", "owner"),
    "status",
)
AREA_STATEMENT = Register(
    "area-statement",
    "area line",
    m.AreaStatement,
    s.AreaStatementIn,
    s.AreaStatementOut,
    ("name", "basis"),
    "status",
)

FLOOR_CONFIGURATION = Register(
    "floor-configuration",
    "floor",
    m.FloorConfiguration,
    s.FloorConfigurationIn,
    s.FloorConfigurationOut,
    ("name", "drawing_reference"),
    "status",
)

DESIGN_DELIVERABLES = Register(
    "design-deliverables",
    "design deliverable",
    m.DesignDeliverable,
    s.DesignDeliverableIn,
    s.DesignDeliverableOut,
    ("name", "discipline", "consultant", "drawing_reference"),
    "status",
)
DESIGN_FREEZES = Register(
    "design-freezes",
    "design freeze",
    m.DesignFreeze,
    s.DesignFreezeIn,
    s.DesignFreezeOut,
    ("name", "scope", "approver"),
    "status",
)
SPECIFICATION_GROUPS = Register(
    "specification-groups",
    "specification group",
    m.SpecificationGroup,
    s.SpecificationGroupIn,
    s.SpecificationGroupOut,
    ("name", "description"),
    None,
)
SPECIFICATION_ITEMS = Register(
    "specification-items",
    "specification",
    m.SpecificationItem,
    s.SpecificationItemIn,
    s.SpecificationItemOut,
    ("name", "spec_group", "grade_material", "boq_reference"),
    "status",
)
BOQ_MAPPINGS = Register(
    "boq-mappings",
    "BOQ mapping",
    m.BoqMapping,
    s.BoqMappingIn,
    s.BoqMappingOut,
    ("boq_reference", "material_requirement", "procurement_code"),
    "status",
)
ROOM_SCHEDULES = Register(
    "room-schedules",
    "room",
    m.RoomSchedule,
    s.RoomScheduleIn,
    s.RoomScheduleOut,
    ("name", "floor_finish", "wall_finish"),
    "status",
)
UNIT_CONFIGURATIONS = Register(
    "unit-configurations",
    "unit configuration",
    m.UnitConfiguration,
    s.UnitConfigurationIn,
    s.UnitConfigurationOut,
    ("floor_plan_reference", "target_segment", "specification_package"),
    "status",
)
OPENING_SCHEDULES = Register(
    "opening-schedules",
    "opening",
    m.OpeningSchedule,
    s.OpeningScheduleIn,
    s.OpeningScheduleOut,
    ("name", "material", "applicable_room", "drawing_reference"),
    "status",
)
TEAM_ROLES = Register(
    "team-roles",
    "team role",
    m.TeamRole,
    s.TeamRoleIn,
    s.TeamRoleOut,
    ("name", "department"),
    None,
    numbered=False,
)
TEAM_MEMBERS = Register(
    "team-members",
    "team member",
    m.TeamMember,
    s.TeamMemberIn,
    s.TeamMemberOut,
    ("access_scope", "responsibilities"),
    "status",
)
TEAM_RESPONSIBILITIES = Register(
    "team-responsibilities",
    "responsibility",
    m.TeamResponsibility,
    s.TeamResponsibilityIn,
    s.TeamResponsibilityOut,
    ("process", "area"),
    None,
)

REGISTERS = (
    PARCELS,
    OWNERS,
    LAND_DOCUMENTS,
    LEGAL_RECORDS,
    LEGAL_RISKS,
    OBLIGATIONS,
    APPROVALS,
    FOLLOW_UPS,
    AREA_STATEMENT,
    FLOOR_CONFIGURATION,
    DESIGN_DELIVERABLES,
    DESIGN_FREEZES,
    SPECIFICATION_GROUPS,
    SPECIFICATION_ITEMS,
    BOQ_MAPPINGS,
    ROOM_SCHEDULES,
    OPENING_SCHEDULES,
    UNIT_CONFIGURATIONS,
    TEAM_ROLES,
    TEAM_MEMBERS,
    TEAM_RESPONSIBILITIES,
)
