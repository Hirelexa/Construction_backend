"""Leak guards: repeated traffic must not strand connections, sessions or tasks."""

import asyncio
import gc

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.core.config import get_settings
from app.main import create_app


def _live(kind: type) -> int:
    gc.collect()
    return sum(1 for obj in gc.get_objects() if isinstance(obj, kind))


async def test_traffic_releases_every_connection_and_session() -> None:
    app = create_app(get_settings())
    baseline_tasks = len(asyncio.all_tasks())
    baseline_sessions = _live(AsyncSession)
    baseline_connections = _live(AsyncConnection)
    async with app.router.lifespan_context(app):
        engine: AsyncEngine = app.state.engine
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as http:
            for _ in range(150):
                assert (await http.get("/health/ready")).status_code == 200
                assert (await http.get("/api/v1/projects")).status_code == 200
                assert (await http.get("/api/v1/projects/not-a-uuid")).status_code == 422

        assert engine.pool.checkedout() == 0  # type: ignore[attr-defined]
        assert _live(AsyncSession) <= baseline_sessions
        assert _live(AsyncConnection) <= baseline_connections

    assert len(asyncio.all_tasks()) <= baseline_tasks
