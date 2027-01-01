import asyncio
import json

import httpx
import pytest
import uvicorn

from rate_limiter.enums import Algorithm
from rate_limiter.gateway import create_app
from rate_limiter.metrics import GatewayMetrics
from rate_limiter.routers.metrics import format_sse, metrics_stream


@pytest.fixture
def metrics():
    return GatewayMetrics(Algorithm.TOKEN_BUCKET)


def data_of(event: str) -> dict:
    line = next(line for line in event.splitlines() if line.startswith("data: "))
    return json.loads(line.removeprefix("data: "))


def test_sse_event_format():
    assert format_sse("metrics", {"a": 1}, 7) == 'id: 7\nevent: metrics\ndata: {"a": 1}\n\n'


async def test_stream_reports_changes_between_events(metrics):
    stream = metrics_stream(metrics, interval=0.05)
    first = data_of(await anext(stream))
    metrics.record("allowed")
    metrics.record("denied")
    second = data_of(await anext(stream))
    third = data_of(await anext(stream))
    await stream.aclose()

    assert (first["allowed"], first["denied"]) == (0, 0)
    assert (second["allowed"], second["denied"]) == (1, 1)
    assert second["requests_per_second"] > 0
    assert third["requests_per_second"] == 0  # a rate, not a running total


async def test_generator_cleans_up_when_closed(metrics):
    stream = metrics_stream(metrics, interval=60)
    await anext(stream)
    assert metrics.registry.get_sample_value("rate_limiter_stream_clients") == 1
    await stream.aclose()
    assert metrics.registry.get_sample_value("rate_limiter_stream_clients") == 0


@pytest.mark.parametrize("interval", ["0", "-1", "61"])
async def test_interval_is_validated(client, interval):
    # 0 would be a busy loop that sends events as fast as possible
    assert (await client.get(f"/metrics/stream?interval={interval}")).status_code == 422


async def test_stream_over_a_real_connection():
    """
    httpx's in-process transport waits for a response to END, which this one never
    does, so this test runs a real server. It also proves the important part: that
    a client disconnecting really does stop the generator.
    """
    app = create_app()
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error", lifespan="on"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]

    def connected_clients():
        return app.state.metrics.registry.get_sample_value("rate_limiter_stream_clients")

    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5) as http:
            async with http.stream("GET", "/metrics/stream?interval=0.1") as response:
                assert response.headers["content-type"].startswith("text/event-stream")
                events = []
                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        events.append(json.loads(line.removeprefix("data: ")))
                        if len(events) == 1:
                            await http.get("/proxy/a")  # served while the stream is open
                        if len(events) == 3:
                            break
                assert connected_clients() == 1

        # opening the stream itself was the first allowed request
        assert (events[0]["allowed"], events[-1]["allowed"]) == (1, 2)

        for _ in range(100):
            if connected_clients() == 0:
                break
            await asyncio.sleep(0.02)
        assert connected_clients() == 0
    finally:
        server.should_exit = True
        await task
