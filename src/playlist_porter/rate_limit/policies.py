"""Adapter-level rate-limit, retry, and circuit-breaker policies."""

from __future__ import annotations

import random as random_module
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, TypeVar

from loguru import logger

T = TypeVar("T")

Clock = Callable[[], float]
Sleeper = Callable[[float], None]
RandomSource = Callable[[], float]
RequestKind = Literal["read", "write"]
SpotifyRequestKind = Literal["default", "search"]
_request_context: ContextVar[dict[str, Any] | None] = ContextVar(
    "playlist_porter_rate_limit_context",
    default=None,
)


class RetryCategory(StrEnum):
    """Retry classification used by platform adapters."""

    TRANSIENT_NETWORK = "transient_network"
    THROTTLED = "throttled"
    TEMPORARY_SERVER = "temporary_server"
    AUTHENTICATION = "authentication"
    VALIDATION = "validation"


class RetryPolicyError(RuntimeError):
    """Base error carrying a retry category."""

    category: RetryCategory

    def __init__(self, message: str, *, category: RetryCategory) -> None:
        super().__init__(message)
        self.category = category


class TransientNetworkError(RetryPolicyError):
    """Temporary network failure that can be retried."""

    def __init__(self, message: str = "transient network failure") -> None:
        super().__init__(message, category=RetryCategory.TRANSIENT_NETWORK)


class TemporaryServerError(RetryPolicyError):
    """Temporary 5xx-style destination-platform failure."""

    def __init__(self, message: str = "temporary server failure") -> None:
        super().__init__(message, category=RetryCategory.TEMPORARY_SERVER)


class RateLimitExceeded(RetryPolicyError):
    """HTTP 429 or suspected throttling signal."""

    def __init__(
        self,
        message: str = "rate limit exceeded",
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message, category=RetryCategory.THROTTLED)
        self.retry_after_seconds = retry_after_seconds


class AuthenticationFailure(RetryPolicyError):
    """Non-retryable authentication, cookie, or session failure."""

    def __init__(self, message: str = "authentication failed") -> None:
        super().__init__(message, category=RetryCategory.AUTHENTICATION)


class ValidationFailure(RetryPolicyError):
    """Non-retryable validation or malformed request failure."""

    def __init__(self, message: str = "validation failed") -> None:
        super().__init__(message, category=RetryCategory.VALIDATION)


