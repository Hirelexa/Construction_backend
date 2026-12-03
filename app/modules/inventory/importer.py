"""Reading and checking an import file. Pure functions: no database, nothing is executed or kept.

The file is parsed with the standard library, with limits on size and rows, and every row is
checked with the same constraints as the API. Problems are collected with their row numbers so a
dry run can show all of them at once.
"""

import csv
import io
import re
from dataclasses import dataclass, field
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

from app.core import xlsx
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


# --- price sheets (an Excel or CSV laid out the way a sales team keeps its inventory) ------------
#
# The same file can come with the client's own column names ("FLAT NO.", "SIZES", "BASIC PRICE",
# "CORNER FACING", ...). Names are matched loosely, and a sheet that prices a flat per sq ft
# (a basic price plus premiums) becomes the app's fields: the per-sq-ft premiums that apply to the
# whole flat are added to its base rate, and the floor rise and view premiums become its amounts.
# A file already in the app's own columns is read exactly as before.

ALIASES: dict[str, str] = {
    "tower name": "tower",
    "block": "tower",
    "floor no": "floor",
    "floor number": "floor",
    "flat no": "number",
    "flat number": "number",
    "unit no": "number",
    "unit number": "number",
    "flat": "number",
    "sizes": "saleable_area",
    "size": "saleable_area",
    "saleable area": "saleable_area",
    "super built up area": "saleable_area",
    "sba": "saleable_area",
    "carpet area": "carpet_area",
    "unit type": "unit_type",
    "type": "unit_type",
    "bhk": "unit_type",
    "basic price": "basic_rate",
    "basic rate": "basic_rate",
    "base price": "basic_rate",
    "facing charges": "facing_charge",
    "facing charge": "facing_charge",
    "corner facing": "corner_charge",
    "corner charges": "corner_charge",
    "totlet facing": "toilet_facing_charge",
    "toilet facing": "toilet_facing_charge",
    "club view": "club_view_charge",
    "floor rise": "floor_rise_rate",
    "amenities infrastructure charges": "amenities_charge",
    "amenities charges": "amenities_charge",
    "corpus": "corpus_fund",
    "maintenance": "maintenance_deposit",
    "share": "share",
    "mortgaged": "mortgaged",
    "ready to move in": "ready_to_move_in",
}
# The per-sq-ft parts of the price that apply to the whole flat, added up into its base rate.
_ON_RATE = ("amenities_charge", "facing_charge", "corner_charge", "toilet_facing_charge")
_FACINGS = {
    "north": "North",
    "south": "South",
    "east": "East",
    "west": "West",
    "north east": "North-East",
    "northeast": "North-East",
    "north west": "North-West",
    "northwest": "North-West",
    "south east": "South-East",
    "southeast": "South-East",
    "south west": "South-West",
    "southwest": "South-West",
}
SHEET_REQUIRED = ("tower", "number", "floor", "facing", "saleable_area")


def column_key(name: str) -> str:
    """A header as the app's column name: lowercased, punctuation dropped, aliases applied."""
    plain = " ".join(re.sub(r"[^a-z0-9_]+", " ", name.lower()).split())
    return ALIASES.get(plain, plain.replace(" ", "_"))


def _csv_table(raw: bytes) -> list[tuple[int, list[str]]]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise UnprocessableError("The file must be UTF-8 text (a CSV) or an Excel file.") from exc
    reader = csv.reader(io.StringIO(text))
    table = [(line, [c.strip() for c in cells]) for line, cells in enumerate(reader, start=1)]
    return [(line, cells) for line, cells in table if any(cells)]


def parse_table(raw: bytes, required: tuple[str, ...]) -> list[tuple[int, dict[str, str]]]:
    """Rows as (row number, values by column) from a CSV or an Excel (.xlsx) file. Column names
    are matched loosely; ``required`` are the columns the file must have."""
    if len(raw) > MAX_BYTES:
        raise UnprocessableError(f"The file is larger than {MAX_BYTES // 1_000_000} MB.")
    table = xlsx.read_rows(raw, max_rows=MAX_ROWS + 1) if xlsx.is_xlsx(raw) else _csv_table(raw)
    if not table:
        raise UnprocessableError("The file has no rows.")
    header = [column_key(h) if h else "" for h in table[0][1]]
    missing = [column for column in required if column not in header]
    if missing:
        raise UnprocessableError(f"The file is missing columns: {', '.join(missing)}.")
    rows: list[tuple[int, dict[str, str]]] = []
    for line, cells in table[1:]:
        values = {k: (cells[i] if i < len(cells) else "") for i, k in enumerate(header) if k}
        if not any(values.values()):
            continue
        if len(rows) >= MAX_ROWS:
            raise UnprocessableError(f"The file has more than {MAX_ROWS} rows.")
        rows.append((line, values))
    if not rows:
        raise UnprocessableError("The file has no rows.")
    return rows


def is_price_sheet(raw: bytes) -> bool:
    """A sheet that prices per sq ft instead of giving the app's own unit columns."""
    table = (
        xlsx.read_rows(raw, max_rows=MAX_ROWS + 1, stop_after=1)
        if xlsx.is_xlsx(raw)
        else _csv_table(raw)[:1]
    )
    header = {column_key(h) for h in table[0][1]} if table else set()
    return "base_rate" not in header and "saleable_area" in header


