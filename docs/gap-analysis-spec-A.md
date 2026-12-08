# Gap analysis: current app vs "ConstructOS – HRMS & Workforce Management" (Spec A)

Analysis only. No source, schema or config was changed. Reviewed on branch `development` of both repos
(backend `1f4bbf8`, frontend `58f54af`). Backend paths are relative to `Construction_backend/`,
frontend paths to `Construction_frontend/`. "Not found" means a search of `app/modules/hrms/` (backend)
and `src/modules/hrms/` (frontend) found nothing.

## 1. Summary

**Overall match: about 20% (plausible range 15–25%).**

- **What exists is real and reasonably built.** There is an HRMS module with 27 tables
  (`migrations/versions/…0049` to `…0055`), about 70 API routes, 14 frontend pages and a test suite. It covers
  employees, departments, QR/GPS and biometric attendance, positions and candidates, shifts and rosters,
  leave, timesheets, a basic payroll run, contract labour (contractors, deployments, muster rolls) and
  safety (permits, toolbox talks, incidents).
- **Most of it is a thin first pass against Spec A's field lists.** For example `employees` has 19 columns
  (about 15 of them HR data) where HR-EMP-002 lists well over 100 fields over 17 sections. Modules the spec names, such as organisation
  (beyond departments), site workforce planning, onboarding, compliance and certification, contractor
  billing, wage register, approval workflows, reports and AI, are absent.
- **The role model is the biggest gap.** Spec A is built on five role workspaces (Admin, HR, Site Manager,
  Contractor, Employee) with per-module scoped access ("own sites", "own workers", "own records"). The app has
  one HRMS workspace gated by ten flat permissions (`hrms:view … hrms:payroll`). There is no Site Manager
  or Contractor role, no contractor login, no site-scoped data access and no field-level permissions.
- **The attendance and muster-roll flow is the main design divergence** (section 3, points 1–3). Spec A is
  contractor submits → Site Manager verifies → HR verifies and locks. The app has HR-side staff type a
  daily headcount and nothing verifies or locks it.

Reasoning for 20%: counting Spec A's roughly 85 screens/sections (HR-DASH, HR-EMP ×3 plus 7 lifecycle
screens, 9 organisation, 8 attendance, 7 biometric, 7 workforce, 10 contract labour, 8 leave, 6 roster,
6 timesheet, 12 payroll, 8 recruitment, 10 compliance, SITE-001…016), about 4 are close to complete, about
25 are partly built at lower field depth, and the rest are absent. Weighted by field depth that gives
roughly one fifth.

## 2. Module-by-module table

Status: **Full** / **Partial** / **None** / **Different**. Rework: S = days, M = 1–3 weeks, L = more than 3 weeks.

### 2.1 Cross-cutting

| Module / Screen | Spec A requirement | Current app status | Evidence | Rework |
|---|---|---|---|---|
| Five role workspaces | Admin, HR, Site Manager, Contractor, Employee portals | **Different.** One HRMS workspace shown by permission. "Employee" self-service exists as a few pages for a linked user. No Site Manager or Contractor workspace | `src/modules/hrms/HrmsModule.tsx`, `src/shared/layout/navigation.ts` (`hrmsItems`); default roles are Administrator, Project manager, Sales executive, Accounts, Viewer (`app/modules/auth/permissions.py`) | L |
| Role access matrix | Per-module access: All / Manage / Verify / Submit / Own / Own workers / Own sites | **Partial.** Ten flat module permissions plus scoped module roles. No "own workers", "own sites" or "verify/submit" tiers | `app/modules/auth/permissions.py` (`_MODULE_ACTIONS["hrms"]`), `app/modules/hrms/*router.py` (`require_module_permission("hrms", …)`) | L |
| API and DB-level enforcement | Enforced in API and queries, not only UI | **Partial.** Every route has an API permission dependency and every HRMS table has tenant RLS, but not per-site or per-owner rules | `app/modules/auth/dependencies.py`, `migrations/versions/20261203_1000_0049_hrms_first_six.py:57-60` (`{table}_tenant` policy) | M |
| Field-level permissions | Separate permissions for payroll, bank, ID, medical | **None.** HRMS has no bank, ID or medical columns at all. Payroll is protected only as a whole by `hrms:payroll`. A reveal/mask pattern exists elsewhere (`owners:reveal_pan`, `partners:reveal_bank`) but not in HRMS | `app/modules/hrms/models.py`, `ops_models.py`; `app/modules/auth/permissions.py` | M |
| Relationship architecture | Every record tied to legal entity, category, department/trade, project, location, manager, cost centre | **Partial.** Employees link to department, manager and projects. No legal entity, cost centre, trade, tower/zone | `app/modules/hrms/models.py` (`employees`, `employee_projects`) | L |
| Approval workflow builder | Configurable approval chains | **None** | search `workflow` in `app/modules/hrms`: 0 files | L |
| Restricted worker mobile interface | Recommended, for daily-wage workers | **None** (only a one-button QR scan page for a signed-in user) | `src/modules/hrms/ScanPage.tsx` | L |

