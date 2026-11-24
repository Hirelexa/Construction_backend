# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Notifications: a person's own list, unread count, mark read, clear, and the bulk versions.

Each test runs as the superuser and as a plain role, where row level security really applies.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import AppRole
from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    PM,
    SALES,
    VIEWER,
    api,
    call,
    ok,
    tamper,
    world,
)

URL = "/notifications"
BASE = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
KEYS = {"id", "kind", "title", "body", "link", "project_id", "created_at", "read_at"}


async def project(api: AsyncClient, code: str) -> str:
    created = await ok(
        await call(api, "POST", "/projects", ADMIN, json={"code": code, "name": code.title()}), 201
    )
    return str(created["id"])


async def put(
    session: AsyncSession,
    app_role: AppRole,
    who: str,
    title: str,
    *,
    project_id: str | None = None,
    minute: int = 0,
    read: bool = False,
    cleared: bool = False,
    key: str | None = None,
) -> str:
    """Insert a notification for ``who``, ``minute`` minutes after a fixed start (newest = highest)."""
    ident = uuid.uuid4()
    async with tamper(session, app_role):
        await session.execute(
            text(
                "insert into notifications (id, organization_id, user_id, project_id, kind, title, "
                "link, dedupe_key, created_at, read_at, cleared_at) "
                "select :id, organization_id, id, cast(:project as uuid), 'test', :title, "
                "'/sales/leads', :key, :created, cast(:read as timestamptz), "
                "cast(:cleared as timestamptz) from users where email = :email"
            ),
            {
                "id": ident,
                "project": project_id,
                "title": title,
                "key": key,
                "created": BASE + timedelta(minutes=minute),
                "read": BASE if read else None,
                "cleared": BASE if cleared else None,
                "email": who,
            },
        )
    return str(ident)


async def row(session: AsyncSession, app_role: AppRole, ident: str) -> dict[str, Any]:
    async with tamper(session, app_role):
        found = (
            await session.execute(
                text("select read_at, cleared_at from notifications where id = :id"),
                {"id": uuid.UUID(ident)},
            )
        ).one()
    return {"read_at": found.read_at, "cleared_at": found.cleared_at}


async def titles(api: AsyncClient, who: str = ADMIN, **params: Any) -> list[str]:
    body = await ok(await call(api, "GET", URL, who, params=params))
    return [i["title"] for i in body["items"]]


async def unread(api: AsyncClient, who: str = ADMIN, **params: Any) -> int:
    body = await ok(await call(api, "GET", f"{URL}/unread-count", who, params=params))
    assert set(body) == {"unread_count"}
    return int(body["unread_count"])


# --- who may call ---------------------------------------------------------------------------


async def test_the_api_is_closed_to_the_signed_out(api: AsyncClient) -> None:
    ident = uuid.uuid4()
    for method, tail in (
        ("GET", ""),
        ("GET", "/unread-count"),
        ("POST", f"/{ident}/read"),
        ("POST", "/read-all"),
        ("DELETE", f"/{ident}"),
        ("POST", "/clear-all"),
    ):
        assert (await call(api, method, f"{URL}{tail}", None)).status_code == 401, tail


@pytest.mark.parametrize("who", [ADMIN, PM, SALES, VIEWER])
async def test_any_signed_in_person_reads_their_own_without_a_permission(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, who: str
) -> None:
    ident = await put(session, app_role, who, "Hello")
    page = await ok(await call(api, "GET", URL, who))
    assert [i["id"] for i in page["items"]] == [ident]
    assert (await call(api, "POST", f"{URL}/read-all", who)).status_code == 200
    assert (await call(api, "DELETE", f"{URL}/{ident}", who)).status_code == 204


# --- the list ---------------------------------------------------------------------------------