def tower_key(name: str) -> str:
    """A tower's name as a sheet may write it: ``A``, ``Tower A`` and ``tower-a`` are the same."""
    plain = " ".join(re.sub(r"[^a-z0-9]+", " ", name.lower()).split())
    return re.sub(r"^(tower|block|wing)\s+", "", plain)


def _amount(text: str | None) -> Decimal:
    try:
        return Decimal((text or "0").replace(",", "").strip() or "0")
    except ArithmeticError:
        return Decimal(0)


def _yes(text: str | None) -> bool:
    return (text or "").strip().lower() in {"yes", "y", "true", "1"}


@dataclass
class SheetExtras:
    """What a price sheet says about a flat beyond the app's columns."""

    corpus_fund: Decimal | None = None
    maintenance_deposit: Decimal | None = None
    is_mortgaged: bool | None = None
    is_corner: bool | None = None
    ready_to_move_in: bool | None = None
    allocation: str | None = None
    labels: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def allocation_of(share: str) -> tuple[str | None, bool]:
    """The SHARE column: whose share the flat is, and whether it is mortgaged (to the authority).
    ``Landlord`` and ``Landlord MG`` are the landowners'; ``Bonsai`` (the developer), ``Builder``
    and ``Mortgage`` the developer's. Anything else is not known."""
    plain = " ".join(re.sub(r"[^a-z]+", " ", share.lower()).split())
    mortgaged = bool(re.search(r"\b(mg|mortgage|mortgaged)\b", plain))
    if re.match(r"(landlord|landlorg|landowner|land owner|owner)\b", plain):
        return "landowner", mortgaged
    if re.match(r"(bonsai|builder|developer|promoter|mortgage)\b", plain):
        return "developer", mortgaged
    return None, mortgaged


def sheet_unit(
    values: dict[str, str], default_base_rate: Decimal | None
) -> tuple[dict[str, str], SheetExtras]:
    """A price sheet's row as the app's unit columns (for ``UnitRow``), and its extras."""
    out = dict(values)
    extras = SheetExtras()
    size = _amount(values.get("saleable_area"))
    tower, floor, number = (values.get(k, "").strip() for k in ("tower", "floor", "number"))
    if number.isdigit() and floor.isdigit() and tower:
        # The sheet numbers flats within a floor (1, 2, 3): the flat's own number is A-0101.
        out["number"] = f"{tower}-{int(floor) * 100 + int(number):04d}"
        out.setdefault("position", number)
    facing = " ".join(re.sub(r"[^a-z]+", " ", values.get("facing", "").lower()).split())
    out["facing"] = _FACINGS.get(facing, values.get("facing", ""))
    if not values.get("carpet_area"):
        out["carpet_area"] = values.get("saleable_area", "")
        extras.notes.append("carpet area is not in the file: set to the saleable area, to confirm")
    if not values.get("unit_type"):
        out["unit_type"] = f"{size.normalize():f} sq ft" if size else ""
    basic = _amount(values["basic_rate"]) if values.get("basic_rate") else default_base_rate
    if basic is not None:
        rate = basic + sum((_amount(values.get(k)) for k in _ON_RATE), Decimal(0))
        out["base_rate"] = f"{rate:f}"
    floor_rise = _amount(values.get("floor_rise_rate"))
    club = _amount(values.get("club_view_charge"))
    out["floor_rise_amount"] = f"{(size * floor_rise).quantize(Decimal('0.01')):f}"
    out["view_charge_amount"] = f"{(size * club).quantize(Decimal('0.01')):f}"
    if club:
        out.setdefault("view", "Club view")
    if values.get("corpus_fund"):
        extras.corpus_fund = _amount(values["corpus_fund"])
    if values.get("maintenance_deposit"):
        extras.maintenance_deposit = _amount(values["maintenance_deposit"])
    if values.get("ready_to_move_in"):
        extras.ready_to_move_in = _yes(values["ready_to_move_in"])
    if values.get("corner_charge"):
        extras.is_corner = _amount(values["corner_charge"]) > 0
    if _amount(values.get("toilet_facing_charge")) > 0:
        extras.labels.append("Toilet facing")
    share = values.get("share", "").strip()
    if share:
        extras.allocation, mortgaged = allocation_of(share)
        if extras.allocation is None:
            extras.labels.append("Share to confirm")
            extras.notes.append(f"share '{share}' is not a known owner: marked 'Share to confirm'")
        if mortgaged:
            extras.is_mortgaged = True
    if values.get("mortgaged"):
        if extras.is_mortgaged and not _yes(values["mortgaged"]):
            extras.notes.append(
                "the share says mortgaged but the MORTGAGED column says no: kept as mortgaged"
            )
        extras.is_mortgaged = _yes(values["mortgaged"]) or bool(extras.is_mortgaged)
    if values.get("status", "").strip().lower() in {"booked", "sold", "registered"}:
        extras.labels.append("Booked in file")
        extras.notes.append(
            "booked in the file: imported unreleased; record its booking to book it"
        )
    return out, extras
