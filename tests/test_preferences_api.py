# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""User preferences: a person's own settings document, merged key by key, private to them."""

from typing import Any

from httpx import AsyncClient

from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    SALES,
    api,
    call,
    ok,
    world,
)

URL = "/me/preferences"


async def read(api: AsyncClient, who: str = ADMIN) -> dict[str, Any]:
    doc: dict[str, Any] = await ok(await call(api, "GET", URL, who))
    return doc


async def change(api: AsyncClient, who: str = ADMIN, **body: Any) -> dict[str, Any]:
    doc: dict[str, Any] = await ok(await call(api, "PATCH", URL, who, json=body))
    return doc


async def test_a_person_starts_with_no_saved_settings(api: AsyncClient) -> None:
    assert await read(api) == {"data": {}, "updated_at": None}


async def test_settings_are_saved_and_read_back(api: AsyncClient) -> None:
    saved = await change(api, values={"theme": "slate-copper", "sidebar.expanded": False})
    assert saved["data"] == {"theme": "slate-copper", "sidebar.expanded": False}
    assert saved["updated_at"] is not None
    assert await read(api) == saved


async def test_each_call_changes_only_the_keys_it_names(api: AsyncClient) -> None:
    await change(api, values={"theme": "bone-ink"})
    both = await change(api, values={"columns:leads": ["name", "status"]})
    assert both["data"] == {"theme": "bone-ink", "columns:leads": ["name", "status"]}
    # A key is replaced as a whole, and another key is left alone.
    replaced = await change(api, values={"columns:leads": ["name"]})
    assert replaced["data"] == {"theme": "bone-ink", "columns:leads": ["name"]}
    gone = await change(api, remove=["theme"])
    assert gone["data"] == {"columns:leads": ["name"]}
    assert (await read(api))["data"] == {"columns:leads": ["name"]}


async def test_setting_and_removing_in_one_call(api: AsyncClient) -> None:
    await change(api, values={"a": 1, "b": 2})
    done = await change(api, values={"c": {"nested": [1, 2]}}, remove=["a"])
    assert done["data"] == {"b": 2, "c": {"nested": [1, 2]}}


async def test_removing_a_key_that_is_not_there_is_fine(api: AsyncClient) -> None:
    done = await change(api, remove=["never-set"])
    assert done["data"] == {}


async def test_bad_requests_are_refused(api: AsyncClient) -> None:
    bad: list[dict[str, Any]] = [
        {},  # nothing to do
        {"values": {}},
        {"values": {"Theme": "x"}},  # a key is lowercase
        {"values": {"1theme": "x"}},  # and starts with a letter
        {"values": {"a" * 61: "x"}},  # and is not too long
        {"remove": ["bad key"]},
        {"values": {"a": 1}, "remove": ["a"]},  # not both
        {"values": {"a": "x" * 20000}},  # a value is bounded
        {"values": {"a": 1}, "extra": True},  # nothing unknown
    ]
    for body in bad:
        response = await call(api, "PATCH", URL, ADMIN, json=body)
        assert response.status_code == 422, body


async def test_the_whole_document_is_bounded(api: AsyncClient) -> None:
    chunk = "x" * 12000
    for i in range(5):
        await change(api, values={f"k{i}": chunk})
    response = await call(api, "PATCH", URL, ADMIN, json={"values": {"k5": chunk}})
    assert response.status_code == 422
    # What was already saved is still there.
    assert len((await read(api))["data"]) == 5


async def test_settings_are_private_to_the_person_and_their_organization(
    api: AsyncClient,
) -> None:
    await change(api, ADMIN, values={"theme": "bone-ink"})
    assert (await read(api, SALES))["data"] == {}
    assert (await read(api, BETA))["data"] == {}
    await change(api, SALES, values={"theme": "aqua-mint"})
    assert (await read(api, ADMIN))["data"] == {"theme": "bone-ink"}
    assert (await read(api, SALES))["data"] == {"theme": "aqua-mint"}


async def test_it_needs_a_signed_in_person(api: AsyncClient) -> None:
    assert (await call(api, "GET", URL, None)).status_code == 401
    assert (await call(api, "PATCH", URL, None, json={"values": {"a": 1}})).status_code == 401
