import math
import time
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rate_limiter.config import get_settings
from rate_limiter.enums import Scope
from rate_limiter.exceptions import RateLimitExceeded, RedisError
from rate_limiter.limiters.factory import RateLimiterFactory
from rate_limiter.logging_config import configure_logging
from rate_limiter.metrics import GatewayMetrics
from rate_limiter.middleware import RateLimitMiddleware, RequestLoggingMiddleware
from rate_limiter.models import RateLimitRule
from rate_limiter.routers import admin, metrics, proxy

logger = structlog.get_logger("rate_limiter")

# health checks and Prometheus scrapes must keep working while a client is over
# its limit: a 429 on /health would make Docker report a healthy container as dead
OPERATIONAL_PATHS = ("/health", "/metrics")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Runs once at server startup (before yield) and once at shutdown (after yield).
    This is where the single shared limiter instance is created — NOT as a
    module-level global.

    Why app.state and not a module-level global:
    app.state is scoped to this specific FastAPI instance. Tests can create
    a fresh app with its own isolated state — no shared global, no leakage
    between test runs or between multiple app instances in the same process.
    """
    # read configuration once at startup — cached via @lru_cache in get_settings()
    settings = get_settings()

    # build the rule from settings — scope hardcoded to IP since Settings
    # doesn't currently expose a configurable scope field
    rule = RateLimitRule(
        requests=settings.rate_limit.requests,
        window_seconds=settings.rate_limit.window_seconds,
        algorithm=settings.algorithm,
        scope=Scope.IP,
        burst=settings.rate_limit.burst,
    )

    # factory picks the correct concrete limiter class based on configured algorithm
    # stored on app.state — middleware reads it fresh on every request via
    # request.app.state.limiter (see middleware.py) rather than at __init__ time
    app.state.limiter = RateLimiterFactory.create(
        algorithm=settings.algorithm, rule=rule, redis_url=settings.redis.url
    )
    app.state.metrics = GatewayMetrics(settings.algorithm)

    logger.info(
        "gateway_started",
        algorithm=settings.algorithm.value,
        requests=rule.requests,
        window_seconds=rule.window_seconds,
        burst=rule.burst,
        redis_host=settings.redis.host,
    )

    yield  # server runs and accepts requests here

    # cleanup on shutdown — closes the Redis connection pool gracefully
    # instead of leaking connections when the process exits
    await app.state.limiter.close()
    logger.info("gateway_stopped")


async def handle_rate_limit_exceeded(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    # raised by @rate_limit, RateLimitDescriptor and RateLimitContext inside a route —
    # without this handler the client would see a 500 instead of a 429
    return JSONResponse(
        status_code=429,
        content={"error": "Rate limit exceeded", "retry_after": exc.retry_after},
        headers={
            "Retry-After": str(math.ceil(exc.retry_after)),
            "X-RateLimit-Limit": str(exc.limit),
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(math.ceil(time.time() + exc.retry_after)),
        },
    )


async def handle_redis_error(request: Request, exc: RedisError) -> JSONResponse:
    logger.error("redis_error", path=request.url.path, error=str(exc))
    return JSONResponse(status_code=503, content={"error": "Rate limiter unavailable"})


def create_app() -> FastAPI:
    """Builds a complete, independent gateway. Tests call this for a fresh app."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.debug)

    app = FastAPI(title="Rate Limiter Gateway", lifespan=lifespan)

    # middleware is registered BEFORE lifespan has run, so the limiter does NOT
    # exist yet at this line. That is fine: dispatch() fetches it per request.
    app.add_middleware(
        RateLimitMiddleware, exempt_paths=OPERATIONAL_PATHS, fail_open=settings.fail_open
    )
    # the middleware added LAST runs FIRST, so logging wraps rate limiting
    # and 429 responses are logged too
    app.add_middleware(RequestLoggingMiddleware, quiet_paths=OPERATIONAL_PATHS)

    app.add_exception_handler(RateLimitExceeded, handle_rate_limit_exceeded)
    app.add_exception_handler(RedisError, handle_redis_error)

    app.include_router(admin.router)
    app.include_router(proxy.router)
    app.include_router(metrics.router)

    @app.get("/health")
    async def health_check():
        # liveness only: "is this process responding", so it doesn't touch Redis
        return {"status": "ok"}

    return app


app = create_app()
