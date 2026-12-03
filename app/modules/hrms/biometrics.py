"""Biometric devices: registering them, enrolling people, and taking the punches they push.

A device (a fingerprint or face reader at a site) authenticates with an API key shown once when it
is added. Only the key's hash is kept; the public push endpoint binds the organization from the
one device row that hash matches, the same way the lead intake keys work. The vendor's own SDK or
middleware turns a scan into ``{device_user_code, punched_at}``; each vendor needs its own small
connector, which is outside this module.

Punches land in the same attendance records as QR check-ins. A punch checks a person in, or out
when they are already in. Resending a punch (devices retry) changes nothing.
"""

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from app.core.errors import ConflictError, NotFoundError, UnauthorizedError, UnprocessableError
from app.core.rate_limit import Rule, consume, rate_key
from app.db.tenancy import bind_device_hash, bind_tenant
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.hrms.attendance import FUTURE_SLACK, STALE_AFTER, STALE_NOTE, work_date_of
from app.modules.hrms.base import HrmsBase
from app.modules.hrms.models import AttendanceRecord, BiometricDevice, BiometricEnrolment
from app.modules.hrms.schemas import (
    DeviceCreate,
    DeviceOut,
    DevicePunch,
    DevicePunches,
    DevicePunchesOut,
    DevicePunchResult,
    DeviceUpdate,
    DeviceWithKey,
    EnrolmentCreate,
    EnrolmentOut,
    PunchOutcome,
)

KEY_PREFIX = "hbk_"
BAD_KEY_PER_MINUTE = 20
DUPLICATE_WINDOW_SECONDS = 90  # a resent punch lands within this of the record it made


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


def new_key() -> tuple[str, str, str]:
    """The key (shown once), its hash and its last four characters."""
    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    return raw, hash_key(raw), raw[-4:]


