"""A worker's mobile is a country code and exactly 10 digits; an Aadhaar number is exactly 12."""

import uuid

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.service import IdentityService
from app.modules.hrms.workforce_schemas import WorkerCreate, checked_id_number, worker_mobile
from tests.conftest import AppRole
from tests.hrms_support import WF, build_world, make_client, post, sign_in


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    return await make_client(request.param, client, session, app_role, identity)


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        ("9876543210", "+919876543210"),
        ("+91 98765 43210", "+919876543210"),
        ("+971-50-1234-5678", "+9715012345678"),
        ("+1 (415) 555-0100", "+14155550100"),
    ],
)
def test_a_mobile_keeps_its_country_code(raw: str, stored: str) -> None:
    assert worker_mobile(raw) == stored


@pytest.mark.parametrize(
    "raw",
    ["987654321", "98765432101", "+91 987654321", "9" * 40, "+0 9876543210", "+1234 9876543210"],
)
def test_a_mobile_must_be_ten_digits(raw: str) -> None:
    with pytest.raises(ValueError, match="10 digit"):
        worker_mobile(raw)


def test_an_aadhaar_number_is_twelve_digits() -> None:
    assert checked_id_number("aadhaar", "1234 5678 9012") == "123456789012"
    assert checked_id_number("passport", "N1234567") == "N1234567"
    assert checked_id_number(None, None) is None
    for bad in ("12345678901", "1234567890123", "1234-5678-9012", "12345678901A"):
        with pytest.raises(ValueError, match="12 digits"):
            checked_id_number("aadhaar", bad)
    base = {"contractor_id": str(uuid.uuid4()), "full_name": "A", "trade_id": str(uuid.uuid4())}
    with pytest.raises(ValidationError):
        WorkerCreate(**base, id_type="aadhaar", id_number="1" * 22)


async def test_the_api_stores_the_full_number_and_refuses_bad_ones(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    # The world's worker was registered with a bare 10 digit number.
    assert world.worker["mobile"] == "+919876543210"
    base = {
        "contractor_id": world.contractor["id"],
        "full_name": "Arjun",
        "trade_id": world.trade["id"],
    }
    await post(client, f"{WF}/workers", {**base, "mobile": "9" * 40}, 422)
    await post(client, f"{WF}/workers", {**base, "mobile": "98765"}, 422)
    # The same phone written with its country code is the same worker.
    await post(client, f"{WF}/workers", {**base, "mobile": "+91 98765 43210"}, 409)
    await post(
        client,
        f"{WF}/workers",
        {**base, "mobile": "9123456780", "id_type": "aadhaar", "id_number": "1" * 22},
        422,
    )
    arjun = await post(
        client,
        f"{WF}/workers",
        {
            **base,
            "mobile": "+971 5012345678",
            "id_type": "aadhaar",
            "id_number": "1234 5678 9012",
        },
    )
    assert arjun["mobile"] == "+9715012345678"
    changed = await client.patch(f"{WF}/workers/{arjun['id']}", json={"mobile": "12345"})
    assert changed.status_code == 422


async def test_a_document_must_be_one_of_the_known_types(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    url = f"{WF}/workers/{world.worker['id']}/documents"
    await post(client, url, {"document_type": "wewewe"}, 422)
    added = await post(client, url, {"document_type": "Medical fitness", "document_number": "MF-1"})
    assert added["document_type"] == "Medical fitness"


async def test_hr_deletes_only_a_rejected_document(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    docs = f"{WF}/workers/{world.worker['id']}/documents"
    wrong = await post(client, docs, {"document_type": "Identity proof", "document_number": "X"})
    kept = await post(client, docs, {"document_type": "Address proof"})
    # Still pending: HR has not decided it.
    assert (await client.delete(f"{docs}/{wrong['id']}")).status_code == 409
    await post(client, f"{docs}/{wrong['id']}/decision", {"approve": False}, 200)
    await post(client, f"{docs}/{kept['id']}/decision", {"approve": True}, 200)
    # A verified document is the worker's record.
    assert (await client.delete(f"{docs}/{kept['id']}")).status_code == 409
    assert (await client.delete(f"{docs}/{wrong['id']}")).status_code == 204
    assert (await client.delete(f"{docs}/{wrong['id']}")).status_code == 404
    listed = (await client.get(docs)).json()
    assert [d["document_type"] for d in listed] == ["Address proof"]
    # With the rejected one gone, the worker's documents are compliant again.
    worker = (await client.get(f"{WF}/workers/{world.worker['id']}")).json()
    assert worker["compliance_status"] == "compliant"
    # A site manager cannot delete documents.
    rejected = await post(client, docs, {"document_type": "Insurance"})
    await post(client, f"{docs}/{rejected['id']}/decision", {"approve": False}, 200)
    client.headers.clear()
    client.headers.update(await sign_in(client, "manager@acme.test"))
    assert (await client.delete(f"{docs}/{rejected['id']}")).status_code == 403


async def test_workers_are_found_by_name_code_or_mobile(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    code = world.worker["worker_code"]

    async def found(q: str) -> list[str]:
        response = await client.get(f"{WF}/workers", params={"q": q})
        assert response.status_code == 200, response.text
        return [w["worker_code"] for w in response.json()["items"]]

    assert await found("ravi") == [code]
    assert await found(code.lower()) == [code]
    assert await found("98765 43210") == [code]
    assert await found("+91-98765") == [code]
    assert await found("nobody") == []
    # A worker code is matched as a code, not as the digits of someone's mobile.
    other = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Venkat",
            "trade_id": world.trade["id"],
            "mobile": f"9100{code[-6:]}",
        },
    )
    assert await found(code) == [code]
    assert await found(other["mobile"][-8:]) == [other["worker_code"]]
    # Too few digits to mean a phone number.
    assert await found("987") == []
