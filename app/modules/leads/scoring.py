"""Lead scoring: how promising each lead is, as a number from 0 to 100 and a band (High, Medium,
Low).

The score is never stored. Each project has at most one scoring model (points per factor, and where
the High and Medium bands start); without one, the defaults below apply. The score is worked out in
SQL from that model whenever leads are read (``repository.score_sql``), so it always reflects the
lead as it is now, and a changed model rescores every lead at once. The lead list, its filters,
segments and campaign audiences all use that one expression. See docs/LEAD_SCORING.md.
"""

import uuid
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.leads.models import LeadScoringModel
from app.modules.leads.repository import SCORE_CLOSED, LeadRepository, Scoring
from app.modules.leads.schemas import (
    ScoreDistribution,
    ScorePart,
    ScoringModelIn,
    ScoringOut,
    ScoringPut,
    ScoringWeights,
)

# The points each factor gives when no model is saved, in the order a breakdown lists them.
DEFAULT_WEIGHTS: dict[str, int] = {
    "rating_hot": 30,
    "rating_warm": 15,
    "rating_cold": 0,
    "qualified": 20,
    "budget_1cr_plus": 15,
    "budget_50l_to_1cr": 10,
    "budget_below_50l": 5,
    "timeline_immediate": 20,
    "timeline_30_days": 15,
    "timeline_90_days": 10,
    "timeline_6_months": 5,
    "property_type_known": 5,
    "site_visit_done": 20,
    "status_interested": 10,
    "status_active": 5,
    "active_7_days": 10,
    "inactive_30_days": -10,
    "email_replied": 5,
}
DEFAULT_HIGH_FROM = 70
DEFAULT_MEDIUM_FROM = 40
DEFAULTS = Scoring(
    weights=DEFAULT_WEIGHTS, high_from=DEFAULT_HIGH_FROM, medium_from=DEFAULT_MEDIUM_FROM
)
LABELS: dict[str, str] = {
    "rating_hot": "Rated Hot",
    "rating_warm": "Rated Warm",
    "rating_cold": "Rated Cold",
    "qualified": "Qualified",
    "budget_1cr_plus": "Budget ₹1 Cr or more",
    "budget_50l_to_1cr": "Budget ₹50 L to ₹1 Cr",
    "budget_below_50l": "Budget under ₹50 L",
    "timeline_immediate": "Buying immediately",
    "timeline_30_days": "Buying within 30 days",
    "timeline_90_days": "Buying within 90 days",
    "timeline_6_months": "Buying within 6 months",
    "property_type_known": "Property type known",
    "site_visit_done": "Site visit done",
    "status_interested": "Interested or asked for a callback",
    "status_active": "Active",
    "active_7_days": "Activity in the last 7 days",
    "inactive_30_days": "No activity for 30 days or more",
    "email_replied": "Replied to an email",
}
CLOSED_LABELS = {"Lost": "Lost leads always score 0", "Junk/Invalid": "Junk leads always score 0"}
STALE = "Someone else changed the scoring meanwhile. Reload it and try again."


def scoring_of(row: LeadScoringModel | None) -> Scoring:
    """The model a project scores with. A factor missing from a saved model (one added after it
    was saved) gives its default points."""
    if row is None:
        return DEFAULTS
    weights = {name: int(row.weights.get(name, points)) for name, points in DEFAULT_WEIGHTS.items()}
    return Scoring(weights=weights, high_from=row.high_from, medium_from=row.medium_from)


async def project_scoring(session: AsyncSession, org: uuid.UUID, project: uuid.UUID) -> Scoring:
    return scoring_of(await LeadRepository(session).scoring_model(org, project))


def breakdown(parts: Any) -> list[ScorePart]:
    """Why a lead has its score (``parts`` from ``LeadRepository.score_parts``): every factor that
    gave it points, then a line for the clamp when there is one, so the lines add up to the score.
    A Lost or Junk lead gets one line saying why it scores 0."""
    if parts.status in SCORE_CLOSED:
        return [ScorePart(factor="closed", label=CLOSED_LABELS[parts.status], points=0)]
    values = parts._mapping
    lines = [
        ScorePart(factor=name, label=LABELS[name], points=int(values[name]))
        for name in DEFAULT_WEIGHTS
        if values[name]
    ]
    total = sum(line.points for line in lines)
    if total > 100:
        lines.append(ScorePart(factor="cap", label="Capped at 100", points=100 - total))
    elif total < 0:
        lines.append(ScorePart(factor="floor", label="Raised to 0", points=-total))
    return lines


