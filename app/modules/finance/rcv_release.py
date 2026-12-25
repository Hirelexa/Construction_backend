"""D-03, additive (RC4.3.2): what each payment rule waits for before it releases its stage.

A rule's condition is derived when it is written. A rule written before conditions existed
keeps its earlier behaviour (``as_certified``) until a person sets one here.
Nothing already billed, accepted or approved is changed."""

import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.finance.rcv_billing import release_state
from app.modules.finance.rcv_models import PaymentMilestoneMapping
from app.modules.planhub.interface import StaleVersionError, add_audit, require_project

Condition = Literal["as_certified", "unit_certified", "tower_certified", "all_units_certified"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Rc432ReleaseLocation(_Model):
    """Where the rule's release is decided, by name: the project, the tower and the unit (the rule's own
    unit, or for a tower or project rule the reference unit whose stage certificate releases it)."""

    project_id: uuid.UUID
    project_name: str
    tower_id: uuid.UUID | None
    tower_name: str | None
    floor: int | None
    unit_id: uuid.UUID | None
    unit_number: str | None
    milestone_name: str | None


class Rc432ReleaseRule(_Model):
    id: uuid.UUID
    sequence: int
    scope_kind: Literal["project", "tower", "unit"]
    tower_id: uuid.UUID | None
    unit_id: uuid.UUID | None
    milestone_id: uuid.UUID | None
    condition: Condition
    released: bool
    detail: str
    version: int
    location: Rc432ReleaseLocation | None = None


class Rc432ReleaseRulePage(_Model):
    items: list[Rc432ReleaseRule]
    next_cursor: str | None


class Rc432ReleaseConditionInput(_Model):
    expected_version: Annotated[int, Field(ge=1)]
    condition: Condition
    reason: Annotated[str, Field(min_length=3, max_length=300)]


async def _dto(
    session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID, m: PaymentMilestoneMapping
) -> Rc432ReleaseRule:
    tower = m.tower_id
    if m.unit_id is not None and tower is None:
        tower = await session.scalar(
            text("SELECT tower_id FROM units WHERE id = :u"), {"u": m.unit_id}
        )
    ok, why = await release_state(session, org, project_id, m, tower_id=tower, unit_id=m.unit_id)
    return Rc432ReleaseRule(
        id=m.id, sequence=m.sequence, scope_kind=m.scope_kind,
        tower_id=m.tower_id, unit_id=m.unit_id, milestone_id=m.milestone_id,
        condition=m.release_condition,
        released=ok, detail=why or "Nothing further is awaited.", version=m.version,
        location=await _location(session, org, project_id, m, tower),
    )  # fmt: skip


async def _location(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    m: PaymentMilestoneMapping,
    tower: uuid.UUID | None,
) -> Rc432ReleaseLocation | None:
    """Names for the rule, all within this project of this organization: the unit is the rule's own or
    the milestone's (a stage certificate is issued for one unit), its tower, floor and number."""
    row = (
        await session.execute(
            text(
                "SELECT p.id AS project_id, p.name AS project_name, t.id AS tower_id, t.name AS tower_name,"
                " u.id AS unit_id, u.number AS unit_number, u.floor, um.name AS milestone_name"
                " FROM projects p"
                " LEFT JOIN unit_milestones um ON um.id = :mi AND um.project_id = p.id"
                " AND um.organization_id = p.organization_id"
                " LEFT JOIN units u ON u.id = coalesce(CAST(:u AS uuid), um.unit_id) AND u.project_id = p.id"
                " AND u.organization_id = p.organization_id"
                " LEFT JOIN towers t ON t.id = coalesce(u.tower_id, CAST(:t AS uuid), um.tower_id)"
                " AND t.project_id = p.id AND t.organization_id = p.organization_id"
                " WHERE p.id = :p AND p.organization_id = :o"
            ),
            {"p": project_id, "o": org, "u": m.unit_id, "t": tower, "mi": m.milestone_id},
        )
    ).first()
    if row is None:
        return None
    return Rc432ReleaseLocation(
        project_id=row.project_id, project_name=row.project_name, tower_id=row.tower_id,
        tower_name=row.tower_name, floor=row.floor, unit_id=row.unit_id,
        unit_number=None if row.unit_number is None else str(row.unit_number),
        milestone_name=row.milestone_name,
    )  # fmt: skip


async def list_release_rules(
    session: AsyncSession,
    caller: ModuleCaller,
    project_id: uuid.UUID,
    *,
    cursor: str | None,
    limit: int,
) -> Rc432ReleaseRulePage:
    org = caller.organization_id
    await require_project(session, org, project_id)
    after = decode_cursor(cursor, 1)
    stmt = select(PaymentMilestoneMapping).where(
        PaymentMilestoneMapping.organization_id == org,
        PaymentMilestoneMapping.project_id == project_id,
    )
    if after:
        stmt = stmt.where(PaymentMilestoneMapping.id > uuid.UUID(after[0]))
    rows = list(await session.scalars(stmt.order_by(PaymentMilestoneMapping.id).limit(limit + 1)))
    page = rows[:limit]
    return Rc432ReleaseRulePage(
        items=[await _dto(session, org, project_id, m) for m in page],
        next_cursor=encode_cursor(str(page[-1].id)) if len(rows) > limit else None,
    )


async def set_release_condition(
    session: AsyncSession, caller: ModuleCaller, project_id: uuid.UUID, rule_id: uuid.UUID,
    body: Rc432ReleaseConditionInput,
) -> Rc432ReleaseRule:  # fmt: skip
    org = caller.organization_id
    await require_project(session, org, project_id)
    m = await session.scalar(
        select(PaymentMilestoneMapping).where(
            PaymentMilestoneMapping.id == rule_id, PaymentMilestoneMapping.organization_id == org,
            PaymentMilestoneMapping.project_id == project_id,
        ).with_for_update()
    )  # fmt: skip
    if m is None:
        raise NotFoundError("Payment rule not found.")
    if m.version != body.expected_version:
        raise StaleVersionError
    if body.condition == "unit_certified" and m.scope_kind != "unit":
        raise UnprocessableError("Only a unit rule can wait for one unit.")
    if body.condition == "tower_certified" and m.scope_kind != "tower":
        raise UnprocessableError("Only a tower rule can wait for the tower's own milestone.")
    if body.condition == "all_units_certified" and m.scope_kind == "unit":
        raise UnprocessableError("A unit rule waits for its own unit.")
    if m.milestone_id is None and m.wbs_id is None and body.condition != "as_certified":
        raise ConflictError("The rule names no milestone or work package to wait for.")
    if body.condition == m.release_condition:
        raise ConflictError("The rule already waits for that.")
    before = m.release_condition
    m.release_condition = body.condition
    m.version += 1
    await session.flush()
    add_audit(
        session, caller.context, caller.client, project_id=project_id,
        source_type="payment_milestone_mapping", source_id=m.id, source_version=m.version,
        action="release_condition_changed", reason=f"{before} -> {body.condition}: {body.reason}",
    )  # fmt: skip
    out = await _dto(session, org, project_id, m)
    # D-03: the change and its audit row are stored together. Without this commit the request's
    # session closed with the change unsaved, so the answer said version n+1 while a later read
    # (a new request, a new session) still found version n.
    await session.commit()
    return out
