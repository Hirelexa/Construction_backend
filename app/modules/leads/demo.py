"""Demo leads for a local organization, so the Leads screens have something to show.

Used only by ``python -m app.cli seed-leads``. Every lead goes through ``capture_lead``, the same
function manual entry, import and intake use, so the demo data obeys the real rules (phone
normalisation, duplicates, numbering, the activity trail). Safe to run twice: a project that
already has leads is left alone.
"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.leads.capture import CaptureCommand, capture_lead
from app.modules.leads.models import Lead, LeadSource, LeadSubSource
from app.modules.leads.repository import LeadRepository

FIRST = (
    "Aarav", "Vihaan", "Aditya", "Sai", "Arjun", "Krishna", "Ishaan", "Rohan", "Ananya", "Diya",
    "Meera", "Priya", "Kavya", "Sneha", "Neha", "Divya", "Rahul", "Karthik", "Nikhil", "Pooja",
)  # fmt: skip
LAST = (
    "Reddy", "Rao", "Sharma", "Iyer", "Nair", "Gupta", "Patel", "Naidu", "Menon", "Verma",
    "Kulkarni", "Joshi", "Singh", "Das", "Pillai",
)  # fmt: skip
CAMPAIGNS = ("Cedar Launch", "Diwali Offer", "Weekend Site Visit", "Early Bird", "Brand Awareness")
SUB_SOURCES = {
    "Instagram": ("Lead form", "Story", "Bio link"),
    "Facebook": ("Lead form", "Page message"),
    "Google Ads": ("Search", "Display"),
}
# status, rating, qualification, lost reason: a believable mix of a sales pipeline
OUTCOMES = (
    ("Not Contacted", None, "Qualification Pending", None),
    ("Not Contacted", None, "Qualification Pending", None),
    ("Active", "Warm", "Qualification Pending", None),
    ("Active", "Hot", "Qualified", None),
    ("Interested", "Hot", "Qualified", None),
    ("Requested Callback", "Warm", "Qualification Pending", None),
    ("Junk/Invalid", None, "Unqualified", None),
    ("Lost", "Cold", "Unqualified", "Bought elsewhere"),
    ("Lost", "Cold", "Qualified", "Budget too low"),
)


async def _project_id(session: AsyncSession, organization_id: uuid.UUID, name: str) -> uuid.UUID:
    found = await session.scalar(
        text("SELECT id FROM projects WHERE organization_id = :o AND lower(name) = lower(:n)"),
        {"o": organization_id, "n": name},
    )
    if found is not None:
        return uuid.UUID(str(found))
    created = await session.scalar(
        text(
            "INSERT INTO projects (organization_id, code, name, city) "
            "VALUES (:o, :c, :n, 'Hyderabad') RETURNING id"
        ),
        {"o": organization_id, "c": name.lower().replace(" ", "-"), "n": name},
    )
    return uuid.UUID(str(created))


async def seed_demo_leads(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    project_name: str = "Cedar",
    count: int = 40,
) -> str:
    """Create ``count`` leads in the named project (created if missing). Returns a message."""
    project_id = await _project_id(session, organization_id, project_name)
    already = await session.scalar(
        select(func.count()).select_from(Lead).where(Lead.project_id == project_id)
    )
    if already:
        return f"Project '{project_name}' already has {already} lead(s). Nothing to do."

    sources = list(
        await session.scalars(
            select(LeadSource)
            .where(LeadSource.organization_id == organization_id, LeadSource.is_active.is_(True))
            .order_by(LeadSource.sort_order)
        )
    )
    if not sources:
        return "This organization has no lead sources. Run seed-dev first."
    subs: dict[str, list[uuid.UUID]] = {}
    for source in sources:
        ids: list[uuid.UUID] = []
        for name in SUB_SOURCES.get(source.name, ()):
            sub = LeadSubSource(organization_id=organization_id, source_id=source.id, name=name)
            session.add(sub)
            await session.flush()
            ids.append(sub.id)
        subs[source.name] = ids
    owners = [
        uuid.UUID(str(r[0]))
        for r in (
            await session.execute(
                text("SELECT id FROM users WHERE organization_id = :o AND status = 'active'"),
                {"o": organization_id},
            )
        ).all()
    ]

    repo = LeadRepository(session)
    now = datetime.now(UTC)
    created = 0
    for i in range(count):
        source = sources[i % len(sources)]
        sub_ids = subs.get(source.name) or []
        first, last = FIRST[i % len(FIRST)], LAST[(i * 7) % len(LAST)]
        result = await capture_lead(
            repo,
            CaptureCommand(
                organization_id=organization_id,
                project_id=project_id,
                via="manual",
                source_id=source.id,
                sub_source_id=sub_ids[i % len(sub_ids)] if sub_ids else None,
                campaign=CAMPAIGNS[i % len(CAMPAIGNS)],
                first_name=first,
                last_name=last,
                email=f"{first.lower()}.{last.lower()}{i}@example.com",
                phone=f"9{87650000 + i * 37:08d}"[-10:],
                default_region="IN",
                actor_label="demo seed",
                owner_id=owners[i % len(owners)] if owners and i % 4 else None,
            ),
        )
        if result.outcome != "created":
            continue
        status, rating, qualification, lost = OUTCOMES[i % len(OUTCOMES)]
        follow_up = now + timedelta(days=1 + i % 5) if status in ("Active", "Interested") else None
        await session.execute(
            update(Lead)
            .where(Lead.id == result.lead_id)
            .values(
                status=status,
                rating=rating,
                qualification_status=qualification,
                lost_reason=lost,
                next_follow_up_at=follow_up,
                created_at=now - timedelta(days=i % 30, hours=i),
            )
        )
        created += 1
    await session.commit()
    return f"Created {created} demo lead(s) in project '{project_name}'."
