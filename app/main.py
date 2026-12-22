"""Application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import api_router
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.core.files import MAX_MULTIPART_BYTES
from app.core.logging import configure_logging
from app.core.mailer import build_email_sender
from app.core.middleware import RequestIdMiddleware, UploadLimitMiddleware
from app.core.security.encryption import FieldCipher
from app.core.security.passwords import PasswordService
from app.core.security.tokens import TokenService
from app.db import registry as _registry  # noqa: F401  (all tables known, so foreign keys resolve)
from app.db.session import create_engine, create_session_factory
from app.modules.auth.internal_router import router as internal_router
from app.modules.health.router import router as health_router


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_output=settings.environment != "local")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings)
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(
        title=settings.app_name,
        lifespan=lifespan,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )

    # Innermost: refuses an oversized upload before its body is read (inside CORS, so the browser
    # can read the 413, and inside the request id middleware, so the error carries the id).
    app.add_middleware(UploadLimitMiddleware, max_bytes=MAX_MULTIPART_BYTES)
    app.state.cors_origins = tuple(settings.cors_origins)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,  # the refresh cookie; origins are explicit, never "*"
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "X-Request-ID",
                "X-Requested-With",
                "Idempotency-Key",
                "If-None-Match",
                "X-Intake-Key",
                # The file's name, sent with the raw bytes of a marketing asset, a spend invoice
                # and a bank statement. Without it the browser's preflight is refused and the
                # upload never starts ("Cannot reach the server").
                "X-File-Name",
                "X-Support-Key",
            ],
            expose_headers=["X-Request-ID", "Retry-After", "Content-Disposition", "ETag"],
        )
    app.add_middleware(RequestIdMiddleware)  # added last = outermost, wraps CORS too

    # Stateless services, built once per process. Building them here (not in the lifespan) means
    # production fails at startup if the email backend is unsafe, and test clients get them too.
    app.state.settings = settings
    app.state.email_sender = build_email_sender(settings)
    app.state.password_service = PasswordService.from_settings(settings)
    app.state.token_service = TokenService.from_settings(settings)
    app.state.field_cipher = FieldCipher.from_settings(settings)

    register_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(internal_router)
    app.include_router(api_router)
    return app
