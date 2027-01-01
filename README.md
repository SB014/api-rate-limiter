# API Rate Limiter & Gateway

A production-grade rate limiting middleware and API gateway built with FastAPI, Redis, and async Python. Implements three industry-standard rate limiting algorithms as atomic Redis Lua scripts, with a full async architecture, pluggable application patterns (middleware, decorator, context manager, descriptor), Prometheus metrics, a live Server-Sent Events stream, and structured JSON logs.

Built as a portfolio project to demonstrate backend engineering depth for SDE1 roles at product-based companies — applying 2 years of automation/SRE experience at TCS toward distributed systems and API design.

---

## Algorithms

| Algorithm | Storage | Characteristics |
|---|---|---|
| **Fixed Window** | Redis string counter + TTL | Simple, cheap, has boundary burst edge case |
| **Sliding Window Log** | Redis sorted set (ZSET) | Accurate, no boundary burst, higher memory cost |
| **Token Bucket** (default) | Redis hash | Allows controlled bursts, smooth long-term rate enforcement |

All three implement a common async interface (`RateLimiter` ABC) and are interchangeable via `RateLimiterFactory` — selected at runtime through configuration, no code changes required.

---

## Architecture

```
rate-limiter-api/
    src/rate_limiter/
        __init__.py              # public API surface
        enums.py                 # Algorithm, RateLimitStatus, Scope
        models.py                # RateLimitRule, RateLimitKey, RateLimitResult
        exceptions.py            # exception hierarchy
        config.py                # Pydantic Settings, env-based configuration
        gateway.py               # create_app(), lifespan, app.state wiring
        middleware.py            # RateLimitMiddleware, RequestLoggingMiddleware
        identifiers.py           # who is calling: Request -> client IP
        decorators.py            # @rate_limit function decorator
        descriptor.py            # RateLimitDescriptor (class method support)
        context.py               # RateLimitContext (async context manager)
        metrics.py               # GatewayMetrics (Prometheus counters, histogram)
        logging_config.py        # structlog setup
        routers/
            admin.py             # status + manual reset, protected by X-Admin-Key
            metrics.py           # Prometheus endpoint + live SSE stream
            proxy.py             # gateway passthrough demo
        limiters/
            base.py              # RateLimiter ABC (async interface)
            redis_base.py        # connection pool, atomic script execution
            async_fixed_window.py
            async_sliding_window.py
            async_token_bucket.py
            factory.py           # RateLimiterFactory (Strategy + Factory pattern)
    tests/
    Dockerfile
    docker-compose.yml
    pyproject.toml
    .env.example
```

What happens to a request:

```
request -> RequestLoggingMiddleware   assigns X-Request-ID, logs one line
        -> RateLimitMiddleware        runs the Lua check in Redis
             allowed -> route handler, X-RateLimit-* headers added
             denied  -> 429 immediately, the route never runs
             Redis unreachable -> let through or 503 (RL_FAIL_OPEN)
```

---

## Tech Stack

- **FastAPI** — async web framework, dependency injection, OpenAPI docs
- **Redis** (via `redis.asyncio`) — distributed rate limit state, atomic Lua scripts, connection pooling
- **Pydantic Settings v2** — type-safe, environment-driven configuration with nested models and secrets handling
- **pytest / pytest-asyncio / fakeredis** — async-aware test suite, no Redis server needed
- **structlog / prometheus_client** — structured logging and metrics
- **Docker Compose** — gateway and Redis with one command

---

## Key Design Decisions

**Why Redis over in-memory state?**
The project started with in-memory dict-based limiters protected by `threading.Lock` (Phase 2). These work for a single process but don't scale across multiple server instances. Migrating to Redis (Phase 4) gives distributed state — multiple gateway instances share the same rate limit counters.

**Why Lua scripts?**
A single Redis command is atomic, but a rate limit check is a sequence: read the state, decide, write it back. Sent as separate commands, concurrent requests all read the same old value and all get allowed. The first version of this project had that bug: with a limit of 10, 200 concurrent requests were **all** allowed by the token bucket. Redis runs a Lua script as one uninterruptible operation, so exactly 10 get through. This does the job `threading.Lock` did in the in-memory version, but across every server.

**Why three different Redis data structures?**
Each algorithm's storage shape matches its semantics: fixed window needs only a counter (`INCR` + `EXPIRE`), sliding window needs an ordered log of timestamps (`ZADD` + `ZREMRANGEBYSCORE`), and token bucket needs two related fields kept together (`HSET`/`HMGET`).

**Why `app.state` instead of a global variable for the limiter?**
The limiter is created once during FastAPI's `lifespan` startup and stored on `app.state`, not as a module-level global. This keeps state scoped to a specific app instance — critical for test isolation, since tests can spin up independent `FastAPI()` instances without shared state leaking between them.

**Why does middleware fetch the limiter from `app.state` instead of receiving it in `__init__`?**
`add_middleware()` is called before `lifespan` runs, so the limiter doesn't exist yet at registration time. Middleware fetches `request.app.state.limiter` fresh on every request — by the time any real request arrives, lifespan has already completed.

**Why several ways to apply rate limiting?**
- `RateLimitMiddleware` — global, applied once, protects every route by default (production pattern)
- `@rate_limit` decorator — per-function override for standalone endpoints needing different rules
- `RateLimitContext` — fine-grained control inside a function body
- `RateLimitDescriptor` — same as the decorator but for class-based method handlers, using the descriptor protocol (`__get__`) to bind `self` automatically

