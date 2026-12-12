"""``capture_lead``: the only place a lead is created.

Manual entry, file import and the public intake endpoint all build a ``CaptureCommand`` and call
this one function, so duplicate rules, assignment, attribution and the activity trail are written
and tested once. A new channel is a thin adapter that builds the command; it never touches the
leads tables.

Race safety: two arrivals of the same phone in the same project at the same moment produce one
lead. The database enforces it (a partial unique index) and the insert is ``INSERT ... ON CONFLICT
DO NOTHING RETURNING``; when no row comes back the function takes the duplicate path. There is no
check-then-insert.
"""

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import func

from app.core.errors import ConflictError, UnprocessableError
from app.modules.leads.assigned import notify_assigned
from app.modules.leads.normalise import normalise_email, normalise_phone, normalise_phones
from app.modules.leads.repository import LeadRepository, format_number


@dataclass
class CaptureCommand:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    via: Literal["manual", "import", "intake"]
    source_id: uuid.UUID
    actor_label: str
    default_region: str
    sub_source_id: uuid.UUID | None = None
    campaign: str | None = None
    first_name: str = ""
    last_name: str = ""
    email: str | None = None
    phone: str | None = None
    secondary_phones: list[str] = field(default_factory=list)
    owner_id: uuid.UUID | None = None
    created_by: uuid.UUID | None = None
    actor_id: uuid.UUID | None = None
    import_id: uuid.UUID | None = None
    # Optional lead fields (description, ad_info, labels, rating, ...), applied as given.
    extras: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CaptureResult:
    outcome: Literal["created", "duplicate"]
    lead_id: uuid.UUID
    lead_number: str
    restored: bool = False
    possible_duplicate: bool = False


def _activity(cmd: CaptureCommand, lead_id: uuid.UUID, kind: str, detail: str) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "organization_id": cmd.organization_id,
        "lead_id": lead_id,
        "type": kind,
        "actor_id": cmd.actor_id,
        "actor_label": cmd.actor_label,
        "detail": detail,
    }


