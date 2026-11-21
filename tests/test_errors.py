from typing import Any

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import get_settings
from app.core.errors import ForbiddenError, NotFoundError, RateLimitedError, UnauthorizedError
from app.main import create_app


async def test_unknown_route_uses_error_envelope(client: AsyncClient) -> None:
    response = await client.get("/api/v1/nope")
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["request_id"] == response.headers["x-request-id"]


async def test_wrong_method_uses_error_envelope(client: AsyncClient) -> None:
    response = await client.put("/health/live")
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "method_not_allowed"


async def test_unhandled_exception_is_hidden_from_client() -> None:
    app: FastAPI = create_app(get_settings())

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        response = await http.get("/boom")

    assert response.status_code == 500
    assert "secret internal detail" not in response.text
    assert response.json()["error"]["code"] == "internal_error"
    assert response.json()["error"]["request_id"]


async def _call(error: Exception) -> Any:
    app: FastAPI = create_app(get_settings())

    @app.get("/fail")
    async def fail() -> None:
        raise error

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        return await http.get("/fail")


async def test_401_carries_the_bearer_challenge_header() -> None:
    response = await _call(UnauthorizedError())
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "unauthorized"


async def test_403_uses_the_error_envelope() -> None:
    response = await _call(ForbiddenError())
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"


async def test_429_carries_retry_after_and_never_less_than_one_second() -> None:
    response = await _call(RateLimitedError(retry_after=42))
    assert response.status_code == 429
    assert response.headers["retry-after"] == "42"
    assert response.json()["error"]["code"] == "rate_limited"
    assert (await _call(RateLimitedError(retry_after=0))).headers["retry-after"] == "1"


async def test_custom_headers_are_merged_with_the_request_id() -> None:
    response = await _call(NotFoundError(headers={"X-Hint": "gone"}))
    assert response.headers["x-hint"] == "gone"
    assert response.headers["x-request-id"]