async def test_the_list_has_the_agreed_shape(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    cedar = await project(api, "cedar")
    await put(session, app_role, ADMIN, "One", project_id=cedar)
    page = await ok(await call(api, "GET", URL, ADMIN))
    assert set(page) == {"items", "next_cursor", "unread_count"}
    assert (page["next_cursor"], page["unread_count"]) == (None, 1)
    item = page["items"][0]
    assert set(item) == KEYS
    assert (item["kind"], item["title"], item["body"], item["link"]) == (
        "test",
        "One",
        None,
        "/sales/leads",
    )
    assert (item["project_id"], item["read_at"]) == (cedar, None)
    assert item["created_at"].startswith("2026-11-01T12:00:00")


async def test_newest_first_and_paged_with_a_cursor(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    for n in range(5):
        await put(session, app_role, ADMIN, f"n{n}", minute=n)
    first = await ok(await call(api, "GET", URL, ADMIN, params={"limit": 2}))
    assert [i["title"] for i in first["items"]] == ["n4", "n3"]
    assert first["next_cursor"]
    assert first["unread_count"] == 5  # all unread, not just this page
    second = await ok(
        await call(api, "GET", URL, ADMIN, params={"limit": 2, "cursor": first["next_cursor"]})
    )
    assert [i["title"] for i in second["items"]] == ["n2", "n1"]
    last = await ok(
        await call(api, "GET", URL, ADMIN, params={"limit": 2, "cursor": second["next_cursor"]})
    )
    assert [i["title"] for i in last["items"]] == ["n0"]
    assert last["next_cursor"] is None
    exact = await ok(await call(api, "GET", URL, ADMIN, params={"limit": 5}))
    assert len(exact["items"]) == 5
    assert exact["next_cursor"] is None  # a full last page does not promise another


async def test_rows_made_at_the_same_instant_are_not_skipped_or_repeated(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    for n in range(5):
        await put(session, app_role, ADMIN, f"same{n}", minute=0)
    seen: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        params: dict[str, Any] = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        page = await ok(await call(api, "GET", URL, ADMIN, params=params))
        seen += [i["title"] for i in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == [f"same{n}" for n in range(5)]


async def test_a_project_shows_its_own_and_the_organization_wide_ones(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    cedar, maple = await project(api, "cedar"), await project(api, "maple")
    await put(session, app_role, ADMIN, "wide", minute=1)
    await put(session, app_role, ADMIN, "cedar-1", project_id=cedar, minute=2)
    await put(session, app_role, ADMIN, "maple-1", project_id=maple, minute=3)
    await put(session, app_role, ADMIN, "cedar-read", project_id=cedar, minute=4, read=True)

    assert await titles(api) == ["cedar-read", "maple-1", "cedar-1", "wide"]
    assert await titles(api, project_id=cedar) == ["cedar-read", "cedar-1", "wide"]
    assert await titles(api, project_id=maple) == ["maple-1", "wide"]
    assert await titles(api, project_id=str(uuid.uuid4())) == ["wide"]
    # The count uses the same filter and counts unread rows only.
    assert await unread(api) == 3
    assert await unread(api, project_id=cedar) == 2
    assert await unread(api, project_id=maple) == 2
    page = await ok(await call(api, "GET", URL, ADMIN, params={"project_id": cedar, "limit": 1}))
    assert page["unread_count"] == 2  # of the project filter, not of the page


async def test_unread_only(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> None:
    await put(session, app_role, ADMIN, "new", minute=2)
    await put(session, app_role, ADMIN, "old-read", minute=1, read=True)
    assert await titles(api, unread_only="true") == ["new"]
    assert await titles(api, unread_only="false") == ["new", "old-read"]
    page = await ok(await call(api, "GET", URL, ADMIN, params={"unread_only": "true"}))
    assert page["unread_count"] == 1


async def test_cleared_rows_are_never_listed_or_counted(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    await put(session, app_role, ADMIN, "kept", minute=1)
    await put(session, app_role, ADMIN, "gone", minute=2, cleared=True)
    assert await titles(api) == ["kept"]
    assert await titles(api, unread_only="true") == ["kept"]
    assert await unread(api) == 1
    assert (await ok(await call(api, "GET", URL, ADMIN)))["unread_count"] == 1


# --- mark one read ----------------------------------------------------------------------------


async def test_mark_read_returns_the_row_and_keeps_the_first_read_time(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ident = await put(session, app_role, ADMIN, "Hello")
    assert await unread(api) == 1
    first = await ok(await call(api, "POST", f"{URL}/{ident}/read", ADMIN))
    assert set(first) == KEYS
    assert first["id"] == ident
    assert first["read_at"]
    assert await unread(api) == 0
    second = await ok(await call(api, "POST", f"{URL}/{ident}/read", ADMIN))
    assert second == first  # idempotent: the first read_at is kept
    assert (await titles(api)) == ["Hello"]  # read rows are still listed


async def test_a_row_of_someone_else_is_not_found_and_untouched(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    theirs = await put(session, app_role, PM, "Private")
    for method, tail in (("POST", f"/{theirs}/read"), ("DELETE", f"/{theirs}")):
        response = await call(api, method, f"{URL}{tail}", ADMIN)
        assert response.status_code == 404, tail
        assert response.json()["error"]["code"] == "not_found"
    assert await row(session, app_role, theirs) == {"read_at": None, "cleared_at": None}
    missing = await call(api, "POST", f"{URL}/{uuid.uuid4()}/read", ADMIN)
    assert missing.status_code == 404
    assert (await call(api, "DELETE", f"{URL}/{uuid.uuid4()}", ADMIN)).status_code == 404
    assert (await call(api, "POST", f"{URL}/not-a-uuid/read", ADMIN)).status_code == 422


async def test_a_cleared_row_cannot_be_marked_read(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ident = await put(session, app_role, ADMIN, "gone", cleared=True)
    assert (await call(api, "POST", f"{URL}/{ident}/read", ADMIN)).status_code == 404


# --- clear one --------------------------------------------------------------------------------


async def test_clearing_one_hides_it_keeps_the_row_and_is_idempotent(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    keep = await put(session, app_role, ADMIN, "keep", minute=1)
    drop = await put(session, app_role, ADMIN, "drop", minute=2)
    response = await call(api, "DELETE", f"{URL}/{drop}", ADMIN)
    assert response.status_code == 204
    assert response.content == b""
    assert await titles(api) == ["keep"]
    assert await unread(api) == 1
    first = await row(session, app_role, drop)
    assert first["cleared_at"] is not None  # the row stays for the audit trail
    again = await call(api, "DELETE", f"{URL}/{drop}", ADMIN)
    assert again.status_code == 204
    assert (await row(session, app_role, drop))["cleared_at"] == first["cleared_at"]
    assert (await row(session, app_role, keep))["cleared_at"] is None


# --- the bulk calls ---------------------------------------------------------------------------


async def test_read_all_marks_what_the_list_shows_and_nothing_else(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    cedar, maple = await project(api, "cedar"), await project(api, "maple")
    wide = await put(session, app_role, ADMIN, "wide")
    in_cedar = await put(session, app_role, ADMIN, "cedar", project_id=cedar)
    in_maple = await put(session, app_role, ADMIN, "maple", project_id=maple)
    cleared = await put(session, app_role, ADMIN, "cleared", cleared=True)
    theirs = await put(session, app_role, PM, "theirs")

    result = await ok(
        await call(api, "POST", f"{URL}/read-all", ADMIN, params={"project_id": cedar})
    )
    assert result == {"updated": 2}
    assert (await row(session, app_role, wide))["read_at"] is not None
    assert (await row(session, app_role, in_cedar))["read_at"] is not None
    assert (await row(session, app_role, in_maple))["read_at"] is None
    assert (await row(session, app_role, cleared))["read_at"] is None
    assert (await row(session, app_role, theirs))["read_at"] is None
    assert await unread(api) == 1

    assert await ok(await call(api, "POST", f"{URL}/read-all", ADMIN)) == {"updated": 1}
    assert await ok(await call(api, "POST", f"{URL}/read-all", ADMIN)) == {"updated": 0}
    assert await unread(api, PM) == 1


async def test_read_all_keeps_the_first_read_time(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ident = await put(session, app_role, ADMIN, "old", read=True)
    await put(session, app_role, ADMIN, "fresh")
    assert await ok(await call(api, "POST", f"{URL}/read-all", ADMIN)) == {"updated": 1}
    assert (await row(session, app_role, ident))["read_at"] == BASE


async def test_clear_all_hides_what_the_list_shows_and_nothing_else(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    cedar, maple = await project(api, "cedar"), await project(api, "maple")
    await put(session, app_role, ADMIN, "wide", minute=1)
    await put(session, app_role, ADMIN, "cedar", project_id=cedar, minute=2, read=True)
    in_maple = await put(session, app_role, ADMIN, "maple", project_id=maple, minute=3)
    theirs = await put(session, app_role, PM, "theirs")

    result = await ok(
        await call(api, "POST", f"{URL}/clear-all", ADMIN, params={"project_id": cedar})
    )
    assert result == {"cleared": 2}  # read rows are cleared too
    assert await titles(api) == ["maple"]
    assert (await row(session, app_role, in_maple))["cleared_at"] is None
    assert (await row(session, app_role, theirs))["cleared_at"] is None

    assert await ok(await call(api, "POST", f"{URL}/clear-all", ADMIN)) == {"cleared": 1}
    assert await ok(await call(api, "POST", f"{URL}/clear-all", ADMIN)) == {"cleared": 0}
    assert await titles(api) == []
    assert await titles(api, PM) == ["theirs"]


# --- other people and other organizations -----------------------------------------------------


async def test_another_organization_sees_none_of_it(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    cedar = await project(api, "cedar")
    ident = await put(session, app_role, ADMIN, "Acme only", project_id=cedar)
    assert await titles(api, BETA) == []
    assert await titles(api, BETA, project_id=cedar) == []
    assert await unread(api, BETA) == 0
    assert (await call(api, "POST", f"{URL}/{ident}/read", BETA)).status_code == 404
    assert (await call(api, "DELETE", f"{URL}/{ident}", BETA)).status_code == 404
    assert await ok(await call(api, "POST", f"{URL}/read-all", BETA)) == {"updated": 0}
    assert await ok(await call(api, "POST", f"{URL}/clear-all", BETA)) == {"cleared": 0}
    assert await row(session, app_role, ident) == {"read_at": None, "cleared_at": None}


# --- bad input --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 51},
        {"limit": -1},
        {"limit": "many"},
        {"cursor": "not-a-cursor"},
        {"cursor": "x" * 201},
        {"project_id": "not-a-uuid"},
        {"unread_only": "maybe"},
    ],
)
async def test_bad_query_values_are_422(api: AsyncClient, params: dict[str, Any]) -> None:
    response = await call(api, "GET", URL, ADMIN, params=params)
    assert response.status_code == 422
    assert response.json()["error"]["code"] in {"validation_error", "unprocessable"}


async def test_the_largest_page_is_fifty(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    for n in range(51):
        await put(session, app_role, ADMIN, f"n{n}", minute=n)
    page = await ok(await call(api, "GET", URL, ADMIN, params={"limit": 50}))
    assert len(page["items"]) == 50
    assert page["next_cursor"]
    assert page["unread_count"] == 51
    assert len(await titles(api)) == 20  # the default
    for bad in ("project_id=not-a-uuid",):
        for tail in ("/unread-count", "/read-all", "/clear-all"):
            method = "GET" if tail == "/unread-count" else "POST"
            assert (await call(api, method, f"{URL}{tail}?{bad}", ADMIN)).status_code == 422
