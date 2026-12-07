"""Room sizes behind the generated floor plans, read from ``floor_plans.json`` next to this file.

The file lists the rooms of each flat type ("2 BHK") and, optionally, of single flats by number
("Tower B-0703"); a flat's own entry wins over its type's. Each room has a name, a kind (which
decides where it goes in the plan and its colour) and its area in square feet. The frontend lays
the rooms out and draws the plan; this module only reads and checks the numbers.

The file is read again whenever it changes on disk, so an edit shows on the next request without a
restart. Only the latest version is kept: one entry, never growing.
"""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.errors import AppError

PARAMETERS_FILE = Path(__file__).with_name("floor_plans.json")

RoomKind = Literal[
    "living", "dining", "kitchen", "utility", "foyer", "balcony", "study", "bedroom", "bathroom"
]


class Room(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=40)
    kind: RoomKind
    sqft: int = Field(ge=10, le=2000)


Rooms = list[Room]


class FloorPlanParameters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    unit_types: dict[str, Rooms] = Field(default_factory=dict)
    flats: dict[str, Rooms] = Field(default_factory=dict)


class FloorPlanParametersInvalid(AppError):
    """The parameter file cannot be read; the message says where, for whoever edits it."""

    status_code = 500
    code = "floor_plan_parameters_invalid"


_cached: tuple[float, FloorPlanParameters] | None = None


def read_parameters(path: Path) -> FloorPlanParameters:
    """The parameters in ``path``, or an error naming the first bad entry."""
    try:
        return FloorPlanParameters.model_validate_json(path.read_bytes())
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise FloorPlanParametersInvalid(
            f"{path.name} is not valid at {where}: {first['msg']}"
        ) from error


def load_parameters() -> FloorPlanParameters:
    """The parameter file's contents, read again only when the file has changed."""
    global _cached
    changed = PARAMETERS_FILE.stat().st_mtime
    if _cached is None or _cached[0] != changed:
        _cached = (changed, read_parameters(PARAMETERS_FILE))
    return _cached[1]


def rooms_for(
    number: str, unit_type: str, parameters: FloorPlanParameters | None = None
) -> tuple[Literal["flat", "unit_type"], Rooms] | None:
    """The rooms of a flat: its own entry, else its type's, else None."""
    parameters = parameters or load_parameters()
    if number in parameters.flats:
        return "flat", parameters.flats[number]
    if unit_type in parameters.unit_types:
        return "unit_type", parameters.unit_types[unit_type]
    return None
