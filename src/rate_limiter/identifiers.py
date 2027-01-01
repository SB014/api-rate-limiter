from typing import Any

from starlette.requests import Request


def resolve_identifier(source: Any) -> str:
    """
    Turns whatever a caller passed as `request` into the string that identifies
    them. Shared by the middleware, @rate_limit and RateLimitDescriptor so all
    three count the same caller the same way.

    A Request must be unpacked to its client IP: str(request) contains the
    object's memory address, which is different on every request, so each request
    would get its own fresh quota and nothing would ever be limited.
    """
    if isinstance(source, Request):
        return source.client.host if source.client else "unknown"
    return str(source)
