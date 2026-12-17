"""HTTP only: parameters in, schemas out. The rules live in the services.

HRMS belongs to the organization (``/api/v1/hrms/...``): people, departments and positions are not
tied to one project. Everything is scoped to the caller's organization, and another
organization's ids return 404. Checking in (``/attendance/punch``, ``/attendance/me``) needs only a
signed-in user who is linked to an employee. A biometric device pushes punches to a separate,
key-authenticated endpoint.
"""

import base64
import json
import uuid
from datetime import date, timedelta
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Header,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)

from app.api.deps import EmailSenderDep, SessionDep
from app.core.errors import ErrorResponse, UnprocessableError
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    ModuleCaller,
    SettingsDep,
    require_module_caller,
    require_module_permission,
)
from app.modules.auth.flows_router import InvitationsDep
from app.modules.auth.mail import send_quietly
from app.modules.hrms.attendance import AttendanceService, today
from app.modules.hrms.biometrics import BiometricService
from app.modules.hrms.dashboard import DashboardService
from app.modules.hrms.repository import EmployeeFilters
from app.modules.hrms.schemas import (
    AttendanceCorrection,
    AttendanceRecordOut,
    AttendanceStatus,
    CandidateCreate,
    CandidateHire,
    CandidateOut,
    CandidatePage,
    CandidateStage,
    CandidateStageChange,
    CandidateUpdate,
    DailyAttendance,
    DepartmentCreate,
    DepartmentOut,
    DepartmentUpdate,
    DeviceCreate,
    DeviceOut,
    DevicePunches,
    DevicePunchesOut,
    DeviceUpdate,
    DeviceWithKey,
    EmployeeCreate,
    EmployeeDetail,
    EmployeeHistoryOut,
    EmployeePage,
    EmployeeRevealRequest,
    EmployeeRevealResponse,
    EmployeeStatus,
    EmployeeStatusChange,
    EmployeeUpdate,
    EnrolmentCreate,
    EnrolmentOut,
    HrmsDashboard,
    LinkableUser,
    ManualAttendance,
    ManualAttendanceBulk,
    MyAttendance,
    PositionCreate,
    PositionOut,
    PositionPublishRequest,
    PositionStatus,
    PositionUpdate,
    PublicApplyResponse,
    PublicCandidateApply,
    PublicPositionRead,
    Punch,
    PunchResult,
    WorkerKind,
    WorkSiteCreate,
    WorkSiteOut,
    WorkSiteUpdate,
)
from app.modules.hrms.scope import site_scope
from app.modules.hrms.sealed import FieldVault
from app.modules.hrms.service import HrmsService

