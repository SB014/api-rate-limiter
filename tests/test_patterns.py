"""The decorator, the descriptor and the context manager."""
import pytest
from starlette.requests import Request

from rate_limiter import (
    Algorithm,
    RateLimitContext,
    RateLimitExceeded,
    RateLimiterFactory,
    RateLimitRule,
    rate_limit,
    rate_limit_descriptor,
)


@pytest.fixture
def limiter():
    return RateLimiterFactory.create(Algorithm.FIXED_WINDOW, RateLimitRule(1, 60))


def request_from(ip):
    return Request({"type": "http", "client": (ip, 1234), "headers": []})


@pytest.fixture(params=["decorator", "descriptor"])
def endpoint(request, limiter):
    """The same endpoint protected both ways, so each test below runs twice."""
    if request.param == "decorator":

        @rate_limit(limiter=limiter)
        async def get_item(request, item="none"):
            """Returns an item."""
            return f"item {item}"

        return get_item

    class Handler:
        prefix = "item"

        @rate_limit_descriptor(limiter=limiter)
        async def get_item(self, request, item="none"):
            """Returns an item."""
            return f"{self.prefix} {item}"  # fails unless __get__ bound self

    return Handler().get_item


async def test_limits_a_caller(endpoint):
    assert await endpoint("alice", item="7") == "item 7"
    with pytest.raises(RateLimitExceeded) as error:
        await endpoint(request="alice")
    assert error.value.limit == 1
    assert error.value.retry_after > 0


async def test_identifies_a_request_object_by_client_ip(endpoint):
    # str(request) differs for every Request object, so this never used to limit
    await endpoint(request_from("1.1.1.1"))
    with pytest.raises(RateLimitExceeded):
        await endpoint(request_from("1.1.1.1"))
    assert await endpoint(request_from("2.2.2.2"))


async def test_function_without_a_request_parameter_is_not_limited(limiter):
    @rate_limit(limiter=limiter)
    async def job():
        return "done"

    assert [await job(), await job()] == ["done", "done"]


def test_wrappers_keep_the_original_name_and_docstring(limiter):
    async def documented(request):
        """Docs."""

    for wrap in (rate_limit(limiter), rate_limit_descriptor(limiter)):
        wrapped = wrap(documented)
        assert (wrapped.__name__, wrapped.__doc__) == ("documented", "Docs.")


async def test_context_manager_limits_and_returns_the_result(limiter, key):
    async with RateLimitContext(limiter, key) as result:
        assert result.remaining == 0
    with pytest.raises(RateLimitExceeded):
        async with RateLimitContext(limiter, key):
            pytest.fail("the block must not run when the caller is over the limit")


async def test_context_manager_reset_on_exit(limiter, key):
    for _ in range(3):
        async with RateLimitContext(limiter, key, reset_on_exit=True):
            pass


async def test_context_manager_does_not_swallow_exceptions(limiter, key):
    with pytest.raises(KeyError):
        async with RateLimitContext(limiter, key):
            raise KeyError("from inside the block")