### 2.2 HR Management Portal

| Module / Screen | Spec A requirement | Current app status | Evidence | Rework |
|---|---|---|---|---|
| HR-DASH-001 Dashboard | Global filters, headcount, attendance, workforce plan vs deployed, payroll, recruitment, compliance, performance, charts, approvals | **Partial.** Headcount, attendance trend, recruitment and department figures, computed server side. No manpower plan/shortage, payroll cost, compliance, approvals widget or global filters | `app/modules/hrms/dashboard.py`, `src/modules/hrms/DashboardPage.tsx` | M |
| HR-EMP-001 Employee directory | 14 columns, actions (view, edit, transfer, deactivate), bulk import, export | **Partial.** Directory with code, name, department, designation, projects, status, edit. No grade, site, attendance status column, transfer, bulk import, export | `GET /hrms/employees`, `src/modules/hrms/EmployeesPage.tsx` | M |
| HR-EMP-002 Add/Edit employee | 17 sections of fields: personal, contact, emergency, employment, organisation, construction assignment, attendance config, payroll, banking, statutory, education, experience, skills, documents, safety, assets, system access | **Partial.** About 15 data fields: name, email, phone, designation, type, kind of work, joined, address, emergency contact, notes, department, manager, projects, portal account/invite. Rest not found | `app/modules/hrms/models.py` `employees`; `src/modules/hrms/EmployeeDrawer.tsx` | L |
| HR-EMP-003 Employee profile | 14 tabs | **None.** There is a drawer, no tabbed profile | `EmployeeDrawer.tsx` | M |
| Employee lifecycle | Onboarding, probation, promotion, transfer, separation, history, bulk import | **Partial.** Status change (active, on_notice, exited, with exit date) only | `POST /hrms/employees/{id}/status` | L |
| Organisation 5.3 | Legal entity, business unit, department, designation, grades/bands, hierarchy, work location, cost centre, trade master | **Partial.** Departments (with parent and head) and work sites (lat/long/radius, QR). The rest not found | `departments`, `work_sites` tables; `DepartmentsPage.tsx`, `SitesPanel.tsx` | L |
| Attendance 5.4 | Daily register, monthly, manual, regularisation, overtime request, exceptions, policy, approval | **Partial.** Daily register and board, QR+GPS self punch, manual entry/correction with reason, "my attendance". Missing: monthly summary, regularisation workflow, OT request, exceptions queue, attendance policy (grace, thresholds), submission/approval/lock | `attendance_records` table; `app/modules/hrms/attendance.py`; `AttendancePage.tsx`, `AttendanceBoard.tsx`, `MyAttendance.tsx` | L |
| Biometric 5.5 | Device registry, employee mapping, sync batch, raw punch logs, reconciliation, device health, integration settings | **Partial.** Device registry with API key, enrolment (device user code ↔ employee), push endpoint, manual sync batch records with reconcile flag. Missing: raw punch log table, device health/heartbeat beyond `last_seen_at`, integration settings, vendor connectors | `biometric_devices`, `biometric_enrolments`, `hrms_biometric_sync_batches`; `app/modules/hrms/biometrics.py`; `POST /hrms/device/punches`; `BiometricsPage.tsx` | L |
| Site workforce 5.6 | Manpower plan, allocation, site transfer, availability, requisition, deployment history, demobilisation | **Partial (rosters only).** `hrms_rosters` is shift/roster allocation per project with allocation %. No manpower plan (required vs deployed by trade), transfer, requisition, history, demobilisation | `hrms_rosters`; `ShiftsPage.tsx`; `GET /hrms/workforce/ghost-signals` | L |
| Contract labour 5.7 | Contractor master (commercial, statutory, banking, documents, performance), worker registration, daily muster roll, wage rate master, wage register, billing, compliance, gate pass, productivity, evaluation | **Partial.** Contractor (name, trade, contact, registration no.), project deployment with daily and OT rates, daily muster roll (headcount). Everything else not found | `labour_contractors`, `contractor_deployments`, `muster_rolls`; `labour_safety_service.py`; `LabourPage.tsx` (tabs: contractors, deployments, muster) | L |
| Leave 5.8 | Types, policy (accrual, carry-forward, encashment), balances, request, approval, calendar, holiday calendar, adjustment | **Partial.** Leave policy (name, code, annual quota, paid/unpaid), request, approve/reject, own request, quota/overlap check at approval. No accrual, carry-forward, balances ledger, holiday calendar, half-day, attachment, adjustment | `hrms_leave_policies`, `hrms_leave_requests`; `ops_service.py`; `LeavePage.tsx` | M |
| Shift & roster 5.9 | Shift master, roster, assignment, swap, weekly off, coverage | **Partial.** Shift master (times, break, OT threshold, night flag) and roster. No swap, weekly-off policy, coverage view | `hrms_shifts`, `hrms_rosters`; `ShiftsPage.tsx` | M |
| Timesheets 5.10 | Daily/weekly/activity timesheets, approval, correction, cost allocation | **Partial.** Daily timesheet (project, category, regular and OT hours), approve/reject. No WBS/activity, weekly, correction, cost allocation | `hrms_timesheets`; `TimesheetsPage.tsx` | M |
| Payroll 5.11 | Component master, structures, compensation, period, input, processing, payslip, statutory, reimbursements, advances, F&F, payment register; separate corporate and contractor workflows | **Partial.** Flat salary structure (basic, allowances, deductions, OT rate), monthly run, payslips with OT pay and loss-of-pay. Nothing else | `hrms_salary_structures`, `hrms_pay_runs`, `hrms_payslips`; `ops_service.py:371-430`; `PayrollPage.tsx` | L |
| Recruitment 5.12 | Requisition, job posting, candidate, pipeline, interview, offer, background check, onboarding | **Partial.** Positions (openings, projects), candidates, stage pipeline, hire creates employee. No requisition approval, job posting, interview evaluation, offer, background check, onboarding | `positions`, `candidates`; `RecruitmentPage.tsx` | L |
| Performance | Review cycles, self-review, competency | **Partial.** Appraisal record (cycle, goals, self/manager rating). The spec has no performance section to build against (see section 5) | `hrms_appraisals`; `PayrollPage.tsx` (shares the page) | M |
| Compliance & safety 5.14 | Dashboard, certification master, employee certification, induction, training, PPE, medical fitness, incident, renewal, audit register | **Partial.** Permits, toolbox talks, incidents/records only | `safety_permits`, `toolbox_talks`, `safety_incidents`; `SafetyPage.tsx` | L |
| Reports, AI intelligence, Settings | Listed in nav and matrix | **None.** Only the "ghost-labour" advisory signals (see section 4) | — | M–L (undefined) |

