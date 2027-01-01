import json

import httpx
import pytest
from starlette.requests import Request
from structlog.testing import capture_logs

from rate_limiter import Algorithm, RateLimiterFactory, RateLimitRule, rate_limit
from tests.conftest import ADMIN_KEY

ADMIN = {"X-Admin-Key": ADMIN_KEY}


async def test_requests_over_the_limit_get_429(client):
    # the assertion on `remaining` proves all four came from the SAME client
    responses = [await client.get("/proxy/users") for _ in range(4)]
    assert [r.status_code for r in responses] == [200, 200, 200, 429]
    assert [r.headers["X-RateLimit-Remaining"] for r in responses] == ["2", "1", "0", "0"]
    assert int(responses[-1].headers["Retry-After"]) >= 1
    assert responses[-1].json()["error"] == "Rate limit exceeded"


@pytest.mark.parametrize("path", ["/health", "/metrics"])
async def test_operational_endpoints_use_no_quota(client, path):
    for _ in range(5):
        assert (await client.get(path)).status_code == 200
    assert (await client.get("/proxy/a")).headers["X-RateLimit-Remaining"] == "2"


async def test_apps_do_not_share_state(make_client):
    first, second = await make_client(), await make_client()
    assert first.app.state.limiter is not second.app.state.limiter
    await first.get("/proxy/a")
    assert first.app.state.metrics.totals()["allowed"] == 1
    assert second.app.state.metrics.totals()["allowed"] == 0


async def test_gateway_connects_to_the_configured_redis(make_client, settings_env):
    # the limiter used to ignore this setting and always use localhost
    settings_env.setenv("RL_REDIS__HOST", "redis")
    client = await make_client()
    assert client.app.state.limiter._redis_url == "redis://redis:6379/0"


# ---- admin ----


@pytest.mark.parametrize("headers", [{}, {"X-Admin-Key": "wrong"}])
@pytest.mark.parametrize("method, path", [("GET", "/admin/status"), ("POST", "/admin/reset/1.1.1.1")])
async def test_admin_requires_the_key(client, method, path, headers):
    assert (await client.request(method, path, headers=headers)).status_code == 401


async def test_admin_status(client):
    response = await client.get("/admin/status", headers=ADMIN)
    assert response.json() == {
        "algorithm": "token_bucket", "requests": 3, "window_seconds": 60, "burst": 0,
    }


async def test_admin_reset_unblocks_a_client(client):
    for _ in range(4):
        blocked = await client.get("/proxy/a")
    assert blocked.status_code == 429

    # the admin calls from another IP: the blocked client can't unblock itself
    transport = httpx.ASGITransport(app=client.app, client=("10.9.9.9", 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as admin:
        assert (await admin.post("/admin/reset/127.0.0.1", headers=ADMIN)).status_code == 200

    assert (await client.get("/proxy/a")).status_code == 200


# ---- Redis outage ----


@pytest.mark.parametrize("fail_open, expected", [("true", 200), ("false", 503)])
async def test_redis_outage(make_client, settings_env, fake_redis, fail_open, expected):
    settings_env.setenv("RL_FAIL_OPEN", fail_open)
    client = await make_client()
    fake_redis.connected = False

    assert (await client.get("/proxy/a")).status_code == expected
    assert (await client.get("/health")).status_code == 200
    assert client.app.state.metrics.totals()["error"] == 1


async def test_route_with_its_own_stricter_limit(client):
    # the global limit is 3, this route allows 1; RateLimitExceeded raised inside
    # a route must reach the client as a 429, not a 500
    limiter = RateLimiterFactory.create(Algorithm.FIXED_WINDOW, RateLimitRule(1, 60))

    @client.app.get("/strict")
    @rate_limit(limiter=limiter, rule_name="strict")
    async def strict(request: Request):
        return "ok"

    assert (await client.get("/strict")).status_code == 200
    denied = await client.get("/strict")
    assert denied.status_code == 429
    assert denied.headers["Retry-After"] == "60"
    # the middleware must not overwrite these with the global limit's values
    assert denied.headers["X-RateLimit-Limit"] == "1"
    assert denied.headers["X-RateLimit-Remaining"] == "0"


# ---- observability ----


async def test_prometheus_endpoint(client):
    for _ in range(4):
        await client.get("/proxy/a")
    response = await client.get("/metrics")
    assert response.headers["content-type"].startswith("text/plain")
    assert 'decisions_total{algorithm="token_bucket",decision="allowed"} 3.0' in response.text
    assert 'decisions_total{algorithm="token_bucket",decision="denied"} 1.0' in response.text
    assert 'check_duration_seconds_count{algorithm="token_bucket"} 4.0' in response.text
    assert "127.0.0.1" not in response.text  # client IPs must never become labels


async def test_denied_requests_are_logged(client):
    for _ in range(3):
        await client.get("/proxy/a")
    with capture_logs() as logs:
        await client.get("/proxy/a")
    denied, request = logs
    assert (denied["event"], denied["client_ip"]) == ("rate_limit_exceeded", "127.0.0.1")
    assert (request["event"], request["status"], request["path"]) == ("request", 429, "/proxy/a")


async def test_log_lines_are_json_and_carry_the_request_id(client, capsys):
    response = await client.get("/proxy/a")
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line["request_id"] == response.headers["X-Request-ID"]
    assert line["level"] == "info"