def follows_defaults(row: LeadScoringModel | None) -> bool:
    """No model saved, or one reset to the defaults: no own points (an empty ``weights`` gives every
    factor its default, today's and any later one) and the default bands."""
    return row is None or (
        not row.weights
        and row.high_from == DEFAULT_HIGH_FROM
        and row.medium_from == DEFAULT_MEDIUM_FROM
    )


def _proposed(data: ScoringModelIn) -> Scoring:
    return Scoring(
        weights=data.weights.model_dump(), high_from=data.high_from, medium_from=data.medium_from
    )


class ScoringService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = LeadRepository(session)

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> uuid.UUID:
        if not await self.repo.project_exists(ctx.organization.id, project_id):
            raise NotFoundError("Project not found.")
        return ctx.organization.id

    async def _distribution(
        self, org: uuid.UUID, project: uuid.UUID, scoring: Scoring
    ) -> ScoreDistribution:
        high, medium, low = await self.repo.score_distribution(org, project, scoring)
        return ScoreDistribution(high=high, medium=medium, low=low)

    async def _out(
        self, org: uuid.UUID, project: uuid.UUID, row: LeadScoringModel | None
    ) -> ScoringOut:
        scoring = scoring_of(row)
        names = await self.repo.user_names(org, [row.updated_by] if row and row.updated_by else [])
        return ScoringOut(
            weights=ScoringWeights.model_validate(dict(scoring.weights)),
            high_from=scoring.high_from,
            medium_from=scoring.medium_from,
            is_default=follows_defaults(row),
            version=row.version if row else 0,
            updated_at=row.updated_at if row else None,
            updated_by_name=names.get(row.updated_by) if row and row.updated_by else None,
            distribution=await self._distribution(org, project, scoring),
        )

    async def get(self, ctx: AuthContext, project_id: uuid.UUID) -> ScoringOut:
        org = await self._project(ctx, project_id)
        return await self._out(org, project_id, await self.repo.scoring_model(org, project_id))

    async def preview(
        self, ctx: AuthContext, project_id: uuid.UUID, data: ScoringModelIn
    ) -> ScoreDistribution:
        """How the leads would fall into the bands with a proposed model. Nothing is saved."""
        org = await self._project(ctx, project_id)
        return await self._distribution(org, project_id, _proposed(data))

    async def put(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: ScoringPut
    ) -> ScoringOut:
        """Saves the whole model. ``version`` is the one that was read (0 for the defaults); when
        someone saved or reset the scoring since, nothing changes and the answer is 409."""
        org = await self._project(ctx, project_id)
        row = await self.repo.scoring_model(org, project_id, lock=True)
        if (row.version if row else 0) != data.version:
            raise ConflictError(STALE)
        weights = data.weights.model_dump()
        try:
            async with self.session.begin_nested():
                if row is None:
                    row = LeadScoringModel(
                        organization_id=org, project_id=project_id, version=1, weights=weights
                    )
                    self.session.add(row)
                else:
                    row.weights = weights
                    row.version += 1
                row.high_from = data.high_from
                row.medium_from = data.medium_from
                row.updated_by = ctx.user.id
                await self.session.flush()
        except IntegrityError as exc:  # someone saved the first model at the same moment
            if "uq_lead_scoring_models_project_id" in str(exc.orig):
                raise ConflictError(STALE) from exc
            raise
        await record_audit(
            self.session,
            ctx,
            client,
            category="Leads",
            action="Changed lead scoring",
            detail=f"High from {data.high_from}, Medium from {data.medium_from}",
        )
        await self.session.commit()
        await self.session.refresh(row)
        return await self._out(org, project_id, row)

    async def reset(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID
    ) -> ScoringOut:
        """Back to the defaults. The saved model keeps its row, with no points of its own, so it
        follows the defaults while its version still counts up: a page opened before the reset
        cannot save over it with an old version."""
        org = await self._project(ctx, project_id)
        row = await self.repo.scoring_model(org, project_id, lock=True)
        if row is not None and not follows_defaults(row):
            row.weights = {}
            row.high_from = DEFAULT_HIGH_FROM
            row.medium_from = DEFAULT_MEDIUM_FROM
            row.version += 1
            row.updated_by = ctx.user.id
            await self.session.flush()
            await record_audit(
                self.session,
                ctx,
                client,
                category="Leads",
                action="Reset lead scoring",
                detail="Back to the defaults",
            )
            await self.session.commit()
            await self.session.refresh(row)
        return await self._out(org, project_id, row)


