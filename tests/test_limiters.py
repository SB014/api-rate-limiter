import asyncio

import pytest

from rate_limiter import (
    Algorithm,
    InvalidConfigurationError,
    RateLimiterFactory,
    RateLimitKey,
    RateLimitRule,
    RedisConnectionError,
    RedisOperationError,
    Scope,
)

ALL_ALGORITHMS = list(Algorithm)


def make(algorithm, requests=3, window_seconds=60, burst=0):
    return RateLimiterFactory.create(algorithm, RateLimitRule(requests, window_seconds, burst=burst))


# ---- behaviour every algorithm must share ----


@pytest.mark.parametrize("algorithm", ALL_ALGORITHMS)
async def test_allows_up_to_the_limit_then_denies(algorithm, key, clock):
    limiter = make(algorithm)
    results = [await limiter.is_allowed(key) for _ in range(4)]

    assert [r.is_allowed for r in results] == [True, True, True, False]
    assert [r.remaining for r in results] == [2, 1, 0, 0]
    assert all(r.retry_after == 0 for r in results[:3])
    assert results[3].retry_after > 0


@pytest.mark.parametrize("algorithm", ALL_ALGORITHMS)
async def test_concurrent_requests_never_exceed_the_limit(algorithm, key):
    # the check used to be several separate Redis commands, so concurrent requests
    # all read the same old value: a limit of 10 let through all 200
    limiter = make(algorithm, requests=10)
    results = await asyncio.gather(*[limiter.is_allowed(key) for _ in range(200)])
    assert sum(r.is_allowed for r in results) == 10


@pytest.mark.parametrize("algorithm", ALL_ALGORITHMS)
async def test_two_gateway_instances_share_one_limit(algorithm, key):
    first, second = make(algorithm), make(algorithm)
    results = [await limiter.is_allowed(key) for limiter in (first, second, first, second)]
    assert [r.is_allowed for r in results] == [True, True, True, False]


@pytest.mark.parametrize("algorithm", ALL_ALGORITHMS)
async def test_callers_are_limited_separately(algorithm, key):
    limiter = make(algorithm, requests=1)
    await limiter.is_allowed(key)
    assert not (await limiter.is_allowed(key)).is_allowed
    assert (await limiter.is_allowed(RateLimitKey("10.0.0.2", Scope.IP))).is_allowed


@pytest.mark.parametrize("algorithm", ALL_ALGORITHMS)
async def test_reset_restores_the_full_quota(algorithm, key):
    limiter = make(algorithm, requests=1)
    await limiter.is_allowed(key)
    await limiter.reset(key)
    assert (await limiter.is_allowed(key)).is_allowed


@pytest.mark.parametrize("algorithm", ALL_ALGORITHMS)
async def test_state_always_expires(algorithm, key):
    # a key with no TTL is never cleaned up, and for fixed window it would also
    # mean a caller stays blocked forever
    limiter = make(algorithm)
    await limiter.is_allowed(key)
    ttl = await (await limiter.get_redis()).ttl(limiter._storage_key(key))
    assert 0 < ttl <= 61


async def test_switching_algorithm_ignores_the_old_state(key):
    # each algorithm uses a different Redis type; sharing one key raised WRONGTYPE
    for algorithm in ALL_ALGORITHMS:
        assert (await make(algorithm).is_allowed(key)).is_allowed


# ---- fixed window vs sliding window ----


async def requests_allowed_across_a_window_boundary(algorithm, key, clock):
    """Limit is 3 per 10s. Sends 3 just before a window ends and 3 just after."""
    limiter = make(algorithm, requests=3, window_seconds=10)
    await limiter.is_allowed(key)  # opens the window at t=0
    clock.advance(9)
    late = [await limiter.is_allowed(key) for _ in range(2)]
    clock.advance(1.5)
    early = [await limiter.is_allowed(key) for _ in range(3)]
    return sum(r.is_allowed for r in late + early)


async def test_fixed_window_lets_a_burst_through_at_the_boundary(key, clock):
    # 5 requests in 1.5 seconds against a limit of 3 per 10 seconds
    assert await requests_allowed_across_a_window_boundary(Algorithm.FIXED_WINDOW, key, clock) == 5


