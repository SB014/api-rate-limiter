import time
from typing import Collection
from uuid import uuid4

import structlog
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response, JSONResponse
from starlette.types import ASGIApp

from rate_limiter.enums import Scope
from rate_limiter.exceptions import RedisError
from rate_limiter.identifiers import resolve_identifier
from rate_limiter.models import RateLimitKey

logger = structlog.get_logger("rate_limiter")


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """
    Logs one line per request and gives each request an ID, returned as
    X-Request-ID. The ID is stored in a context variable, so every log line
    written while handling the request carries it automatically — concurrent
    requests don't mix, because each runs in its own asyncio context.
    """

    def __init__(self, app: ASGIApp, quiet_paths: Collection[str] = ()):
        super().__init__(app)
        # health checks and scrapes run every few seconds; log them at debug
        self._quiet_paths = frozenset(quiet_paths)

    async def dispatch(self, request: Request, call_next) -> Response:
        request_id = uuid4().hex
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)

        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            logger.exception("request_failed", method=request.method, path=request.url.path)
            raise

        log = logger.debug if request.url.path in self._quiet_paths else logger.info
        log(
            "request",
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            client_ip=resolve_identifier(request),
            duration_ms=round((time.perf_counter() - start) * 1000, 2),
        )
        response.headers["X-Request-ID"] = request_id
        return response


class RateLimitMiddleware(BaseHTTPMiddleware):

    def __init__(
        self,
        app: ASGIApp,
        scope: Scope = Scope.IP,
        rule_name: str = "default",
        exempt_paths: Collection[str] = (),
        fail_open: bool = True,
    ):
        # limiter is NOT passed here — it doesn't exist yet at registration time
        # add_middleware() runs BEFORE lifespan creates the limiter
        # everything accepted here is plain configuration that doesn't depend on lifespan
        super().__init__(app)
        self._scope = scope
        self._rule_name = rule_name
        self._exempt_paths = frozenset(exempt_paths)
        self._fail_open = fail_open

    async def dispatch(self, request: Request, call_next) -> Response:
        if request.url.path in self._exempt_paths:
            return await call_next(request)

        # fetch the limiter from app.state on EVERY request, not once at construction
        # by the time any request arrives, lifespan has already run and set app.state.limiter
        limiter = request.app.state.limiter
        metrics = request.app.state.metrics

        # build RL key using instance-level scope/rule_name (set once at registration)
        # combined with the per-request client IP
        rl_key = RateLimitKey(
            identifier=resolve_identifier(request), scope=self._scope, rule_name=self._rule_name
        )

        try:
            with metrics.time_check():
                rl_result = await limiter.is_allowed(rl_key)
        except RedisError as exc:
            # Redis is down, so there is no way to know whether this caller is over
            # the limit. Fail open: the API stays up, unprotected. Fail closed: the
            # API stays protected but goes down along with Redis.
            metrics.record("error")
            logger.error("rate_limit_check_failed", error=str(exc), fail_open=self._fail_open)
            if self._fail_open:
                return await call_next(request)
            return JSONResponse(status_code=503, content={"error": "Rate limiter unavailable"})

        if rl_result.is_allowed:
            metrics.record("allowed")
            response = await call_next(request)

            # setdefault, not assignment: a route with its own stricter limit may have
            # returned a 429 with its own headers, and those are the ones that apply
            for key, value in rl_result.headers.items():
                response.headers.setdefault(key, value)

            return response

        # request denied — route handler never runs, respond immediately with 429
        metrics.record("denied")
        logger.warning(
            "rate_limit_exceeded",
            client_ip=rl_key.identifier,
            limit=rl_result.limit,
            retry_after=round(rl_result.retry_after, 3),
        )
        return JSONResponse(
            status_code=429,
            content={"error": "Rate limit exceeded", "retry_after": rl_result.retry_after},
            headers=rl_result.headers,
        )
