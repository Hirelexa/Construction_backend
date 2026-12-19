"""Employee & payroll payslip enrichment, PDF rendering, and ZIP export tests."""

import io
import re
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.core.pdf import picture
from app.modules.hrms.payslip_pdf import PayslipDocument, Signatory, payslip_pdf
from tests.support import GOOD_PASSWORD
from tests.test_hrms_ops_api import BASE, create_project, sign_in
from tests.test_hrms_ops_api import client as hrms_client
from tests.test_organization_logo import PNG, png, stored

client = hrms_client


def _check_pdf(pdf: bytes) -> None:
    assert pdf.startswith(b"%PDF-")
    start = int(pdf.rsplit(b"startxref\n", 1)[1].split()[0])
    assert pdf[start : start + 4] == b"xref"
    offsets = [int(m) for m in re.findall(rb"(\d{10}) 00000 n", pdf[start:])]
    assert offsets
    for number, offset in enumerate(offsets, start=1):
        assert pdf[offset:].startswith(b"%d 0 obj" % number)


def test_payslip_pdf_layout_with_and_without_logo() -> None:
    doc = PayslipDocument(
        company="Acme Builders Pvt Ltd",
        employee_code="EMP-101",
        employee_name="Asha Rao",
        pay_month=date(2026, 12, 1),
        pay_run_status="paid",
        paid_at=datetime(2026, 12, 31, 10, 0, tzinfo=UTC),
        designation="Senior Site Engineer",
        department_name="Engineering",
        employment_type="full_time",
        joined_on=date(2025, 1, 15),
        statutory_uan="100987654321",
        pf_no="MH/BAN/00123",
        esic_no=None,
        pan_last4="987K",
        bank_name="HDFC Bank",
        bank_ifsc="HDFC0000123",
        bank_account_last4="4321",
        basic_pay=Decimal("30000.00"),
        allowances=Decimal("5000.00"),
        overtime_hours=Decimal("4.00"),
        overtime_pay=Decimal("800.00"),
        gross_pay=Decimal("35800.00"),
        unpaid_leave_days=Decimal("1.5"),
        lop_deduction=Decimal("1750.00"),
        epf_contribution=Decimal("1800.00"),
        professional_tax=Decimal("200.00"),
        other_deductions=Decimal("1000.00"),
        total_deductions=Decimal("4750.00"),
        net_pay=Decimal("31050.00"),
    )
    pdf_plain = payslip_pdf(doc, None)
    _check_pdf(pdf_plain)
    assert b"SALARY SLIP" in pdf_plain
    assert b"Asha Rao" in pdf_plain
    assert b"EMP-101" in pdf_plain
    assert b"EPF contribution" in pdf_plain
    assert b"Professional tax" in pdf_plain
    assert b"Rs. 31,050.00" in pdf_plain
    assert b"Thirty One Thousand" in pdf_plain

    logo = picture(PNG, "image/png")
    assert logo is not None
    pdf_branded = payslip_pdf(doc, logo)
    _check_pdf(pdf_branded)
    assert logo.data in pdf_branded

    # The signature is fitted to its box against the right margin, above who signed.
    sign = picture(png(400, 100), "image/png")
    assert sign is not None
    pdf_signed = payslip_pdf(doc, logo, Signatory(sign, "Ravi Kumar", "Director"))
    _check_pdf(pdf_signed)
    assert b"q 105.00 0 0 26.25 442.00 " in pdf_signed
    assert b"(Ravi Kumar, Director)" in pdf_signed
    assert b"Authorised signatory" in pdf_signed
    long = payslip_pdf(doc, None, Signatory(sign, "R" * 120, None))
    assert b"(" + b"R" * 97 + b"...)" in long