class BiometricService(HrmsBase):
    # --- devices ---------------------------------------------------------------------------

    async def list_devices(self, ctx: AuthContext) -> list[DeviceOut]:
        rows = await self.repo.devices(ctx.organization.id)
        return [DeviceOut.model_validate(dict(r)) for r in rows]

    async def _device_out(self, org: uuid.UUID, device_id: uuid.UUID) -> DeviceOut:
        row = await self.repo.device_row(org, device_id)
        if row is None:
            raise NotFoundError("Device not found.")
        return DeviceOut.model_validate(dict(row))

    async def create_device(
        self, ctx: AuthContext, client: ClientInfo, data: DeviceCreate
    ) -> DeviceWithKey:
        org = ctx.organization.id
        site = await self.repo.site(org, data.work_site_id)
        if site is None or not site.is_active:
            raise UnprocessableError("The site does not exist or is not active.")
        if await self.repo.serial_taken(org, data.serial_number):
            raise ConflictError("A device with this serial number is already registered.")
        raw, key_hash, last4 = new_key()
        device = BiometricDevice(
            organization_id=org,
            work_site_id=site.id,
            name=data.name,
            vendor=data.vendor,
            serial_number=data.serial_number,
            key_hash=key_hash,
            key_last4=last4,
        )
        self.session.add(device)
        await self._flush()
        await self._audit(
            ctx, client, "Biometric device added", data.name, device.id, "biometric_device"
        )
        device_id = device.id
        await self._commit()
        out = await self._device_out(org, device_id)
        return DeviceWithKey(**out.model_dump(), api_key=raw)

    async def update_device(
        self, ctx: AuthContext, client: ClientInfo, device_id: uuid.UUID, data: DeviceUpdate
    ) -> DeviceOut:
        org = ctx.organization.id
        device = await self.repo.device(org, device_id)
        if device is None:
            raise NotFoundError("Device not found.")
        sent = data.model_fields_set
        for name in ("name", "work_site_id", "status"):
            if name in sent and getattr(data, name) is None:
                raise UnprocessableError(f"{name.replace('_', ' ').capitalize()} cannot be empty.")
        if "work_site_id" in sent and data.work_site_id is not None:
            site = await self.repo.site(org, data.work_site_id)
            if site is None or not site.is_active:
                raise UnprocessableError("The site does not exist or is not active.")
        for name in sent:
            setattr(device, name, getattr(data, name))
        await self._flush()
        await self._audit(
            ctx, client, "Biometric device changed", device.name, device.id, "biometric_device"
        )
        await self._commit()
        return await self._device_out(org, device_id)

    async def rotate_key(
        self, ctx: AuthContext, client: ClientInfo, device_id: uuid.UUID
    ) -> DeviceWithKey:
        """A new key; the old one stops working at once."""
        org = ctx.organization.id
        device = await self.repo.device(org, device_id)
        if device is None:
            raise NotFoundError("Device not found.")
        raw, device.key_hash, device.key_last4 = new_key()
        await self._flush()
        await self._audit(
            ctx, client, "Device key replaced", device.name, device.id, "biometric_device"
        )
        await self._commit()
        out = await self._device_out(org, device_id)
        return DeviceWithKey(**out.model_dump(), api_key=raw)

    # --- enrolments ------------------------------------------------------------------------

    async def list_enrolments(self, ctx: AuthContext, device_id: uuid.UUID) -> list[EnrolmentOut]:
        org = ctx.organization.id
        if await self.repo.device(org, device_id) is None:
            raise NotFoundError("Device not found.")
        return [
            EnrolmentOut.model_validate(dict(r)) for r in await self.repo.enrolments(org, device_id)
        ]

    async def enrol(
        self, ctx: AuthContext, client: ClientInfo, data: EnrolmentCreate
    ) -> EnrolmentOut:
        org = ctx.organization.id
        device = await self.repo.device(org, data.device_id)
        if device is None:
            raise UnprocessableError("The device does not exist.")
        employee = await self.repo.employee(org, data.employee_id)
        if employee is None or employee.status == "exited":
            raise UnprocessableError("The employee does not exist or has left.")
        if await self.repo.enrolment_for_code(org, device.id, data.device_user_code):
            raise ConflictError("This user code is already enrolled on the device.")
        if await self.repo.enrolled_employee(org, device.id, employee.id):
            raise ConflictError("This person is already enrolled on the device.")
        enrolment = BiometricEnrolment(
            organization_id=org,
            device_id=device.id,
            employee_id=employee.id,
            device_user_code=data.device_user_code,
        )
        self.session.add(enrolment)
        await self._flush()
        await self._audit(
            ctx,
            client,
            "Biometric enrolment added",
            f"{employee.employee_code} on {device.name}",
            enrolment.id,
            "biometric_enrolment",
        )
        enrolment_id = enrolment.id
        await self._commit()
        row = await self.repo.enrolment_row(org, enrolment_id)
        if row is None:
            raise NotFoundError("Enrolment not found.")
        return EnrolmentOut.model_validate(dict(row))

    async def remove_enrolment(
        self, ctx: AuthContext, client: ClientInfo, enrolment_id: uuid.UUID
    ) -> None:
        enrolment = await self.repo.enrolment(ctx.organization.id, enrolment_id)
        if enrolment is None:
            raise NotFoundError("Enrolment not found.")
        await self.session.delete(enrolment)
        await self._flush()
        await self._audit(
            ctx, client, "Biometric enrolment removed", "", enrolment_id, "biometric_enrolment"
        )
        await self._commit()

    # --- the device pushes punches ---------------------------------------------------------

    async def _authenticate(self, raw_key: str | None, client_ip: str | None) -> BiometricDevice:
        if raw_key:
            key_hash = hash_key(raw_key)
            await bind_device_hash(self.session, key_hash)
            device = await self.repo.device_by_key_hash(key_hash)
            if (
                device is not None
                and device.status == "active"
                and hmac.compare_digest(device.key_hash, key_hash)
            ):
                await bind_tenant(self.session, device.organization_id)
                return device
        # A wrong key counts against the caller's address, so keys cannot be guessed at speed.
        await consume(
            self.session,
            rate_key("device-bad-key", client_ip or "-"),
            [Rule(BAD_KEY_PER_MINUTE, 60)],
        )
        raise UnauthorizedError("The device key is missing, wrong or disabled.")

    async def receive(
        self, raw_key: str | None, data: DevicePunches, client_ip: str | None
    ) -> DevicePunchesOut:
        device = await self._authenticate(raw_key, client_ip)
        now = datetime.now(UTC)
        device.last_seen_at = now
        results: list[DevicePunchResult] = []
        for punch in sorted(data.punches, key=lambda p: p.punched_at):
            results.append(await self._one(device, punch, now))
        await self._commit()
        return DevicePunchesOut(results=results)

    async def _one(
        self, device: BiometricDevice, punch: DevicePunch, now: datetime
    ) -> DevicePunchResult:
        org, code, moment = device.organization_id, punch.device_user_code, punch.punched_at

        def result(outcome: PunchOutcome, message: str | None = None) -> DevicePunchResult:
            return DevicePunchResult(device_user_code=code, outcome=outcome, message=message)

        enrolment = await self.repo.enrolment_for_code(org, device.id, code)
        if enrolment is None:
            return result("unknown_user", "This user code is not enrolled on the device.")
        employee = await self.repo.employee(org, enrolment.employee_id)
        if employee is None or employee.status == "exited":
            return result("inactive_employee", "The employee has left the company.")
        if moment > now + FUTURE_SLACK:
            return result("rejected", "The punch time is in the future. Check the device clock.")
        if await self.repo.punch_exists_near(org, employee.id, moment, DUPLICATE_WINDOW_SECONDS):
            return result("duplicate")
        open_record = await self.repo.open_record(org, employee.id)
        if open_record is not None and moment < open_record.check_in_at:
            return result("rejected", "The punch is earlier than the person's open check-in.")
        if open_record is not None and moment - open_record.check_in_at > STALE_AFTER:
            open_record.check_out_at = open_record.check_in_at
            open_record.note = (f"{open_record.note} " if open_record.note else "") + STALE_NOTE
            await self._flush()
            open_record = None
        if open_record is None:
            self.session.add(
                AttendanceRecord(
                    organization_id=org,
                    employee_id=employee.id,
                    work_site_id=device.work_site_id,
                    device_id=device.id,
                    work_date=work_date_of(moment),
                    check_in_at=moment,
                    source="biometric",
                )
            )
            await self._flush()
            return result("check_in")
        if moment - open_record.check_in_at < timedelta(seconds=DUPLICATE_WINDOW_SECONDS):
            return result("duplicate")
        open_record.check_out_at = moment
        await self._flush()
        return result("check_out")
