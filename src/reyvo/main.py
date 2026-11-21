from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from scalar_fastapi import get_scalar_api_reference

from reyvo.api.health import router as health_router
from reyvo.api.v1.router import api_router
from reyvo.core.access_log import install_access_log_filter
from reyvo.core.config import Settings, get_settings, set_settings
from reyvo.core.exceptions import AppError
from reyvo.core.redis import close_redis
from reyvo.core.request_context import get_request_id, set_request_id
from reyvo.db.session import (
    build_engine,
    build_session_factory,
    dispose_engine,
    init_models,
)
from reyvo.services import billing_service
from reyvo.workers.queue import close_job_queue

logger = logging.getLogger("reyvo")


def _error_response(
    *,
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": details or {},
                "request_id": get_request_id(),
            }
        },
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    if settings.is_production:
        if settings.secret_key == Settings._LOCAL_DEV_SECRET_KEY:
            raise RuntimeError("Production requires a non-default SECRET_KEY.")
        if not settings.token_encryption_key:
            raise RuntimeError("Production requires TOKEN_ENCRYPTION_KEY to be set.")
        if not settings.email_webhook_secret:
            raise RuntimeError("Production requires EMAIL_WEBHOOK_SECRET to be set.")
        if not settings.cors_origin_list or any(
            origin.strip().lower() in {"*", "http://localhost:3000", "http://localhost:5173"}
            for origin in settings.cors_origin_list
        ):
            raise RuntimeError(
                "Production requires CORS_ORIGINS to be restricted to trusted domains."
            )
    set_settings(settings)

    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    install_access_log_filter()

    engine = build_engine(settings)
    session_factory = build_session_factory(engine)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.auto_create_tables:
            await init_models(engine)
            async with session_factory() as session:
                await billing_service.ensure_default_plans(session)
        yield
        await close_job_queue()
        await close_redis()
        await dispose_engine(engine)

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description=(
            "Multi-tenant outbound growth platform for staffing agencies. "
            "Tenant scope is derived from the authenticated access token."
        ),
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json",
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        set_request_id(request_id)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        return _error_response(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            details=exc.details,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _error_response(
            status_code=422,
            code="validation_error",
            message="The request payload is not valid.",
            details={"errors": jsonable_encoder(exc.errors())},
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error while processing request %s", get_request_id())
        return _error_response(
            status_code=500,
            code="internal_error",
            message="An unexpected error occurred.",
        )

    app.include_router(health_router)
    app.include_router(api_router, prefix=settings.api_v1_prefix)

    @app.get("/docs", include_in_schema=False)
    async def scalar_docs():
        if settings.is_production:
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        return get_scalar_api_reference(
            openapi_url=app.openapi_url,
            title=f"{settings.app_name} - API Reference",
            persist_auth=True,
            telemetry=False,
        )

    @app.get("/", include_in_schema=False)
    async def root() -> dict[str, str]:
        return {
            "service": settings.app_name,
            "version": "0.1.0",
            "docs": "/docs",
        }

    return app


app = create_app()