async def _invite_and_accept(
    client: AsyncClient,
    *,
    full_name: str,
    email: str,
    role_name: str,
    designation: str,
    department_id: str | None = None,
    caplog: pytest.LogCaptureFixture,
) -> tuple[dict[str, Any], str]:
    roles_res = await client.get("/api/v1/admin/module-roles", params={"module_id": "hrms"})
    assert roles_res.status_code == 200
    role = next(r for r in roles_res.json() if r["name"] == role_name)
    created = await client.post(
        f"{BASE}/employees",
        json={
            "full_name": full_name,
            "email": email,
            "designation": designation,
            "department_id": department_id,
            "joined_on": "2026-10-01",
            "bank_name": "ICICI Bank",
            "bank_ifsc": "ICIC0000456",
            "bank_account": "998877661234",
            "pan": "ABCDE1234F",
            "statutory_uan": "100112233445",
            "pf_no": "PF/HYD/007",
            "invite_module_role_id": role["id"],
        },
    )
    assert created.status_code == 201, created.text
    emp = created.json()
    token_match = re.findall(r"#token=([A-Za-z0-9_-]+)", caplog.text)
    assert token_match
    invite_token = token_match[-1]

    saved_headers = dict(client.headers)
    client.headers.pop("Authorization", None)
    client.cookies.clear()
    accepted = await client.post(
        "/api/v1/auth/accept-invite",
        json={"token": invite_token, "name": full_name, "password": GOOD_PASSWORD},
    )
    assert accepted.status_code == 200, accepted.text
    token = accepted.json()["access_token"]
    client.headers.update(saved_headers)
    return emp, token