### 2.3 Site Manager Portal

| Screen | Spec A requirement | Current app status | Evidence | Rework |
|---|---|---|---|---|
| SITE-001…016 (whole portal) | 16 screens: dashboard, workforce register, activity allocation, attendance verification, muster roll approval, manpower request, transfer, OT approval, daily progress, timesheet verification, safety checklist, incident reporting, clearance, leave approvals, site reports, handover | **None as a portal; fragments exist.** Site-level pieces exist in the general HRMS pages: daily attendance board (≈SITE-002), manual correction (≈SITE-004), timesheet approval (≈SITE-010), leave approval (≈SITE-014), incident reporting (≈SITE-012). No site-scoped login or data, no activity/WBS model, no progress, checklist, clearance, handover | `AttendanceBoard.tsx`, `TimesheetsPage.tsx`, `LeavePage.tsx`, `SafetyPage.tsx`; no `site`/`SITE-` route in `HrmsModule.tsx` | L |
| Muster roll approval (SITE-005) | Site manager verifies contractor's muster roll | **None.** Muster roll has no status, verifier or approval | `muster_rolls` columns: `headcount, overtime_hours, total_wage, notes, recorded_by` | M |

## 3. Answers to the 10 design questions

1. **Who records or submits daily labour attendance?** A signed-in user holding `hrms:labour`, in practice HR or
   a Project manager, records the contractor's daily **headcount** (`create_muster_roll`, `recorded_by` =
   that user). Individual people record attendance themselves by QR/GPS (`POST /hrms/attendance/punch`), by a
   biometric device push (`POST /hrms/device/punches`) or by manual entry by an `hrms:attendance` holder.
   The contractor does not submit anything (a contractor is a row, not a user: `labour_contractors` has
   no user link). Spec A: contractor submits, Site Manager verifies.
   Evidence: `app/modules/hrms/labour_safety_service.py:132-166`, `labour_safety_router.py` (`LabourWriter`).
