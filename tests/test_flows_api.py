"""Support registration, invitations, password reset/change and sessions, over HTTP.

Each test runs twice: as the (superuser) test database user and as a plain role, where row level
security really applies, which is how the app runs in production.
"""

import hashlib
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.mailer import Email
from app.db.tenancy import clear_bindings
from app.modules.auth.models import AuditLog, Invitation, Organization, User
from tests.conftest import AppRole

SUPPORT_KEY = "test-support-key-0123456789"
SUPPORT = {"X-Support-Key": SUPPORT_KEY}
REGISTER = "/internal/v1/organizations"
ADMIN_EMAIL = "owner@acme.test"
STRONG = "correct horse battery staple"
NEW_STRONG = "another long passphrase 2026"
CSRF = {"X-Requested-With": "construction-web"}
ORIGIN = "http://app.test"


class Outbox:
    """Stands in for the email provider and keeps what would have been sent."""

    def __init__(self) -> None:
        self.sent: list[Email] = []

    async def send(self, email: Email) -> None:
        self.sent.append(email)

    def token(self, index: int = -1) -> str:
        found = re.search(r"#token=([A-Za-z0-9_-]+)", self.sent[index].text)
        assert found, "no link in the email"
        return found.group(1)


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
        update={"support_key_hashes": [SecretStr(f"ops:{digest}")], "cors_origins": [ORIGIN]}
    )
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


@asynccontextmanager
async def superuser(session: AsyncSession, app_role: AppRole) -> AsyncIterator[None]:
    """Run a block as the superuser (to read or tamper with rows), then go back."""
    await app_role.off()
    await clear_bindings(session)
    try:
        yield
    except BaseException:
        # If the block left the transaction aborted, switching back fails too ("current
        # transaction is aborted"); report the block's own error instead of that one.
        with suppress(DBAPIError):
            await app_role.on()
        raise
    await app_role.on()


def body_without_id(response: Response) -> dict[str, object]:
    data = response.json()
    data["error"].pop("request_id", None)
    return data  # type: ignore[no-any-return]


async def register(
    api: AsyncClient,
    *,
    key: str = "idem-key-0001",
    name: str = "Acme Builders",
    email: str = ADMIN_EMAIL,
    headers: dict[str, str] | None = None,
) -> Response:
    return await api.post(
        REGISTER,
        json={"name": name, "admin_name": "Olivia Owner", "admin_email": email},
        headers={**SUPPORT, "Idempotency-Key": key, **(headers or {})},
    )


async def accept(api: AsyncClient, token: str, password: str = STRONG, **extra: str) -> Response:
    api.cookies.clear()
    return await api.post(
        "/api/v1/auth/accept-invite", json={"token": token, "password": password, **extra}
    )


async def sign_in(api: AsyncClient, email: str, password: str) -> Response:
    api.cookies.clear()
    return await api.post("/api/v1/auth/login", json={"email": email, "password": password})


def cookie_of(response: Response) -> str:
    value = next(
        v for v in response.headers.get_list("set-cookie") if v.startswith("refresh_token=")
    )
    return value.split(";", 1)[0].split("=", 1)[1]


async def me(api: AsyncClient, token: str) -> Response:
    api.cookies.clear()
    return await api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})


async def onboard(api: AsyncClient, outbox: Outbox) -> Response:
    """Register an organization and accept the Administrator's invitation."""
    assert (await register(api)).status_code == 201
    return await accept(api, outbox.token())


# --- support registration ---------------------------------------------------------------------


async def test_the_support_endpoint_does_not_exist_until_a_key_is_configured(
    api: AsyncClient,
) -> None:
    app = api._transport.app  # type: ignore[attr-defined]
    app.state.settings = app.state.settings.model_copy(update={"support_key_hashes": []})
    assert (await register(api)).status_code == 404


