import time
from datetime import datetime, timedelta
from uuid import uuid4

from rate_limiter.enums import Algorithm, RateLimitStatus
from rate_limiter.limiters.redis_base import AsyncRedisRateLimiter
from rate_limiter.models import RateLimitKey, RateLimitResult


class AsyncSlidingWindowLimiter(AsyncRedisRateLimiter):
    """Redis sorted set — one entry per allowed request, scored by timestamp."""

    ALGORITHM = Algorithm.SLIDING_WINDOW

    # ARGV: now, window_seconds, limit, unique member
    #
    # 1. drop timestamps that have left the window — this is what makes it slide
    # 2. count what's left; add this request only if there is room, so denied
    #    requests don't consume quota
    # 3. EXPIRE is only cleanup for idle users; the window logic is step 1
    #
    # Returns the oldest timestamp too: that is when the next slot frees up.
    # (as a string — Lua numbers lose their decimals when returned to the client)
    SCRIPT = """
    local now, window, limit = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
    redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
    local count = redis.call('ZCARD', KEYS[1])
    local allowed = 0
    if count < limit then
        redis.call('ZADD', KEYS[1], ARGV[1], ARGV[4])
        redis.call('EXPIRE', KEYS[1], ARGV[2])
        count = count + 1
        allowed = 1
    end
    local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    return {allowed, count, oldest[2]}
    """

    async def is_allowed(self, key: RateLimitKey) -> RateLimitResult:
        # time.time() not time.monotonic() — scores are compared across servers,
        # and monotonic clocks are relative to each machine's boot
        now = time.time()

        # the member must be unique per request: with the timestamp alone, two
        # requests in the same instant would overwrite each other and count as one
        allowed, count, oldest = await self._run_script(
            key, now, self.rule.window_seconds, self.rule.requests, uuid4().hex
        )

        # capacity frees when the oldest request leaves the window
        frees_in = max(0.0, float(oldest) + self.rule.window_seconds - now)

        return RateLimitResult(
            status=RateLimitStatus.ALLOWED if allowed else RateLimitStatus.DENIED,
            limit=self.rule.requests,
            remaining=self.rule.requests - count,
            reset_at=datetime.now() + timedelta(seconds=frees_in),
            retry_after=0.0 if allowed else frees_in,
        )
