import time
from contextlib import contextmanager
from typing import Iterator, Literal

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from rate_limiter.enums import Algorithm

Decision = Literal["allowed", "denied", "error"]
DECISIONS: tuple[Decision, ...] = ("allowed", "denied", "error")

# a check is one Redis round trip, so the interesting range is roughly
# 0.1ms to 1s; prometheus_client's default buckets start at 5ms
CHECK_BUCKETS = (0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5)


class GatewayMetrics:
    """
    All metrics for one gateway instance. Lives on app.state, like the limiter.

    Uses its own CollectorRegistry rather than prometheus_client's global one:
    a second FastAPI app in the same process (every test creates one) would
    otherwise fail with "Duplicated timeseries".

    The caller's IP is deliberately NOT a label. Each label value creates a new
    time series, so one per client would grow without limit.
    """

    def __init__(self, algorithm: Algorithm):
        self.algorithm = algorithm
        self.registry = CollectorRegistry()

        self._decisions = Counter(
            "rate_limiter_decisions_total",
            "Rate limit decisions by outcome; error means Redis could not be reached",
            ["algorithm", "decision"],
            registry=self.registry,
        )
        self._check_seconds = Histogram(
            "rate_limiter_check_duration_seconds",
            "Time spent deciding whether to allow a request",
            ["algorithm"],
            buckets=CHECK_BUCKETS,
            registry=self.registry,
        )
        self.stream_clients = Gauge(
            "rate_limiter_stream_clients",
            "Clients currently connected to the live metrics stream",
            registry=self.registry,
        )
        # create all series at 0 now, so a dashboard shows 0 rather than "no data"
        for decision in DECISIONS:
            self._decisions.labels(algorithm.value, decision)

    def record(self, decision: Decision) -> None:
        self._decisions.labels(self.algorithm.value, decision).inc()

    @contextmanager
    def time_check(self) -> Iterator[None]:
        start = time.perf_counter()
        try:
            yield
        finally:
            self._check_seconds.labels(self.algorithm.value).observe(time.perf_counter() - start)

    def totals(self) -> dict[str, int]:
        """Current decision counts, e.g. {"allowed": 41, "denied": 3, "error": 0}."""
        return {
            decision: int(
                self.registry.get_sample_value(
                    "rate_limiter_decisions_total",
                    {"algorithm": self.algorithm.value, "decision": decision},
                )
                or 0
            )
            for decision in DECISIONS
        }

    def render(self) -> bytes:
        """The Prometheus text format served by GET /metrics."""
        return generate_latest(self.registry)
