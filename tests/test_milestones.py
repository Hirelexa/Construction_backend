# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Construction milestones: each tower's steps in order, which open one after another, with the
progress worked out from them."""

import uuid
from typing import Any

from httpx import AsyncClient

from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    VIEWER,
    api,
    call,
    ok,
    world,
)


async def tower(api: AsyncClient) -> tuple[str, str]:
    project = await ok(
        await call(api, "POST", "/projects", ADMIN, json={"code": "elm", "name": "Elm"}), 201
    )
    block = await ok(
        await call(
            api,
            "POST",
            f"/projects/{project['id']}/towers",
            ADMIN,
            json={"name": "A", "floors": 10},
        ),
        201,
    )
    return project["id"], block["id"]


async def add(api: AsyncClient, project: str, tower_id: str, name: str) -> Any:
    return await ok(
        await call(
            api,
            "POST",
            f"/projects/{project}/milestones",
            ADMIN,
            json={"tower_id": tower_id, "name": name},
        ),
        201,
    )


async def move(api: AsyncClient, project: str, milestone: str, status: str, code: int = 200) -> Any:
    return await ok(
        await call(
            api,
            "PATCH",
            f"/projects/{project}/milestones/{milestone}",
            ADMIN,
            json={"status": status},
        ),
        code,
    )


async def test_steps_open_in_order_and_progress_follows(api: AsyncClient) -> None:
    project, tower_id = await tower(api)
    empty = await ok(
        await call(
            api, "GET", f"/projects/{project}/milestones", VIEWER, params={"tower_id": tower_id}
        )
    )
    assert empty["progress"]["total"] == 0
    assert empty["progress"]["percent"] == 0

    await add(api, project, tower_id, "Excavation")
    await add(api, project, tower_id, "Foundation")
    report = await add(api, project, tower_id, "Plinth")
    first, second, third = report["items"]
    assert [m["seq"] for m in report["items"]] == [1, 2, 3]
    assert second["locked"]
    assert second["opens_after"] == "Excavation"
    assert report["progress"]["up_next"] == "Excavation"

    # Foundation cannot start before excavation is completed.
    await move(api, project, second["id"], "in_progress", 409)
    started = await move(api, project, first["id"], "in_progress")
    assert started["progress"]["in_progress_name"] == "Excavation"
    # Already in progress.
    await move(api, project, first["id"], "in_progress", 409)
    done = await move(api, project, first["id"], "completed")
    assert done["items"][0]["completed_at"] is not None
    assert done["progress"]["last_completed"] == "Excavation"
    assert done["progress"]["percent"] == 33
    assert not done["items"][1]["locked"]

    # Reopening is allowed while nothing after it has started.
    reopened = await move(api, project, first["id"], "in_progress")
    assert reopened["items"][0]["completed_at"] is None
    await move(api, project, first["id"], "completed")
    await move(api, project, second["id"], "in_progress")
    # Now Foundation has started, so Excavation stays completed.
    await move(api, project, first["id"], "in_progress", 409)
    # A step in progress can go back to not started.
    back = await move(api, project, second["id"], "yet_to_start")
    assert back["progress"]["in_progress"] == 0
    # A step that has not started cannot jump straight to completed.
    await move(api, project, third["id"], "completed", 409)


async def test_milestones_need_a_known_tower_and_the_right_role(api: AsyncClient) -> None:
    project, tower_id = await tower(api)
    unknown_tower = await call(
        api,
        "POST",
        f"/projects/{project}/milestones",
        ADMIN,
        json={"tower_id": str(uuid.uuid4()), "name": "Slab"},
    )
    assert unknown_tower.status_code == 404
    missing = await call(
        api,
        "PATCH",
        f"/projects/{project}/milestones/{uuid.uuid4()}",
        ADMIN,
        json={"status": "in_progress"},
    )
    assert missing.status_code == 404
    unread = await call(
        api, "GET", f"/projects/{project}/milestones", ADMIN, params={"tower_id": str(uuid.uuid4())}
    )
    assert unread.status_code == 404
    # A viewer may read but not change.
    refused = await call(
        api,
        "POST",
        f"/projects/{project}/milestones",
        VIEWER,
        json={"tower_id": tower_id, "name": "Slab"},
    )
    assert refused.status_code == 403
    # Another organization does not see the tower at all.
    other = await call(
        api, "GET", f"/projects/{project}/milestones", BETA, params={"tower_id": tower_id}
    )
    assert other.status_code == 404
