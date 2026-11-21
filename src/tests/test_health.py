from __future__ import annotations

import pytest
from reyvo.core.config import Settings
from reyvo.main import create_app


async def test_health(client):
    response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["environment"] == "test"


async def test_readiness(client):
    response = await client.get("/health/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    # Redis is optional; without REDIS_URL readiness reports it as disabled.
    assert body["redis"] == "disabled"


async def test_request_id_header(client):
    response = await client.get("/health", headers={"X-Request-ID": "test-request-1"})
    assert response.headers["x-request-id"] == "test-request-1"


def test_production_config_guardrails_reject_unsafe_defaults():
    with pytest.raises(ValueError, match="SECRET_KEY"):
        Settings(
            environment="production",
            database_url="postgresql+psycopg://reyvo:reyvo@localhost:5432/reyvo",
            secret_key="local-development-secret-change-me-please",
            token_encryption_key="S3VjcmV0S2V5Zm9yVGVzdHM="
            "S3VjcmV0S2V5Zm9yVGVzdHM=",
            email_webhook_secret="prod-secret",
            cors_origins="https://app.example.com",
        )


def test_create_app_rejects_untrusted_production_cors():
    settings = Settings(
        environment="production",
        database_url="postgresql+psycopg://reyvo:reyvo@localhost:5432/reyvo",
        secret_key="replace-this-with-a-real-prod-secret-1234",
        token_encryption_key="S3VjcmV0S2V5Zm9yVGVzdHM=",
        email_webhook_secret="prod-secret",
        cors_origins="https://app.example.com",
    )
    with pytest.raises(RuntimeError, match="CORS_ORIGINS"):
        create_app(settings.model_copy(update={"cors_origins": "http://localhost:3000"}))


async def test_scalar_api_reference_is_served(client):
    docs = await client.get("/docs")
    assert docs.status_code == 200
    assert "scalar" in docs.text.lower()
    assert "/openapi.json" in docs.text

    schema = await client.get("/openapi.json")
    assert schema.status_code == 200
    assert schema.json()["info"]["title"] == "Reyvo API"

    # The legacy Swagger UI / ReDoc pages are no longer mounted.
    assert (await client.get("/redoc")).status_code == 404
