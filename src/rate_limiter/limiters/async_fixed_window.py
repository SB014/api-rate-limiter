from datetime import datetime, timedelta

from rate_limiter.enums import Algorithm, RateLimitStatus
from rate_limiter.limiters.redis_base import AsyncRedisRateLimiter
from rate_limiter.models import RateLimitKey, RateLimitResult


class AsyncFixedWindowLimiter(AsyncRedisRateLimiter):
    """Redis string counter. The key's TTL IS the window."""

    ALGORITHM = Algorithm.FIXED_WINDOW

    # INCR creates the key at 1 if it doesn't exist, so no GET is needed first.
    # The TTL is set ONCE, by the request that opens the window. Refreshing it on
    # every request would mean a busy key's window never closes.
    # Atomic, so the key can never be left without a TTL (= blocked forever).
    SCRIPT = """
    local count = redis.call('INCR', KEYS[1])
    if count == 1 then
        redis.call('EXPIRE', KEYS[1], ARGV[1])
    end
    return {count, redis.call('PTTL', KEYS[1])}
    """

    async def is_allowed(self, key: RateLimitKey) -> RateLimitResult:
        count, ttl_ms = await self._run_script(key, self.rule.window_seconds)

        # seconds until Redis deletes the key and a new window can start
        ttl = max(0, ttl_ms) / 1000

        # count <= requests (not <) because count already includes this request
        allowed = count <= self.rule.requests

        return RateLimitResult(
            status=RateLimitStatus.ALLOWED if allowed else RateLimitStatus.DENIED,
            limit=self.rule.requests,
            remaining=max(0, self.rule.requests - count),
            reset_at=datetime.now() + timedelta(seconds=ttl),
            retry_after=0.0 if allowed else ttl,
        )
