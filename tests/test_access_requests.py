"""Access requests: the public form, and the platform team's review (approve or reject).

Each test runs as the superuser and as a plain role, where row level security really applies.
"""

import hashlib
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenancy import clear_bindings
from app.modules.auth.models import AccessRequest, AuditLog, Organization
from tests.conftest import AppRole
from tests.test_flows_api import (
    ORIGIN,
    STRONG,
    SUPPORT,
    SUPPORT_KEY,
    Outbox,
    accept,
    register,
    sign_in,
    superuser,
)

FORM = "/api/v1/access-requests"
REVIEW = "/internal/v1/access-requests"
NOTIFY = "platform@construction-os.test"
ASKER = "olivia@acme.test"


@pytest.fixture
def outbox() -> Outbox:
    return Outbox()


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    outbox: Outbox,
) -> AsyncClient:
    app = client._transport.app  # type: ignore[attr-defined]
    assert isinstance(app, FastAPI)
    app.state.email_sender = outbox
    digest = hashlib.sha256(SUPPORT_KEY.encode()).hexdigest()
    app.state.settings = app.state.settings.model_copy(
        update={
            "support_key_hashes": [SecretStr(f"ops:{digest}")],
            "cors_origins": [ORIGIN],
            "support_notify_email": NOTIFY,
        }
    )
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


def payload(**overrides: Any) -> dict[str, Any]:
    return {
        "company_name": "Acme Builders",
        "contact_name": "Olivia Owner",
        "email": ASKER,
        "phone": "+91 98765 43210",
        "message": "We run three sites in Hyderabad.",
        **overrides,
    }


async def ask(api: AsyncClient, **overrides: Any) -> Response:
    return await api.post(FORM, json=payload(**overrides))


async def request_id(api: AsyncClient, status: str = "pending") -> str:
    rows = (await api.get(REVIEW, params={"status": status}, headers=SUPPORT)).json()
    return str(rows[-1]["id"])


# --- the public form -------------------------------------------------------------------------------


async def test_a_request_is_recorded_and_both_sides_are_told(
    api: AsyncClient, outbox: Outbox, session: AsyncSession
) -> None:
    response = await ask(api)
    assert response.status_code == 202
    assert "review your request" in response.json()["detail"]

    assert sorted(e.to for e in outbox.sent) == sorted([ASKER, NOTIFY])
    thanks = next(e for e in outbox.sent if e.to == ASKER)
    assert "Acme Builders" in thanks.text
    notice = next(e for e in outbox.sent if e.to == NOTIFY)
    assert "approve-request" in notice.text
    # Neither message holds a link or a token: nothing exists to sign in to yet.
    assert all("token=" not in e.text for e in outbox.sent)

    rows = (await session.scalars(select(AccessRequest))).all()
    assert [(r.company_name, r.email, r.status) for r in rows] == [
        ("Acme Builders", ASKER, "pending")
    ]


async def test_the_notice_is_optional(api: AsyncClient, outbox: Outbox) -> None:
    app = api._transport.app  # type: ignore[attr-defined]
    app.state.settings = app.state.settings.model_copy(update={"support_notify_email": ""})
    assert (await ask(api)).status_code == 202
    assert [e.to for e in outbox.sent] == [ASKER]


async def test_asking_twice_while_pending_stores_one_request_and_sends_one_email(
    api: AsyncClient, outbox: Outbox, session: AsyncSession
) -> None:
    first = await ask(api)
    sent = len(outbox.sent)
    second = await ask(api, company_name="Acme Builders Pvt Ltd")
    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()  # the form cannot be used to probe
    assert len(outbox.sent) == sent
    assert len((await session.scalars(select(AccessRequest))).all()) == 1