2. **How is the muster roll created?** Typed in by hand as a daily total (`headcount`, `overtime_hours`) for
   one contractor deployment and day; one per deployment per day. The wage is then calculated by the system
   as `headcount × daily_wage_rate + overtime_hours × overtime_hourly_rate`. It is **not** generated from
   attendance punches and has **no worker lines**. Spec A's HR-CL-003 is per worker with punches, activity
   and calculated pay. Evidence: `labour_safety_service.py:143-146`, table `muster_rolls`.
3. **Who approves and who locks it?** Nobody. There is no status, verifier, HR verification or lock field.
   Rows cannot be edited or deleted afterwards (only POST and GET routes exist), so a mistake cannot be
   corrected. Evidence: `labour_safety_router.py` (`/labour/muster-rolls` POST, GET only).
4. **Separate daily-wage worker interface?** No. `ScanPage.tsx` is a minimal QR check-in page, but it needs a
   signed-in user linked to an employee. There is no restricted mobile UI or worker role.
5. **Who registers contract workers?** HR, as ordinary employees (`POST /hrms/employees`, `hrms:manage`) with
   `employment_type="contract"` and `worker_kind="site"`. There is no contractor link on the employee
   (`employees` has no `contractor_id`), no pending-verification state and no contractor self-registration.
6. **API and query level, or UI only?** API level: every route depends on `require_module_permission("hrms", …)`
   (`app/modules/auth/dependencies.py`), and Postgres RLS isolates organisations
   (`{table}_tenant` policies). Not scoped to site, project or owner in the database. Own-data rules exist
   in only a few places (leave list for users without `hrms:leave`, `POST /leave/my-requests`,
   `GET /attendance/me`). Gaps: any `hrms:view` holder can list all attendance records
   (`GET /hrms/attendance/records`, `/daily`) and all timesheets (`GET /hrms/timesheets`), and there is
   no endpoint for an employee's own payslips (`/payroll/runs/{id}/payslips` needs `hrms:payroll`).
   `require_project_permission` exists but no route uses it.
7. **Field-level protection for payroll, bank, ID, medical?** No. The fields do not exist in HRMS tables, and
   payroll is gated as one unit by `hrms:payroll`. The reveal/mask pattern used by owners and partners is not
   applied here.
8. **Statutory payroll rules configurable or hardcoded?** Neither: there are no statutory rules. The formula is
   hardcoded: loss of pay = days × (basic + allowances) ÷ **30** (`app/modules/hrms/ops_service.py:397`).
   No PF, ESIC, professional tax, TDS or labour welfare fund, and no legal-entity, jurisdiction or
   effective-date dimension.
9. **Corporate payroll and contractor wages separate?** Separate code paths but incomplete. Corporate payroll is
   `hrms_pay_runs` and `hrms_payslips`. Contractor wages are only a `total_wage` on each muster row.
   No contractor wage register, billing, retention, payment register or reconciliation between them.
