# HRMS: screens by portal (what exists, what is missing, who builds it)

Audience: the team lead and developers. One page per portal answers three questions: **which screens does the project
already have, which are missing, and what is the user story for each missing one.**

Sources checked: the frontend (`Construction_frontend/src/modules/hrms`, `src/modules/admin`), the Spec B screen lists
(`HRMS_COS.docx`: SITE-ATT-001…014, CTR-001…015, ESS-001…024, 22 reports) and Spec A (`ConstructOS_HRMS_Spec_A.txt`:
HR screens, SITE-001…016). Story ids (`H1-4`, `S-5`, …) are the ones in `docs/HRMS_PORTAL_STORIES.md`; schema and rules
are in `docs/HRMS_SCHEMA_AND_STORIES.md`. This is a planning inventory; implementation status below reflects the current workspace.

**Status words.** `EXISTS` = built and usable for this purpose. `PARTIAL` = a page exists but covers only part of the need.
`LEGACY` = exists but is replaced by the new flow (kept read only). `MISSING` = nothing in the project.
Role-specific employee, Site Manager, and contractor URLs redirect to their own portal when a user
opens an HR-only URL; QR scan links remain available.

**Summary of the work (screens, not stories)**

| Portal | Spec screens | Exists | Partial or legacy | Missing |
|---|---|---|---|---|
| Admin | 9 areas | 8 | 1 | 2 new |
| HR | 14 existing pages + 12 new | 6 | 8 | 12 |
| Site Manager | 14 (Spec B) + 11 more (Spec A only) | 0 | 4 fragments | 14 + 11 |
| Contractor | 15 | 0 | 0 (HR's contractor tab does not count) | 15 |
| Employee | 24 | 0 | 4 fragments | 20 |
| Reports | 22 | 0 | 1 (dashboard widgets) | 22 |

---

## 1. Admin portal

Today: the Admin area lives in `src/modules/admin` and is reached from the company menu. It is CRM-and-company oriented
and already handles users, module access and audit.

| # | Screen | Status | Where today | What is missing | Story |
|---|---|---|---|---|---|
| AD-1 | Users and roles (invite, role editor) | EXISTS (needs HRMS verbs) | `UsersPage.tsx`, `users.ts`, `config.ts` | Group and label the 27 new HRMS permissions; show the 6 built-in HRMS roles | A-10 |
| AD-2 | Module access (who gets which module role) | EXISTS | `access/ModuleAccessPage.tsx`, `AccessMembers.tsx`, `InviteModal.tsx` | List only modules the company has; the new HRMS roles appear without code change | A-5 |
| AD-3 | Project members | EXISTS | `access/ProjectMembersPage.tsx` | none for this release | none |
| AD-4 | Company profile and branding | EXISTS | `CompanyPage.tsx`, `AppearancePage.tsx` | none | none |
| AD-5 | Projects | EXISTS | `ProjectsPage.tsx`, `ProjectForm.tsx` | none | none |
| AD-6 | Site configuration (sites, QR) | EXISTS (HRMS part lives in HR portal too) | `SiteConfigurationPage.tsx`, `SitesPanel.tsx` | Towers, floors, zones and activities are added by the Site stories | S-2 |
| AD-7 | Audit log | EXISTS | `AuditLogPage.tsx`, `audit.ts` | New HRMS actions appear automatically once each story calls `record_audit` | each story |
| AD-8 | Landing and switcher (what an HRMS-only company sees) | PARTIAL | `OverviewPage.tsx`, `ModuleCard.tsx`, `ModuleSwitcher.tsx`, `access.ts` | Hide modules the company does not have; land each role on its own portal | A-5, A-7 |
| AD-9 | CRM-only settings (sources) | EXISTS (CRM) | `SourcesSettingsPage.tsx` | none (hidden when CRM is off) | A-5 |
| AD-10 | **Company modules (entitlement)** | MISSING | none (support-only action today) | A read-only "Your plan" page for company admins listing the modules they have; changes stay with support | A-12 (new, below) |
| AD-11 | **Policies, integrations, approval workflows** (Spec A) | MISSING | none | Out of this release (Spec A section 5, later epic) | later |

**New story A-12: Company modules page (2 days, FE)**
As a company administrator I want to see which modules my company has and which are available so that I know what I can
switch on by asking support. *Acceptance:* shows built and not-built modules with status; no edit controls; 403 for
non-admins. Depends on A-3.

---

## 2. HR portal

HR Manager and Payroll Officer. The existing HRMS pages are the HR portal today. The work here is: keep them, extend
the ones that must change, and add the contractor-workforce screens that do not exist.

### 2.1 Existing pages (what they cover, what they lack)

| # | Screen | Status | File | Covers today | Missing for this release | Story |
|---|---|---|---|---|---|---|
| HR-1 | HRMS dashboard | PARTIAL | `DashboardPage.tsx` | headcount, attendance trend, hiring, devices, site workforce | approvals inbox; contractor workforce and muster status | H1-10 |
| HR-2 | Employee directory and drawer | PARTIAL | `EmployeesPage.tsx`, `EmployeeDrawer.tsx` | list, add, edit, status, portal invite | grade, site, bulk import, export (Spec A, later) | later (ORG-EMP) |
| HR-3 | Departments | EXISTS | `DepartmentsPage.tsx` | tree, head, closed toggle | none | none |
| HR-4 | Recruitment | PARTIAL | `RecruitmentPage.tsx`, `RecruitmentDialogs.tsx` | positions, candidates, stages, hire | requisition approval, offers, onboarding (Spec A, later) | later |
| HR-5 | Attendance (employees) | PARTIAL | `AttendancePage.tsx`, `AttendanceBoard.tsx`, `MyAttendance.tsx` | daily board, single and bulk manual entries, corrections, QR and GPS, sites tab | monthly summary, policy, regularisation (Spec A, later); **contractor workers are not here** | S-5…S-11 |
| HR-6 | Biometrics | PARTIAL | `BiometricsPage.tsx` | devices, enrolments, sync batches | enrol a **worker** (not only an employee) | S-10 |
| HR-7 | Shifts and rosters | EXISTS | `ShiftsPage.tsx` | templates, rosters | shifts are reused by worker attendance, no change | none |
| HR-8 | Leave | PARTIAL | `LeavePage.tsx` | policies, requests, approve | accrual, balances (Spec A, later) | later |
| HR-9 | Timesheets | EXISTS | `TimesheetsPage.tsx` | log, submit, approve | none | none |
| HR-10 | Payroll and appraisals | PARTIAL | `PayrollPage.tsx` | salary structures, pay runs, payslips, appraisals | statutory rules, component master (Spec A, later) | later (PAYROLL) |
| HR-11 | Safety | EXISTS | `SafetyPage.tsx` | permits, toolbox talks, findings | none | none |
| HR-12 | Contract labour (old) | LEGACY | `LabourPage.tsx` | contractors, headcount deployments, headcount muster | replaced by the new flow below; shows a notice and links | H1-2, H1-9, S-16 |
| HR-13 | Sites and QR | EXISTS | `SitesPanel.tsx` | work sites, geo, QR | locations and activities are new screens (below) | S-2 |
| HR-14 | HRMS overview | EXISTS | `HrmsHome.tsx` | module status | none | none |

### 2.2 New HR screens (all MISSING today)

Folders: `portals/hr/workforce/` (Lane H1), `portals/hr/billing/` (Lane H2).

| # | Screen | Story |
|---|---|---|
| HN-1 | Trades master | H1-1 |
| HN-2 | Contractors (expanded master with tax, bank masked, contacts, users) | H1-2, H1-3 |
| HN-3 | Workers list | H1-4 |
| HN-4 | Worker verification queue | H1-4 |
| HN-5 | Worker documents and compliance | H1-5 |
| HN-6 | Work orders (with rates tab) | H1-6, H1-7 |
| HN-7 | Workforce deployment (shared with Site Manager) | H1-8 |
| HN-8 | HR inbox (pending verifications, corrections, muster rolls, overtime, expiring documents) | H1-10 |
| HN-9 | Muster roll verification queue (screen built by Lane S, routed here) | S-15 |
| HN-10 | Wage register | H2-1 |
| HN-11 | Invoices (verify records, approve) | H2-3 |
| HN-12 | Payments and reconciliation, daily labour cost | H2-4, H2-5, H2-6 |

User stories for the new HR screens (the full acceptance criteria are in the story ids above):

| # | User story |
|---|---|
| HN-1 | As HR I want a list of trades so that workers, rates and attendance use the same names. |
| HN-2 | As HR I want a full contractor record, with bank and tax details hidden until I choose to reveal them, so that payments and compliance are correct and the data is safe. |
| HN-3 | As HR I want to see every worker across contractors, with trade, status and document compliance, so that I know who is cleared to work. |
| HN-4 | As HR I want a queue of workers waiting for verification so that I can approve or reject them with a reason before they can be marked present. |
| HN-5 | As HR I want worker documents with expiry dates so that expired papers are flagged before a worker is deployed. |
| HN-6 | As HR I want work orders with effective-dated rates so that wages use the rate that applied on the day. |
| HN-7 | As a Site Manager or HR I want to allocate workers to a work order, site and shift so that attendance can only be marked for deployed workers. |
| HN-8 | As HR I want one inbox of everything waiting for me so that I do not look through five pages each morning. |
| HN-9 | As HR I want to verify, lock or return a muster roll so that approved attendance cannot be edited afterwards. |
| HN-10 | As HR or payroll I want a wage register built only from locked muster rolls so that wages match approved attendance. |
| HN-11 | As HR I want contractor invoices checked against locked muster rolls so that nothing is billed twice. |
| HN-12 | As HR I want payments recorded against invoices, a reconciliation list and the daily labour cost per project so that finance can close the month. |

---

## 3. Site Manager portal

The Site Manager portal lives under `portals/site/` and uses project-scoped endpoints for site operations. The
site-manager leave page reuses `LeavePage.tsx` in self-service mode through `hrms:leave_own`; requests are created for
the signed-in manager's linked employee record. Self-service submissions notify the employee's linked direct manager;
if no manager account is linked, HR users with `hrms:leave` are notified. This notification does not grant approval access.

### 3.1 Spec B screens (SITE-ATT-001…014): the first release

| Spec id | Screen | Status | Story | User story |
|---|---|---|---|---|
| (home) | Site Manager home | MISSING | S-1 | As a Site Manager I want one page showing today's workforce, pending attendance, exceptions and muster status for my sites so that I know what to do first. |
| SITE-ATT-001 | Daily contractor attendance | MISSING | S-5 | As a Site Manager I want to mark one worker present, absent or half-day with site, tower, floor, zone, activity and work order so that the day is on record. |
| SITE-ATT-002 | Bulk attendance | MISSING | S-6 | As a Site Manager I want to mark many workers of a contractor at once, even offline-safe, so that a 200-worker site takes minutes. |
| SITE-ATT-003 | Contractor-wise attendance | MISSING | S-6 | As a Site Manager I want attendance grouped by contractor so that I can check each contractor's count. |
| SITE-ATT-004 | Trade-wise attendance | MISSING | S-6 | As a Site Manager I want attendance grouped by trade so that I can see skill coverage. |
| SITE-ATT-005 | Monthly attendance register | MISSING | S-11 | As a Site Manager I want a month grid per worker so that I can review and reconcile days. |
| SITE-ATT-006 | Attendance exceptions | MISSING | S-8 | As a Site Manager I want a list of deployed workers with no record, missing out-times or unmatched punches so that I fix gaps before submitting. |
| SITE-ATT-007 | Attendance corrections | MISSING | S-9 | As a Site Manager I want to request a change to a submitted record with a reason so that HR approves it and the history is kept. |
| SITE-ATT-008 | Overtime register | MISSING | S-10 | As a Site Manager I want to record overtime within the work order limit so that extra hours are paid and larger amounts go to HR. |
| SITE-ATT-009 | Daily muster roll | MISSING | S-13, S-14 | As a Site Manager I want the muster roll generated from my attendance, then submitted, so that nothing is typed twice. |
| SITE-ATT-010 | Monthly muster roll | MISSING | S-16 | As a Site Manager I want the month's locked daily rolls consolidated per contractor so that I can confirm the month. |
| SITE-ATT-011 | Workforce deployment | MISSING | H1-8 (shared screen) | As a Site Manager I want to assign workers to activities, shifts and supervisors so that attendance is only possible for deployed workers. |
| SITE-ATT-012 | Labour productivity | MISSING | **not covered, see S-18 below** | As a Site Manager I want labour hours compared with work completed so that I see output per man-hour. |
| SITE-ATT-013 | Daily labour cost | MISSING | H2-6 (screen routed here) | As a Site Manager I want the labour cost of each day and project so that I track spend. |
| SITE-ATT-014 | Attendance history and audit | MISSING | S-9, S-11 | As a Site Manager or auditor I want every change to a record with before, after, reason, who and when so that nothing is untraceable. |
| (support) | Worker registration (start a worker) | MISSING | S-12 | As a Site Manager I want to start a worker's registration so that the contractor completes it and HR verifies. |
| (support) | Locations and activities | MISSING | S-2 | As HR or a Site Manager I want towers, floors, zones and construction activities so that attendance records the exact place of work. |
| (support) | Assignments and delegation | MISSING | S-3 | As HR I want to assign a Site Manager to projects and sites, and as a Site Manager to delegate a supervisor, so that people only act where they are authorised. |
| (support) | Invoice manpower verification | MISSING | S-17 | As a Site Manager I want to confirm a contractor's invoiced manpower so that HR can verify records against it. |
| (self-service) | Own leave request and history | PARTIAL | Shared `LeavePage.tsx`; requires `hrms:leave_own` and a linked employee record. | As a Site Manager I want to apply for leave and see its status so that I can plan time away from site. |

**Gap in my stories: SITE-ATT-012 Labour productivity.** It needs a record of work completed (quantity per activity per
day). That data does not exist anywhere in the schema, and Spec A's "daily progress" screen (SITE-009) is the screen that
would capture it. Proposed (not yet in the portal document):

**New story S-18: Daily progress and labour productivity (8 days, BE 5, FE 3)**
As a Site Manager I want to record quantity completed per activity per day and see labour hours per unit so that I can
judge productivity. *Needs:* a new table `activity_progress` (organization, project, activity, date, quantity, unit,
recorded_by), requested through a schema change request to Lane F; permission `hrms:progress_record` (new verb). *Depends
on:* S-5. *Later epic if the team wants to ship the first release without it.*

### 3.2 Spec A site screens that Spec B does not replace (later epic SITE-PORTAL)

| Spec A id | Screen | Status | Note | Story |
|---|---|---|---|---|
| SITE-001 | Site dashboard | MISSING | replaced by the Site Manager home above | S-1 |
| SITE-002 | Daily workforce register | MISSING | replaced by SITE-ATT-001/002 | S-5, S-6 |
| SITE-003 | Activity allocation | MISSING | replaced by SITE-ATT-011 | H1-8 |
| SITE-004 | Attendance verification | MISSING | replaced by SITE-ATT-007 | S-9 |
| SITE-005 | Muster roll approval | MISSING | replaced by SITE-ATT-009 | S-13…S-15 |
| SITE-008 | Overtime approval | MISSING | replaced by SITE-ATT-008 | S-10 |
| SITE-006 | Manpower request | DONE | `portals/site/ManpowerRequestsPage.tsx`: shortages on own sites, request workers; HR decides in Workers & deployments > Requisitions (`/hrms/manpower-requisitions`) | done |
| SITE-007 | Worker transfer | DONE | `portals/site/TransfersPage.tsx`: move a deployed worker to an active work order of the same contractor; HR approves in Workers & deployments > Transfers (`/hrms/workforce/transfers`) | done |
| SITE-009 | Daily progress | MISSING | becomes S-18 | S-18 |
| SITE-010 | Timesheet verification | PARTIAL | `TimesheetsPage.tsx` approves timesheets, not site scoped | later |
| SITE-011 | Safety checklist | MISSING | later | later |
| SITE-012 | Incident reporting | PARTIAL | `SafetyPage.tsx` records findings and incidents, not site scoped | later |
| SITE-013 | Workforce clearance | MISSING | later | later |
| SITE-014 | Leave approvals | PARTIAL | `LeavePage.tsx`, not site scoped | later |
| SITE-015 | Site reports | MISSING | see section 6 | later |
| SITE-016 | Site handover | MISSING | later | later |

---

## 4. Labour Contractor portal

The contractor portal lives under `portals/contractor/` (Lane C). Contractor accounts are linked to contractor records,
and portal requests are scoped to those linked records.

| Spec id | Screen | Status | Story | User story |
|---|---|---|---|---|
| (home) | Contractor home and no-access state | MISSING | C-1 | As a contractor user I want a home page that explains if my account is not linked to a contractor so that I know whom to contact. |
| CTR-001 | Contractor dashboard | MISSING | C-2 | As a contractor I want worker, deployment, project, pending muster, approved wages and pending invoice figures so that I see my business at a glance. |
| CTR-002 | My workers | PARTIAL | C-3 | As a contractor I want a table of my workers with trade, skill level, mobile and verification status so that I manage my workforce. |
| CTR-003 | Register worker | PARTIAL | C-3 | As a contractor I want to submit a worker with an existing or custom trade so HR can verify the worker and approve a custom trade before it becomes available. |
| CTR-004 | Worker deployment | MISSING | C-4 | As a contractor I want to see where each of my workers is deployed so that I know my site commitments. |
| CTR-005 | Daily muster roll | MISSING | C-5 | As a contractor I want to view the muster rolls submitted for my workers so that I can check attendance before billing. |
| CTR-006 | Attendance correction (dispute) | MISSING | C-6 | As a contractor I want to dispute a record with a reason and evidence so that HR reviews it. |
| CTR-007 | Wage register | MISSING | C-7 | As a contractor I want to see approved days, hours, rates, deductions and net wages so that I can verify what is payable. |
| CTR-008 | Work orders | MISSING | C-4 | As a contractor I want my work orders with authorised manpower, rates and balance so that I plan within limits. |
| CTR-009 | Invoice submission | MISSING | C-8 | As a contractor I want to submit an invoice built from locked muster rolls so that my billing matches approved attendance. |
| CTR-010 | Payment tracking | MISSING | C-9 | As a contractor I want each invoice's approved amount, retention, deductions, paid and balance so that I know what I am owed. |
| CTR-011 | Compliance documents | MISSING | C-3 | As a contractor I want to upload registration and worker documents with expiry so that I stay compliant. |
| CTR-012 | Safety training | MISSING | C-11 | As a contractor I want to see my workers' induction and training status so that none is deployed untrained. |
| CTR-013 | Worker replacement | MISSING | C-10 | As a contractor I want to request a replacement worker with a reason and date so that deployment continues without gaps. |
| CTR-014 | Contractor reports | MISSING | **not covered, see C-12 below** | As a contractor I want reports of attendance, hours, wages and invoice status by period, project and trade so that I can reconcile my books. |
| CTR-015 | Contractor profile | MISSING | C-11 | As a contractor I want to view and update my contact details so that the company can reach me. |

The worker form displays the contractor contact name when available, falling back to the contractor record name; submissions
remain linked to that contractor record. A custom trade stays on the pending worker submission until HR verifies the worker,
then it is created or reactivated in the organization's trade list.

**New story C-12: Contractor reports (3 days, FE with BE 1)** covering CTR-014. Depends on C-5, C-7, H2-3. Filters: period,
project, trade; output: worker count, attendance, hours, wages, invoice status; export to CSV. Scope-limited to the
contractor. (Added to the portal document.)

---

## 5. Employee portal (later release)

Employee self-service for corporate employees only. Daily-wage workers have no login. Folder `portals/employee/` (Lane E).
Spec B lists 24 screens; four have fragments today.

| Spec id | Screen | Status | What exists | Story | User story |
|---|---|---|---|---|---|
| ESS-001 | Personal dashboard | MISSING | none | E-0 | As an employee I want a home with my attendance, leave balance, shift and pending requests so that I see my day. |
| ESS-002 | My profile | MISSING | none | E-1 | As an employee I want to see my own details so that I can check them. |
| ESS-003 | Check-in and out | PARTIAL | `ScanPage.tsx` (QR) | E-2 | As an employee I want to check in and out from my phone at a site so that attendance is automatic. |
| ESS-004 | My attendance | PARTIAL | `MyAttendance.tsx` (last two weeks) | E-2 | As an employee I want my attendance history with hours and status so that I can verify it. |
| ESS-005 | Regularisation | MISSING | backend table planned | E-5 | As an employee I want to request a correction with a reason so that HR can fix a missed punch. |
| ESS-006 | Apply leave | PARTIAL | own leave request in `LeavePage.tsx` | E-4 | As an employee I want to apply for leave and see my balance so that I plan time off. |
| ESS-007 | My leave history | PARTIAL | `LeavePage.tsx` (own requests) | E-4 | As an employee I want the status of my leave requests so that I know if they are approved. |
| ESS-008 | My roster | MISSING | `hrms_rosters` data exists | later | As an employee I want my shifts for the week so that I know when to report. |
| ESS-009 | My timesheets | MISSING | HR page only | later | As an employee I want to log and view my timesheets so that hours are approved. |
| ESS-010 | My payslips | MISSING | no own-payslip endpoint (HR only) | E-3 | As an employee I want to download my payslips so that I do not ask HR. |
| ESS-011…024 | Tax declarations, reimbursements, goals, competencies, self-appraisal, performance history, documents, assets, project assignments, HR requests, announcements, resignation, learning, account settings | MISSING | none | later (ESS epic) | As an employee I want self-service for each of these so that HR is not the bottleneck. One story per screen when scheduled. |

---

## 6. Reports (Spec B lists 22; later epic REPORTS)

None exist as report screens. The dashboard widgets (`DashboardPage.tsx`) are the only reporting today. Group them by
portal so each lane owns its own:

| Portal | Reports | Story to write when scheduled |
|---|---|---|
| Site Manager | Daily attendance; Monthly attendance; Manpower deployment; Manpower shortage; Overtime; Workforce utilisation; Labour productivity | REP-S |
| HR | Headcount; Payroll register; Leave; Recruitment; Attrition; Performance; Skill gap; Compliance; Safety; Biometric reconciliation; Audit | REP-H |
| Contractor and billing | Labour cost; Contractor wage; Contractor billing | REP-C (one of them, labour cost, is also H2-6) |

As a manager I want each report filtered by project, contractor and period with CSV export so that I can share it.

---

## 7. What to do with this

1. The **HR** and **Admin** portals are mostly extending what exists. Start there for quick wins: HN-1 to HN-8 and AD-1,
   AD-2, AD-8 are each small.
2. The **Site Manager** and **Contractor** portals are fully new. Their screens share the same contracts (see the portal
   document), so the frontend can build all 15 SITE-ATT/CTR screens against fixtures while the backend catches up.
3. Two gaps were found in my own earlier stories and are listed here as **new stories**: **S-18** (daily progress and labour
   productivity, needs a new table) and **C-12** (contractor reports). Both are also added to `HRMS_PORTAL_STORIES.md`.
   **A-12** (company modules page) is the third addition.
4. Everything marked "later" is outside the first release estimate.
