"""The HRMS dashboard: every figure is computed here, from the same rows the pages list."""

# ruff: noqa: E501  (SQL text)

from datetime import date, timedelta

from app.modules.auth.dependencies import AuthContext
from app.modules.hrms.attendance import daily_row, summarise, today
from app.modules.hrms.base import HrmsBase
from app.modules.hrms.schemas import CountBy, DayCount, HrmsDashboard, RecentHire

STAGES = ("applied", "screening", "interview", "offer")  # people still in play
TREND_DAYS = 7


class DashboardService(HrmsBase):
    async def build(self, ctx: AuthContext, day: date | None) -> HrmsDashboard:
        org = ctx.organization.id
        day = day or today()
        params = {"org": org, "day": day}
        repo = self.repo

        by_status = dict(
            await repo.count_by(
                "SELECT status AS label, count(*) AS n FROM employees "
                "WHERE organization_id = :org GROUP BY status",
                params,
            )
        )
        by_department = await repo.count_by(
            "SELECT coalesce(d.name, 'No department') AS label, count(*) AS n FROM employees e "
            "LEFT JOIN departments d ON d.id = e.department_id AND d.organization_id = e.organization_id "
            "WHERE e.organization_id = :org AND e.status <> 'exited' "
            "GROUP BY 1 ORDER BY n DESC, label",
            params,
        )
        by_kind = await repo.count_by(
            "SELECT worker_kind AS label, count(*) AS n FROM employees "
            "WHERE organization_id = :org AND status <> 'exited' GROUP BY 1 ORDER BY n DESC, label",
            params,
        )
        by_type = await repo.count_by(
            "SELECT employment_type AS label, count(*) AS n FROM employees "
            "WHERE organization_id = :org AND status <> 'exited' GROUP BY 1 ORDER BY n DESC, label",
            params,
        )
        exited_this_month = await repo.scalar_int(
            "SELECT count(*) FROM employees WHERE organization_id = :org AND status = 'exited' "
            "AND exited_on >= date_trunc('month', CAST(:day AS date))",
            params,
        )
        without_login = await repo.scalar_int(
            "SELECT count(*) FROM employees WHERE organization_id = :org "
            "AND status <> 'exited' AND user_id IS NULL",
            params,
        )

        rows = [daily_row(r) for r in await repo.daily(org, day, department_id=None, q=None)]
        first = day - timedelta(days=TREND_DAYS - 1)
        present = {r["day"]: int(r["n"]) for r in await repo.present_by_day(org, first, day)}
        trend = [
            DayCount(
                date=first + timedelta(days=i), present=present.get(first + timedelta(days=i), 0)
            )
            for i in range(TREND_DAYS)
        ]

        open_positions = await repo.scalar_int(
            "SELECT count(*) FROM positions WHERE organization_id = :org AND status = 'open'",
            params,
        )
        vacancies = await repo.scalar_int(
            "SELECT coalesce(sum(greatest(x.openings - h.n, 0)), 0) FROM positions x "
            "CROSS JOIN LATERAL (SELECT count(*) AS n FROM candidates c WHERE c.position_id = x.id "
            "AND c.organization_id = x.organization_id AND c.stage = 'hired') h "
            "WHERE x.organization_id = :org AND x.status = 'open'",
            params,
        )
        staged = dict(
            await repo.count_by(
                "SELECT c.stage AS label, count(*) AS n FROM candidates c "
                "JOIN positions x ON x.id = c.position_id AND x.organization_id = c.organization_id "
                "WHERE c.organization_id = :org AND x.status <> 'closed' GROUP BY c.stage",
                params,
            )
        )
        pipeline = [CountBy(label=s, count=staged.get(s, 0)) for s in STAGES]

        devices_active = await repo.scalar_int(
            "SELECT count(*) FROM biometric_devices WHERE organization_id = :org AND status = 'active'",
            params,
        )
        devices_offline = await repo.scalar_int(
            "SELECT count(*) FROM biometric_devices WHERE organization_id = :org AND status = 'active' "
            "AND (last_seen_at IS NULL OR last_seen_at < now() - interval '24 hours')",
            params,
        )
        enrolled = await repo.scalar_int(
            "SELECT count(DISTINCT employee_id) FROM biometric_enrolments WHERE organization_id = :org",
            params,
        )
        hires = [RecentHire.model_validate(dict(r)) for r in await repo.recent_hires(org, 5)]

        active, on_notice = by_status.get("active", 0), by_status.get("on_notice", 0)
        return HrmsDashboard(
            as_of=day,
            headcount=active + on_notice,
            active=active,
            on_notice=on_notice,
            exited_this_month=exited_this_month,
            by_department=[CountBy(label=k, count=n) for k, n in by_department],
            by_kind=[CountBy(label=k, count=n) for k, n in by_kind],
            by_type=[CountBy(label=k, count=n) for k, n in by_type],
            attendance=summarise(rows),
            attendance_trend=trend,
            open_positions=open_positions,
            open_vacancies=vacancies,
            in_pipeline=sum(p.count for p in pipeline),
            pipeline=pipeline,
            devices_active=devices_active,
            devices_offline=devices_offline,
            enrolled=enrolled,
            employees_without_login=without_login,
            recent_hires=hires,
        )