router = APIRouter(
    prefix="/hrms",
    tags=["hrms"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
# Devices are not signed-in users, so their endpoint sits outside the authenticated router.
device_router = APIRouter(
    prefix="/hrms/device",
    tags=["hrms-device"],
    responses={401: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)

Viewer = require_module_permission("hrms", "hrms:view")
Manager = require_module_permission("hrms", "hrms:manage")
Recruiter = require_module_permission("hrms", "hrms:recruit")
Attendant = require_module_permission("hrms", "hrms:attendance")
Biometric = require_module_permission("hrms", "hrms:biometrics")
WorkSiteReader = require_module_caller(
    "hrms",
    "hrms:view",
    "hrms:worker_initiate",
    "hrms:allocation_manage",
    "hrms:attendance_record",
    any_of=True,
)


def get_service(session: SessionDep) -> HrmsService:
    return HrmsService(session)


def get_attendance(session: SessionDep) -> AttendanceService:
    return AttendanceService(session)


def get_biometrics(session: SessionDep) -> BiometricService:
    return BiometricService(session)


def get_dashboard(session: SessionDep) -> DashboardService:
    return DashboardService(session)


ServiceDep = Annotated[HrmsService, Depends(get_service)]
AttendanceDep = Annotated[AttendanceService, Depends(get_attendance)]
BiometricDep = Annotated[BiometricService, Depends(get_biometrics)]
DashboardDep = Annotated[DashboardService, Depends(get_dashboard)]
Search = Annotated[str | None, Query(max_length=100)]


# --- dashboard ------------------------------------------------------------------------------


@router.get("/dashboard", response_model=HrmsDashboard, dependencies=[Viewer])
async def dashboard(
    service: DashboardDep, auth: CurrentAuth, on: Annotated[date | None, Query(alias="date")] = None
) -> HrmsDashboard:
    """Headcount, today's attendance, open positions and devices, computed on the server."""
    return await service.build(auth, on)


# --- departments ----------------------------------------------------------------------------


@router.get("/departments", response_model=list[DepartmentOut], dependencies=[Viewer])
async def list_departments(
    service: ServiceDep, auth: CurrentAuth, include_inactive: bool = False
) -> list[DepartmentOut]:
    return await service.list_departments(auth, include_inactive=include_inactive)


@router.post(
    "/departments",
    response_model=DepartmentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
)
async def create_department(
    data: DepartmentCreate, service: ServiceDep, auth: CurrentAuth, client: ClientDep
) -> DepartmentOut:
    return await service.create_department(auth, client, data)


@router.patch("/departments/{department_id}", response_model=DepartmentOut, dependencies=[Manager])
async def update_department(
    department_id: uuid.UUID,
    data: DepartmentUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> DepartmentOut:
    return await service.update_department(auth, client, department_id, data)


@router.delete(
    "/departments/{department_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
)
async def delete_department(
    department_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.delete_department(auth, client, department_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- employees ------------------------------------------------------------------------------


@router.get("/employees", response_model=EmployeePage, dependencies=[Viewer])
async def list_employees(
    service: ServiceDep,
    auth: CurrentAuth,
    page: PageQuery,
    q: Search = None,
    status: EmployeeStatus | None = None,
    department_id: uuid.UUID | None = None,
    worker_kind: WorkerKind | None = None,
    project_id: uuid.UUID | None = None,
    manager_id: uuid.UUID | None = None,
) -> EmployeePage:
    filters = EmployeeFilters(
        q=q,
        status=status,
        department_id=department_id,
        worker_kind=worker_kind,
        project_id=project_id,
        manager_id=manager_id,
    )
    return await service.list_employees(auth, filters, page.limit, page.offset)


@router.get("/linkable-users", response_model=list[LinkableUser], dependencies=[Manager])
async def linkable_users(
    service: ServiceDep, auth: CurrentAuth, employee_id: uuid.UUID | None = None
) -> list[LinkableUser]:
    """Users who can still be someone's login (the one already linked to ``employee_id`` too)."""
    return await service.linkable_users(auth, employee_id)


def get_vault(settings: SettingsDep) -> FieldVault:
    return FieldVault(settings.pan_keys, settings.owners_pan_hash_key.get_secret_value().encode())


VaultDep = Annotated[FieldVault, Depends(get_vault)]
SensitiveRevealer = require_module_permission("hrms", "hrms:sensitive_reveal")


@router.post(
    "/employees",
    response_model=EmployeeDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
)
async def create_employee(
    data: EmployeeCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    invitations: InvitationsDep,
    background: BackgroundTasks,
    sender: EmailSenderDep,
    vault: VaultDep,
) -> EmployeeDetail:
    detail, mail = await service.create_employee(
        auth, client, data, invitations=invitations, vault=vault
    )
    if mail is not None:
        background.add_task(send_quietly, sender, mail)
    return detail


@router.get("/employees/{employee_id}", response_model=EmployeeDetail, dependencies=[Viewer])
async def get_employee(
    employee_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> EmployeeDetail:
    return await service.employee_detail(auth, employee_id)


@router.get(
    "/employees/{employee_id}/history",
    response_model=list[EmployeeHistoryOut],
    dependencies=[Viewer],
)
async def get_employee_history(
    employee_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> list[EmployeeHistoryOut]:
    return await service.employee_history(auth, employee_id)


@router.post(
    "/employees/{employee_id}/reveal",
    response_model=EmployeeRevealResponse,
    dependencies=[SensitiveRevealer],
)
async def reveal_employee_sensitive(
    employee_id: uuid.UUID,
    data: EmployeeRevealRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    vault: VaultDep,
) -> EmployeeRevealResponse:
    return await service.reveal_sensitive(auth, client, employee_id, data.field, data.reason, vault)


@router.patch("/employees/{employee_id}", response_model=EmployeeDetail, dependencies=[Manager])
async def update_employee(
    employee_id: uuid.UUID,
    data: EmployeeUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    invitations: InvitationsDep,
    background: BackgroundTasks,
    sender: EmailSenderDep,
    vault: VaultDep,
) -> EmployeeDetail:
    detail, mail = await service.update_employee(
        auth, client, employee_id, data, invitations=invitations, vault=vault
    )
    if mail is not None:
        background.add_task(send_quietly, sender, mail)
    return detail


@router.post(
    "/employees/{employee_id}/status", response_model=EmployeeDetail, dependencies=[Manager]
)
async def change_employee_status(
    employee_id: uuid.UUID,
    data: EmployeeStatusChange,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> EmployeeDetail:
    """Put someone on notice, record that they left (with the day), or bring them back."""
    return await service.change_status(auth, client, employee_id, data)


# --- recruitment ----------------------------------------------------------------------------


@router.get("/positions", response_model=list[PositionOut], dependencies=[Viewer])
async def list_positions(
    service: ServiceDep,
    auth: CurrentAuth,
    status: PositionStatus | None = None,
    department_id: uuid.UUID | None = None,
    q: Search = None,
) -> list[PositionOut]:
    return await service.list_positions(auth, status=status, department_id=department_id, q=q)


@router.post(
    "/positions",
    response_model=PositionOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Recruiter],
)
async def create_position(
    data: PositionCreate, service: ServiceDep, auth: CurrentAuth, client: ClientDep
) -> PositionOut:
    return await service.create_position(auth, client, data)


@router.patch("/positions/{position_id}", response_model=PositionOut, dependencies=[Recruiter])
async def update_position(
    position_id: uuid.UUID,
    data: PositionUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> PositionOut:
    return await service.update_position(auth, client, position_id, data)


@router.post(
    "/positions/{position_id}/publish",
    response_model=PositionOut,
    dependencies=[Recruiter],
)
async def publish_position(
    position_id: uuid.UUID,
    data: PositionPublishRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> PositionOut:
    return await service.publish_position(auth, client, position_id, list(data.boards))


@router.get(
    "/public/positions/{share_token}",
    response_model=PublicPositionRead,
    responses={404: {"model": ErrorResponse}},
)
async def get_public_position(share_token: str, service: ServiceDep) -> PublicPositionRead:
    return await service.public_position(share_token)


@router.post(
    "/public/positions/{share_token}/apply",
    response_model=PublicApplyResponse,
    status_code=status.HTTP_201_CREATED,
    responses={404: {"model": ErrorResponse}},
)
async def apply_public_position(
    share_token: str,
    service: ServiceDep,
    full_name: Annotated[str, Form(...)],
    email: Annotated[str, Form(...)],
    phone: Annotated[str, Form(...)],
    notes: Annotated[str | None, Form()] = None,
    answers_json: Annotated[str, Form()] = "{}",
    resume: Annotated[UploadFile | None, File()] = None,
    files: Annotated[list[UploadFile] | None, File()] = None,
    file_question_ids: Annotated[list[str] | None, Form()] = None,
) -> PublicApplyResponse:
    files = files or []
    file_question_ids = file_question_ids or []
    max_bytes = 5 * 1024 * 1024
    payload = PublicCandidateApply(full_name=full_name, email=email, phone=phone, notes=notes)
    try:
        parsed_answers = json.loads(answers_json) if answers_json else {}
        if not isinstance(parsed_answers, dict):
            parsed_answers = {}
    except json.JSONDecodeError as exc:
        raise UnprocessableError("Invalid answers format.") from exc
    answers: dict[str, str] = {str(k): str(v) for k, v in parsed_answers.items() if v is not None}

    resume_filename: str | None = None
    resume_content_type: str | None = None
    resume_data: bytes | None = None
    if resume is not None and resume.filename:
        data = await resume.read()
        if len(data) > max_bytes:
            raise UnprocessableError("Resume file exceeds 5 MB limit.")
        resume_filename = resume.filename[:255]
        resume_content_type = resume.content_type or "application/octet-stream"
        resume_data = data

    attachments: list[dict[str, Any]] = []
    for idx, up in enumerate(files):
        if not up.filename:
            continue
        qid = file_question_ids[idx] if idx < len(file_question_ids) else f"file_{idx}"
        content = await up.read()
        if len(content) > max_bytes:
            raise UnprocessableError(f"Uploaded file {up.filename} exceeds 5 MB limit.")
        attachments.append(
            {
                "question_id": qid,
                "filename": up.filename[:255],
                "content_type": up.content_type or "application/octet-stream",
                "data_b64": base64.b64encode(content).decode("ascii"),
            }
        )
        answers[qid] = up.filename[:255]

    return await service.public_apply(
        share_token,
        payload,
        answers=answers,
        resume_filename=resume_filename,
        resume_content_type=resume_content_type,
        resume_data=resume_data,
        file_attachments=attachments,
    )


@router.get("/candidates/{candidate_id}/resume", dependencies=[Viewer])
async def download_candidate_resume(
    candidate_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> Response:
    filename, media_type, content = await service.candidate_resume(auth, candidate_id)
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/candidates/{candidate_id}/attachments/{question_id}", dependencies=[Viewer])
async def download_candidate_attachment(
    candidate_id: uuid.UUID, question_id: str, service: ServiceDep, auth: CurrentAuth
) -> Response:
    filename, media_type, content = await service.candidate_attachment(
        auth, candidate_id, question_id
    )
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/candidates", response_model=CandidatePage, dependencies=[Viewer])
async def list_candidates(
    service: ServiceDep,
    auth: CurrentAuth,
    page: PageQuery,
    position_id: uuid.UUID | None = None,
    stage: CandidateStage | None = None,
    q: Search = None,
) -> CandidatePage:
    return await service.list_candidates(
        auth, position_id=position_id, stage=stage, q=q, limit=page.limit, offset=page.offset
    )


@router.post(
    "/candidates",
    response_model=CandidateOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Recruiter],
)
async def create_candidate(
    data: CandidateCreate, service: ServiceDep, auth: CurrentAuth, client: ClientDep
) -> CandidateOut:
    return await service.create_candidate(auth, client, data)


@router.patch("/candidates/{candidate_id}", response_model=CandidateOut, dependencies=[Recruiter])
async def update_candidate(
    candidate_id: uuid.UUID,
    data: CandidateUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CandidateOut:
    return await service.update_candidate(auth, client, candidate_id, data)


@router.post(
    "/candidates/{candidate_id}/stage", response_model=CandidateOut, dependencies=[Recruiter]
)
async def move_candidate(
    candidate_id: uuid.UUID,
    data: CandidateStageChange,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CandidateOut:
    return await service.move_candidate(auth, client, candidate_id, data)


@router.post(
    "/candidates/{candidate_id}/hire", response_model=CandidateOut, dependencies=[Recruiter]
)
async def hire_candidate(
    candidate_id: uuid.UUID,
    data: CandidateHire,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CandidateOut:
    """The candidate becomes an employee. Only a candidate who has been made an offer."""
    return await service.hire_candidate(auth, client, candidate_id, data)


# --- work sites -----------------------------------------------------------------------------


@router.get("/work-sites", response_model=list[WorkSiteOut])
async def list_work_sites(
    caller: Annotated[ModuleCaller, WorkSiteReader],
    session: SessionDep,
    service: AttendanceDep,
    auth: CurrentAuth,
    project_id: uuid.UUID | None = None,
) -> list[WorkSiteOut]:
    """The QR token is included only for people who manage HRMS."""
    scope = None if caller.can("hrms:view") else await site_scope(session, caller)
    return await service.list_sites(auth, project_id=project_id, scope=scope)


@router.post(
    "/work-sites",
    response_model=WorkSiteOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
)
async def create_work_site(
    data: WorkSiteCreate, service: AttendanceDep, auth: CurrentAuth, client: ClientDep
) -> WorkSiteOut:
    return await service.create_site(auth, client, data)


@router.patch("/work-sites/{site_id}", response_model=WorkSiteOut, dependencies=[Manager])
async def update_work_site(
    site_id: uuid.UUID,
    data: WorkSiteUpdate,
    service: AttendanceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> WorkSiteOut:
    return await service.update_site(auth, client, site_id, data)


@router.post("/work-sites/{site_id}/rotate-qr", response_model=WorkSiteOut, dependencies=[Manager])
async def rotate_site_qr(
    site_id: uuid.UUID, service: AttendanceDep, auth: CurrentAuth, client: ClientDep
) -> WorkSiteOut:
    """A new QR code; the printed one stops working at once."""
    return await service.rotate_qr(auth, client, site_id)


# --- attendance -----------------------------------------------------------------------------


@router.post("/attendance/punch", response_model=PunchResult)
async def punch(data: Punch, service: AttendanceDep, auth: CurrentAuth) -> PunchResult:
    """Scan a site's QR code: checks in, or out when already in. The server checks the position."""
    return await service.punch(auth, data)


@router.get("/attendance/me", response_model=MyAttendance)
async def my_attendance(
    service: AttendanceDep, auth: CurrentAuth, page: PageQuery
) -> MyAttendance:
    return await service.mine(auth, limit=page.limit, offset=page.offset)


@router.get("/attendance/daily", response_model=DailyAttendance, dependencies=[Viewer])
async def daily_attendance(
    service: AttendanceDep,
    auth: CurrentAuth,
    on: Annotated[date | None, Query(alias="date")] = None,
    department_id: uuid.UUID | None = None,
    status: AttendanceStatus | None = None,
    q: Search = None,
) -> DailyAttendance:
    """Everyone who was employed that day, with how they were marked (absent included)."""
    return await service.daily(auth, on, department_id=department_id, q=q, status=status)


@router.get("/attendance/records", response_model=Page[AttendanceRecordOut], dependencies=[Viewer])
async def attendance_records(
    service: AttendanceDep,
    auth: CurrentAuth,
    page: PageQuery,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
    employee_id: uuid.UUID | None = None,
    site_id: uuid.UUID | None = None,
) -> Page[AttendanceRecordOut]:
    last = end or today()
    first = start or last - timedelta(days=6)
    items, total = await service.records(
        auth,
        first,
        last,
        employee_id=employee_id,
        site_id=site_id,
        limit=page.limit,
        offset=page.offset,
    )
    return Page(items=items, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/attendance/manual",
    response_model=AttendanceRecordOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Attendant],
)
async def add_manual_attendance(
    data: ManualAttendance, service: AttendanceDep, auth: CurrentAuth, client: ClientDep
) -> AttendanceRecordOut:
    return await service.add_manual(auth, client, data)


@router.post(
    "/attendance/manual/bulk",
    response_model=list[AttendanceRecordOut],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Attendant],
)
async def add_manual_attendance_bulk(
    data: ManualAttendanceBulk, service: AttendanceDep, auth: CurrentAuth, client: ClientDep
) -> list[AttendanceRecordOut]:
    return await service.add_manual_bulk(auth, client, data)


@router.patch(
    "/attendance/records/{record_id}", response_model=AttendanceRecordOut, dependencies=[Attendant]
)
async def correct_attendance(
    record_id: uuid.UUID,
    data: AttendanceCorrection,
    service: AttendanceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> AttendanceRecordOut:
    """A supervisor fixes a time, with the reason on the record."""
    return await service.correct(auth, client, record_id, data)


# --- biometrics -----------------------------------------------------------------------------


@router.get("/biometric/devices", response_model=list[DeviceOut], dependencies=[Viewer])
async def list_devices(service: BiometricDep, auth: CurrentAuth) -> list[DeviceOut]:
    return await service.list_devices(auth)


@router.post(
    "/biometric/devices",
    response_model=DeviceWithKey,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Biometric],
)
async def create_device(
    data: DeviceCreate, service: BiometricDep, auth: CurrentAuth, client: ClientDep
) -> DeviceWithKey:
    """The API key is in the answer once; keep it, it is never shown again."""
    return await service.create_device(auth, client, data)


@router.patch("/biometric/devices/{device_id}", response_model=DeviceOut, dependencies=[Biometric])
async def update_device(
    device_id: uuid.UUID,
    data: DeviceUpdate,
    service: BiometricDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> DeviceOut:
    return await service.update_device(auth, client, device_id, data)


@router.post(
    "/biometric/devices/{device_id}/rotate-key",
    response_model=DeviceWithKey,
    dependencies=[Biometric],
)
async def rotate_device_key(
    device_id: uuid.UUID, service: BiometricDep, auth: CurrentAuth, client: ClientDep
) -> DeviceWithKey:
    return await service.rotate_key(auth, client, device_id)


@router.get(
    "/biometric/devices/{device_id}/enrolments",
    response_model=list[EnrolmentOut],
    dependencies=[Viewer],
)
async def list_enrolments(
    device_id: uuid.UUID, service: BiometricDep, auth: CurrentAuth
) -> list[EnrolmentOut]:
    return await service.list_enrolments(auth, device_id)


@router.post(
    "/biometric/enrolments",
    response_model=EnrolmentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Biometric],
)
async def enrol(
    data: EnrolmentCreate, service: BiometricDep, auth: CurrentAuth, client: ClientDep
) -> EnrolmentOut:
    return await service.enrol(auth, client, data)


@router.delete(
    "/biometric/enrolments/{enrolment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Biometric],
)
async def remove_enrolment(
    enrolment_id: uuid.UUID, service: BiometricDep, auth: CurrentAuth, client: ClientDep
) -> Response:
    await service.remove_enrolment(auth, client, enrolment_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- the device pushes punches --------------------------------------------------------------


@device_router.post("/punches", response_model=DevicePunchesOut)
async def device_punches(
    data: DevicePunches,
    request: Request,
    service: BiometricDep,
    x_device_key: Annotated[str | None, Header(max_length=200)] = None,
) -> DevicePunchesOut:
    """A device sends what its readers saw: each punch checks the person in, or out when they are
    already in. Resending a punch changes nothing. Authenticated by ``X-Device-Key`` alone."""
    return await service.receive(
        x_device_key, data, request.client.host if request.client else None
    )
