"""How the acceptance fixture builders reach the application (synthetic data only).

The builders in ``seed_fpna_fixtures_demo`` and ``seed_fpna_f14_demo`` talk to a ``Runtime``: an
authenticated API call as a named account, a statement in the organization's tenant, and ``settle``,
which lets queued work (forecast jobs, document scans) advance. ``HttpRuntime`` is the running local
API plus its database, used by the command line; the tests give the same builders the in-process
application instead, so a builder is proved on a test database before it ever runs on the demo.

Accounts are named by role, not by person: ``maker`` prepares and submits, ``checker`` decides (a
different person, so no one approves their own record).
"""

import asyncio
import uuid
from typing import Any, Protocol

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.session import create_session_factory
from app.db.tenancy import bind_tenant
from scripts.throttle import retry_after


class Refused(Exception):
    """The API answered with an unexpected status; ``status`` and ``body`` say what it said."""

    def __init__(self, method: str, tail: str, status: int, body: str) -> None:
        super().__init__(f"{method} {tail} -> {status} {body[:300]}")
        self.status = status
        self.body = body


class Runtime(Protocol):
    org: uuid.UUID

    async def call(
        self,
        who: str,
        method: str,
        tail: str,
        body: Any = None,
        *,
        params: Any = None,
        files: Any = None,
        expect: tuple[int, ...] = (200, 201, 202),
    ) -> Any: ...

    async def execute(self, statement: str, **params: Any) -> None: ...

    async def scalar(self, statement: str, **params: Any) -> Any: ...

    async def rows(self, statement: str, **params: Any) -> list[Any]: ...

    async def settle(self) -> None: ...

    def email(self, who: str) -> str: ...


class HttpRuntime:
    """The local API (one sign-in per account, the throttle waited out, never reset) and its database."""

    def __init__(
        self,
        api: str,
        creds: dict[str, dict[str, str]],
        engine: AsyncEngine,
        org: uuid.UUID,
        roles: dict[str, str],
    ) -> None:
        self.http = httpx.AsyncClient(base_url=api.rstrip("/") + "/api/v1", timeout=180)
        self.creds = creds
        self.engine = engine
        self.org = org
        self.roles = roles  # runtime role -> key in the credentials file
        self.tokens: dict[str, str] = {}

    async def aclose(self) -> None:
        await self.http.aclose()

    def email(self, who: str) -> str:
        return self.creds[self.roles[who]]["email"]

    async def _token(self, who: str) -> str:
        if who not in self.tokens:
            r = await self.http.post("/auth/login", json=self.creds[self.roles[who]])
            for _ in range(30):
                if r.status_code != 429:
                    break
                await asyncio.sleep(retry_after(r))
                r = await self.http.post("/auth/login", json=self.creds[self.roles[who]])
            r.raise_for_status()
            self.tokens[who] = r.json()["access_token"]
        return self.tokens[who]

    async def call(
        self,
        who: str,
        method: str,
        tail: str,
        body: Any = None,
        *,
        params: Any = None,
        files: Any = None,
        expect: tuple[int, ...] = (200, 201, 202),
    ) -> Any:
        headers = {
            "Authorization": f"Bearer {await self._token(who)}",
            "Idempotency-Key": uuid.uuid4().hex,
        }
        r = await self.http.request(
            method, tail, json=body, params=params, files=files, headers=headers
        )
        if r.status_code not in expect:
            raise Refused(method, tail, r.status_code, r.text)
        return r.json() if r.content else None

    async def execute(self, statement: str, **params: Any) -> None:
        async with create_session_factory(self.engine)() as s:
            await bind_tenant(s, self.org)
            await s.execute(text(statement), {"o": self.org, **params})
            await s.commit()

    async def scalar(self, statement: str, **params: Any) -> Any:
        async with create_session_factory(self.engine)() as s:
            await bind_tenant(s, self.org)
            value = await s.scalar(text(statement), {"o": self.org, **params})
            await (
                s.commit()
            )  # an INSERT ... RETURNING must persist, as it does in the shared test session
            return value

    async def rows(self, statement: str, **params: Any) -> list[Any]:
        async with create_session_factory(self.engine)() as s:
            await bind_tenant(s, self.org)
            return list((await s.execute(text(statement), {"o": self.org, **params})).all())

    async def settle(self) -> None:
        await asyncio.sleep(5)  # the local worker runs jobs and scans files on its own schedule
