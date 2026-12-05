"""The HRMS dashboard: every figure is computed here, from the same rows the pages list."""

# ruff: noqa: E501  (SQL text)

from datetime import date, timedelta

from app.modules.auth.dependencies import AuthContext
from app.modules.hrms.attendance import daily_row, summarise, today
from app.modules.hrms.base import HrmsBase
from app.modules.hrms.schemas import (
    CountBy,
    DayBreakdownCount,
    DayCount,
    HrmsDashboard,
    RecentHire,
)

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
        active_headcount = by_status.get("active", 0) + by_status.get("on_notice", 0)
        leave_rows = dict(
            await repo.count_by(
                "SELECT to_char(d::date, 'YYYY-MM-DD') AS label, count(DISTINCT r.employee_code) AS n "
                "FROM generate_series(CAST(:first AS date), CAST(:day AS date), interval '1 day') d "
                "JOIN hrms_leave_requests r ON r.organization_id = :org "
                "AND r.status = 'approved' AND d::date BETWEEN r.start_date AND r.end_date "
                "GROUP BY 1",
                {"org": org, "first": first, "day": day},
            )
        )
        trend = []
        trend_detail = []
        for i in range(TREND_DAYS):
            cur = first + timedelta(days=i)
            p_cnt = present.get(cur, 0)
            l_cnt = leave_rows.get(cur.isoformat(), 0)
            a_cnt = max(0, active_headcount - p_cnt - l_cnt) if cur <= day else 0
            trend.append(DayCount(date=cur, present=p_cnt))
            trend_detail.append(
                DayBreakdownCount(date=cur, present=p_cnt, absent=a_cnt, on_leave=l_cnt)
            )

        on_leave_today = await repo.scalar_int(
            "SELECT count(DISTINCT employee_code) FROM hrms_leave_requests "
            "WHERE organization_id = :org AND status = 'approved' "
            "AND CAST(:day AS date) BETWEEN start_date AND end_date",
            params,
        )
        site_workforce = await repo.scalar_int(
            "SELECT count(*) FROM hrms_rosters WHERE organization_id = :org "
            "AND status IN ('scheduled', 'active') AND CAST(:day AS date) BETWEEN start_date AND end_date",
            params,
        )
        active_deployments = await repo.scalar_int(
            "SELECT count(*) FROM contractor_deployments WHERE organization_id = :org AND status = 'active'",
            params,
        )
        attendance_exceptions = await repo.scalar_int(
            "SELECT count(*) FROM attendance_records WHERE organization_id = :org "
            "AND work_date >= CAST(:first AS date) "
            "AND ((check_out_at IS NULL AND work_date < CAST(:day AS date)) "
            "OR corrected_at IS NOT NULL OR coalesce(in_distance_m, 0) > 250)",
            {"org": org, "first": first, "day": day},
        )
        project_workforce = await repo.count_by(
            "SELECT p.name AS label, count(*) AS n FROM projects p "
            "JOIN ("
            "  SELECT ep.project_id FROM employee_projects ep "
            "  JOIN employees e ON e.id = ep.employee_id AND e.organization_id = ep.organization_id "
            "  WHERE ep.organization_id = :org AND e.status <> 'exited' "
            "  UNION ALL "
            "  SELECT project_id FROM hrms_rosters WHERE organization_id = :org "
            "  AND status IN ('scheduled', 'active') AND CAST(:day AS date) BETWEEN start_date AND end_date"
            ") w ON w.project_id = p.id "
            "WHERE p.organization_id = :org GROUP BY p.name ORDER BY n DESC, p.name",
            params,
        )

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
            attendance_trend_detail=trend_detail,
            open_positions=open_positions,
            open_vacancies=vacancies,
            in_pipeline=sum(p.count for p in pipeline),
            pipeline=pipeline,
            devices_active=devices_active,
            devices_offline=devices_offline,
            enrolled=enrolled,
            employees_without_login=without_login,
            on_leave_today=on_leave_today,
            site_workforce=site_workforce + active_deployments,
            attendance_exceptions=attendance_exceptions,
            project_workforce=[CountBy(label=k, count=n) for k, n in project_workforce],
            recent_hires=hires,
        )
