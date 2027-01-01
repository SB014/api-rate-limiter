import os
import time

import httpx
import pytest
from fakeredis import FakeAsyncRedis, FakeServer

# rate_limiter.gateway builds its module-level `app` at import time, which needs
# this required setting to exist before any test module imports it
os.environ.setdefault("RL_ADMIN_KEY", "test-admin-key")

from rate_limiter.config import Settings, get_settings
from rate_limiter.enums import Scope
from rate_limiter.limiters.redis_base import AsyncRedisRateLimiter
from rate_limiter.models import RateLimitKey

ADMIN_KEY = "test-admin-key"


@pytest.fixture(autouse=True)
def settings_env(monkeypatch):
    """
    Known configuration for every test: a small limit, and none of the
    developer's own .env or RL_* variables leaking in.
    """
    for name in list(os.environ):
        if name.startswith("RL_"):
            monkeypatch.delenv(name)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("RL_ADMIN_KEY", ADMIN_KEY)
    monkeypatch.setenv("RL_RATE_LIMIT__REQUESTS", "3")
    monkeypatch.setenv("RL_RATE_LIMIT__WINDOW_SECONDS", "60")
    monkeypatch.setenv("RL_RATE_LIMIT__BURST", "0")

    # get_settings is lru_cached: clear before, so this test reads the values above,
    # and after, so the next one doesn't inherit them
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch):
    """
    Replaces the Redis connection with fakeredis, an in-memory Redis that also
    runs the Lua scripts. Every test gets its own empty server. Limiters created
    in the same test share it, like gateway instances sharing one Redis.
    """
    server = FakeServer()

    async def get_redis(self):
        if self._redis is None:
            # above the default cap of 100, so the concurrency tests don't hit it
            self._redis = FakeAsyncRedis(
                server=server, decode_responses=True, max_connections=1000
            )
        return self._redis

    monkeypatch.setattr(AsyncRedisRateLimiter, "get_redis", get_redis)
    return server


class Clock:
    """Stands in for time.time(), so window tests don't have to sleep."""

    def __init__(self):
        # exactly on a whole second, to make window arithmetic easy to read
        self.now = float(int(time.time()))

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(time, "time", lambda: clock.now)
    return clock


@pytest.fixture
def key():
    return RateLimitKey(identifier="10.0.0.1", scope=Scope.IP)


@pytest.fixture
async def make_client():
    """
    Factory fixture: returns a function that starts a fresh gateway and gives back
    an HTTP client for it. It is a factory so a test can change settings first.
    Requests go straight to the app in-process — no server, no port.
    """
    from rate_limiter.gateway import create_app

    cleanups = []

    async def start():
        get_settings.cache_clear()
        app = create_app()
        # httpx doesn't run startup/shutdown itself, and without lifespan there
        # would be no app.state.limiter
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        )
        client.app = app
        cleanups.append((client, lifespan))
        return client

    yield start

    for client, lifespan in cleanups:
        await client.aclose()
        await lifespan.__aexit__(None, None, None)


@pytest.fixture
async def client(make_client):
    return await make_client()