async def test_the_answer_is_the_same_for_an_address_that_already_has_an_account(
    api: AsyncClient, outbox: Outbox
) -> None:
    assert (await register(api)).status_code == 201
    outbox.sent.clear()
    response = await ask(api, email="owner@acme.test")  # the registered administrator's address
    assert response.status_code == 202
    assert "review your request" in response.json()["detail"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"company_name": "A"},
        {"company_name": ""},
        {"contact_name": "   "},
        {"email": "not-an-email"},
        {"phone": "call me maybe"},
        {"phone": "12"},
        {"message": "x" * 1001},
        {"organization_id": str(uuid.uuid4())},
        {"status": "approved"},
    ],
)
async def test_the_form_is_validated(api: AsyncClient, overrides: dict[str, Any]) -> None:
    response = await ask(api, **overrides)
    assert response.status_code == 422
    assert response.json()["error"]["code"] in {"validation_error", "unprocessable"}


async def test_phone_and_message_are_optional(api: AsyncClient, session: AsyncSession) -> None:
    body = payload()
    del body["phone"], body["message"]
    assert (await api.post(FORM, json=body)).status_code == 202
    row = (await session.scalars(select(AccessRequest))).one()
    assert row.phone is None
    assert row.message is None


async def test_the_form_is_throttled_per_address(api: AsyncClient) -> None:
    codes = [(await ask(api, email=f"person{n}@acme.test")).status_code for n in range(7)]
    assert codes[:5] == [202] * 5
    assert codes[5:] == [429, 429]


async def test_one_email_cannot_keep_asking(api: AsyncClient) -> None:
    codes = []
    for _ in range(4):
        codes.append((await ask(api)).status_code)
    assert codes == [202, 202, 202, 429]


# --- the platform team ---------------------------------------------------------------------------


async def test_the_review_endpoints_need_the_support_key(api: AsyncClient) -> None:
    await ask(api)
    some = str(uuid.uuid4())
    for method, path in (
        ("GET", REVIEW),
        ("POST", f"{REVIEW}/{some}/approve"),
        ("POST", f"{REVIEW}/{some}/reject"),
    ):
        none = await api.request(method, path, json={} if method == "POST" else None)
        wrong = await api.request(method, path, headers={"X-Support-Key": "x" * 30}, json={})
        assert none.status_code == wrong.status_code == 401, path
        assert none.json()["error"]["code"] == "invalid_support_key"


async def test_pending_requests_are_listed_for_review(api: AsyncClient) -> None:
    await ask(api)
    await ask(api, email="second@beta.test", company_name="Beta Builders")
    rows = (await api.get(REVIEW, headers=SUPPORT)).json()
    assert [r["company_name"] for r in rows] == ["Acme Builders", "Beta Builders"]
    first = rows[0]
    assert first["status"] == "pending"
    assert first["email"] == ASKER
    assert first["organization_id"] is None
    assert (await api.get(REVIEW, params={"status": "approved"}, headers=SUPPORT)).json() == []
    assert (
        await api.get(REVIEW, params={"status": "nonsense"}, headers=SUPPORT)
    ).status_code == 422
    assert (await api.get(REVIEW, params={"limit": 1}, headers=SUPPORT)).json()[0]["id"] == first[
        "id"
    ]
    assert len((await api.get(REVIEW, params={"limit": 1}, headers=SUPPORT)).json()) == 1


async def test_approving_creates_the_organization_and_invites_the_requester(
    api: AsyncClient, outbox: Outbox, session: AsyncSession
) -> None:
    await ask(api)
    outbox.sent.clear()
    rid = await request_id(api)

    response = await api.post(f"{REVIEW}/{rid}/approve", headers=SUPPORT)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "approved"
    assert body["reviewed_by"] == "ops"
    assert body["organization_id"]

    # One invitation, to the person who asked, naming the company they asked for.
    assert [e.to for e in outbox.sent] == [ASKER]
    assert "Acme Builders" in outbox.sent[0].subject
    assert "Organization admin" in outbox.sent[0].text

    # ... which they accept, and then sign in as the organization's Administrator.
    accepted = await accept(api, outbox.token(), name="Olivia Owner")
    assert accepted.status_code == 200
    assert accepted.json()["user"]["organization"]["name"] == "Acme Builders"
    assert accepted.json()["user"]["role"]["name"] == "Administrator"
    assert (await sign_in(api, ASKER, STRONG)).status_code == 200

    org = (
        await session.scalars(select(Organization).where(Organization.name == "Acme Builders"))
    ).one()
    assert str(org.id) == body["organization_id"]


