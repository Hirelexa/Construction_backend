from app.modules.auth.hrms_roles import HRMS_DEFAULT_ROLES, HRMS_ROLE_KEYS
from app.modules.auth.permissions import ALL_PERMISSIONS, unknown_permissions


def role(key: str) -> frozenset[str]:
    return next(r.permissions for r in HRMS_DEFAULT_ROLES if r.key == key)


def test_the_four_default_hrms_roles_exist_with_stable_keys() -> None:
    assert HRMS_ROLE_KEYS == ("hr_manager", "site_manager", "contractor", "employee")
    assert len({r.name for r in HRMS_DEFAULT_ROLES}) == 4


def test_every_role_only_uses_catalogue_keys() -> None:
    for r in HRMS_DEFAULT_ROLES:
        assert not unknown_permissions(r.permissions), r.key
        assert all(p.startswith("hrms:") for p in r.permissions), r.key
        assert r.permissions <= ALL_PERMISSIONS


def test_payroll_and_wage_rates_belong_to_the_hr_manager_alone() -> None:
    for permission in ("hrms:wage_rate_view", "hrms:payroll", "hrms:wage_manage"):
        holders = {r.key for r in HRMS_DEFAULT_ROLES if permission in r.permissions}
        assert holders == {"hr_manager"}, permission


def test_site_contractor_and_employee_roles_do_not_hold_view() -> None:
    # hrms:view lists every employee's personal data.
    for key in ("site_manager", "contractor", "employee"):
        assert "hrms:view" not in role(key), key


def test_the_site_manager_records_attendance_but_cannot_verify_or_lock() -> None:
    sm = role("site_manager")
    assert {"hrms:attendance_record", "hrms:muster_generate", "hrms:overtime_approve"} <= sm
    assert "hrms:leave_own" in sm
    assert "hrms:attendance_view_own" not in sm
    assert not sm & {"hrms:muster_verify", "hrms:muster_lock", "hrms:wage_rate_view"}


def test_the_contractor_cannot_mark_attendance() -> None:
    c = role("contractor")
    assert "hrms:attendance_record" not in c
    assert {"hrms:invoice_submit", "hrms:worker_submit", "hrms:correction_dispute"} <= c


def test_hr_manager_keeps_every_existing_key_and_verifies_and_locks() -> None:
    hr = role("hr_manager")
    assert {"hrms:view", "hrms:manage", "hrms:payroll", "hrms:leave"} <= hr
    assert {"hrms:worker_verify", "hrms:muster_verify", "hrms:muster_lock"} <= hr
    assert "hrms:attendance_record" not in hr  # HR audits, the Site Manager records


def test_hr_plans_manpower_and_the_site_manager_only_requests_it() -> None:
    assert {"hrms:manpower_plan", "hrms:manpower_request"} <= role("hr_manager")
    assert "hrms:manpower_request" in role("site_manager")
    assert "hrms:manpower_plan" not in role("site_manager")
    for key in ("contractor", "employee"):
        assert not role(key) & {"hrms:manpower_plan", "hrms:manpower_request"}, key


def test_safety_clearances_belong_to_hr_and_the_site_manager() -> None:
    holders = {r.key for r in HRMS_DEFAULT_ROLES if "hrms:clearance_manage" in r.permissions}
    assert holders == {"hr_manager", "site_manager"}
