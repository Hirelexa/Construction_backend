"""Login, refresh, logout and /me over HTTP: the security suite from AUTH_REQUIREMENTS section 11.

The core flows run twice: as the (superuser) test database user, and as a plain role, where row
level security really applies. A policy mistake shows up as a failure in the second run only.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import Rule
from app.core.security.passwords import PasswordService
from app.core.security.tokens import TokenService
from app.db.tenancy import clear_bindings
from app.modules.auth import auth_service
from app.modules.auth.dependencies import require_permission
from app.modules.auth.models import AuditLog, RefreshToken
from app.modules.auth.permissions import ADMIN_PERMISSIONS, ALL_PERMISSIONS, MODULE_PERMISSIONS
from app.modules.auth.service import IdentityService
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM

LOGIN = "/api/v1/auth/login"
REFRESH = "/api/v1/auth/refresh"
LOGOUT = "/api/v1/auth/logout"
ME = "/api/v1/auth/me"
CSRF = {"X-Requested-With": "construction-web"}
ORIGIN = "http://app.test"


@dataclass
class Account:
    org_id: object
    email: str
    password: str


@pytest.fixture
async def account(identity: IdentityService) -> Account:
    org = await identity.create_organization("Acme Builders", SYSTEM)
    await identity.create_user(
        org.id,
        role_name="Administrator",
        email="admin@acme.test",
        name="Ada Admin",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    await identity.create_user(
        org.id,
        role_name="Viewer",
        email="viewer@acme.test",
        name="Vic Viewer",
        password=GOOD_PASSWORD,
        context=SYSTEM,
    )
    return Account(org.id, "admin@acme.test", GOOD_PASSWORD)


def app_of(client: AsyncClient) -> FastAPI:
    app = client._transport.app  # type: ignore[attr-defined]
    assert isinstance(app, FastAPI)
    return app


@pytest.fixture
async def allowed_origin(client: AsyncClient) -> None:
    """The allowlist the CSRF check compares against (the real one comes from CORS_ORIGINS)."""
    app = app_of(client)
    app.state.settings = app.state.settings.model_copy(update={"cors_origins": [ORIGIN]})


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    account: Account,
    allowed_origin: None,
) -> AsyncClient:
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()  # from here on, row level security applies to every query
    return client


# --- helpers ----------------------------------------------------------------------------------


async def login(
    client: AsyncClient,
    email: str = "admin@acme.test",
    password: str = GOOD_PASSWORD,
    **extra: object,
) -> Response:
    client.cookies.clear()
    return await client.post(LOGIN, json={"email": email, "password": password, **extra})


def cookie_header(response: Response) -> str:
    values = [v for v in response.headers.get_list("set-cookie") if v.startswith("refresh_token=")]
    assert values, "no refresh_token cookie was set"
    return values[-1]


def refresh_token(response: Response) -> str:
    return cookie_header(response).split(";", 1)[0].split("=", 1)[1]


async def refresh(
    client: AsyncClient, token: str | None, *, headers: dict[str, str] | None = None
) -> Response:
    client.cookies.clear()
    cookie = {"Cookie": f"refresh_token={token}"} if token else {}
    return await client.post(REFRESH, headers={**CSRF, **cookie, **(headers or {})})


async def logout(client: AsyncClient, token: str | None) -> Response:
    client.cookies.clear()
    cookie = {"Cookie": f"refresh_token={token}"} if token else {}
    return await client.post(LOGOUT, headers={**CSRF, **cookie})


async def me(client: AsyncClient, access_token: str | None) -> Response:
    client.cookies.clear()
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
    return await client.get(ME, headers=headers)


def without_request_id(response: Response) -> dict[str, object]:
    body = response.json()
    body["error"].pop("request_id")
    return body  # type: ignore[no-any-return]


async def audit_actions(session: AsyncSession) -> list[tuple[str, str]]:
    rows = await session.execute(
        select(AuditLog.action, AuditLog.detail).order_by(AuditLog.created_at, AuditLog.id)
    )
    return [(a, d) for a, d in rows.all()]


# --- login ------------------------------------------------------------------------------------


async def test_login_returns_a_session_the_user_and_their_permissions(api: AsyncClient) -> None:
    response = await login(api)
    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 900
    assert body["user"]["email"] == "admin@acme.test"
    assert body["user"]["role"] == {
        "id": body["user"]["role"]["id"],
        "name": "Administrator",
        "is_system": True,
    }
    assert body["user"]["organization"]["name"] == "Acme Builders"
    assert body["user"]["permissions"] == sorted(ALL_PERMISSIONS)  # org admin + both admin roles
    assert body["user"]["is_org_admin"] is True
    assert body["user"]["enabled_modules"] == ["crm", "hrms"]
    assert body["user"]["modules"] == ["crm", "hrms"]
    assert body["user"]["module_roles"] == {"crm": "crm_admin", "hrms": "hr_admin"}
    assert "password" not in response.text.lower()


async def test_login_reports_the_modules_granted_to_a_viewer(api: AsyncClient) -> None:
    response = await login(api, email="viewer@acme.test")
    assert response.status_code == 200
    user = response.json()["user"]
    assert user["modules"] == ["crm", "hrms"]
    assert user["module_roles"] == {"crm": "management", "hrms": "hr_viewer"}
    assert user["is_org_admin"] is False
    assert "hrms:view" in user["permissions"]


async def test_the_refresh_token_only_travels_in_an_httponly_cookie(api: AsyncClient) -> None:
    response = await login(api)
    token = refresh_token(response)
    assert token not in response.text  # never in the body
    header = cookie_header(response).lower()
    assert "httponly" in header
    assert "path=/api/v1/auth" in header
    assert "samesite=lax" in header
    assert "secure" not in header.replace("samesite", "")  # local default
    assert "max-age" not in header  # a session cookie unless "keep me signed in"


async def test_keep_me_signed_in_makes_the_cookie_persistent(api: AsyncClient) -> None:
    response = await login(api, remember_me=True)
    match = re.search(r"max-age=(\d+)", cookie_header(response).lower())
    assert match
    assert 29 * 86400 < int(match.group(1)) <= 30 * 86400


async def test_only_the_hash_of_the_refresh_token_is_stored(
    api: AsyncClient, session: AsyncSession
) -> None:
    token = refresh_token(await login(api))
    await clear_bindings(session)
    stored = (await session.scalars(select(RefreshToken.token_hash))).all()
    assert token not in stored
    assert all(re.fullmatch(r"[0-9a-f]{64}", h) for h in stored)


async def test_email_is_case_and_space_insensitive(api: AsyncClient) -> None:
    assert (await login(api, email="  ADMIN@Acme.TEST ")).status_code == 200


async def test_unknown_email_and_wrong_password_are_indistinguishable(api: AsyncClient) -> None:
    wrong = await login(api, password="not the right password")
    unknown = await login(api, email="nobody@acme.test")
    assert wrong.status_code == unknown.status_code == 401
    assert without_request_id(wrong) == without_request_id(unknown)
    assert wrong.headers["www-authenticate"] == unknown.headers["www-authenticate"]
    assert not wrong.headers.get_list("set-cookie")
    assert without_request_id(wrong)["error"]["code"] == "invalid_credentials"  # type: ignore[index]


async def test_unknown_accounts_still_cost_a_password_verification(
    api: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real = PasswordService.verify_missing_account

    def spy(self: PasswordService, password: str) -> None:
        calls.append(password)
        real(self, password)

    monkeypatch.setattr(PasswordService, "verify_missing_account", spy)
    await login(api, email="nobody@acme.test", password="whatever password")
    assert calls == ["whatever password"]


async def test_unknown_fields_are_errors_not_ignored(api: AsyncClient) -> None:
    api.cookies.clear()
    response = await api.post(
        LOGIN,
        json={"email": "admin@acme.test", "password": GOOD_PASSWORD, "role": "Administrator"},
    )
    assert response.status_code == 422


async def test_an_absurdly_long_password_is_a_normal_failure_not_a_cpu_bomb(
    api: AsyncClient,
) -> None:
    response = await login(api, password="a" * 1000)
    assert response.status_code == 401


# --- who may not sign in ---------------------------------------------------------------------


async def test_a_suspended_user_cannot_sign_in_and_gets_the_generic_error(
    client: AsyncClient, session: AsyncSession, account: Account, allowed_origin: None
) -> None:
    await session.execute(
        text("update users set status = 'suspended' where email = :e"), {"e": account.email}
    )
    response = await login(client)
    assert response.status_code == 401
    assert without_request_id(response)["error"]["code"] == "invalid_credentials"  # type: ignore[index]
    assert ("Failed sign-in", "user suspended") in await audit_actions(session)


async def test_a_suspended_organization_cannot_sign_in(
    client: AsyncClient, session: AsyncSession, account: Account, allowed_origin: None
) -> None:
    await session.execute(text("update organizations set status = 'suspended'"))
    response = await login(client)
    assert response.status_code == 401
    assert ("Failed sign-in", "organization suspended") in await audit_actions(session)


# --- throttling -------------------------------------------------------------------------------


async def test_repeated_failures_for_one_account_are_throttled(api: AsyncClient) -> None:
    statuses = [(await login(api, password="wrong password!")).status_code for _ in range(5)]
    assert statuses == [401] * 5
    blocked = await login(api, password="wrong password!")
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1
    assert blocked.json()["error"]["code"] == "rate_limited"
    # Even the right password is refused while throttled: the limit is on attempts, not on outcome.
    assert (await login(api)).status_code == 429


async def test_throttling_one_account_does_not_lock_out_another(api: AsyncClient) -> None:
    for _ in range(6):
        await login(api, password="wrong password!")
    assert (await login(api, email="viewer@acme.test")).status_code == 200


async def test_one_address_trying_many_accounts_is_throttled_per_ip(
    api: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real limit, in a day-long window: windows are aligned to the clock, so 31 attempts in a
    # one-minute window could straddle a minute boundary on a slow runner and be split across two
    # counters, letting the last attempt through.
    limit = auth_service.LOGIN_IP_RULES[0].limit
    monkeypatch.setattr(auth_service, "LOGIN_IP_RULES", [Rule(limit=limit, window_seconds=86400)])
    attempts = limit + 1
    codes = [(await login(api, email=f"user{i}@acme.test")).status_code for i in range(attempts)]
    assert codes[:limit] == [401] * limit
    assert codes[limit] == 429


async def test_throttle_counters_survive_the_failed_requests(
    api: AsyncClient, session: AsyncSession
) -> None:
    await login(api, password="wrong password!")
    await clear_bindings(session)
    counters = await session.scalar(select(func.count()).select_from(text("rate_limits")))
    assert counters is not None
    assert counters >= 2


# --- audit ------------------------------------------------------------------------------------


async def test_sign_ins_and_failures_are_audited_without_secrets(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    await login(api, password="a wrong password 123")
    await login(api, email="nobody@acme.test", password="another wrong one 456")
    await login(api)
    await app_role.off()  # read as the superuser; tenants cannot see organization-less entries
    await clear_bindings(session)
    actions = await audit_actions(session)
    assert ("Failed sign-in", "wrong password") in actions
    assert ("Failed sign-in", "unknown account") in actions
    assert ("Signed in", "") in actions
    dump = " ".join(
        str(v)
        for entry in (await session.scalars(select(AuditLog))).all()
        for v in vars(entry).values()
    )
    for secret in (GOOD_PASSWORD, "a wrong password 123", "another wrong one 456", "argon2"):
        assert secret not in dump


async def test_a_successful_sign_in_records_who_where_and_when(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    await login(api)
    await app_role.off()
    await clear_bindings(session)
    entry = (await session.scalars(select(AuditLog).where(AuditLog.action == "Signed in"))).one()
    assert entry.actor_label == "Ada Admin"
    assert entry.category == "Security"
    assert entry.ip
    assert entry.request_id


# --- /me and access tokens --------------------------------------------------------------------


async def test_me_requires_a_valid_bearer_token(api: AsyncClient) -> None:
    for token in (None, "garbage", "a.b.c"):
        response = await me(api, token)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
    assert (await me(api, (await login(api)).json()["access_token"])).status_code == 200


async def test_me_shows_what_the_role_allows(api: AsyncClient) -> None:
    viewer = (await login(api, email="viewer@acme.test")).json()
    body = (await me(api, viewer["access_token"])).json()
    assert body["role"]["name"] == "Member"
    assert set(body["permissions"]) == {p for p in MODULE_PERMISSIONS if p.endswith(":view")} | {
        "sales:view_all"
    }


async def test_tampered_and_expired_tokens_are_rejected(api: AsyncClient) -> None:
    token = (await login(api)).json()["access_token"]
    head, payload, sig = token.split(".")
    assert (await me(api, f"{head}.{payload}.{sig[:-3]}abc")).status_code == 401
    tokens: TokenService = app_of(api).state.token_service
    claims = tokens.decode_access_token(token)
    old = tokens.create_access_token(
        user_id=claims.user_id,
        organization_id=claims.organization_id,
        session_id=claims.session_id,
        now=datetime.now(UTC) - timedelta(hours=1),
    )
    assert (await me(api, old)).status_code == 401


async def test_a_role_change_applies_to_the_token_already_issued(
    client: AsyncClient, session: AsyncSession, account: Account, allowed_origin: None
) -> None:
    token = (await login(client)).json()["access_token"]
    assert len((await me(client, token)).json()["permissions"]) == len(ALL_PERMISSIONS)
    await session.execute(
        text(
            "update module_memberships set role_key = 'sales_executive' "
            "where module_id = 'crm' and account_id = "
            "(select account_id from users where email = :e)"
        ),
        {"e": account.email},
    )
    shrunk = (await me(client, token)).json()
    assert shrunk["module_roles"]["crm"] == "sales_executive"
    assert "finance:view" not in shrunk["permissions"]
    await session.execute(text("update organization_modules set status = 'suspended'"))
    disabled = (await me(client, token)).json()
    assert disabled["modules"] == []
    assert set(disabled["permissions"]) == ADMIN_PERMISSIONS  # still the organization admin


async def test_suspending_a_user_stops_a_token_that_is_still_valid(
    client: AsyncClient, session: AsyncSession, account: Account, allowed_origin: None
) -> None:
    token = (await login(client)).json()["access_token"]
    await session.execute(text("update users set status = 'suspended'"))
    assert (await me(client, token)).status_code == 401


async def test_suspending_the_organization_stops_a_token_that_is_still_valid(
    client: AsyncClient, session: AsyncSession, account: Account, allowed_origin: None
) -> None:
    token = (await login(client)).json()["access_token"]
    await session.execute(text("update organizations set status = 'suspended'"))
    assert (await me(client, token)).status_code == 401


# --- refresh ----------------------------------------------------------------------------------


async def test_refresh_rotates_the_token_and_returns_a_new_access_token(api: AsyncClient) -> None:
    first = await login(api)
    second = await refresh(api, refresh_token(first))
    assert second.status_code == 200
    assert refresh_token(second) != refresh_token(first)
    assert (await me(api, second.json()["access_token"])).status_code == 200


async def test_refresh_needs_the_cookie_the_header_and_a_known_origin(api: AsyncClient) -> None:
    token = refresh_token(await login(api))
    api.cookies.clear()
    cookie = {"Cookie": f"refresh_token={token}"}
    assert (await api.post(REFRESH, headers=cookie)).status_code == 403  # no custom header
    foreign = await api.post(REFRESH, headers={**CSRF, **cookie, "Origin": "https://evil.test"})
    assert foreign.status_code == 403
    assert foreign.json()["error"]["code"] == "csrf_failed"
    ok = await api.post(REFRESH, headers={**CSRF, **cookie, "Origin": ORIGIN})
    assert ok.status_code == 200
    api.cookies.clear()
    missing = await api.post(REFRESH, headers=CSRF)  # no cookie at all
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "invalid_refresh_token"


async def test_an_unknown_refresh_token_is_rejected(api: AsyncClient) -> None:
    assert (await refresh(api, "not-a-real-token")).status_code == 401


async def test_the_previous_token_still_works_for_a_few_seconds_so_two_tabs_do_not_clash(
    api: AsyncClient,
) -> None:
    original = refresh_token(await login(api))
    assert (await refresh(api, original)).status_code == 200
    assert (await refresh(api, original)).status_code == 200  # the second tab, same instant


async def test_replaying_a_rotated_token_after_the_grace_window_revokes_the_session(
    client: AsyncClient, session: AsyncSession, account: Account, allowed_origin: None
) -> None:
    first = await login(client)
    original = refresh_token(first)
    rotated = await refresh(client, original)
    newest = refresh_token(rotated)
    # Age the rotation past the grace window.
    await session.execute(
        text(
            "update refresh_tokens set created_at = created_at - interval '1 minute' "
            "where token_hash <> "
            "(select token_hash from refresh_tokens order by created_at limit 1)"
        )
    )
    replay = await refresh(client, original)
    assert replay.status_code == 401
    # The whole session is dead, including the newest token and the access token.
    assert (await refresh(client, newest)).status_code == 401
    assert (await me(client, first.json()["access_token"])).status_code == 401
    assert (await me(client, rotated.json()["access_token"])).status_code == 401
    assert ("Refresh token reuse detected", "session revoked") in await audit_actions(session)


async def test_an_idle_session_expires_after_seven_days(
    client: AsyncClient, session: AsyncSession, account: Account, allowed_origin: None
) -> None:
    token = refresh_token(await login(client))
    await session.execute(
        text("update refresh_tokens set last_used_at = now() - interval '8 days'")
    )
    assert (await refresh(client, token)).status_code == 401


async def test_a_session_expires_after_thirty_days_however_active(
    client: AsyncClient, session: AsyncSession, account: Account, allowed_origin: None
) -> None:
    token = refresh_token(await login(client))
    await session.execute(
        text("update refresh_tokens set expires_at = now() - interval '1 second'")
    )
    assert (await refresh(client, token)).status_code == 401


async def test_rotation_never_extends_the_thirty_day_limit(
    client: AsyncClient, session: AsyncSession, account: Account, allowed_origin: None
) -> None:
    token = refresh_token(await login(client))
    await refresh(client, token)
    limits = (await session.scalars(select(RefreshToken.expires_at))).all()
    assert len(set(limits)) == 1


async def test_refreshing_a_suspended_user_fails_and_kills_the_session(
    client: AsyncClient, session: AsyncSession, account: Account, allowed_origin: None
) -> None:
    token = refresh_token(await login(client))
    await session.execute(text("update users set status = 'suspended'"))
    assert (await refresh(client, token)).status_code == 401
    live = await session.scalar(select(func.count()).where(RefreshToken.revoked_at.is_(None)))
    assert live == 0


async def test_persistence_chosen_at_sign_in_survives_rotation(api: AsyncClient) -> None:
    kept = await refresh(api, refresh_token(await login(api, remember_me=True)))
    assert "max-age" in cookie_header(kept).lower()
    session_only = await refresh(api, refresh_token(await login(api)))
    assert "max-age" not in cookie_header(session_only).lower()


async def test_cookie_flags_follow_the_hosting_settings(
    client: AsyncClient, account: Account, allowed_origin: None
) -> None:
    app = app_of(client)
    app.state.settings = app.state.settings.model_copy(
        update={
            "auth_cookie_secure": True,
            "auth_cookie_samesite": "none",
            "auth_cookie_domain": ".example.test",
        }
    )
    header = cookie_header(await login(client)).lower()
    assert "secure" in header.replace("samesite", "")
    assert "samesite=none" in header
    assert "domain=.example.test" in header


# --- logout -----------------------------------------------------------------------------------


async def test_logout_ends_the_session_everywhere(api: AsyncClient) -> None:
    signed_in = await login(api)
    token = refresh_token(signed_in)
    response = await logout(api, token)
    assert response.status_code == 204
    assert "max-age=0" in cookie_header(response).lower()  # cookie cleared
    assert (await me(api, signed_in.json()["access_token"])).status_code == 401  # at once
    assert (await refresh(api, token)).status_code == 401


async def test_logout_is_safe_to_repeat_and_needs_no_session(api: AsyncClient) -> None:
    token = refresh_token(await login(api))
    assert (await logout(api, token)).status_code == 204
    assert (await logout(api, token)).status_code == 204
    assert (await logout(api, None)).status_code == 204
    assert (await logout(api, "unknown-token")).status_code == 204


async def test_logout_needs_the_csrf_header(api: AsyncClient) -> None:
    token = refresh_token(await login(api))
    api.cookies.clear()
    assert (await api.post(LOGOUT, headers={"Cookie": f"refresh_token={token}"})).status_code == 403
    assert (await refresh(api, token)).status_code == 200  # the session survived


async def test_logging_out_one_session_leaves_the_others_alone(api: AsyncClient) -> None:
    laptop = await login(api)
    phone = await login(api)
    await logout(api, refresh_token(laptop))
    assert (await me(api, phone.json()["access_token"])).status_code == 200


# --- authorisation dependency -----------------------------------------------------------------


def guarded_app(client: AsyncClient) -> FastAPI:
    app = app_of(client)

    @app.get("/guarded/reconcile", dependencies=[require_permission("finance:reconcile")])
    async def reconcile() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/guarded/view", dependencies=[require_permission("finance:view", "owners:view")])
    async def view() -> dict[str, bool]:
        return {"ok": True}

    return app


async def test_require_permission_allows_only_holders(
    client: AsyncClient, account: Account, allowed_origin: None
) -> None:
    guarded_app(client)
    admin = (await login(client)).json()["access_token"]
    viewer = (await login(client, email="viewer@acme.test")).json()["access_token"]

    async def get(path: str, token: str | None) -> int:
        client.cookies.clear()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return (await client.get(path, headers=headers)).status_code

    assert await get("/guarded/reconcile", admin) == 200  # Administrator holds everything
    assert await get("/guarded/reconcile", viewer) == 403  # authenticated, not allowed
    assert await get("/guarded/reconcile", None) == 401  # deny by default
    assert await get("/guarded/view", viewer) == 200  # needs all listed; the viewer has both


def test_require_permission_rejects_typos_when_the_route_is_defined() -> None:
    with pytest.raises(ValueError, match="unknown permission"):
        require_permission("finance:reconsile")
    with pytest.raises(ValueError, match="at least one"):
        require_permission()
