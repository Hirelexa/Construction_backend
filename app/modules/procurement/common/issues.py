"""RC5 exceptions on the existing queue (``planning_exceptions``): one open issue per problem,
deduplicated by key, resolved through its source. Domains raise and resolve here; the P28
projection (insight) reads and acts on them."""

import uuid
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.planhub.interface import raise_issue, resolve_issue


async def raise_rc5(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    kind: str,
    record_id: uuid.UUID,
    code: str,
    message: str,
    blocking: bool,
    owner_id: uuid.UUID | None = None,
    due_on: date | None = None,
    dedupe: str | None = None,
) -> None:
    await raise_issue(
        session,
        organization_id=organization_id,
        project_id=project_id,
        dedupe_key=f"rc5:{code}:{kind}:{record_id}:{dedupe or '-'}"[:200],
        code=code[:60],
        message=message[:500],
        severity="blocking" if blocking else "warning",
        source_type=f"procurement_{kind}",
        source_id=record_id,
        owner_id=owner_id,
        due_on=due_on,
    )


async def resolve_rc5(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    kind: str,
    record_id: uuid.UUID,
    code: str,
    dedupe: str | None = None,
) -> None:
    await resolve_issue(
        session,
        organization_id=organization_id,
        project_id=project_id,
        dedupe_key=f"rc5:{code}:{kind}:{record_id}:{dedupe or '-'}"[:200],
    )