async def test_enriched_payslips_and_pdf_zip_downloads(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await create_project(client)
    dept_res = await client.post(f"{BASE}/departments", json={"name": "Field Operations"})
    assert dept_res.status_code == 201
    dept_id = dept_res.json()["id"]

    emp_a, emp_token = await _invite_and_accept(
        client,
        full_name="Mahesh P",
        email="mahesh@acme.test",
        role_name="Employee",
        designation="Project Engineer",
        department_id=dept_id,
        caplog=caplog,
    )
    mgr_b, mgr_token = await _invite_and_accept(
        client,
        full_name="Anil Site",
        email="anil.site@acme.test",
        role_name="Site Manager",
        designation="Site Manager",
        department_id=dept_id,
        caplog=caplog,
    )

    # Set active salaries for both
    for emp, basic in ((emp_a, "30000.00"), (mgr_b, "45000.00")):
        res = await client.post(
            f"{BASE}/payroll/structures",
            json={
                "employee_id": emp["id"],
                "employee_code": emp["employee_code"],
                "employee_name": emp["full_name"],
                "basic_pay": basic,
                "allowances": "5000.00",
                "epf_contribution": "1800.00",
                "professional_tax": "200.00",
                "deductions": "1000.00",
                "overtime_hourly_rate": "200.00",
                "effective_from": "2026-11-01",
            },
        )
        assert res.status_code == 201, res.text

    run_res = await client.post(f"{BASE}/payroll/runs", json={"pay_month": "2026-11-01"})
    assert run_res.status_code == 201, run_res.text
    run_id = run_res.json()["id"]

    # Draft payslips are visible to Payroll/HR/Admin, NOT visible to self-service yet
    admin_slips = await client.get(f"{BASE}/payroll/runs/{run_id}/payslips")
    assert admin_slips.status_code == 200
    items = admin_slips.json()["items"]
    assert len(items) == 2
    mahesh_slip = next(s for s in items if s["employee_code"] == emp_a["employee_code"])
    assert mahesh_slip["pay_month"] == "2026-11-01"
    assert mahesh_slip["pay_run_status"] == "draft"
    assert mahesh_slip["designation"] == "Project Engineer"
    assert mahesh_slip["department_name"] == "Field Operations"
    assert mahesh_slip["bank_name"] == "ICICI Bank"
    assert mahesh_slip["bank_ifsc"] == "ICIC0000456"
    assert mahesh_slip["bank_account_last4"] == "1234"
    assert mahesh_slip["pan_last4"] == "234F"
    assert mahesh_slip["statutory_uan"] == "100112233445"
    assert mahesh_slip["pf_no"] == "PF/HYD/007"
    assert mahesh_slip["epf_contribution"] == "1800.00"
    assert mahesh_slip["professional_tax"] == "200.00"
    assert mahesh_slip["total_deductions"] == "3000.00"

    # Admin/HR can download individual PDF & full ZIP
    pdf_res = await client.get(f"{BASE}/payroll/runs/{run_id}/payslips/{mahesh_slip['id']}/pdf")
    assert pdf_res.status_code == 200
    assert pdf_res.headers["content-type"] == "application/pdf"
    assert f"Payslip-{emp_a['employee_code']}-2026-11.pdf" in pdf_res.headers["content-disposition"]
    _check_pdf(pdf_res.content)

    zip_res = await client.get(f"{BASE}/payroll/runs/{run_id}/payslips/zip")
    assert zip_res.status_code == 200
    assert zip_res.headers["content-type"] == "application/zip"
    assert "Payslips-2026-11.zip" in zip_res.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(zip_res.content)) as zf:
        names = set(zf.namelist())
        assert f"Payslip-{emp_a['employee_code']}-2026-11.pdf" in names
        assert f"Payslip-{mgr_b['employee_code']}-2026-11.pdf" in names
        _check_pdf(zf.read(f"Payslip-{emp_a['employee_code']}-2026-11.pdf"))

    # Draft run must still be hidden on /me/payslips
    admin_headers = dict(client.headers)
    client.headers.update({"Authorization": f"Bearer {emp_token}"})
    assert (await client.get(f"{BASE}/me/payslips")).json()["total"] == 0
    assert (await client.get(f"{BASE}/me/payslips/{mahesh_slip['id']}/pdf")).status_code == 404

    # Approve and mark paid -> self-service reveals enriched payslips + PDF download
    client.headers.update(admin_headers)
    assert (
        await client.patch(f"{BASE}/payroll/runs/{run_id}", json={"status": "approved"})
    ).status_code == 200
    assert (
        await client.patch(f"{BASE}/payroll/runs/{run_id}", json={"status": "paid"})
    ).status_code == 200

    # Employee can view & download own payslip, cannot download Site Manager's
    client.headers.update({"Authorization": f"Bearer {emp_token}"})
    my_slips = await client.get(f"{BASE}/me/payslips")
    assert my_slips.status_code == 200
    assert my_slips.json()["total"] == 1
    my_slip = my_slips.json()["items"][0]
    assert my_slip["pay_run_status"] == "paid"
    assert my_slip["paid_at"] is not None
    assert my_slip["designation"] == "Project Engineer"
    assert my_slip["epf_contribution"] == "1800.00"
    assert my_slip["professional_tax"] == "200.00"
    assert my_slip["total_deductions"] == "3000.00"

    my_pdf = await client.get(f"{BASE}/me/payslips/{my_slip['id']}/pdf")
    assert my_pdf.status_code == 200
    assert my_pdf.headers["content-type"] == "application/pdf"
    _check_pdf(my_pdf.content)

    # Cross-employee guard
    mgr_slip = next(s for s in items if s["employee_code"] == mgr_b["employee_code"])
    assert (await client.get(f"{BASE}/me/payslips/{mgr_slip['id']}")).status_code == 404
    assert (await client.get(f"{BASE}/me/payslips/{mgr_slip['id']}/pdf")).status_code == 404

    # Site Manager can also view & download their own payslip
    client.headers.update({"Authorization": f"Bearer {mgr_token}"})
    mgr_me = await client.get(f"{BASE}/me/payslips")
    assert mgr_me.status_code == 200
    assert mgr_me.json()["total"] == 1
    assert mgr_me.json()["items"][0]["employee_code"] == mgr_b["employee_code"]
    mgr_pdf = await client.get(f"{BASE}/me/payslips/{mgr_slip['id']}/pdf")
    assert mgr_pdf.status_code == 200
    _check_pdf(mgr_pdf.content)

    # Viewer (hrms:view only, without payroll or own-payslip permissions) gets 403
    client.headers.update(await sign_in(client, "viewer@acme.test"))
    assert (await client.get(f"{BASE}/me/payslips")).status_code == 403
    assert (
        await client.get(f"{BASE}/payroll/runs/{run_id}/payslips/{my_slip['id']}/pdf")
    ).status_code == 403
    assert (await client.get(f"{BASE}/payroll/runs/{run_id}/payslips/zip")).status_code == 403

    # Other tenant gets 404 on admin download endpoints
    client.headers.update(await sign_in(client, "admin@beta.test"))
    assert (
        await client.get(f"{BASE}/payroll/runs/{run_id}/payslips/{my_slip['id']}/pdf")
    ).status_code == 404
    assert (await client.get(f"{BASE}/payroll/runs/{run_id}/payslips/zip")).status_code == 404


