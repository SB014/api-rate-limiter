import math
import time
from datetime import datetime, timedelta

from rate_limiter.enums import Algorithm, RateLimitStatus
from rate_limiter.limiters.redis_base import DEFAULT_REDIS_URL, AsyncRedisRateLimiter
from rate_limiter.models import RateLimitKey, RateLimitResult, RateLimitRule


class AsyncTokenBucketLimiter(AsyncRedisRateLimiter):
    """Redis hash with two related fields: token_count and last_refill."""

    ALGORITHM = Algorithm.TOKEN_BUCKET

    # ARGV: capacity, refill_rate, now, ttl_seconds
    #
    # A missing bucket counts as a full one, so a first request needs no special
    # case. Refill is lazy: tokens earned since last_refill are added on access.
    # `max(0, ...)` guards against servers whose clocks disagree slightly.
    # Fractions of a token are kept — rounding them down on every request would
    # make the real refill rate slower than the configured one.
    SCRIPT = """
    local capacity, rate, now = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
    local data = redis.call('HMGET', KEYS[1], 'token_count', 'last_refill')
    local tokens = tonumber(data[1]) or capacity
    local last_refill = tonumber(data[2]) or now
    tokens = math.min(capacity, tokens + math.max(0, now - last_refill) * rate)
    local allowed = 0
    if tokens >= 1 then
        tokens = tokens - 1
        allowed = 1
    end
    local tokens_str = string.format('%.17g', tokens)
    redis.call('HSET', KEYS[1], 'token_count', tokens_str,
               'last_refill', string.format('%.17g', math.max(now, last_refill)))
    redis.call('EXPIRE', KEYS[1], ARGV[4])
    return {allowed, tokens_str}
    """

    def __init__(self, rule: RateLimitRule, redis_url: str = DEFAULT_REDIS_URL):
        super().__init__(rule, redis_url)
        # tokens earned per second (e.g. 100 req / 60s = 1.67 tokens/sec)
        self._refill_rate = rule.requests / rule.window_seconds

        # burst is the bucket's capacity, NOT the refill rate
        # burst=0 means not configured — fall back to rule.requests
        self._capacity = rule.burst if rule.burst > 0 else rule.requests

        # after this long the bucket is full again, and a missing bucket also
        # counts as full — so expiry frees memory without changing any decision
        self._ttl = math.ceil(self._capacity / self._refill_rate) + 1

    async def is_allowed(self, key: RateLimitKey) -> RateLimitResult:
        # time.time() not time.monotonic() — must be comparable across servers
        allowed, tokens = await self._run_script(
            key, self._capacity, self._refill_rate, time.time(), self._ttl
        )
        tokens = float(tokens)

        # time until one whole token is available. Uses the deficit (1 - tokens),
        # not 1 / rate, which overestimates when a partial token already exists
        next_token_in = max(0.0, 1 - tokens) / self._refill_rate

        return RateLimitResult(
            status=RateLimitStatus.ALLOWED if allowed else RateLimitStatus.DENIED,
            limit=self.rule.requests,
            remaining=int(tokens),  # you can't use half a token
            reset_at=datetime.now() + timedelta(seconds=next_token_in),
            retry_after=0.0 if allowed else next_token_in,
        )