async def test_approving_twice_is_refused(api: AsyncClient, outbox: Outbox) -> None:
    await ask(api)
    rid = await request_id(api)
    assert (await api.post(f"{REVIEW}/{rid}/approve", headers=SUPPORT)).status_code == 200
    sent = len(outbox.sent)
    again = await api.post(f"{REVIEW}/{rid}/approve", headers=SUPPORT)
    assert again.status_code == 409
    assert "already approved" in again.json()["error"]["message"]
    assert len(outbox.sent) == sent  # no second invitation


async def test_an_address_that_became_a_user_in_the_meantime_cannot_be_approved(
    api: AsyncClient, outbox: Outbox, session: AsyncSession
) -> None:
    await ask(api, email="owner@acme.test")
    rid = await request_id(api)
    assert (await register(api)).status_code == 201  # support registered that address another way
    assert (await accept(api, outbox.token())).status_code == 200

    response = await api.post(f"{REVIEW}/{rid}/approve", headers=SUPPORT)
    assert response.status_code == 409
    row = await session.get(AccessRequest, uuid.UUID(rid))
    assert row is not None
    assert row.status == "pending"  # nothing half-done: it can still be rejected


async def test_rejecting_records_the_reason_and_is_final(
    api: AsyncClient, outbox: Outbox, session: AsyncSession, app_role: AppRole
) -> None:
    await ask(api)
    outbox.sent.clear()
    rid = await request_id(api)
    response = await api.post(
        f"{REVIEW}/{rid}/reject", json={"reason": "Could not verify the company"}, headers=SUPPORT
    )
    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert response.json()["reject_reason"] == "Could not verify the company"
    assert outbox.sent == []  # no organization, no invitation, no email

    assert (await api.post(f"{REVIEW}/{rid}/approve", headers=SUPPORT)).status_code == 409
    assert (await api.post(f"{REVIEW}/{rid}/reject", json={}, headers=SUPPORT)).status_code == 409
    assert (await session.scalars(select(Organization))).all() == []

    async with superuser(session, app_role):  # organization-less rows are invisible to tenants
        entry = (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "Rejected access request")
            )
        ).one()
    assert entry.actor_label == "support:ops"
    assert entry.organization_id is None


async def test_a_rejected_company_may_ask_again(api: AsyncClient) -> None:
    await ask(api)
    rid = await request_id(api)
    await api.post(f"{REVIEW}/{rid}/reject", json={}, headers=SUPPORT)
    assert (await ask(api)).status_code == 202
    pending = (await api.get(REVIEW, headers=SUPPORT)).json()
    assert [r["id"] for r in pending] != [rid]
    assert len(pending) == 1
    rejected = (await api.get(REVIEW, params={"status": "rejected"}, headers=SUPPORT)).json()
    assert [r["id"] for r in rejected] == [rid]


async def test_an_unknown_request_is_not_found(api: AsyncClient) -> None:
    missing = uuid.uuid4()
    assert (await api.post(f"{REVIEW}/{missing}/approve", headers=SUPPORT)).status_code == 404
    assert (
        await api.post(f"{REVIEW}/{missing}/reject", json={}, headers=SUPPORT)
    ).status_code == 404
    assert (await api.post(f"{REVIEW}/not-a-uuid/approve", headers=SUPPORT)).status_code == 422


async def test_the_reject_reason_is_validated(api: AsyncClient) -> None:
    await ask(api)
    rid = await request_id(api)
    for bad in ({"reason": "x" * 501}, {"reason": "   "}, {"surprise": 1}):
        assert (
            await api.post(f"{REVIEW}/{rid}/reject", json=bad, headers=SUPPORT)
        ).status_code == 422


async def test_the_review_endpoints_are_hidden_from_the_api_docs(api: AsyncClient) -> None:
    paths = (await api.get("/openapi.json")).json()["paths"]
    assert "/api/v1/access-requests" in paths
    assert not [p for p in paths if p.startswith("/internal")]
