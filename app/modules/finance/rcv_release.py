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
    return await _dto(session, org, project_id, m)