**What happens when Redis is down?**
The gateway can't know whether a caller is over the limit, so it is a policy choice. By default it fails open: requests go through unlimited, each one is logged and counted as `decision="error"`, and the API stays up. Set `RL_FAIL_OPEN=false` to reject with 503 instead, where an unprotected backend is the bigger risk.

**Why does the connection pool block when it is full?**
redis-py's default pool raises an error when it runs out of connections. Combined with failing open, a traffic spike would have switched the rate limiter off at the moment it was needed. A blocking pool makes the extra requests wait for a free connection.

**Why Server-Sent Events rather than WebSockets for live metrics?**
The data flows one way, server to client. SSE does that over ordinary HTTP, and browsers reconnect automatically. The stream is an async generator, so an open connection holds no thread, and a disconnect cancels the generator and runs its `finally` cleanup.

**Why is the client IP not a Prometheus label?**
Every distinct label value creates a new time series, so one per client would grow without limit. IPs go in the logs, counts go in the metrics.

---

## Setup

### With Docker Compose

```bash
cp .env.example .env        # then set RL_ADMIN_KEY
docker compose up --build
```

The gateway is on http://localhost:8000, with interactive API docs at `/docs`.

### For development

```bash
# install dependencies
pip install -e ".[dev]"

# copy environment template and fill in values
cp .env.example .env

# start Redis locally via Docker
docker run -d --name redis-rl -p 6379:6379 redis:7-alpine

# run the gateway
uvicorn rate_limiter.gateway:app --reload --timeout-graceful-shutdown 3
```

The shutdown timeout matters because `/metrics/stream` connections never end on their own; without it, a reload waits for them forever.

### Environment variables (`.env`)

| Variable | Default | Description |
|---|---|---|
| `RL_ADMIN_KEY` | required | Key for the `/admin` endpoints |
| `RL_ALGORITHM` | `token_bucket` | `token_bucket`, `sliding_window` or `fixed_window` |
| `RL_RATE_LIMIT__REQUESTS` | `100` | Requests allowed per window |
| `RL_RATE_LIMIT__WINDOW_SECONDS` | `60` | Window length |
| `RL_RATE_LIMIT__BURST` | `20` | Token bucket size: how many requests can arrive at once. `0` means same as requests |
| `RL_REDIS__HOST` / `PORT` / `DB` / `PASSWORD` | `localhost` / `6379` / `0` / none | Redis connection |
| `RL_FAIL_OPEN` | `true` | When Redis is down: `true` allows requests, `false` returns 503 |
| `RL_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `RL_DEBUG` | `false` | `true` prints readable coloured logs instead of JSON |

---

## Tests

```bash
pytest
```

No Redis server is needed: [fakeredis](https://github.com/cunla/fakeredis-py) runs the real Lua scripts in memory. A few tests that need real network concurrency are skipped unless you point them at a server:

```bash
RL_TEST_REDIS_URL=redis://localhost:6379/0 pytest
# PowerShell: $env:RL_TEST_REDIS_URL="redis://localhost:6379/0"; pytest
```

---

## API Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/health` | Liveness check, not rate limited |
| GET | `/metrics` | Prometheus metrics, not rate limited |
| GET | `/metrics/stream?interval=1` | Live metrics as Server-Sent Events |
| GET | `/admin/status` | Current algorithm and rate limit configuration |
| POST | `/admin/reset/{identifier}` | Manually reset rate limit state for a client IP |
| GET | `/proxy/{path}` | Gateway passthrough demonstration |

`/admin` endpoints need the key in an `X-Admin-Key` header. They are rate limited too, which slows down guessing the key.

Rate limited responses include these headers:
```
X-RateLimit-Limit: 100
X-RateLimit-Remaining: 19
X-RateLimit-Reset: 1781990607
Retry-After: 0
```

Watching the live stream (on Windows use `curl.exe`):
```
$ curl -N http://localhost:8000/metrics/stream
id: 1
event: metrics
data: {"algorithm": "token_bucket", "allowed": 6, "denied": 2, "error": 0, "requests_per_second": 0.0}
```

---

## Project Status

All planned phases are complete:

- Phase 1 — Core data models, exception hierarchy, Pydantic Settings configuration
- Phase 2 — Three rate limiting algorithms (originally in-memory + threading.Lock)
- Phase 3 — Decorator, context manager, FastAPI middleware, descriptor protocol
- Phase 4 — Async Redis migration, atomic Lua scripts, FastAPI gateway with lifespan, admin/proxy routers, live metrics over SSE
- Phase 5 — pytest suite, structured logging, Prometheus metrics, Docker Compose

**Known limitations:**
- `/proxy` is a placeholder: it reports where a request would go but doesn't forward it to a backend
- Callers are identified by IP address only. Behind a load balancer, run uvicorn with `--proxy-headers` and `--forwarded-allow-ips`, or every client appears to share the balancer's IP
- Metrics are per process, so with several instances Prometheus should scrape each one, and the live stream shows only the instance you are connected to

---

## Concepts Demonstrated

`ABC` & abstract methods · Strategy + Factory design patterns · closures & decorator factories · `functools.wraps`/`update_wrapper` · descriptor protocol (`__get__`) · async/await & `asyncio` · async generators & Server-Sent Events · atomic Redis Lua scripts · Redis data structures (strings, sorted sets, hashes) · connection pooling · FastAPI dependency injection · ASGI middleware · lifespan events · Pydantic Settings v2 with nested models and secrets · structured logging · Prometheus metrics · async testing with pytest & fakeredis
