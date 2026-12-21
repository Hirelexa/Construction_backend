"""Helpers for the sales, collections and cash flow planning tests (Bonsai SP-CF v1)."""

import uuid
from datetime import date
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests.conftest import AppRole

ADMIN, PM, SALES, VIEWER = fs.ADMIN, fs.PM, fs.SALES, fs.VIEWER
call, ok = fs.call, fs.ok


def first_of_month(today: date, add: int = 0) -> date:
    index = today.year * 12 + today.month - 1 + add
    return date(index // 12, index % 12 + 1, 1)


def key() -> dict[str, str]:
    return {"Idempotency-Key": uuid.uuid4().hex}


async def user_id(session: AsyncSession, app_role: AppRole, email: str) -> str:
    from tests import test_inventory_api as inv

    async with inv.tamper(session, app_role):
        return str(
            await session.scalar(
                text(
                    "select u.id::text from users u join accounts a on a.id = u.account_id "
                    "where a.email = :e"
                ),
                {"e": email},
            )
        )


async def payment_plan(api: AsyncClient, fin: fs.Fin, *, stage_on: date) -> dict[str, Any]:
    """Booking 10%, agreement 10% a month later, a construction stage of 25% and the rest."""
    body = {
        "name": "Construction linked",
        "is_default": True,
        "milestones": [
            {"name": "Booking", "percent": "10", "trigger": "on_booking", "due_in_days": 0},
            {"name": "Agreement", "percent": "10", "trigger": "on_agreement", "due_in_days": 30},
            {
                "name": "Plinth",
                "percent": "25",
                "trigger": "on_stage",
                "due_in_days": 7,
                "expected_on": str(stage_on),
            },
            {"name": "Possession", "percent": "55", "trigger": "on_registration", "due_in_days": 7},
        ],
    }
    return dict(
        await ok(await call(api, "POST", fin.path("/payment-plans"), ADMIN, json=body), 201)
    )


def minimal_xlsx(rows: list[list[str]], *, formula: str | None = None) -> bytes:
    """A real workbook with one sheet of text cells (and optionally one formula), built by hand."""
    import io
    import zipfile
    from xml.sax.saxutils import escape

    strings: list[str] = []
    sheet_rows = []
    for r, row in enumerate(rows, start=1):
        cells = []
        for col, value in enumerate(row):
            ref = f"{chr(65 + col)}{r}"
            if value.startswith("="):
                cells.append(f'<c r="{ref}"><f>{escape(value[1:])}</f><v>0</v></c>')
                continue
            if value.replace(".", "", 1).isdigit():
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
                continue
            strings.append(value)
            cells.append(f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>')
        sheet_rows.append(f'<row r="{r}">{"".join(cells)}</row>')
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
            'content-types"><Default Extension="xml" ContentType="application/xml"/></Types>',
        )
        z.writestr(
            "xl/workbook.xml",
            f'<?xml version="1.0"?><workbook xmlns="{ns}" xmlns:r="http://schemas.openxmlformats.'
            'org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" sheetId="1" '
            'r:id="rId1"/></sheets></workbook>',
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/'
            '2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        z.writestr(
            "xl/sharedStrings.xml",
            f'<?xml version="1.0"?><sst xmlns="{ns}">'
            + "".join(f"<si><t>{escape(s)}</t></si>" for s in strings)
            + "</sst>",
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            f'<?xml version="1.0"?><worksheet xmlns="{ns}"><sheetData>{"".join(sheet_rows)}'
            "</sheetData></worksheet>",
        )
    _ = formula
    return buffer.getvalue()


async def approval_workflow(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    fin: fs.Fin,
    subject: str,
    approver_email: str,
) -> None:
    """A one-level workflow for ``subject`` whose approver role is held by ``approver_email``."""
    from tests import test_inventory_api as inv

    approver = await user_id(session, app_role, approver_email)
    role, employee = str(uuid.uuid4()), str(uuid.uuid4())
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "insert into team_roles (id, organization_id, project_id, name) values (:i, :o, :p, :n)"
            ),
            {"i": role, "o": fin.org, "p": fin.project, "n": f"{subject} approver"},
        )
        known = await session.scalar(
            text("select id::text from employees where user_id = :u"), {"u": approver}
        )
        if known:
            employee = str(known)
        else:
            await session.execute(
                text(
                    "insert into employees (id, organization_id, employee_code, user_id, full_name, joined_on)"
                    " values (:i, :o, :c, :u, 'Approver', current_date)"
                ),
                {"i": employee, "o": fin.org, "c": f"E{employee[:6]}", "u": approver},
            )
        await session.execute(
            text(
                "insert into team_members (id, organization_id, project_id, number, role_id, employee_id,"
                " allocation_percent, status) values (gen_random_uuid(), :o, :p, (select coalesce(max(number), 0) + 1 from team_members where project_id = :p), :r, :e, 100, 'active')"
            ),
            {"o": fin.org, "p": fin.project, "r": role, "e": employee},
        )
    flow = await ok(
        await call(
            api,
            "POST",
            f"/projects/{fin.project}/approval-workflows",
            ADMIN,
            json={"name": f"{subject} flow", "subject_type": subject, "status": "draft"},
        ),
        201,
    )
    await ok(
        await call(
            api,
            "POST",
            f"/projects/{fin.project}/approval-levels",
            ADMIN,
            json={
                "workflow_id": flow["id"],
                "level_order": 1,
                "name": "Checker",
                "approver_role_id": role,
            },
        ),
        201,
    )
    await ok(
        await call(
            api,
            "PUT",
            f"/projects/{fin.project}/approval-workflows/{flow['id']}",
            ADMIN,
            json={"name": f"{subject} flow", "subject_type": subject, "status": "active"},
        )
    )
