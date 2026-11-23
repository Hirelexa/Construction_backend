"""Reading and checking an import file. Pure functions: no database, nothing is executed or kept.

The file is parsed with the standard library, with limits on size and rows, and every row is
checked with the same constraints as the API. Problems are collected with their row numbers so a
dry run can show all of them at once.
"""

import csv
import io
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from app.core.errors import UnprocessableError
from app.modules.inventory.schemas import Area, Facing, ImportIssue, Money

MAX_BYTES = 2_000_000
MAX_ROWS = 5000

UNIT_REQUIRED = (
    "tower",
    "number",
    "floor",
    "position",
    "unit_type",
    "facing",
    "carpet_area",
    "saleable_area",
    "base_rate",
)
PARKING_REQUIRED = ("area", "bay_number")

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]


class UnitRow(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tower: Text
    number: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)]
    floor: Annotated[int, Field(ge=0, le=200)]
    position: Annotated[int, Field(ge=1, le=100)]
    unit_type: Text
    facing: Facing
    view: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None = None
    carpet_area: Area
    saleable_area: Area
    base_rate: Money
    floor_rise_amount: Money = Decimal(0)
    view_charge_amount: Money = Decimal(0)

    @model_validator(mode="after")
    def _saleable_covers_carpet(self) -> Self:
        if self.saleable_area < self.carpet_area:
            raise ValueError("saleable_area cannot be smaller than carpet_area")
        return self


class ParkingRow(BaseModel):
    model_config = ConfigDict(extra="ignore")

    area: Text
    bay_number: Annotated[int, Field(ge=1, le=100000)]
    status: Literal["free", "separate_sale"] = "free"
    sale_price: Money | None = None

    @model_validator(mode="after")
    def _price_only_for_sale(self) -> Self:
        if (self.status == "separate_sale") != (self.sale_price is not None):
            raise ValueError("sale_price is required for separate_sale, and only for it")
        return self


def parse_csv(raw: bytes, required: tuple[str, ...]) -> list[tuple[int, dict[str, str]]]:
    """Rows as (line number, values). The first line is the header; numbers start at 2."""
    if len(raw) > MAX_BYTES:
        raise UnprocessableError(f"The file is larger than {MAX_BYTES // 1_000_000} MB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise UnprocessableError("The file must be UTF-8 text (a CSV file).") from exc
    reader = csv.DictReader(io.StringIO(text))
    header = [(name or "").strip().lower() for name in (reader.fieldnames or [])]
    missing = [column for column in required if column not in header]
    if missing:
        raise UnprocessableError(f"The file is missing columns: {', '.join(missing)}.")
    reader.fieldnames = header
    rows: list[tuple[int, dict[str, str]]] = []
    for line, record in enumerate(reader, start=2):
        values = {k: (v or "").strip() for k, v in record.items() if k}
        if not any(values.values()):
            continue  # a blank line
        if len(rows) >= MAX_ROWS:
            raise UnprocessableError(f"The file has more than {MAX_ROWS} rows.")
        rows.append((line, values))
    if not rows:
        raise UnprocessableError("The file has no rows.")
    return rows


def check_rows[T: BaseModel](
    rows: list[tuple[int, dict[str, str]]], model: type[T]
) -> tuple[list[tuple[int, T]], list[ImportIssue]]:
    """Validate every row. Blank optional cells count as not given."""
    good: list[tuple[int, T]] = []
    issues: list[ImportIssue] = []
    for line, values in rows:
        given: dict[str, Any] = {k: v for k, v in values.items() if v != ""}
        try:
            good.append((line, model.model_validate(given)))
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(p) for p in first["loc"]) or "row"
            issues.append(ImportIssue(row=line, message=f"{where}: {first['msg']}"))
    return good, issues
