from collections.abc import AsyncIterator

from httpx import ASGITransport, AsyncClient

from app.core.config import get_settings
from app.db.session import get_session
from app.main import create_app


async def test_live(client: AsyncClient) -> None:
    response = await client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_checks_database(client: AsyncClient) -> None:
    response = await client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "up"}


async def test_request_id_is_generated_and_echoed(client: AsyncClient) -> None:
    generated = await client.get("/health/live")
    assert len(generated.headers["x-request-id"]) == 32

    echoed = await client.get("/health/live", headers={"X-Request-ID": "trace-123"})
    assert echoed.headers["x-request-id"] == "trace-123"


async def test_unsafe_request_id_is_replaced(client: AsyncClient) -> None:
    response = await client.get("/health/live", headers={"X-Request-ID": "bad id\twith spaces"})
    assert response.headers["x-request-id"] != "bad id\twith spaces"
    assert len(response.headers["x-request-id"]) == 32


async def test_ready_reports_unavailable_when_database_fails() -> None:
    class BrokenSession:
        async def execute(self, *args: object, **kwargs: object) -> None:
            raise ConnectionError("database is down")

    app = create_app(get_settings())

    async def broken() -> AsyncIterator[BrokenSession]:
        yield BrokenSession()

    app.dependency_overrides[get_session] = broken
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        response = await http.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "down"}


async def test_lifespan_wires_a_working_database_session() -> None:
    """No dependency overrides: exercises the real engine, session factory and shutdown."""
    app = create_app(get_settings())
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as http:
            response = await http.get("/health/ready")
        assert response.status_code == 200
        assert response.json()["database"] == "up"


# --- the browser's pre-flight check, for every header the frontend sends -------------------------

FRONTEND_HEADERS = [
    "authorization",
    "content-type",
    "idempotency-key",
    "x-requested-with",
    "x-file-name",  # marketing assets, spend invoices and bank statements are sent as raw bytes
]


async def test_the_preflight_allows_every_header_the_frontend_sends() -> None:
    origin = "https://app.example.test"
    settings = get_settings().model_copy(update={"cors_origins": [origin]})
    app = create_app(settings)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        for header in FRONTEND_HEADERS:
            response = await http.options(
                "/api/v1/projects/p/marketing/assets",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": header,
                },
            )
            assert response.status_code == 200, f"{header}: {response.status_code} {response.text}"
            allowed = response.headers["access-control-allow-headers"].lower()
            assert header in allowed, header