class RetryBudgetExceeded(RuntimeError):
    """Raised when a retryable operation exhausts its retry budget."""

    def __init__(
        self,
        message: str,
        *,
        operation_name: str | None = None,
        attempts: int | None = None,
        category: RetryCategory | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.operation_name = operation_name
        self.attempts = attempts
        self.category = category
        self.retry_after_seconds = retry_after_seconds


class CircuitBreakerOpen(RuntimeError):
    """Raised when repeated QQ Music failures should pause transfer work."""

    def __init__(self, message: str, *, retry_after_seconds: float) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class TemporaryServerCircuitOpen(RuntimeError):
    """Raised when repeated provider 5xx failures should pause transfer work."""

    def __init__(
        self,
        message: str,
        *,
        operation_name: str,
        failure_count: int,
        retry_after_seconds: float,
    ) -> None:
        super().__init__(message)
        self.operation_name = operation_name
        self.failure_count = failure_count
        self.retry_after_seconds = retry_after_seconds


@contextmanager
def rate_limit_context(**metadata: Any):
    """Bind request metadata for retry/pacing diagnostics inside the current call."""

    current = _request_context.get() or {}
    token = _request_context.set({**current, **metadata})
    try:
        yield
    finally:
        _request_context.reset(token)


def current_rate_limit_context() -> dict[str, Any]:
    """Return request metadata bound for the current rate-limited operation."""

    return dict(_request_context.get() or {})


@dataclass(frozen=True)
class BackoffConfig:
    """Capped exponential backoff settings."""

    max_attempts: int = 4
    initial_seconds: float = 1.0
    multiplier: float = 2.0
    max_seconds: float = 30.0
    jitter_seconds: float = 0.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if self.initial_seconds < 0:
            raise ValueError("initial_seconds must be non-negative")
        if self.multiplier < 1:
            raise ValueError("multiplier must be at least 1")
        if self.max_seconds < 0:
            raise ValueError("max_seconds must be non-negative")
        if self.jitter_seconds < 0:
            raise ValueError("jitter_seconds must be non-negative")


@dataclass
class RollingWindowLimiter:
    """Local rolling-window limiter for platform request caps."""

    max_requests: int
    window_seconds: float = 30.0
    clock: Clock = time.monotonic
    sleep: Sleeper = time.sleep
    _request_times: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.max_requests < 1:
            raise ValueError("max_requests must be at least 1")
        if self.window_seconds <= 0:
            raise ValueError("window_seconds must be positive")

    def wait_for_slot(self) -> None:
        """Wait until the rolling window has capacity, then reserve a slot."""

        now = self.clock()
        self._prune(now)
        if len(self._request_times) >= self.max_requests:
            wait_seconds = self.window_seconds - (now - self._request_times[0])
            if wait_seconds > 0:
                self.sleep(wait_seconds)
                now = self.clock()
                self._prune(now)
        self._request_times.append(now)

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        self._request_times = [timestamp for timestamp in self._request_times if timestamp > cutoff]


@dataclass
class RequestPacer:
    """Separate proactive pacing for QQ Music reads and writes."""

    read_interval_seconds: float = 0.5
    write_interval_seconds: float = 1.0
    clock: Clock = time.monotonic
    sleep: Sleeper = time.sleep
    _last_started_at: dict[RequestKind, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.read_interval_seconds < 0:
            raise ValueError("read_interval_seconds must be non-negative")
        if self.write_interval_seconds < 0:
            raise ValueError("write_interval_seconds must be non-negative")

    def wait(self, request_kind: RequestKind) -> None:
        """Pace request starts independently for read and write operations."""

        now = self.clock()
        last_started_at = self._last_started_at.get(request_kind)
        interval = (
            self.read_interval_seconds
            if request_kind == "read"
            else self.write_interval_seconds
        )
        if last_started_at is not None:
            wait_seconds = interval - (now - last_started_at)
            if wait_seconds > 0:
                self.sleep(wait_seconds)
                now = self.clock()
        self._last_started_at[request_kind] = now


@dataclass
class AdaptiveRequestPacer:
    """Pace request starts and allow a provider throttle to slow later traffic."""

    baseline_interval_seconds: float = 1.0
    throttled_interval_seconds: float = 2.0
    clock: Clock = time.monotonic
    sleep: Sleeper = time.sleep
    _last_started_at: float | None = None
    _slowed: bool = False

    def __post_init__(self) -> None:
        if self.baseline_interval_seconds < 0:
            raise ValueError("baseline_interval_seconds must be non-negative")
        if self.throttled_interval_seconds < self.baseline_interval_seconds:
            raise ValueError(
                "throttled_interval_seconds must be at least baseline_interval_seconds"
            )

    @property
    def interval_seconds(self) -> float:
        """Return the currently active interval."""

        if self._slowed:
            return self.throttled_interval_seconds
        return self.baseline_interval_seconds

    @property
    def slowed(self) -> bool:
        """Return whether the pacer has entered the throttled profile."""

        return self._slowed

    def wait(self) -> None:
        """Wait until the next request may start, then reserve that start time."""

        now = self.clock()
        if self._last_started_at is not None:
            wait_seconds = self.interval_seconds - (now - self._last_started_at)
            if wait_seconds > 0:
                self.sleep(wait_seconds)
                now = self.clock()
        self._last_started_at = now

    def slow_down(self) -> bool:
        """Switch to the throttled interval and return whether this changed state."""

        was_slowed = self._slowed
        self._slowed = True
        return not was_slowed


class SpotifyRateLimitPolicy:
    """Spotify retry policy with rolling-window local limiting."""

    def __init__(
        self,
        *,
        limiter: RollingWindowLimiter | None = None,
        search_pacer: AdaptiveRequestPacer | None = None,
        backoff: BackoffConfig | None = None,
        search_server_error_threshold: int = 5,
        search_server_error_window_seconds: float = 600.0,
        search_server_error_cooldown_seconds: float = 900.0,
        clock: Clock = time.monotonic,
        sleep: Sleeper = time.sleep,
        random: RandomSource = random_module.random,
    ) -> None:
        if search_server_error_threshold < 1:
            raise ValueError("search_server_error_threshold must be at least 1")
        if search_server_error_window_seconds <= 0:
            raise ValueError("search_server_error_window_seconds must be positive")
        if search_server_error_cooldown_seconds < 0:
            raise ValueError("search_server_error_cooldown_seconds must be non-negative")
        self.limiter = limiter
        self.search_pacer = search_pacer
        self.backoff = backoff or BackoffConfig(max_attempts=4, max_seconds=30.0)
        self.search_server_error_threshold = search_server_error_threshold
        self.search_server_error_window_seconds = search_server_error_window_seconds
        self.search_server_error_cooldown_seconds = search_server_error_cooldown_seconds
        self.clock = clock
        self.sleep = sleep
        self.random = random
        self._search_server_error_times: list[float] = []

    def execute(
        self,
        operation_name: str,
        operation: Callable[[], T],
        *,
        request_kind: SpotifyRequestKind = "default",
    ) -> T:
        """Run an adapter operation under Spotify retry behavior."""

        max_attempts = self.backoff.max_attempts
        if request_kind == "search":
            max_attempts = max(max_attempts, self.search_server_error_threshold)

        for attempt in range(1, max_attempts + 1):
            if self.limiter is not None:
                self.limiter.wait_for_slot()
            if request_kind == "search" and self.search_pacer is not None:
                self.search_pacer.wait()
            try:
                return operation()
            except RetryPolicyError as exc:
                if not _is_retryable(exc.category):
                    logger.error(
                        "spotify operation failed without retry",
                        operation=operation_name,
                        category=exc.category,
                        error=exc,
                    )
                    raise
                if request_kind == "search" and isinstance(exc, TemporaryServerError):
                    self._record_spotify_search_server_error(operation_name)
                if request_kind == "search" and isinstance(exc, RateLimitExceeded):
                    self._log_spotify_search_throttle(
                        operation_name,
                        attempt=attempt,
                        retry_after_seconds=exc.retry_after_seconds,
                        action=(
                            "pause_for_resume"
                            if (
                                attempt >= self.backoff.max_attempts
                                or _retry_after_exceeds_budget(
                                    exc,
                                    self.backoff.max_seconds,
                                )
                            )
                            else "retry_with_budget"
                        ),
                    )
                if _retry_after_exceeds_budget(exc, self.backoff.max_seconds):
                    logger.warning(
                        "spotify retry-after exceeds retry budget",
                        operation=operation_name,
                        attempt=attempt,
                        category=exc.category,
                        retry_after_seconds=exc.retry_after_seconds,
                        max_seconds=self.backoff.max_seconds,
                    )
                    raise RetryBudgetExceeded(
                        _retry_budget_message(
                            operation_name,
                            attempts=attempt,
                            last_error=exc,
                        )
                        + (
                            "; retry after exceeds max retry delay: "
                            f"{self.backoff.max_seconds:g}s"
                        ),
                        operation_name=operation_name,
                        attempts=attempt,
                        category=exc.category,
                        retry_after_seconds=exc.retry_after_seconds,
                    ) from exc
                if attempt >= self.backoff.max_attempts and not (
                    request_kind == "search"
                    and isinstance(exc, TemporaryServerError)
                    and attempt < self.search_server_error_threshold
                ):
                    logger.warning(
                        "spotify retry budget exhausted",
                        operation=operation_name,
                        attempts=self.backoff.max_attempts,
                        category=exc.category,
                        error=exc,
                    )
                    raise RetryBudgetExceeded(
                        _retry_budget_message(
                            operation_name,
                            attempts=self.backoff.max_attempts,
                            last_error=exc,
                        ),
                        operation_name=operation_name,
                        attempts=self.backoff.max_attempts,
                        category=exc.category,
                        retry_after_seconds=getattr(exc, "retry_after_seconds", None),
                    ) from exc
                delay = self._delay_for(exc, retry_index=attempt)
                logger.warning(
                    "spotify operation retrying",
                    operation=operation_name,
                    attempt=attempt,
                    next_attempt=attempt + 1,
                    category=exc.category,
                    delay_seconds=delay,
                    error=exc,
                )
                self.sleep(delay)
        raise AssertionError("retry loop exited unexpectedly")

    def wrap(
        self,
        operation_name: str,
        operation: Callable[..., T],
        *,
        request_kind: SpotifyRequestKind = "default",
    ) -> Callable[..., T]:
        """Return an adapter-method wrapper that applies this policy."""

        def wrapped(*args: object, **kwargs: object) -> T:
            return self.execute(
                operation_name,
                lambda: operation(*args, **kwargs),
                request_kind=request_kind,
            )

        return wrapped

    def _log_spotify_search_throttle(
        self,
        operation_name: str,
        *,
        attempt: int,
        retry_after_seconds: float | None,
        action: str,
    ) -> None:
        logger.warning(
            "spotify search throttled",
            operation=operation_name,
            attempt=attempt,
            retry_after_seconds=retry_after_seconds,
            action=action,
            search_interval_seconds=(
                self.search_pacer.interval_seconds
                if self.search_pacer is not None
                else None
            ),
            **current_rate_limit_context(),
        )

    def _record_spotify_search_server_error(self, operation_name: str) -> None:
        now = self.clock()
        cutoff = now - self.search_server_error_window_seconds
        self._search_server_error_times = [
            timestamp
            for timestamp in self._search_server_error_times
            if timestamp > cutoff
        ]
        self._search_server_error_times.append(now)
        failure_count = len(self._search_server_error_times)
        logger.warning(
            "spotify search temporary server error recorded",
            operation=operation_name,
            failure_count=failure_count,
            failure_threshold=self.search_server_error_threshold,
            window_seconds=self.search_server_error_window_seconds,
            retry_after_seconds=self.search_server_error_cooldown_seconds,
            **current_rate_limit_context(),
        )
        if failure_count < self.search_server_error_threshold:
            return
        raise TemporaryServerCircuitOpen(
            (
                "spotify search temporary server errors reached pause threshold: "
                f"{failure_count}/{self.search_server_error_threshold} failures in "
                f"{self.search_server_error_window_seconds:g}s"
            ),
            operation_name=operation_name,
            failure_count=failure_count,
            retry_after_seconds=self.search_server_error_cooldown_seconds,
        )

    def _delay_for(self, exc: RetryPolicyError, *, retry_index: int) -> float:
        retry_after = getattr(exc, "retry_after_seconds", None)
        if isinstance(retry_after, int | float) and retry_after >= 0:
            return retry_after + self._bounded_jitter()
        return _capped_exponential_delay(self.backoff, retry_index) + self._bounded_jitter()

    def _bounded_jitter(self) -> float:
        return self.random() * self.backoff.jitter_seconds


class QQMusicRateLimitPolicy:
    """Conservative QQ Music retry policy with pacing and circuit breaking."""

    def __init__(
        self,
        *,
        pacer: RequestPacer | None = None,
        backoff: BackoffConfig | None = None,
        circuit_breaker_threshold: int = 5,
        circuit_breaker_cooldown_seconds: float = 60.0,
        clock: Clock = time.monotonic,
        sleep: Sleeper = time.sleep,
        random: RandomSource = random_module.random,
    ) -> None:
        if circuit_breaker_threshold < 1:
            raise ValueError("circuit_breaker_threshold must be at least 1")
        if circuit_breaker_cooldown_seconds < 0:
            raise ValueError("circuit_breaker_cooldown_seconds must be non-negative")
        self.pacer = pacer or RequestPacer(clock=clock, sleep=sleep)
        self.backoff = backoff or BackoffConfig(
            max_attempts=4,
            max_seconds=30.0,
            jitter_seconds=0.0,
        )
        self.circuit_breaker_threshold = circuit_breaker_threshold
        self.circuit_breaker_cooldown_seconds = circuit_breaker_cooldown_seconds
        self.clock = clock
        self.sleep = sleep
        self.random = random
        self._consecutive_failures = 0
        self._circuit_opened_at: float | None = None

    @property
    def consecutive_failures(self) -> int:
        """Current consecutive retryable failure count."""

        return self._consecutive_failures

    def execute(
        self,
        operation_name: str,
        operation: Callable[[], T],
        *,
        request_kind: RequestKind = "read",
    ) -> T:
        """Run an adapter operation under QQ Music retry and pacing behavior."""

        self._raise_if_circuit_open(operation_name)
        for attempt in range(1, self.backoff.max_attempts + 1):
            self.pacer.wait(request_kind)
            try:
                result = operation()
            except RetryPolicyError as exc:
                if not _is_retryable(exc.category):
                    logger.error(
                        "qqmusic operation failed without retry",
                        operation=operation_name,
                        category=exc.category,
                        error=exc,
                    )
                    raise
                next_failure_count = self._consecutive_failures + 1
                if _is_qqmusic_track_search(operation_name) and isinstance(
                    exc, RateLimitExceeded
                ):
                    self._log_qqmusic_search_throttle(
                        operation_name,
                        attempt=attempt,
                        retry_after_seconds=exc.retry_after_seconds,
                        action=self._qqmusic_search_throttle_action(
                            exc,
                            attempt=attempt,
                            next_failure_count=next_failure_count,
                        ),
                        consecutive_failures=next_failure_count,
                    )
                self._record_retryable_failure(operation_name)
                if _retry_after_exceeds_budget(exc, self.backoff.max_seconds):
                    logger.warning(
                        "qqmusic retry-after exceeds retry budget",
                        operation=operation_name,
                        attempt=attempt,
                        category=exc.category,
                        retry_after_seconds=exc.retry_after_seconds,
                        max_seconds=self.backoff.max_seconds,
                        **current_rate_limit_context(),
                    )
                    raise RetryBudgetExceeded(
                        _retry_budget_message(
                            operation_name,
                            attempts=attempt,
                            last_error=exc,
                        )
                        + (
                            "; retry after exceeds max retry delay: "
                            f"{self.backoff.max_seconds:g}s"
                        ),
                        operation_name=operation_name,
                        attempts=attempt,
                        category=exc.category,
                        retry_after_seconds=exc.retry_after_seconds,
                    ) from exc
                if attempt >= self.backoff.max_attempts:
                    logger.warning(
                        "qqmusic retry budget exhausted",
                        operation=operation_name,
                        attempts=self.backoff.max_attempts,
                        category=exc.category,
                        error=exc,
                        **current_rate_limit_context(),
                    )
                    raise RetryBudgetExceeded(
                        _retry_budget_message(
                            operation_name,
                            attempts=self.backoff.max_attempts,
                            last_error=exc,
                        ),
                        operation_name=operation_name,
                        attempts=self.backoff.max_attempts,
                        category=exc.category,
                        retry_after_seconds=getattr(exc, "retry_after_seconds", None),
                    ) from exc
                delay = self._full_jitter_delay(retry_index=attempt)
                logger.warning(
                    "qqmusic operation retrying",
                    operation=operation_name,
                    attempt=attempt,
                    next_attempt=attempt + 1,
                    category=exc.category,
                    delay_seconds=delay,
                    error=exc,
                    **current_rate_limit_context(),
                )
                self.sleep(delay)
            else:
                self._consecutive_failures = 0
                return result
        raise AssertionError("retry loop exited unexpectedly")

    def wrap(
        self,
        operation_name: str,
        operation: Callable[..., T],
        *,
        request_kind: RequestKind = "read",
    ) -> Callable[..., T]:
        """Return an adapter-method wrapper that applies this policy."""

        def wrapped(*args: object, **kwargs: object) -> T:
            return self.execute(
                operation_name,
                lambda: operation(*args, **kwargs),
                request_kind=request_kind,
            )

        return wrapped

    def _full_jitter_delay(self, *, retry_index: int) -> float:
        cap = _capped_exponential_delay(self.backoff, retry_index)
        return self.random() * cap

    def _log_qqmusic_search_throttle(
        self,
        operation_name: str,
        *,
        attempt: int,
        retry_after_seconds: float | None,
        action: str,
        consecutive_failures: int,
    ) -> None:
        logger.warning(
            "qqmusic search throttled",
            operation=operation_name,
            attempt=attempt,
            category=RetryCategory.THROTTLED,
            retry_after_seconds=retry_after_seconds,
            action=action,
            consecutive_failures=consecutive_failures,
            circuit_breaker_threshold=self.circuit_breaker_threshold,
            **current_rate_limit_context(),
        )

    def _qqmusic_search_throttle_action(
        self,
        exc: RetryPolicyError,
        *,
        attempt: int,
        next_failure_count: int,
    ) -> str:
        if next_failure_count >= self.circuit_breaker_threshold:
            return "open_circuit"
        if attempt >= self.backoff.max_attempts or _retry_after_exceeds_budget(
            exc,
            self.backoff.max_seconds,
        ):
            return "pause_for_resume"
        return "retry_with_budget"

    def _record_retryable_failure(self, operation_name: str) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.circuit_breaker_threshold:
            self._circuit_opened_at = self.clock()
            logger.warning(
                "qqmusic circuit breaker opened",
                operation=operation_name,
                consecutive_failures=self._consecutive_failures,
                retry_after_seconds=self.circuit_breaker_cooldown_seconds,
                **current_rate_limit_context(),
            )
            raise CircuitBreakerOpen(
                f"{operation_name} paused after repeated QQ Music failures",
                retry_after_seconds=self.circuit_breaker_cooldown_seconds,
            )

    def _raise_if_circuit_open(self, operation_name: str) -> None:
        if self._circuit_opened_at is None:
            return
        elapsed = self.clock() - self._circuit_opened_at
        if elapsed < self.circuit_breaker_cooldown_seconds:
            logger.warning(
                "qqmusic circuit breaker still open",
                operation=operation_name,
                retry_after_seconds=self.circuit_breaker_cooldown_seconds - elapsed,
                **current_rate_limit_context(),
            )
            raise CircuitBreakerOpen(
                f"{operation_name} paused while QQ Music circuit breaker is open",
                retry_after_seconds=self.circuit_breaker_cooldown_seconds - elapsed,
            )
        self._circuit_opened_at = None
        self._consecutive_failures = 0


def _is_retryable(category: RetryCategory) -> bool:
    return category in {
        RetryCategory.TRANSIENT_NETWORK,
        RetryCategory.THROTTLED,
        RetryCategory.TEMPORARY_SERVER,
    }


def _is_qqmusic_track_search(operation_name: str) -> bool:
    return operation_name == "qqmusic track search"


def _capped_exponential_delay(backoff: BackoffConfig, retry_index: int) -> float:
    uncapped = backoff.initial_seconds * (backoff.multiplier ** (retry_index - 1))
    return min(backoff.max_seconds, uncapped)


def _retry_after_exceeds_budget(exc: RetryPolicyError, max_seconds: float) -> bool:
    retry_after = getattr(exc, "retry_after_seconds", None)
    return isinstance(retry_after, int | float) and retry_after > max_seconds


def _retry_budget_message(
    operation_name: str,
    *,
    attempts: int,
    last_error: RetryPolicyError,
) -> str:
    message = (
        f"{operation_name} exhausted retry budget after {attempts} attempts; "
        f"last {last_error.category} error: {last_error}"
    )
    retry_after = getattr(last_error, "retry_after_seconds", None)
    if isinstance(retry_after, int | float):
        message += f"; retry after: {retry_after:g}s"
    return message


__all__ = [
    "AuthenticationFailure",
    "AdaptiveRequestPacer",
    "BackoffConfig",
    "CircuitBreakerOpen",
    "QQMusicRateLimitPolicy",
    "RateLimitExceeded",
    "RequestPacer",
    "RetryBudgetExceeded",
    "RetryCategory",
    "RetryPolicyError",
    "RollingWindowLimiter",
    "SpotifyRequestKind",
    "SpotifyRateLimitPolicy",
    "TemporaryServerError",
    "TemporaryServerCircuitOpen",
    "TransientNetworkError",
    "ValidationFailure",
    "current_rate_limit_context",
    "rate_limit_context",
]