async def test_payslips_carry_the_signature(
    client: AsyncClient, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    app = client._transport.app  # type: ignore[attr-defined]
    assert isinstance(app, FastAPI)
    app.state.settings = app.state.settings.model_copy(update={"storage_dir": str(tmp_path)})
    admin = dict(client.headers)

    employee, employee_token = await _invite_and_accept(
        client,
        full_name="Mahesh P",
        email="mahesh@acme.test",
        role_name="Employee",
        designation="Project Engineer",
        caplog=caplog,
    )
    structure = await client.post(
        f"{BASE}/payroll/structures",
        json={
            "employee_id": employee["id"],
            "employee_code": employee["employee_code"],
            "employee_name": employee["full_name"],
            "basic_pay": "30000.00",
            "effective_from": "2026-11-01",
        },
    )
    assert structure.status_code == 201, structure.text
    run = await client.post(f"{BASE}/payroll/runs", json={"pay_month": "2026-11-01"})
    assert run.status_code == 201, run.text
    run_url = f"{BASE}/payroll/runs/{run.json()['id']}"
    slip_id = (await client.get(f"{run_url}/payslips")).json()["items"][0]["id"]
    who = b"(Ravi Kumar, Director)"

    async def pdf(url: str, **params: str) -> bytes:
        response = await client.get(url, params=params)
        assert response.status_code == 200, response.text
        _check_pdf(response.content)
        return response.content

    async def zipped(**params: str) -> bytes:
        response = await client.get(f"{run_url}/payslips/zip", params=params)
        assert response.status_code == 200, response.text
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            return archive.read(archive.namelist()[0])

    # No signature yet: the payslip is still made.
    assert (await client.get(f"{BASE}/payroll/signatory")).json() is None
    assert who not in await pdf(f"{run_url}/payslips/{slip_id}/pdf")

    saved = await client.put(
        "/api/v1/organization/signature",
        data={"name": "Ravi Kumar", "title": "Director"},
        files={"file": ("sign.png", PNG, "image/png")},
    )
    assert saved.status_code == 204, saved.text
    signatory = await client.get(f"{BASE}/payroll/signatory")
    assert signatory.json() == {"name": "Ravi Kumar", "title": "Director"}

    # A draft is signed too, unless asked not to be.
    assert who in await pdf(f"{run_url}/payslips/{slip_id}/pdf")
    assert who in await zipped()
    assert who not in await pdf(f"{run_url}/payslips/{slip_id}/pdf", signed="false")
    assert who not in await zipped(signed="false")

    assert (await client.patch(run_url, json={"status": "approved"})).status_code == 200
    assert who in await pdf(f"{run_url}/payslips/{slip_id}/pdf")
    assert who in await zipped()
    assert who not in await pdf(f"{run_url}/payslips/{slip_id}/pdf", signed="false")
    assert who not in await zipped(signed="false")

    # The employee's own copy is signed, but who signs is only told to payroll.
    client.headers.update({"Authorization": f"Bearer {employee_token}"})
    assert who in await pdf(f"{BASE}/me/payslips/{slip_id}/pdf")
    assert (await client.get(f"{BASE}/payroll/signatory")).status_code == 403

    # Another organization does not see it.
    client.headers.update(admin)
    client.headers.update(await sign_in(client, "admin@beta.test"))
    assert (await client.get(f"{BASE}/payroll/signatory")).json() is None

    # The file is gone: the payslip is made without it.
    client.headers.update(admin)
    for path in stored(tmp_path):
        path.unlink()
    assert who not in await pdf(f"{run_url}/payslips/{slip_id}/pdf")