10. **Biometric: UI only or real integration?** Partly real. A device can push punches to
    `POST /hrms/device/punches` using an API key that is hashed, rotatable and rate limited, and resends are
    idempotent (`app/modules/hrms/biometrics.py`). Punches go straight into `attendance_records`.
    Not built: vendor SDK or middleware connectors (the module's own docstring says "each vendor needs its
    own small connector, which is outside this module"), raw punch-log storage, auto-created sync
    batches (batches are typed in through the UI: `POST /hrms/biometric/batches`), and a reconcile step that
    does anything beyond setting `reconciled=true` (`ops_service.py:532-542`). So there is no operational
    link to FacePulse or ESSL hardware.

## 4. Built but not in Spec A

- **Ghost-labour advisory signals** (`GET /hrms/workforce/ghost-signals`, `ops_service.py:544`): flags rostered
  people with no punch or leave, and unreconciled biometric batches. Spec A has no equivalent.
- **QR + GPS check-in with geofence** and QR token rotation (`work_sites.qr_token`, `POST /work-sites/{id}/rotate-qr`):
  Spec A mentions geofence and QR references but not as the main attendance method.
- **Toolbox talks and safety permits** (`toolbox_talks`, `safety_permits`): Spec A's safety section has none of these.
- **Employee-to-login linking and invitations**, plus self-service leave and attendance
  (`/hrms/linkable-users`, `POST /leave/my-requests`, `/attendance/me`).
- **Positions with several open projects** and hire-to-employee conversion (`position_projects`, `POST /candidates/{id}/hire`).
- **Scoped module access** (per-module roles, memberships and invitations) from the access-management work,
  a prerequisite Spec A does not discuss.

## 5. Ambiguities and contradictions in Spec A to decide before coding

1. **Muster roll origin** (your design question 2). HR-CL-003 shows "Check-in/out: Recorded punches" (suggests
   system-generated from attendance) and also "Contractor submission: submission date and status"
   (suggests contractor-entered). The access matrix gives Contractors no Biometric access. Decide:
   generated from punches, entered by the contractor, or both with the contractor correcting?
2. **Who records attendance for individual contract workers?** The worker (QR or phone), the contractor
   (bulk), a biometric device, or the Site Manager? Spec A gives the contractor "Submit" and the Site
   Manager "Verify", but also lists a "restricted mobile interface" without saying who uses it.
3. **Do contract workers get logins?** The mobile interface and "Own" access for workers imply yes; the
   contractor-portal wording ("worker registration, daily deployment") implies the contractor acts for them.
4. **Who registers contract workers and who verifies?** HR-CL-002 has a "pending verification" state and the matrix gives
   the Contractor "Own workers" and HR "Manage", which suggests contractor registers and HR verifies, but this is not stated.
5. **Section numbering has gaps.** The sections jump from 5.12 to 5.14 and from section 5 to 7. "Performance" appears in the
   matrix and navigation but has no screen section, so 5.13 (and 6, which appears to be the approval workflow
   builder) are missing. The approval workflow builder has only one unlabelled example.
6. **Undefined modules.** "AI intelligence", "Reports" and "Settings" appear in the matrix and navigation with no screens or
   fields. They cannot be sized or built until defined.
7. **Approval chains.** Leave has two approvers (HR "Approve", Site manager "Approve"): sequential, either, or by
   rule? Overtime and transfers do too. "Financial approval applies only where required" is not defined.
8. **Legal entity vs the current tenancy model.** Spec A has legal entities inside one deployment. The app's
   tenant is the organization (row-level security on `organization_id`). Is a legal entity a child of an
   organization, or a separate tenant? This changes the database design.
9. **Payroll "Restricted" (Admin) and "Authorised" (HR).** Which people and which fields? Spec A names the
   fields (bank, ID, medical, payroll) but not which role may see which.
10. **Statutory rules.** "Configurable by legal entity, jurisdiction, worker category and effective date" but no rule
    list (which Indian states, which acts, which rates) to seed.
11. **Wage rate resolution.** The rate master has contractor, project, trade, skill, effective and expiry dates. Which wins when
    several match? Does a muster roll use the rate at its date or at approval?
12. **Contractor wage vs bill.** Muster "Total wages" and the contractor "net invoice" (service charge, tax, retention) are separate figures;
    the order of calculation and who pays the workers (contractor or company) is not stated.
13. **Biometric hardware.** The wireframe names FacePulse F2 and ESSL X990. Spec A also says the existing UI "alone does not
    establish" integration, but does not say which vendors or middleware are in scope.
14. **Site Manager "own sites".** How is a Site Manager tied to sites: project membership, a work-site assignment, or a
    field on the employee?
15. **Wireframe numbers do not add up** (present 1,086 + absent 92 + exceptions 24 = 1,202, not 1,248). It is marked illustrative,
    so only a note.

## 6. Prioritised build list

Effort in person-weeks for one developer who knows the codebase; estimates are rough (±50%) and assume the
decisions in section 5 are made first. Decisions 1–4, 7, 8 and 14 block items 2–5.

| # | Item | Why first | Effort |
|---|---|---|---|
| 0 | **Decisions** on section 5 items 1–4, 7, 8, 9, 14 | Blocks the rest | 0.5 (meetings) |
| 1 | **Role model:** Site Manager and Contractor roles, contractor user accounts linked to `labour_contractors`, site-scoped ("own sites", "own workers", "own records") data access at API and query level; use the existing `require_project_permission` | Everything in Spec A hangs on it; today any `hrms:view` sees all attendance and timesheets | 4–6 |
| 2 | **Muster roll rework:** per-worker lines, contractor submit → Site Manager verify → HR verify and lock, correction flow, status and audit; generated from or reconciled with punches | Closes design questions 1–3; today's headcount-only roll cannot be verified | 4–5 |
| 3 | **Contract worker registration and verification:** contractor link on the worker, pending-verification status, trade and skill, wage rate master with effective dates, gate pass | Needed for item 2 and for compliance | 3–4 |
| 4 | **Field-level permissions** and the missing sensitive fields (bank, statutory IDs, medical) with masking and reveal permissions, applied to employee and payroll endpoints; own-payslip endpoint | Required by spec; closes the exposure in answer 6 | 2–3 |
| 5 | **Payroll rework:** component master, structures, statutory rules configurable by entity/jurisdiction/category/effective date (PF, ESIC, PT, TDS), payroll input, reimbursement, advance, full and final, payment register; separate contractor wage register and billing | Replaces the hardcoded ÷30 formula | 8–12 |
| 6 | **Attendance completion:** policy (grace, thresholds), regularisation and OT requests, exceptions queue, monthly summary, submission and approval and lock | Feeds payroll and muster roll | 3–4 |
| 7 | **Biometric integration:** raw punch log, auto-generated sync batches from pushes, device health, at least one vendor connector or middleware, a reconcile step that resolves records | Answer 10; today there is no live hardware link | 3–5 per vendor |
| 8 | **Site Manager portal** (SITE-001…016): dashboard, activity allocation (needs an activity/WBS model), progress, checklist, clearance, handover, manpower request | Large but mostly UI once items 1–3 exist | 6–8 |
| 9 | **Organisation model:** legal entity, business unit, grade/band, cost centre, trade master, hierarchy; employee master expansion (17 sections) and tabbed profile | Foundation for payroll and reporting | 5–7 |
| 10 | **Site workforce:** manpower plan vs deployed, requisition, transfer, availability, demobilisation, deployment history | Dashboard shortage figures depend on it | 3–4 |
| 11 | **Leave completion:** accrual, carry-forward, balances, holiday calendar, half-day, adjustment | | 2–3 |
| 12 | **Compliance and safety:** certification master and tracking, induction, PPE, medical fitness, renewal reminders, audit register | | 3–4 |
| 13 | **Recruitment completion:** job posting, interviews, offer, background check, onboarding checklist | | 3–4 |
| 14 | **Approval workflow builder** | Needs decision 7 first | 3–5 |
| 15 | **Worker mobile interface** (restricted) | Needs decisions 2–3 | 3–4 |
| 16 | **Reports, AI intelligence, Settings, performance** | Undefined in Spec A | not estimable until defined |

Rough total for items 1–15: **55–80 person-weeks**, so roughly 6–9 months for a team of two. A defensible
first release is items 0–4 and 6 (about 17–25 weeks): the role model, a verifiable muster roll, registered
contract workers, field-level protection and complete attendance.
