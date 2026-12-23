# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Debt evidence is only usable after a real content scan: pending, clean, infected, retried after a
scanner failure, and authorized on every download. No trust-everything scanner is used here."""

import contextlib
import io
import uuid
from collections.abc import AsyncIterator
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.files import LocalSignatureScanner
from app.core.storage import document_storage
from app.modules.planhub.files import scan_pending
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, SALES, VIEWER, call, key
from tests.test_fpna_financing_recon import event
from tests.test_fpna_treasury_api import terms

PDF = b"%PDF-1.4\n%test\n"
EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$" + b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


class Down:
    async def is_clean(self, chunks: AsyncIterator[bytes]) -> bool:
        raise ConnectionError("scanner unreachable")


async def scan(session: AsyncSession, app_role: AppRole, scanner: Any) -> dict[str, int]:
    async with inv.tamper(session, app_role):
        return await scan_pending(session, document_storage(get_settings()), scanner)


async def upload(api: AsyncClient, fin: Any, facility: str, body: bytes) -> str:
    made = await call(
        api, "POST", fp.path(fin, f"/facilities/{facility}/evidence"), ADMIN, headers=key(),
        files={"file": ("sanction.pdf", io.BytesIO(PDF + body + uuid.uuid4().bytes), "application/pdf")},
    )  # fmt: skip
    assert made.status_code == 201, made.text
    return str(made.json()["document_id"])


async def test_evidence_waits_for_a_real_scan_and_infected_files_are_never_usable(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    fac = await fp.post(
        api,
        fin,
        "/facilities",
        ADMIN,
        terms(ids, sanctioned="5000000.00", rate="0.100000", term=24),
        201,
    )
    fac = await fp.decide(api, ids, "/facilities", fac, ("submit", "approve", "activate"))
    good, bad = await upload(api, fin, fac["id"], b"ok"), await upload(api, fin, fac["id"], EICAR)
    download = f"/planning-files/{good}/download"

    # pending: it cannot back a record and cannot be downloaded yet
    pending = await call(
        api, "POST", fp.path(fin, f"/facilities/{fac['id']}/events"), ADMIN, headers=key(),
        json={
            "expected_version": fac["version"], "kind": "draw", "on": str(fp.TODAY),
            "principal": "100000.00", "interest": "0.00", "fees": "0.00", "reference": "R-1",
            "evidence_id": good, "reason": "x",
        },
    )  # fmt: skip
    assert pending.status_code in (409, 422)
    assert (await call(api, "GET", fin.path(download), ADMIN)).status_code == 409

    # the scanner is down: nothing is decided, and the files stay pending for the next pass
    with contextlib.suppress(ConnectionError):
        await scan(session, app_role, Down())
    async with inv.tamper(session, app_role):
        assert (
            await session.scalar(
                text("select count(*) from planning_files where scan_status = 'pending'")
            )
        ) == 2

    counts = await scan(session, app_role, LocalSignatureScanner())  # the retry
    assert counts["clean"] == 1
    assert counts["infected"] == 1

    # clean: usable, and downloaded only with the right grant
    ok = await event(api, ids, fac, good)
    assert ok["status"] == "approved"
    assert (await call(api, "GET", fin.path(download), ADMIN)).status_code == 200
    assert (await call(api, "GET", fin.path(download), VIEWER)).status_code == 403  # not granted
    assert (await call(api, "GET", fin.path(download), SALES)).status_code == 403

    # infected: quarantined, refused as evidence, never downloadable
    fac = await fp.get(api, fin, f"/facilities/{fac['id']}", ADMIN)
    refused = await call(
        api, "POST", fp.path(fin, f"/facilities/{fac['id']}/events"), ADMIN, headers=key(),
        json={
            "expected_version": fac["version"], "kind": "draw", "on": str(fp.TODAY),
            "principal": "1000.00", "interest": "0.00", "fees": "0.00", "reference": "R-2",
            "evidence_id": bad, "reason": "x",
        },
    )  # fmt: skip
    assert refused.status_code in (409, 422)
    quarantined = await call(api, "GET", fin.path(f"/planning-files/{bad}/download"), ADMIN)
    assert quarantined.status_code == 409
    assert "quarantined" in quarantined.text