async def recompute_lead_temperature(
    session: AsyncSession, org: uuid.UUID, lead_id: uuid.UUID
) -> None:
    """Recompute a lead's temperature_score and temperature_band from all engagement signals
    (completed site visits, logged calls, emails/notes/follow-ups, qualification, and opp stage)."""
    from sqlalchemy import text as sa_text

    row = (
        await session.execute(
            sa_text(
                "SELECT l.status, l.qualification_status, "
                "  (SELECT count(*) FROM site_visits sv "
                "   WHERE sv.lead_id = l.id AND sv.organization_id = l.organization_id "
                "     AND sv.status = 'completed') AS visits_done, "
                "  (SELECT count(*) FROM lead_activities la "
                "   WHERE la.lead_id = l.id AND la.organization_id = l.organization_id "
                "     AND la.type = 'call') AS calls_count, "
                "  (SELECT count(*) FROM lead_activities la "
                "   WHERE la.lead_id = l.id AND la.organization_id = l.organization_id "
                "     AND la.type IN ('email', 'follow_up', 'note')) AS other_acts, "
                "  EXISTS (SELECT 1 FROM opportunities o JOIN opportunity_stages os "
                "          ON os.id = o.stage_id "
                "          WHERE o.lead_id = l.id AND o.organization_id = l.organization_id "
                "            AND (o.outcome = 'won' "
                "                 OR os.name IN ('Negotiation', 'Booking'))) AS hot_stage "
                "FROM leads l WHERE l.id = :lid AND l.organization_id = :oid"
            ),
            {"lid": lead_id, "oid": org},
        )
    ).first()
    if row is None:
        return
    status, qualification, visits_done, calls_count, other_acts, hot_stage = row
    if status in ("Lost", "Junk/Invalid"):
        score, band = 0, "Cold"
    elif hot_stage:
        score, band = 85, "Hot"
    else:
        visit_pts = min(70, int(visits_done or 0) * 40 if int(visits_done or 0) <= 1 else 70)
        call_pts = min(30, int(calls_count or 0) * 15)
        other_pts = min(20, int(other_acts or 0) * 10)
        qual_pts = 15 if (qualification == "Qualified" or status == "Qualified") else 0
        score = min(100, visit_pts + call_pts + other_pts + qual_pts)
        band = "Hot" if score >= 70 else ("Warm" if score >= 40 else "Cold")

    await session.execute(
        sa_text(
            "UPDATE leads SET "
            "  site_visit_count = :vc, "
            "  temperature_score = :sc, "
            "  temperature_band = :bd, "
            # A booked lead stays Booked until its booking is cancelled.
            "  rating = CASE WHEN EXISTS (SELECT 1 FROM bookings b WHERE b.lead_id = leads.id "
            "      AND b.organization_id = leads.organization_id AND b.status <> 'cancelled') "
            "      THEN 'Booked' "
            "    WHEN status IN ('Lost', 'Junk/Invalid') THEN 'Cold' "
            "    ELSE CAST(:bd AS varchar) END "
            "WHERE id = :lid AND organization_id = :oid"
        ),
        {
            "vc": int(visits_done or 0),
            "sc": score,
            "bd": band,
            "lid": lead_id,
            "oid": org,
        },
    )
