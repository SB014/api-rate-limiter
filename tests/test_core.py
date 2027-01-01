from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from rate_limiter import RateLimitKey, RateLimitResult, RateLimitRule, RateLimitStatus, Scope
from rate_limiter.config import RedisSettings, Settings, get_settings


@pytest.mark.parametrize(
    "values",
    [
        {"requests": 0, "window_seconds": 60},
        {"requests": -1, "window_seconds": 60},
        {"requests": 1, "window_seconds": 0},
        {"requests": 1, "window_seconds": 60, "burst": -1},
    ],
)
def test_rule_rejects_impossible_values(values):
    with pytest.raises(ValueError):
        RateLimitRule(**values)


def test_redis_key_format():
    assert RateLimitKey("1.2.3.4", Scope.IP, "login").redis_key == "rl:ip:login:1.2.3.4"


def test_headers_are_whole_numbers_rounded_up():
    # HTTP requires Retry-After in whole seconds; rounding 1.2 down to 1 would tell
    # the client to come back while it is still blocked
    reset_at = datetime.fromtimestamp(1_800_000_000) + timedelta(seconds=0.4)
    denied = RateLimitResult(RateLimitStatus.DENIED, 10, 0, reset_at, retry_after=1.2)
    assert denied.headers == {
        "X-RateLimit-Limit": "10",
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Reset": "1800000001",
        "Retry-After": "2",
    }


def test_settings_read_nested_values_from_the_environment(settings_env):
    settings_env.setenv("RL_REDIS__HOST", "redis.internal")
    settings_env.setenv("RL_ALGORITHM", "sliding_window")
    settings = Settings()
    assert settings.redis.url == "redis://redis.internal:6379/0"
    assert settings.algorithm == "sliding_window"
    assert settings.rate_limit.requests == 3


def test_admin_key_is_required(settings_env):
    settings_env.delenv("RL_ADMIN_KEY")
    with pytest.raises(ValidationError):
        Settings()


def test_admin_key_is_hidden_when_printed():
    assert "test-admin-key" not in repr(Settings())


def test_redis_password_is_escaped_in_the_url():
    assert RedisSettings(password="p@ss/word").url == "redis://:p%40ss%2Fword@localhost:6379/0"


def test_get_settings_is_cached_until_cleared(settings_env):
    first = get_settings()
    settings_env.setenv("RL_RATE_LIMIT__REQUESTS", "99")
    assert get_settings() is first
    get_settings.cache_clear()
    assert get_settings().rate_limit.requests == 99
