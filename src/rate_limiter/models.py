from __future__ import annotations
import math
from dataclasses import dataclass
from datetime import datetime
from rate_limiter.enums import Algorithm,RateLimitStatus,Scope

@dataclass(frozen=True)
class RateLimitRule:
    requests : int
    window_seconds : int
    algorithm : Algorithm = Algorithm.TOKEN_BUCKET
    scope : Scope = Scope.IP
    burst : int = 0
    
    def __post_init__(self):
        if self.requests <= 0:
            raise ValueError(f"Requests value should be greater then zero | {self.requests}")
        if self.window_seconds <= 0:
            raise ValueError(f"window_seconds value should be greater then zero | {self.window_seconds}")
        if self.burst < 0:
            raise ValueError(f"Burst value cannot be negative | {self.burst}")

@dataclass(frozen=True)
class RateLimitKey:
    identifier: str
    scope : Scope
    rule_name : str = "default"
    
    @property
    def redis_key(self):
        return f"rl:{self.scope.value}:{self.rule_name}:{self.identifier}"
    
@dataclass
class RateLimitResult:
    status : RateLimitStatus
    limit : int
    remaining : int
    reset_at : datetime
    retry_after : float = 0.0
    
    @property
    def is_allowed(self):
        return self.status == RateLimitStatus.ALLOWED
    
    @property
    def headers(self) -> dict[str, str]:
        # HTTP defines Retry-After as whole seconds. Both values are rounded UP so a
        # client that waits exactly this long is never a fraction of a second early
        return {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(self.remaining),
            "X-RateLimit-Reset": str(math.ceil(self.reset_at.timestamp())),
            "Retry-After": "0" if self.is_allowed else str(math.ceil(self.retry_after)),
        }
