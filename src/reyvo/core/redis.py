"""Shared async Redis client.

Redis is optional. When ``REDIS_URL`` is blank the application uses an
in-process rate limiter and the background job queue stays disabled. Callers
should treat :func:`get_redis` as best-effort and handle ``RedisError``; the rate
limiter does this automatically.

The ``redis`` package itself is optional at runtime: if it is not installed the
API still starts and Redis features simply stay disabled.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from reyvo.core.config import get_settings

if TYPE_CHECKING:  # pragma: no cover
    from redis.asyncio import Redis

logger = logging.getLogger(__name__)

try:
    from redis.asyncio import Redis as _RedisClient
    from redis.exceptions import RedisError
except ModuleNotFoundError:  # pragma: no cover - depends on the environment
    _RedisClient = None  # type: ignore[assignment,misc]
    RedisError = OSError  # type: ignore[misc,assignment]

_redis: Redis | None = None


def get_redis() -> Redis | None:
    """Return the process-wide Redis client, or ``None`` when not configured."""

    global _redis
    settings = get_settings()
    if not settings.redis_url:
        return None
    if _RedisClient is None:
        logger.error(
            "REDIS_URL is set but the 'redis' package is not installed; "
            "Redis features stay disabled. Install the project dependencies."
        )
        return None
    if _redis is None:
        _redis = _RedisClient.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=settings.redis_timeout_seconds,
            socket_timeout=settings.redis_timeout_seconds,
            health_check_interval=30,
        )
    return _redis


async def ping_redis() -> bool:
    """Return ``True`` when Redis is configured and reachable."""

    client = get_redis()
    if client is None:
        return False
    try:
        return bool(await client.ping())
    except (RedisError, OSError):
        logger.warning("Redis health check failed.", exc_info=True)
        return False


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None


def reset_redis() -> None:
    """Drop the cached client without closing it (used by tests)."""

    global _redis
    _redis = None
