"""The readiness gates of a project, one entry each. What each gate checks is described here; the
service works from this list, so a gate is described once."""

from dataclasses import dataclass

from app.modules.readiness.choices import GateKind
from app.modules.workflows.choices import SubjectType


@dataclass(frozen=True)
class Gate:
    key: str
    number: int
    title: str
    responsible: str  # who answers for it, unless the project names someone else
    kind: GateKind
    subject: SubjectType | None = None  # for an approval gate: the workflow that clears it


GATES: tuple[Gate, ...] = (
    Gate("general", 1, "Project general information", "Project manager", GateKind.COMPUTED),
    Gate("land", 2, "Land ownership verified", "Legal counsel", GateKind.COMPUTED),
    Gate(
        "legal",
        3,
        "Legal clearance",
        "Legal counsel",
        GateKind.APPROVAL,
        SubjectType.LEGAL_CLEARANCE,
    ),
    Gate("approvals", 4, "Required statutory approvals", "Liaison officer", GateKind.COMPUTED),
    Gate(
        "area",
        5,
        "Area baseline approved",
        "Design lead",
        GateKind.APPROVAL,
        SubjectType.AREA_BASELINE,
    ),
    Gate(
        "design",
        6,
        "Design freeze",
        "Design lead",
        GateKind.APPROVAL,
        SubjectType.DESIGN_FREEZE,
    ),
    Gate("inventory", 7, "Inventory set up", "Project manager", GateKind.COMPUTED),
    Gate(
        "budget",
        8,
        "Budget baseline",
        "Finance manager",
        GateKind.APPROVAL,
        SubjectType.BUDGET_APPROVAL,
    ),
    Gate("cost_codes", 9, "Cost codes configured", "Finance manager", GateKind.MANUAL),
    Gate("team", 10, "Project team assigned", "Project director", GateKind.COMPUTED),
)
BY_KEY = {gate.key: gate for gate in GATES}