@pytest.mark.parametrize("headers", [{}, {"X-Support-Key": "wrong-key"}, {"X-Support-Key": ""}])
async def test_a_missing_or_wrong_support_key_is_refused(
    api: AsyncClient, outbox: Outbox, headers: dict[str, str]
) -> None:
    response = await api.post(
        REGISTER,
        json={"name": "Acme", "admin_name": "Olivia", "admin_email": ADMIN_EMAIL},
        headers={**headers, "Idempotency-Key": "idem-key-0001"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_support_key"
    assert outbox.sent == []


async def test_support_endpoint_is_hidden_from_the_api_docs(api: AsyncClient) -> None:
    # The support endpoints live under /internal/. (Some public fields legitimately contain the
    # word, for example a booking's internal_notes, so the path is what is checked.)
    assert "/internal/" not in (await api.get("/openapi.json")).text


async def test_guessing_support_keys_is_throttled(api: AsyncClient) -> None:
    codes = [
        (await api.post(REGISTER, json={}, headers={"X-Support-Key": f"guess-{i}"})).status_code
        for i in range(12)
    ]
    assert codes[:10] == [401] * 10
    assert 429 in codes[10:]


async def test_registration_creates_the_organization_and_emails_an_invitation(
    api: AsyncClient, outbox: Outbox, session: AsyncSession, app_role: AppRole
) -> None:
    response = await register(api)
    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"organization_id", "admin_email"}  # never a token, link or password
    assert body["admin_email"] == ADMIN_EMAIL
    assert len(outbox.sent) == 1
    mail = outbox.sent[0]
    assert mail.to == ADMIN_EMAIL
    assert "Acme Builders" in mail.subject
    assert "/accept-invite#token=" in mail.text  # the token is in the fragment, not the query
    assert outbox.token() not in response.text
    async with superuser(session, app_role):
        org = (await session.scalars(select(Organization))).one()
        assert org.name == "Acme Builders"
        assert (await session.scalar(select(func.count()).select_from(User))) == 0  # none yet
        invitation = (await session.scalars(select(Invitation))).one()
        assert invitation.invited_by is None
        assert invitation.token_hash != outbox.token()  # only the hash is stored
        assert len(invitation.token_hash) == 64
        actor = await session.scalar(
            select(AuditLog.actor_label).where(AuditLog.action == "Created organization")
        )
        assert actor == "support:ops"


async def test_an_idempotency_key_is_required(api: AsyncClient) -> None:
    response = await api.post(
        REGISTER,
        json={"name": "Acme", "admin_name": "Olivia", "admin_email": ADMIN_EMAIL},
        headers=SUPPORT,
    )
    assert response.status_code == 422


async def test_retrying_the_same_request_creates_nothing_twice(
    api: AsyncClient, outbox: Outbox, session: AsyncSession, app_role: AppRole
) -> None:
    first = await register(api)
    again = await register(api)
    assert again.status_code == 201
    assert again.json() == first.json()
    assert len(outbox.sent) == 1  # no second email
    async with superuser(session, app_role):
        assert (await session.scalar(select(func.count()).select_from(Organization))) == 1


async def test_reusing_a_key_for_a_different_request_is_refused(api: AsyncClient) -> None:
    await register(api)
    other = await register(api, name="Different Builders")
    assert other.status_code == 422
    assert other.json()["error"]["code"] == "idempotency_key_reused"


async def test_registration_rejects_unknown_fields_and_bad_input(api: AsyncClient) -> None:
    headers = {**SUPPORT, "Idempotency-Key": "idem-key-0002"}
    extra = {"name": "Acme", "admin_name": "O", "admin_email": ADMIN_EMAIL, "status": "active"}
    assert (await api.post(REGISTER, json=extra, headers=headers)).status_code == 422
    bad = {"name": "Acme", "admin_name": "O", "admin_email": "not-an-email"}
    assert (await api.post(REGISTER, json=bad, headers=headers)).status_code == 422


async def test_an_email_already_in_use_is_a_conflict(api: AsyncClient, outbox: Outbox) -> None:
    await onboard(api, outbox)
    taken = await register(api, key="idem-key-0003", name="Other Builders")
    assert taken.status_code == 409
    pending = await register(api, key="idem-key-0004", name="Third Builders", email="new@x.test")
    assert pending.status_code == 201
    again = await register(api, key="idem-key-0005", name="Fourth Builders", email="new@x.test")
    assert again.status_code == 409  # a pending invitation also reserves the address


async def test_resending_revokes_the_old_link_and_issues_a_new_one(
    api: AsyncClient, outbox: Outbox
) -> None:
    created = await register(api)
    org_id = created.json()["organization_id"]
    old = outbox.token()
    resend = await api.post(f"{REGISTER}/{org_id}/admin-invite", headers=SUPPORT)
    assert resend.status_code == 202
    assert len(outbox.sent) == 2
    new = outbox.token()
    assert new != old
    assert (await accept(api, old)).status_code == 400  # the old link no longer works
    assert (await accept(api, new)).status_code == 200
    # Once the administrator has joined there is nothing left to resend.
    assert (await api.post(f"{REGISTER}/{org_id}/admin-invite", headers=SUPPORT)).status_code == 409


# --- accepting an invitation --------------------------------------------------------------------


async def test_the_invited_person_sees_who_invited_them_then_joins(
    api: AsyncClient, outbox: Outbox
) -> None:
    await register(api)
    token = outbox.token()
    info = await api.post("/api/v1/auth/invite-info", json={"token": token})
    assert info.json() == {
        "organization": "Acme Builders",
        "email": ADMIN_EMAIL,
        "role": "Organization admin, CRM: CRM Admin, HRMS: HR Admin",
        "name": "Olivia Owner",
    }
    joined = await accept(api, token)
    assert joined.status_code == 200
    data = joined.json()
    assert data["user"]["email"] == ADMIN_EMAIL
    assert data["user"]["name"] == "Olivia Owner"  # prefilled by support
    assert data["user"]["role"]["name"] == "Administrator"
    assert len(data["user"]["permissions"]) > 24
    assert data["user"]["modules"] == ["crm", "hrms"]
    assert data["user"]["module_roles"] == {"crm": "crm_admin", "hrms": "hr_admin"}
    assert "hrms:view" in data["user"]["permissions"]
    assert "HttpOnly" in next(
        v for v in joined.headers.get_list("set-cookie") if "refresh_token" in v
    )
    assert (await me(api, data["access_token"])).status_code == 200
    assert (await sign_in(api, ADMIN_EMAIL, STRONG)).status_code == 200  # the password works


async def test_an_invitation_can_be_used_exactly_once(api: AsyncClient, outbox: Outbox) -> None:
    await register(api)
    token = outbox.token()
    assert (await accept(api, token)).status_code == 200
    second = await accept(api, token, password=NEW_STRONG)
    assert second.status_code == 400
    assert second.json()["error"]["code"] == "invalid_invitation"
    # The first password still works; the second attempt changed nothing.
    assert (await sign_in(api, ADMIN_EMAIL, STRONG)).status_code == 200
    assert (await sign_in(api, ADMIN_EMAIL, NEW_STRONG)).status_code == 401


async def test_every_bad_invitation_looks_the_same(
    api: AsyncClient, outbox: Outbox, session: AsyncSession, app_role: AppRole
) -> None:
    await register(api)
    good = outbox.token()
    unknown = await accept(api, "x" * 43)
    info_unknown = await api.post("/api/v1/auth/invite-info", json={"token": "y" * 43})
    async with superuser(session, app_role):
        await session.execute(
            text("update invitations set expires_at = now() - interval '1 second'")
        )
    expired = await accept(api, good)
    assert unknown.status_code == expired.status_code == info_unknown.status_code == 400
    assert body_without_id(unknown) == body_without_id(expired) == body_without_id(info_unknown)


async def test_a_revoked_invitation_cannot_be_used(
    api: AsyncClient, outbox: Outbox, session: AsyncSession, app_role: AppRole
) -> None:
    await register(api)
    async with superuser(session, app_role):
        await session.execute(text("update invitations set revoked_at = now()"))
    assert (await accept(api, outbox.token())).status_code == 400


async def test_a_weak_password_is_refused_without_using_up_the_invitation(
    api: AsyncClient, outbox: Outbox
) -> None:
    await register(api)
    token = outbox.token()
    weak = await accept(api, token, password="password1234")
    assert weak.status_code == 422
    assert weak.json()["error"]["code"] == "weak_password"
    short = await accept(api, token, password="short")
    assert short.status_code == 422
    assert (await accept(api, token)).status_code == 200  # still usable


async def test_the_invited_email_cannot_be_changed_or_extra_fields_injected(
    api: AsyncClient, outbox: Outbox
) -> None:
    await register(api)
    response = await accept(api, outbox.token(), email="attacker@evil.test", role="Administrator")
    assert response.status_code == 422  # unknown fields are errors, not ignored


async def test_joining_writes_audit_entries_without_secrets(
    api: AsyncClient, outbox: Outbox, session: AsyncSession, app_role: AppRole
) -> None:
    await onboard(api, outbox)
    async with superuser(session, app_role):
        entries = (await session.scalars(select(AuditLog).order_by(AuditLog.created_at))).all()
        actions = [e.action for e in entries]
        assert "Accepted invitation" in actions
        assert "Created user" in actions
        dump = " ".join(str(v) for e in entries for v in vars(e).values())
        assert STRONG not in dump
        assert outbox.token() not in dump


# --- forgot and reset password -------------------------------------------------------------------


async def forgot(api: AsyncClient, email: str) -> Response:
    return await api.post("/api/v1/auth/forgot-password", json={"email": email})


async def reset(api: AsyncClient, token: str, password: str = NEW_STRONG) -> Response:
    return await api.post(
        "/api/v1/auth/reset-password", json={"token": token, "password": password}
    )


async def test_forgot_password_is_the_same_for_known_and_unknown_emails(
    api: AsyncClient, outbox: Outbox
) -> None:
    await onboard(api, outbox)
    outbox.sent.clear()
    known = await forgot(api, ADMIN_EMAIL)
    unknown = await forgot(api, "nobody@nowhere.test")
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert len(outbox.sent) == 1  # only the real account got an email
    assert outbox.sent[0].to == ADMIN_EMAIL
    assert "/reset-password#token=" in outbox.sent[0].text


async def test_a_suspended_account_gets_no_reset_email(
    api: AsyncClient, outbox: Outbox, session: AsyncSession, app_role: AppRole
) -> None:
    await onboard(api, outbox)
    outbox.sent.clear()
    async with superuser(session, app_role):
        await session.execute(text("update users set status = 'suspended'"))
    assert (await forgot(api, ADMIN_EMAIL)).status_code == 202
    assert outbox.sent == []


async def test_reset_sets_the_new_password_and_signs_everyone_out(
    api: AsyncClient, outbox: Outbox
) -> None:
    joined = await onboard(api, outbox)
    old_access = joined.json()["access_token"]
    old_cookie = cookie_of(joined)
    await forgot(api, ADMIN_EMAIL)
    token = outbox.token()
    assert (await reset(api, token)).status_code == 204
    assert (await sign_in(api, ADMIN_EMAIL, NEW_STRONG)).status_code == 200
    assert (await sign_in(api, ADMIN_EMAIL, STRONG)).status_code == 401
    assert (await me(api, old_access)).status_code == 401  # signed out at once
    api.cookies.clear()
    refreshed = await api.post(
        "/api/v1/auth/refresh", headers={**CSRF, "Cookie": f"refresh_token={old_cookie}"}
    )
    assert refreshed.status_code == 401


async def test_a_reset_link_works_once(api: AsyncClient, outbox: Outbox) -> None:
    await onboard(api, outbox)
    await forgot(api, ADMIN_EMAIL)
    token = outbox.token()
    assert (await reset(api, token)).status_code == 204
    again = await reset(api, token, password="a third long passphrase 3")
    assert again.status_code == 400
    assert again.json()["error"]["code"] == "invalid_reset_token"
    assert (await sign_in(api, ADMIN_EMAIL, NEW_STRONG)).status_code == 200


async def test_a_weak_new_password_does_not_use_up_the_link(
    api: AsyncClient, outbox: Outbox
) -> None:
    await onboard(api, outbox)
    await forgot(api, ADMIN_EMAIL)
    token = outbox.token()
    assert (await reset(api, token, password="password1234")).status_code == 422
    assert (await reset(api, token)).status_code == 204


async def test_only_the_newest_reset_link_works(api: AsyncClient, outbox: Outbox) -> None:
    await onboard(api, outbox)
    await forgot(api, ADMIN_EMAIL)
    first = outbox.token()
    await forgot(api, ADMIN_EMAIL)
    second = outbox.token()
    assert (await reset(api, first)).status_code == 400
    assert (await reset(api, second)).status_code == 204


async def test_expired_and_unknown_reset_links_look_the_same(
    api: AsyncClient, outbox: Outbox, session: AsyncSession, app_role: AppRole
) -> None:
    await onboard(api, outbox)
    await forgot(api, ADMIN_EMAIL)
    token = outbox.token()
    async with superuser(session, app_role):
        await session.execute(
            text("update password_reset_tokens set expires_at = now() - interval '1 second'")
        )
    expired = await reset(api, token)
    unknown = await reset(api, "z" * 43)
    assert expired.status_code == unknown.status_code == 400
    assert body_without_id(expired) == body_without_id(unknown)


async def test_asking_for_resets_too_often_is_throttled(api: AsyncClient, outbox: Outbox) -> None:
    await onboard(api, outbox)
    codes = [(await forgot(api, ADMIN_EMAIL)).status_code for _ in range(4)]
    assert codes == [202, 202, 202, 429]


# --- change password and sessions ---------------------------------------------------------------


async def test_changing_the_password_signs_out_other_sessions_but_not_this_one(
    api: AsyncClient, outbox: Outbox
) -> None:
    here = await onboard(api, outbox)
    elsewhere = await sign_in(api, ADMIN_EMAIL, STRONG)
    api.cookies.clear()
    changed = await api.post(
        "/api/v1/auth/change-password",
        json={"current_password": STRONG, "new_password": NEW_STRONG},
        headers={"Authorization": f"Bearer {here.json()['access_token']}"},
    )
    assert changed.status_code == 204
    assert (await me(api, here.json()["access_token"])).status_code == 200  # this one survives
    assert (await me(api, elsewhere.json()["access_token"])).status_code == 401
    assert (await sign_in(api, ADMIN_EMAIL, NEW_STRONG)).status_code == 200


async def test_changing_the_password_needs_the_right_current_one_and_a_good_new_one(
    api: AsyncClient, outbox: Outbox
) -> None:
    token = (await onboard(api, outbox)).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    path = "/api/v1/auth/change-password"
    wrong = await api.post(
        path, json={"current_password": "not it", "new_password": NEW_STRONG}, headers=headers
    )
    assert (wrong.status_code, wrong.json()["error"]["code"]) == (422, "wrong_password")
    weak = await api.post(
        path, json={"current_password": STRONG, "new_password": "password1234"}, headers=headers
    )
    assert weak.json()["error"]["code"] == "weak_password"
    same = await api.post(
        path, json={"current_password": STRONG, "new_password": STRONG}, headers=headers
    )
    assert same.status_code == 422
    assert (
        await api.post(path, json={"current_password": STRONG, "new_password": NEW_STRONG})
    ).status_code == 401


async def test_a_person_sees_and_ends_their_own_sessions(api: AsyncClient, outbox: Outbox) -> None:
    here = await onboard(api, outbox)
    other = await sign_in(api, ADMIN_EMAIL, STRONG)
    api.cookies.clear()
    headers = {"Authorization": f"Bearer {here.json()['access_token']}"}
    listed = (await api.get("/api/v1/auth/sessions", headers=headers)).json()
    assert len(listed) == 2
    assert sum(1 for s in listed if s["current"]) == 1
    other_id = next(s["id"] for s in listed if not s["current"])
    assert (
        await api.delete(f"/api/v1/auth/sessions/{other_id}", headers=headers)
    ).status_code == 204
    assert (await me(api, other.json()["access_token"])).status_code == 401
    assert (await me(api, here.json()["access_token"])).status_code == 200
    assert (
        await api.delete(f"/api/v1/auth/sessions/{other_id}", headers=headers)
    ).status_code == 404


# --- enabled modules ------------------------------------------------------------------------------


async def test_support_registers_an_organization_with_only_its_enabled_modules(
    api: AsyncClient, outbox: Outbox
) -> None:
    made = await api.post(
        REGISTER,
        json={"name": "Crm Only", "admin_name": "Olivia Owner", "admin_email": ADMIN_EMAIL,
              "modules": ["crm"]},
        headers={**SUPPORT, "Idempotency-Key": "idem-modules-1"},
    )  # fmt: skip
    assert made.status_code == 201, made.text
    org = made.json()["organization_id"]
    joined = await accept(api, outbox.token(), name="Olivia Owner")
    user = joined.json()["user"]
    assert user["is_org_admin"] is True
    assert user["enabled_modules"] == ["crm"]
    assert user["module_roles"] == {"crm": "crm_admin"}
    token = joined.json()["access_token"]
    auth = {"Authorization": f"Bearer {token}"}

    hrms = await api.get("/api/v1/hrms/employees", headers=auth)
    assert (hrms.status_code, hrms.json()["error"]["code"]) == (403, "module_not_enabled")

    listed = await api.get(f"{REGISTER}/{org}/modules", headers=SUPPORT)
    assert listed.json() == [{"module_id": "crm", "status": "active"}]
    both = await api.put(f"{REGISTER}/{org}/modules", json={"modules": ["crm", "hrms"]},
                         headers=SUPPORT)  # fmt: skip
    assert {m["module_id"]: m["status"] for m in both.json()} == {"crm": "active", "hrms": "active"}
    # Enabled now, but the admin still has to give themselves (or others) an HRMS role.
    me = (await api.get("/api/v1/auth/me", headers=auth)).json()
    assert (me["enabled_modules"], me["modules"]) == (["crm", "hrms"], ["crm"])

    dropped = await api.put(f"{REGISTER}/{org}/modules", json={"modules": ["hrms"]},
                            headers=SUPPORT)  # fmt: skip
    assert {m["module_id"]: m["status"] for m in dropped.json()} == {
        "crm": "suspended",
        "hrms": "active",
    }
    me = (await api.get("/api/v1/auth/me", headers=auth)).json()
    assert me["modules"] == []
    assert me["module_roles"] == {"crm": "crm_admin"}  # kept for when CRM is enabled again
    leads = await api.get("/api/v1/leads/stats", headers=auth)
    assert leads.json()["error"]["code"] == "module_not_enabled"

    assert (
        await api.put(f"{REGISTER}/{org}/modules", json={"modules": []}, headers=SUPPORT)
    ).status_code == 422
    assert (
        await api.put(f"{REGISTER}/{org}/modules", json={"modules": ["crm"]})
    ).status_code == 401
