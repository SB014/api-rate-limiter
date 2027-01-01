"""
The same guarantees against a real Redis server. fakeredis runs inside the test
process, so it can't exercise the connection pool or real network concurrency.

Skipped unless RL_TEST_REDIS_URL is set. Uses random keys and deletes them
afterwards, so it is safe to run against a Redis that holds other data.
"""
import asyncio
import os
from uuid import uuid4

import pytest

from rate_limiter import Algorithm, RateLimiterFactory, RateLimitKey, RateLimitRule, Scope
from rate_limiter.limiters.redis_base import AsyncRedisRateLimiter

# read at import time, before the fixtures replace get_redis and clear RL_* variables
REDIS_URL = os.environ.get("RL_TEST_REDIS_URL")
REAL_GET_REDIS = AsyncRedisRateLimiter.get_redis

pytestmark = pytest.mark.skipif(not REDIS_URL, reason="RL_TEST_REDIS_URL is not set")


@pytest.fixture(params=list(Algorithm))
async def limiter(request, fake_redis, monkeypatch):
    monkeypatch.setattr(AsyncRedisRateLimiter, "get_redis", REAL_GET_REDIS)
    limiter = RateLimiterFactory.create(request.param, RateLimitRule(10, 60), REDIS_URL)
    yield limiter
    await limiter.close()


async def test_limit_holds_under_real_concurrency(limiter):
    # 500 is far more than the pool's 50 connections: the extra requests must
    # queue for a connection, not fail
    key = RateLimitKey(f"test-{uuid4().hex}", Scope.IP)
    results = await asyncio.gather(*[limiter.is_allowed(key) for _ in range(500)])
    assert sum(r.is_allowed for r in results) == 10
    await limiter.reset(key)


async def test_concurrent_first_requests_share_one_client(limiter):
    clients = await asyncio.gather(*[limiter.get_redis() for _ in range(100)])
    assert len({id(client) for client in clients}) == 1
