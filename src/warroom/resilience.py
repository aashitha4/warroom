"""Resilience primitives: error taxonomy, timeouts, backoff, circuit breakers."""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import TypeVar

from pydantic import ValidationError

from .chaos import TransientUpstreamError, WorkerCrash
from .llm import LLMRefusal
from .tools import DataSourceUnavailable

T = TypeVar("T")


class AgentTimeout(TimeoutError):
    pass


@dataclass(frozen=True)
class ErrorClass:
    label: str
    retryable: bool


def classify(exc: BaseException) -> ErrorClass:
    """Map an exception to a failure class. Only some failures are worth retrying."""
    if isinstance(exc, AgentTimeout):
        return ErrorClass("timeout", True)
    if isinstance(exc, ValidationError):
        return ErrorClass("invalid_output", True)
    if isinstance(exc, (TransientUpstreamError, ConnectionError)):
        return ErrorClass("transient", True)
    if isinstance(exc, WorkerCrash):
        return ErrorClass("crash", True)
    if isinstance(exc, DataSourceUnavailable):
        return ErrorClass("data_source_unavailable", False)
    if isinstance(exc, LLMRefusal):
        return ErrorClass("refusal", False)
    try:  # Anthropic SDK errors, when the live backend is in use
        import anthropic

        if isinstance(exc, (anthropic.RateLimitError, anthropic.InternalServerError, anthropic.APIConnectionError)):
            return ErrorClass("transient", True)
        if isinstance(exc, anthropic.APIStatusError):
            return ErrorClass(f"api_{exc.status_code}", exc.status_code >= 500)
    except ImportError:  # pragma: no cover
        pass
    return ErrorClass("unknown", True)


def backoff_delay(attempt: int, base: float, cap: float = 8.0) -> float:
    """Exponential backoff with full jitter."""
    return random.uniform(0, min(cap, base * 2 ** (attempt - 1)))


_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="agent-call")


def call_with_timeout(fn: Callable[[threading.Event], T], timeout_s: float) -> T:
    """Run ``fn`` with a hard deadline. ``fn`` receives a cancel event it should honour."""
    cancel = threading.Event()
    future = _POOL.submit(fn, cancel)
    try:
        return future.result(timeout=timeout_s)
    except FutureTimeout:
        cancel.set()
        raise AgentTimeout(f"no response within {timeout_s:.1f}s deadline") from None


@dataclass
class CircuitBreaker:
    """Classic closed -> open -> half-open breaker, one per specialist.

    After ``threshold`` consecutive failures the breaker opens and calls fail
    fast to the fallback path for ``cooldown_s``. The next call after the
    cooldown is a half-open probe: success closes it, failure re-opens it.
    """

    name: str
    threshold: int = 3
    cooldown_s: float = 30.0
    failures: int = 0
    opened_at: float | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        if time.monotonic() - self.opened_at >= self.cooldown_s:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        return self.state != "open"

    def record_success(self) -> None:
        with self._lock:
            self.failures = 0
            self.opened_at = None

    def record_failure(self) -> bool:
        """Returns True if this failure tripped the breaker (closed/half-open -> open)."""
        with self._lock:
            self.failures += 1
            state = self.state
            if state == "half_open" or (state == "closed" and self.failures >= self.threshold):
                self.opened_at = time.monotonic()
                return True
            return False
