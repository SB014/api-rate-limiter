from typing import Any, ClassVar

import redis.asyncio as aioredis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisPyConnectionError
from redis.exceptions import RedisError as RedisPyError
from redis.exceptions import TimeoutError as RedisPyTimeoutError

from rate_limiter.enums import Algorithm
from rate_limiter.exceptions import RedisConnectionError, RedisOperationError
from rate_limiter.limiters.base import RateLimiter
from rate_limiter.models import RateLimitKey, RateLimitRule

DEFAULT_REDIS_URL = "redis://localhost:6379"

# Every request waits on Redis, so a dead Redis must fail fast instead of
# making every caller hang.
REDIS_TIMEOUT_SECONDS = 1.0
MAX_CONNECTIONS = 50


class AsyncRedisRateLimiter(RateLimiter):
    """
    Intermediate base class — shared Redis plumbing for all Redis-backed
    limiters (fixed window, sliding window, token bucket).

    Does NOT implement is_allowed — that remains abstract from RateLimiter, so
    Python raises TypeError if this class is instantiated directly. Only the
    three concrete subclasses are meant to be used.

    Each subclass supplies SCRIPT, a Lua script that does its whole
    read-decide-write sequence. Redis runs a script as ONE atomic operation.
    Single commands like INCR are atomic on their own, but a sequence such as
    HGETALL -> decide -> HSET is not: another request can read the same old
    value in between, and both get allowed.
    """

    ALGORITHM: ClassVar[Algorithm]
    SCRIPT: ClassVar[str]

    def __init__(self, rule: RateLimitRule, redis_url: str = DEFAULT_REDIS_URL):
        super().__init__(rule)
        self._redis_url = redis_url
        # connection NOT created here — lazy initialisation
        self._redis = None
        self._script = None

    async def get_redis(self):
        """
        Lazily creates and caches a Redis client (with its connection pool) on
        first access. Later calls reuse the same pool, avoiding a new TCP
        connection per request.

        There is no `await` between the None-check and the assignment, so no
        other coroutine can run in between: concurrent first requests cannot
        create duplicate pools. Nothing connects here; a TCP connection is
        opened when the first command is sent.
        """
        if self._redis is None:
            pool = aioredis.BlockingConnectionPool.from_url(
                self._redis_url,
                # a full Blocking pool makes requests WAIT for a free connection.
                # The default pool raises an error instead, so a traffic spike
                # would look like a Redis outage and switch rate limiting off
                max_connections=MAX_CONNECTIONS,
                timeout=REDIS_TIMEOUT_SECONDS,
                encoding="utf-8",
                decode_responses=True,  # ensures Redis returns strings instead of bytes
                socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
                socket_timeout=REDIS_TIMEOUT_SECONDS,
                # one immediate retry covers a stale pooled connection; redis-py's
                # default backoff would hold requests for seconds during an outage
                retry=Retry(NoBackoff(), 1),
            )
            # from_pool() makes the client own the pool, so aclose() closes both
            self._redis = aioredis.Redis.from_pool(pool)
        return self._redis

    def _storage_key(self, key: RateLimitKey) -> str:
        """
        Each algorithm stores a different Redis type, so the algorithm is part
        of the key. Without it, changing RL_ALGORITHM while old keys still exist
        fails with WRONGTYPE.
        """
        return f"{key.redis_key}:{self.ALGORITHM.value}"

    async def _run_script(self, key: RateLimitKey, *args: Any) -> Any:
        """Runs SCRIPT atomically against this key's state."""
        redis = await self.get_redis()
        if self._script is None:
            # sends only the script's hash (EVALSHA) and re-uploads the source
            # automatically if Redis has restarted and forgotten it
            self._script = redis.register_script(self.SCRIPT)
        try:
            return await self._script(keys=[self._storage_key(key)], args=args)
        except (RedisPyConnectionError, RedisPyTimeoutError) as exc:
            raise RedisConnectionError(f"Redis unreachable: {exc}") from exc
        except RedisPyError as exc:
            raise RedisOperationError(f"Rate limit check failed: {exc}") from exc

    async def reset(self, key: RateLimitKey) -> None:
        # deletes all state for this identifier — next request starts fresh
        # used by the admin API and RateLimitContext(reset_on_exit=True)
        redis = await self.get_redis()
        try:
            await redis.delete(self._storage_key(key))
        except (RedisPyConnectionError, RedisPyTimeoutError) as exc:
            raise RedisConnectionError(f"Redis unreachable: {exc}") from exc
        except RedisPyError as exc:
            raise RedisOperationError(f"Reset failed: {exc}") from exc

    async def close(self) -> None:
        """
        Overrides RateLimiter.close(). Called from FastAPI's lifespan during
        shutdown so the connection pool is released instead of leaked.
        """
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None
            self._script = None