async def test_sliding_window_does_not(key, clock):
    # only the t=0 request has left the window, so only one slot has freed up
    assert await requests_allowed_across_a_window_boundary(Algorithm.SLIDING_WINDOW, key, clock) == 3


async def test_sliding_window_retry_after_is_when_the_oldest_request_expires(key, clock):
    limiter = make(Algorithm.SLIDING_WINDOW, requests=2, window_seconds=10)
    await limiter.is_allowed(key)
    clock.advance(4)
    await limiter.is_allowed(key)
    clock.advance(3)

    denied = await limiter.is_allowed(key)
    assert denied.retry_after == pytest.approx(3)  # 10 - 7, not a full 10

    clock.advance(denied.retry_after)
    assert (await limiter.is_allowed(key)).is_allowed


async def test_sliding_window_counts_requests_made_at_the_same_instant(key, clock):
    # the clock is frozen, so all timestamps are identical
    limiter = make(Algorithm.SLIDING_WINDOW, requests=2)
    results = [await limiter.is_allowed(key) for _ in range(3)]
    assert [r.is_allowed for r in results] == [True, True, False]


# ---- token bucket ----


async def test_token_bucket_starts_at_burst_capacity(key, clock):
    # burst is the bucket size, so it applies to the very first request too
    limiter = make(Algorithm.TOKEN_BUCKET, requests=100, burst=2)
    results = [await limiter.is_allowed(key) for _ in range(3)]
    assert [r.remaining for r in results] == [1, 0, 0]
    assert [r.is_allowed for r in results] == [True, True, False]


async def test_token_bucket_refills_over_time_but_not_past_capacity(key, clock):
    limiter = make(Algorithm.TOKEN_BUCKET, requests=60, window_seconds=60, burst=5)  # 1 token/s
    for _ in range(5):
        await limiter.is_allowed(key)

    clock.advance(2)
    assert (await limiter.is_allowed(key)).remaining == 1  # refilled 2, used 1

    clock.advance(3600)
    assert (await limiter.is_allowed(key)).remaining == 4  # full at 5, used 1


async def test_token_bucket_retry_after_accounts_for_partial_tokens(key, clock):
    limiter = make(Algorithm.TOKEN_BUCKET, requests=60, window_seconds=60, burst=1)
    await limiter.is_allowed(key)
    clock.advance(0.7)
    assert (await limiter.is_allowed(key)).retry_after == pytest.approx(0.3)


async def test_token_bucket_delivers_the_configured_rate(key, clock):
    # rounding tokens down on every request silently lost about a quarter of the rate
    limiter = make(Algorithm.TOKEN_BUCKET, requests=8, window_seconds=1, burst=2)
    allowed = 0
    for _ in range(160):  # 16 requests/s for 10 seconds, against a rate of 8/s
        allowed += (await limiter.is_allowed(key)).is_allowed
        clock.advance(1 / 16)
    assert allowed == pytest.approx(8 * 10 + 2, abs=1)


async def test_token_bucket_survives_a_clock_running_behind(key, clock):
    # another server's clock may be slightly behind: that must not remove tokens
    limiter = make(Algorithm.TOKEN_BUCKET)
    await limiter.is_allowed(key)
    clock.advance(-5)
    assert (await limiter.is_allowed(key)).remaining == 1


# ---- failures ----


@pytest.mark.parametrize("operation", ["is_allowed", "reset"])
async def test_connection_failure_becomes_a_project_exception(operation, key, fake_redis):
    limiter = make(Algorithm.TOKEN_BUCKET)
    fake_redis.connected = False
    with pytest.raises(RedisConnectionError):
        await getattr(limiter, operation)(key)


async def test_command_failure_becomes_a_project_exception(key):
    limiter = make(Algorithm.FIXED_WINDOW)
    redis = await limiter.get_redis()
    await redis.hset(limiter._storage_key(key), "not", "a counter")
    with pytest.raises(RedisOperationError):
        await limiter.is_allowed(key)


def test_factory_rejects_an_unknown_algorithm():
    with pytest.raises(InvalidConfigurationError):
        RateLimiterFactory.create("leaky_bucket", RateLimitRule(1, 1))