async def capture_lead(repo: LeadRepository, cmd: CaptureCommand) -> CaptureResult:
    org, project = cmd.organization_id, cmd.project_id
    phone, country_code = normalise_phone(cmd.phone, cmd.default_region)
    email = normalise_email(cmd.email)
    if not phone and not email:
        raise UnprocessableError("A usable phone number or email is required.")

    if phone:
        existing = await repo.lead_by_phone(project, phone)
        if existing is not None:
            return await _duplicate(
                repo, cmd, existing.id, existing.lead_number, existing.archived_at
            )

    possible = await repo.lead_by_email(project, email) if email else None
    number = await repo.next_lead_number(org)
    owner_id = cmd.owner_id
    if owner_id is None:
        rule = await repo.rule_for(org, project, cmd.source_id)
        if rule is not None and rule.auto_assign:
            owner_id = await repo.next_assignee(org, rule)

    contact_id: uuid.UUID | None = None
    if phone:
        from sqlalchemy import text as sa_text

        full_name = f"{cmd.first_name} {cmd.last_name}".strip() or phone
        c_row = (
            await repo.session.execute(
                sa_text(
                    "INSERT INTO crm_contacts "
                    "(id, organization_id, primary_phone_e164, email, full_name) "
                    "VALUES (:id, :oid, :ph, :em, :nm) "
                    "ON CONFLICT (organization_id, primary_phone_e164) DO UPDATE "
                    "SET full_name = COALESCE("
                    "NULLIF(EXCLUDED.full_name, ''), crm_contacts.full_name) "
                    "RETURNING id"
                ),
                {"id": uuid.uuid4(), "oid": org, "ph": phone, "em": email, "nm": full_name[:160]},
            )
        ).first()
        if c_row:
            contact_id = c_row[0]

    lead_id = uuid.uuid4()
    values: dict[str, Any] = {
        "id": lead_id,
        "organization_id": org,
        "project_id": project,
        "lead_number": number,
        "first_name": cmd.first_name,
        "last_name": cmd.last_name,
        "email": email,
        "country_code": country_code,
        "phone_e164": phone,
        "secondary_phones": normalise_phones(cmd.secondary_phones, cmd.default_region),
        "source_id": cmd.source_id,
        "sub_source_id": cmd.sub_source_id,
        "campaign": cmd.campaign,
        "owner_id": owner_id,
        "lead_owner_id": owner_id,
        "contact_id": contact_id,
        "first_touch_source_id": cmd.source_id,
        "latest_touch_source_id": cmd.source_id,
        "created_by": cmd.created_by,
        "created_via": cmd.via,
        "import_id": cmd.import_id,
        **cmd.extras,
    }
    if owner_id is not None:
        values["assigned_at"] = func.now()
    inserted = await repo.insert_lead(values)
    if inserted is None:
        # Someone else took this phone between the check and the insert: it is a duplicate now.
        winner = await repo.lead_by_phone(project, phone or "")
        if winner is None:  # pragma: no cover - the other transaction rolled back
            raise ConflictError("The lead could not be saved. Try again.")
        return await _duplicate(repo, cmd, winner.id, winner.lead_number, winner.archived_at)

    activities = [_activity(cmd, lead_id, "note", f"Created ({cmd.via})")]
    if owner_id is not None:
        how = "assigned" if cmd.owner_id else "assigned by the round robin rule"
        activities.append(_activity(cmd, lead_id, "assignment", f"Lead {how}"))
    if possible is not None:
        await repo.add_duplicate(
            organization_id=org,
            lead_id=lead_id,
            source_id=cmd.source_id,
            sub_source_id=cmd.sub_source_id,
            campaign=cmd.campaign,
            via=cmd.via,
            possible=True,
            other_lead_id=possible,
        )
        activities.append(
            _activity(cmd, lead_id, "duplicate", "Possible duplicate: same email, different phone")
        )
    await repo.add_activities(activities)
    from app.modules.leads.models import LeadTouchpoint

    repo.session.add(
        LeadTouchpoint(
            organization_id=org,
            lead_id=lead_id,
            contact_id=contact_id,
            source_id=cmd.source_id,
            sub_source_id=cmd.sub_source_id,
            touch_type="first",
            payload={"via": cmd.via, "campaign": cmd.campaign},
        )
    )
    if owner_id is not None:
        name = f"{cmd.first_name} {cmd.last_name}".strip() or format_number(number)
        await notify_assigned(
            repo.session,
            organization_id=org,
            project_id=project,
            owner_id=owner_id,
            lead_name=name,
            actor_id=cmd.actor_id,
        )
    return CaptureResult(
        "created", lead_id, format_number(number), possible_duplicate=possible is not None
    )


async def _duplicate(
    repo: LeadRepository,
    cmd: CaptureCommand,
    lead_id: uuid.UUID,
    lead_number: int,
    archived_at: Any,
) -> CaptureResult:
    """The same person again: record the arrival, never a second lead, never a source change."""
    await repo.add_duplicate(
        organization_id=cmd.organization_id,
        lead_id=lead_id,
        source_id=cmd.source_id,
        sub_source_id=cmd.sub_source_id,
        campaign=cmd.campaign,
        via=cmd.via,
        possible=False,
    )
    activities = [_activity(cmd, lead_id, "duplicate", f"Enquired again ({cmd.via})")]
    restored = archived_at is not None
    if restored:
        activities.append(_activity(cmd, lead_id, "restore", "Restored: the person enquired again"))
        await repo.touch(lead_id, archived_at=None)
    else:
        await repo.touch(lead_id)
    await repo.add_activities(activities)
    from sqlalchemy import text as sa_text

    from app.modules.leads.models import LeadTouchpoint

    repo.session.add(
        LeadTouchpoint(
            organization_id=cmd.organization_id,
            lead_id=lead_id,
            source_id=cmd.source_id,
            sub_source_id=cmd.sub_source_id,
            touch_type="reengaged",
            payload={"via": cmd.via, "campaign": cmd.campaign},
        )
    )
    if cmd.source_id is not None:
        await repo.session.execute(
            sa_text("UPDATE leads SET latest_touch_source_id = :sid WHERE id = :lid"),
            {"sid": cmd.source_id, "lid": lead_id},
        )
    return CaptureResult("duplicate", lead_id, format_number(lead_number), restored=restored)
