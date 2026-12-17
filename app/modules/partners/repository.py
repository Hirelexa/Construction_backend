"""Data access only: no business rules, no commits.

Every method takes the organization and filters on it; row level security is the second wall. The
list paths select columns, not entities. Other modules' tables (projects, users) are read with raw
SQL on purpose: their internals are not this module's business.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from sqlalchemy import (
    Select,
    Text,
    bindparam,
    delete,
    func,
    insert,
    literal,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.partners.models import (
    CommissionRule,
    CommissionRuleTranche,
    Partner,
    PartnerCounter,
    PartnerProject,
)

FACET_LIMIT = 500


@dataclass(frozen=True)
class PartnerFilters:
    """The one filter object: the list, the facets, the download and bulk actions all use it."""

    status: Sequence[str] = field(default_factory=tuple)
    label: Sequence[str] = field(default_factory=tuple)
    source_manager_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    locality: Sequence[str] = field(default_factory=tuple)
    postal_code: Sequence[str] = field(default_factory=tuple)
    q: str | None = None


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def apply_partner_filters(statement: Select[Any], f: PartnerFilters) -> Select[Any]:
    if f.status:
        statement = statement.where(Partner.status.in_(f.status))
    if f.label:
        statement = statement.where(Partner.labels.overlap(literal(list(f.label), ARRAY(Text))))
    if f.source_manager_id:
        statement = statement.where(Partner.source_manager_id.in_(f.source_manager_id))
    if f.locality:
        statement = statement.where(Partner.locality.in_(f.locality))
    if f.postal_code:
        statement = statement.where(Partner.postal_code.in_(f.postal_code))
    if f.q:
        needle = f"%{_escape_like(f.q)}%"
        statement = statement.where(
            or_(
                Partner.name.ilike(needle, escape="\\"),
                Partner.company_name.ilike(needle, escape="\\"),
                Partner.partner_code.ilike(needle, escape="\\"),
            )
        )
    return statement


# Newest first. Codes are numbered in order, so this is also partner code order, without the
# string-sort trap of BON999 sorting after BON1000.
_LIST_ORDER = (Partner.created_at.desc(), Partner.partner_code.desc())
_ROW = (
    Partner.id,
    Partner.name,
    Partner.partner_code,
    Partner.status,
    Partner.company_name,
    Partner.email,
    Partner.phone_e164,
)
_RETURNING = (Partner.id, Partner.partner_code)


def _rows(org: uuid.UUID, f: PartnerFilters) -> Select[Any]:
    statement = cast(Select[Any], select(*_ROW).where(Partner.organization_id == org))
    return apply_partner_filters(statement, f)


class PartnersRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- other modules' tables ---------------------------------------------------------------

    async def existing_projects(
        self, org: uuid.UUID, project_ids: Sequence[uuid.UUID]
    ) -> set[uuid.UUID]:
        if not project_ids:
            return set()
        rows = await self.session.execute(
            text("SELECT id FROM projects WHERE organization_id = :o AND id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"o": org, "ids": list(project_ids)},
        )
        return {row[0] for row in rows}

    async def user_names(
        self, org: uuid.UUID, user_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        if not user_ids:
            return {}
        rows = await self.session.execute(
            text("SELECT id, name FROM users WHERE organization_id = :o AND id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"o": org, "ids": list(user_ids)},
        )
        return {row[0]: row[1] for row in rows}

    # --- partners ----------------------------------------------------------------------------

    async def next_partner_number(self, org: uuid.UUID) -> int:
        """One atomic upsert: two partners created at once always get different numbers."""
        statement = (
            pg_insert(PartnerCounter)
            .values(organization_id=org, last_number=1)
            .on_conflict_do_update(
                index_elements=[PartnerCounter.organization_id],
                set_={"last_number": PartnerCounter.last_number + 1},
            )
            .returning(PartnerCounter.last_number)
        )
        number: int = (await self.session.execute(statement)).scalar_one()
        return number

    async def add_partner(self, partner: Partner) -> None:
        self.session.add(partner)
        await self.session.flush()

    async def get_partner(self, org: uuid.UUID, partner_id: uuid.UUID) -> Partner | None:
        return await self.session.scalar(
            select(Partner).where(Partner.organization_id == org, Partner.id == partner_id)
        )

    async def list_partners(
        self, org: uuid.UUID, f: PartnerFilters, limit: int, offset: int
    ) -> tuple[Sequence[Row[Any]], int]:
        base = _rows(org, f)
        total = await self.session.scalar(select(func.count()).select_from(base.subquery()))
        rows = await self.session.execute(base.order_by(*_LIST_ORDER).limit(limit).offset(offset))
        return rows.all(), int(total or 0)

    async def export_rows(
        self, org: uuid.UUID, f: PartnerFilters, limit: int
    ) -> Sequence[Row[Any]]:
        rows = await self.session.execute(_rows(org, f).order_by(*_LIST_ORDER).limit(limit))
        return cast(Sequence[Row[Any]], rows.all())

    async def analytics(
        self,
        org: uuid.UUID,
        *,
        q: str | None,
        project_id: uuid.UUID | None,
        limit: int,
        offset: int,
        partner_id: uuid.UUID | None = None,
    ) -> tuple[Sequence[Row[Any]], int]:
        """Per partner: the leads they brought, the site visits and bookings those made, what the
        bookings are worth and the commission they earn. The commission is an estimate: the rate
        of the commission rule the partner is empanelled on in the booking's project, else the
        partner's own default percentage, applied to the agreement value (nothing is paid out
        from here). Cancelled bookings and merged or erased leads are not counted."""
        pattern = None
        if q and q.strip():
            escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
        params = {
            "org": org,
            "project": project_id,
            "q": pattern,
            "limit": limit,
            "offset": offset,
            "partner": partner_id,
        }
        match = (
            "p.organization_id = :org AND (CAST(:partner AS uuid) IS NULL "
            "OR p.id = CAST(:partner AS uuid)) AND (CAST(:q AS text) IS NULL "
            "OR p.name ILIKE CAST(:q AS text) ESCAPE '\\' "
            "OR p.partner_code ILIKE CAST(:q AS text) ESCAPE '\\')"
        )
        total = await self.session.scalar(
            text(f"SELECT count(*) FROM partners p WHERE {match}"),  # noqa: S608  (fixed text)
            params,
        )
        rows = await self.session.execute(
            text(f"""
                WITH lead_agg AS (
                  SELECT l.partner_id, count(*) AS leads,
                    count(*) FILTER (WHERE l.site_visit_count > 0) AS site_visit_leads,
                    count(*) FILTER (WHERE EXISTS (
                      SELECT 1 FROM bookings b
                      WHERE b.lead_id = l.id AND b.organization_id = l.organization_id
                        AND b.status <> 'cancelled'
                    )) AS booked_leads
                  FROM leads l
                  WHERE l.organization_id = :org AND l.partner_id IS NOT NULL
                    AND l.merged_into_id IS NULL AND l.anonymized_at IS NULL
                    AND (CAST(:project AS uuid) IS NULL OR l.project_id = CAST(:project AS uuid))
                  GROUP BY l.partner_id
                ), booking_agg AS (
                  SELECT l.partner_id, count(*) AS bookings,
                    sum(b.agreement_value) AS booking_value,
                    sum(b.agreement_value * coalesce(r.rate_percent, p.commission_percent) / 100)
                      AS commission
                  FROM bookings b
                  JOIN leads l ON l.id = b.lead_id AND l.organization_id = b.organization_id
                  JOIN partners p ON p.id = l.partner_id AND p.organization_id = l.organization_id
                  LEFT JOIN partner_projects pp
                    ON pp.partner_id = p.id AND pp.project_id = b.project_id AND pp.is_active
                  LEFT JOIN commission_rules r ON r.id = pp.commission_rule_id
                  WHERE b.organization_id = :org AND b.status <> 'cancelled'
                    AND l.partner_id IS NOT NULL
                    AND (CAST(:project AS uuid) IS NULL OR b.project_id = CAST(:project AS uuid))
                  GROUP BY l.partner_id
                )
                SELECT p.id, p.partner_code, p.name, p.status, p.company_name,
                  coalesce(la.leads, 0) AS leads,
                  coalesce(la.site_visit_leads, 0) AS site_visit_leads,
                  coalesce(la.booked_leads, 0) AS booked_leads,
                  coalesce(ba.bookings, 0) AS bookings,
                  coalesce(ba.booking_value, 0) AS booking_value,
                  ba.commission AS commission
                FROM partners p
                LEFT JOIN lead_agg la ON la.partner_id = p.id
                LEFT JOIN booking_agg ba ON ba.partner_id = p.id
                WHERE {match}
                ORDER BY coalesce(la.leads, 0) DESC, p.name, p.id
                LIMIT :limit OFFSET :offset
            """),  # noqa: S608  (fixed fragments; every value is a bound parameter)
            params,
        )
        return rows.all(), int(total or 0)

    async def partner_ids(self, org: uuid.UUID, f: PartnerFilters, limit: int) -> list[uuid.UUID]:
        statement = apply_partner_filters(
            cast(Select[Any], select(Partner.id).where(Partner.organization_id == org)), f
        )
        return list(await self.session.scalars(statement.order_by(*_LIST_ORDER).limit(limit)))

    async def facets(self, org: uuid.UUID) -> Row[Any]:
        """The filter choices of the Partner List, in one round trip."""
        sql = text(f"""
            SELECT
              ARRAY(SELECT DISTINCT l FROM partners p, unnest(p.labels) AS l
                    WHERE p.organization_id = :o ORDER BY l LIMIT {FACET_LIMIT}) AS labels,
              ARRAY(SELECT DISTINCT source_manager_id FROM partners
                    WHERE organization_id = :o AND source_manager_id IS NOT NULL
                    LIMIT {FACET_LIMIT}) AS source_managers,
              ARRAY(SELECT DISTINCT locality FROM partners
                    WHERE organization_id = :o AND locality IS NOT NULL
                    ORDER BY locality LIMIT {FACET_LIMIT}) AS localities,
              ARRAY(SELECT DISTINCT postal_code FROM partners
                    WHERE organization_id = :o AND postal_code IS NOT NULL
                    ORDER BY postal_code LIMIT {FACET_LIMIT}) AS postal_codes
        """)  # noqa: S608 (FACET_LIMIT is a constant, every value is a bound parameter)
        return (await self.session.execute(sql, {"o": org})).one()

    async def summaries(
        self, org: uuid.UUID, partner_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[str, str, list[str], uuid.UUID | None]]:
        """id -> (partner code, status, labels, source manager), for skip reasons."""
        if not partner_ids:
            return {}
        rows = await self.session.execute(
            select(
                Partner.id,
                Partner.partner_code,
                Partner.status,
                Partner.labels,
                Partner.source_manager_id,
            ).where(Partner.organization_id == org, Partner.id.in_(partner_ids))
        )
        return {row[0]: (row[1], row[2], list(row[3]), row[4]) for row in rows}

    async def update_partner(
        self, org: uuid.UUID, partner_id: uuid.UUID, version: int, values: dict[str, Any]
    ) -> bool:
        """Conditional on the version the caller read, so a concurrent edit is never lost."""
        found = await self.session.scalar(
            update(Partner)
            .where(
                Partner.organization_id == org,
                Partner.id == partner_id,
                Partner.version == version,
            )
            .values(**values, version=Partner.version + 1, updated_at=func.now())
            .returning(Partner.id)
        )
        return found is not None

    async def move_status(
        self,
        org: uuid.UUID,
        partner_ids: Sequence[uuid.UUID],
        from_statuses: Sequence[str],
        values: dict[str, Any],
    ) -> list[tuple[uuid.UUID, str]]:
        """Conditional UPDATE (``WHERE status IN :from``): no read-then-write race."""
        if not partner_ids:
            return []
        rows = await self.session.execute(
            update(Partner)
            .where(
                Partner.organization_id == org,
                Partner.id.in_(partner_ids),
                Partner.status.in_(from_statuses),
            )
            .values(**values, version=Partner.version + 1, updated_at=func.now())
            .returning(*_RETURNING)
        )
        return [(row[0], row[1]) for row in rows]

    async def add_label(
        self, org: uuid.UUID, partner_ids: Sequence[uuid.UUID], label: str, max_labels: int
    ) -> list[tuple[uuid.UUID, str]]:
        as_array = literal([label], ARRAY(Text))
        rows = await self.session.execute(
            update(Partner)
            .where(
                Partner.organization_id == org,
                Partner.id.in_(partner_ids),
                ~Partner.labels.contains(as_array),
                func.cardinality(Partner.labels) < max_labels,
            )
            .values(
                labels=func.array_append(Partner.labels, literal(label, Text)),
                version=Partner.version + 1,
                updated_at=func.now(),
            )
            .returning(*_RETURNING)
        )
        return [(row[0], row[1]) for row in rows]

    async def remove_label(
        self, org: uuid.UUID, partner_ids: Sequence[uuid.UUID], label: str
    ) -> list[tuple[uuid.UUID, str]]:
        rows = await self.session.execute(
            update(Partner)
            .where(
                Partner.organization_id == org,
                Partner.id.in_(partner_ids),
                Partner.labels.contains(literal([label], ARRAY(Text))),
            )
            .values(
                labels=func.array_remove(Partner.labels, literal(label, Text)),
                version=Partner.version + 1,
                updated_at=func.now(),
            )
            .returning(*_RETURNING)
        )
        return [(row[0], row[1]) for row in rows]

    async def assign_source_manager(
        self, org: uuid.UUID, partner_ids: Sequence[uuid.UUID], manager_id: uuid.UUID | None
    ) -> list[tuple[uuid.UUID, str]]:
        rows = await self.session.execute(
            update(Partner)
            .where(
                Partner.organization_id == org,
                Partner.id.in_(partner_ids),
                Partner.source_manager_id.is_distinct_from(manager_id),
            )
            .values(
                source_manager_id=manager_id, version=Partner.version + 1, updated_at=func.now()
            )
            .returning(*_RETURNING)
        )
        return [(row[0], row[1]) for row in rows]

    # --- empanelment -------------------------------------------------------------------------

    async def empanelments(
        self, org: uuid.UUID, partner_id: uuid.UUID
    ) -> list[tuple[uuid.UUID, uuid.UUID | None, bool]]:
        rows = await self.session.execute(
            select(
                PartnerProject.project_id,
                PartnerProject.commission_rule_id,
                PartnerProject.is_active,
            )
            .where(PartnerProject.organization_id == org, PartnerProject.partner_id == partner_id)
            .order_by(PartnerProject.created_at, PartnerProject.project_id)
        )
        return [(row[0], row[1], row[2]) for row in rows]

    async def replace_empanelments(
        self, org: uuid.UUID, partner_id: uuid.UUID, rows: list[dict[str, Any]]
    ) -> None:
        keep = [r["project_id"] for r in rows]
        removal = delete(PartnerProject).where(
            PartnerProject.organization_id == org, PartnerProject.partner_id == partner_id
        )
        if keep:
            removal = removal.where(PartnerProject.project_id.not_in(keep))
        await self.session.execute(removal)
        if not rows:
            return
        upsert = pg_insert(PartnerProject).values(rows)
        await self.session.execute(
            upsert.on_conflict_do_update(
                index_elements=[PartnerProject.partner_id, PartnerProject.project_id],
                set_={
                    "commission_rule_id": upsert.excluded.commission_rule_id,
                    "is_active": upsert.excluded.is_active,
                },
            )
        )

    # --- commission rules --------------------------------------------------------------------

    async def rule_projects(
        self, org: uuid.UUID, rule_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, uuid.UUID]:
        """rule id -> the project it belongs to."""
        if not rule_ids:
            return {}
        rows = await self.session.execute(
            select(CommissionRule.id, CommissionRule.project_id).where(
                CommissionRule.organization_id == org, CommissionRule.id.in_(rule_ids)
            )
        )
        return {row[0]: row[1] for row in rows}

    async def list_rules(
        self, org: uuid.UUID, project_id: uuid.UUID, limit: int, offset: int
    ) -> tuple[Sequence[CommissionRule], int]:
        where = (CommissionRule.organization_id == org, CommissionRule.project_id == project_id)
        total = await self.session.scalar(
            select(func.count()).select_from(CommissionRule).where(*where)
        )
        rules = await self.session.scalars(
            select(CommissionRule)
            .where(*where)
            .order_by(CommissionRule.effective_from.desc(), CommissionRule.name)
            .limit(limit)
            .offset(offset)
        )
        return rules.all(), int(total or 0)

    async def get_rule(
        self, org: uuid.UUID, project_id: uuid.UUID, rule_id: uuid.UUID
    ) -> CommissionRule | None:
        return await self.session.scalar(
            select(CommissionRule).where(
                CommissionRule.organization_id == org,
                CommissionRule.project_id == project_id,
                CommissionRule.id == rule_id,
            )
        )

    async def tranches(
        self, org: uuid.UUID, rule_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, list[CommissionRuleTranche]]:
        found: dict[uuid.UUID, list[CommissionRuleTranche]] = {rid: [] for rid in rule_ids}
        if not rule_ids:
            return found
        rows = await self.session.scalars(
            select(CommissionRuleTranche)
            .where(
                CommissionRuleTranche.organization_id == org,
                CommissionRuleTranche.rule_id.in_(rule_ids),
            )
            .order_by(CommissionRuleTranche.rule_id, CommissionRuleTranche.seq)
        )
        for tranche in rows:
            found[tranche.rule_id].append(tranche)
        return found

    async def add_rule(self, rule: CommissionRule) -> None:
        self.session.add(rule)
        await self.session.flush()

    async def replace_tranches(
        self, org: uuid.UUID, rule_id: uuid.UUID, rows: list[dict[str, Any]]
    ) -> None:
        """Delete then insert, as two statements in this order, so (rule, seq) never collides."""
        await self.session.execute(
            delete(CommissionRuleTranche).where(
                CommissionRuleTranche.organization_id == org,
                CommissionRuleTranche.rule_id == rule_id,
            )
        )
        await self.session.execute(insert(CommissionRuleTranche).values(rows))

    async def check_deferred_rules(self) -> None:
        """Run the commit-time tranche total check now, so its failure is a normal error.

        IMMEDIATE fires the queued checks; DEFERRED then puts the mode back, because the setting
        lasts for the rest of the transaction and a later rule write must again be checked as a
        whole (rule row and tranche rows together), not row by row.
        """
        names = "commission_rules_have_tranches, commission_tranches_total"
        await self.session.execute(text(f"SET CONSTRAINTS {names} IMMEDIATE"))
        await self.session.execute(text(f"SET CONSTRAINTS {names} DEFERRED"))

    # --- the partner portal: everything below is for one partner, found from the login --------

    async def partner_of_user(self, org: uuid.UUID, user_id: uuid.UUID) -> Partner | None:
        return await self.session.scalar(
            select(Partner).where(Partner.organization_id == org, Partner.portal_user_id == user_id)
        )

    async def open_portal_invitation(
        self, org: uuid.UUID, partner_id: uuid.UUID
    ) -> Row[Any] | None:
        """The portal invitation sent for this partner that is still open, if there is one."""
        return (
            await self.session.execute(
                text(
                    "SELECT email, expires_at FROM invitations "
                    "WHERE organization_id = :o AND partner_id = :p "
                    "AND accepted_at IS NULL AND revoked_at IS NULL AND expires_at > now() "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {"o": org, "p": partner_id},
            )
        ).first()

    async def user_for_portal(self, org: uuid.UUID, user_id: uuid.UUID) -> Row[Any] | None:
        """The person a partner is to be linked to: id, account, name, email and status."""
        return (
            await self.session.execute(
                text(
                    "SELECT id, account_id, name, email, status FROM users "
                    "WHERE organization_id = :o AND id = :u"
                ),
                {"o": org, "u": user_id},
            )
        ).first()

    async def set_portal_user(
        self, org: uuid.UUID, partner_id: uuid.UUID, user_id: uuid.UUID | None
    ) -> None:
        await self.session.execute(
            update(Partner)
            .where(Partner.organization_id == org, Partner.id == partner_id)
            .values(portal_user_id=user_id)
        )

    async def portal_commission_totals(
        self, org: uuid.UUID, partner_id: uuid.UUID
    ) -> Sequence[Row[Any]]:
        """Count and net payable of this partner's commissions, by status."""
        rows = await self.session.execute(
            text(
                "SELECT status, count(*) AS n, coalesce(sum(net_payable), 0) AS net "
                "FROM partner_commissions "
                "WHERE organization_id = :o AND partner_id = :p GROUP BY status"
            ),
            {"o": org, "p": partner_id},
        )
        return rows.all()

    async def portal_leads(
        self, org: uuid.UUID, partner_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[Row[Any]], int]:
        """The leads this partner brought, newest first. Merged and erased leads are not shown."""
        params = {"o": org, "p": partner_id, "limit": limit, "offset": offset}
        total = await self.session.scalar(
            text(
                "SELECT count(*) FROM leads l WHERE l.organization_id = :o AND l.partner_id = :p "
                "AND l.merged_into_id IS NULL AND l.anonymized_at IS NULL"
            ),
            params,
        )
        rows = await self.session.execute(
            text(
                "SELECT l.id, l.lead_number, l.first_name, l.last_name, l.phone_e164, "
                "  l.project_id, pr.name AS project_name, l.status, l.site_visit_count, "
                "  l.created_at, "
                "  EXISTS (SELECT 1 FROM bookings b WHERE b.lead_id = l.id "
                "    AND b.organization_id = l.organization_id AND b.status <> 'cancelled') "
                "    AS booked "
                "FROM leads l LEFT JOIN projects pr "
                "  ON pr.id = l.project_id AND pr.organization_id = l.organization_id "
                "WHERE l.organization_id = :o AND l.partner_id = :p "
                "AND l.merged_into_id IS NULL AND l.anonymized_at IS NULL "
                "ORDER BY l.created_at DESC, l.id LIMIT :limit OFFSET :offset"
            ),
            params,
        )
        return rows.all(), int(total or 0)

    async def portal_commissions(
        self, org: uuid.UUID, partner_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[Row[Any]], int]:
        """This partner's commissions with the booking they came from, newest first."""
        params = {"o": org, "p": partner_id, "limit": limit, "offset": offset}
        total = await self.session.scalar(
            text(
                "SELECT count(*) FROM partner_commissions c "
                "WHERE c.organization_id = :o AND c.partner_id = :p"
            ),
            params,
        )
        rows = await self.session.execute(
            text(
                "SELECT c.id, c.project_id, pr.name AS project_name, c.booking_id, "
                "  b.booking_number, b.buyer_name, u.number AS unit_number, "
                "  c.gross_amount, c.gst_amount, c.tds_amount, c.net_payable, c.status, "
                "  c.paid_at, c.created_at "
                "FROM partner_commissions c "
                "LEFT JOIN projects pr ON pr.id = c.project_id "
                "  AND pr.organization_id = c.organization_id "
                "LEFT JOIN bookings b ON b.id = c.booking_id "
                "  AND b.organization_id = c.organization_id "
                "LEFT JOIN units u ON u.id = b.unit_id AND u.organization_id = c.organization_id "
                "WHERE c.organization_id = :o AND c.partner_id = :p "
                "ORDER BY c.created_at DESC, c.id LIMIT :limit OFFSET :offset"
            ),
            params,
        )
        return rows.all(), int(total or 0)

    async def portal_projects(self, org: uuid.UUID, partner_id: uuid.UUID) -> Sequence[Row[Any]]:
        """The projects this partner may work on and the commission rate they earn in each (the
        rule they are empanelled on, else their own default percentage)."""
        rows = await self.session.execute(
            text(
                "SELECT pp.project_id, pr.name AS project_name, pp.is_active, "
                "  coalesce(r.rate_percent, p.commission_percent) AS rate_percent "
                "FROM partner_projects pp "
                "JOIN partners p ON p.id = pp.partner_id "
                "  AND p.organization_id = pp.organization_id "
                "JOIN projects pr ON pr.id = pp.project_id "
                "  AND pr.organization_id = pp.organization_id "
                "LEFT JOIN commission_rules r ON r.id = pp.commission_rule_id "
                "WHERE pp.organization_id = :o AND pp.partner_id = :p ORDER BY pr.name"
            ),
            {"o": org, "p": partner_id},
        )
        return rows.all()

    async def portal_availability(
        self, org: uuid.UUID, project_ids: Sequence[uuid.UUID]
    ) -> Sequence[Row[Any]]:
        """Units per project and type that are on sale: how many are open for booking now."""
        if not project_ids:
            return []
        rows = await self.session.execute(
            text(
                "SELECT u.project_id, coalesce(t.name, 'Other') AS unit_type, "
                "  count(*) FILTER (WHERE u.status = 'open') AS available, "
                "  count(*) FILTER (WHERE u.status <> 'not_released') AS released "
                "FROM units u LEFT JOIN unit_types t "
                "  ON t.id = u.unit_type_id AND t.organization_id = u.organization_id "
                "WHERE u.organization_id = :o AND u.project_id IN :ids "
                "GROUP BY u.project_id, coalesce(t.name, 'Other') "
                "ORDER BY u.project_id, coalesce(t.name, 'Other')"
            ).bindparams(bindparam("ids", expanding=True)),
            {"o": org, "ids": list(project_ids)},
        )
        return rows.all()
