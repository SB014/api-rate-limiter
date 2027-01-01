import asyncio
import json
import time
from collections.abc import AsyncIterator

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST

from rate_limiter.metrics import GatewayMetrics

router = APIRouter(prefix="/metrics", tags=["metrics"])


def format_sse(event: str, data: dict, event_id: int) -> str:
    """
    One Server-Sent Event. SSE is plain text over an ordinary HTTP response:
    `field: value` lines, and a BLANK LINE marks the end of the event. Without
    that second newline the browser keeps waiting and never delivers it.
    """
    return f"id: {event_id}\nevent: {event}\ndata: {json.dumps(data)}\n\n"


async def metrics_stream(metrics: GatewayMetrics, interval: float = 1.0) -> AsyncIterator[str]:
    """
    Async generator: yields the current metrics every `interval` seconds, for as
    long as the client stays connected.

    `yield` hands one event to StreamingResponse and pauses here with all local
    variables intact. `await asyncio.sleep()` gives the event loop back, so one
    process can serve many streams and normal requests at once — time.sleep()
    would freeze the whole server.

    There is no "is the client still there?" check: when the client disconnects,
    Starlette cancels the response, which raises CancelledError at whichever
    await is active. `finally` therefore always runs, and is where cleanup goes.
    """
    metrics.stream_clients.inc()
    try:
        previous, previous_time = metrics.totals(), time.monotonic()
        event_id = 0
        while True:
            totals, now = metrics.totals(), time.monotonic()
            elapsed = now - previous_time
            handled = sum(totals.values()) - sum(previous.values())
            event_id += 1
            yield format_sse(
                "metrics",
                {
                    "algorithm": metrics.algorithm.value,
                    **totals,
                    # rate since the previous event, not since startup
                    "requests_per_second": round(handled / elapsed, 2) if event_id > 1 else 0.0,
                },
                event_id,
            )
            previous, previous_time = totals, now
            await asyncio.sleep(interval)
    finally:
        metrics.stream_clients.dec()


@router.get("")
async def prometheus_metrics(request: Request):
    # scraped by Prometheus, so it must use Prometheus's text format, not JSON
    return Response(request.app.state.metrics.render(), media_type=CONTENT_TYPE_LATEST)


@router.get("/stream")
async def stream_metrics(
    request: Request,
    interval: float = Query(1.0, ge=0.1, le=60, description="Seconds between events"),
):
    # the generator is only created here, not run — StreamingResponse iterates it
    # after this function has already returned
    return StreamingResponse(
        metrics_stream(request.app.state.metrics, interval),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # stops nginx from holding events back
        },
    )
