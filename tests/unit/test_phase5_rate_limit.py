import pytest

from playlist_porter.rate_limit import (
    AdaptiveRequestPacer,
    AuthenticationFailure,
    BackoffConfig,
    CircuitBreakerOpen,
    QQMusicRateLimitPolicy,
    RateLimitExceeded,
    RequestPacer,
    RetryBudgetExceeded,
    RollingWindowLimiter,
    SpotifyRateLimitPolicy,
    TemporaryServerCircuitOpen,
    TemporaryServerError,
    TransientNetworkError,
    rate_limit_context,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class RecordingLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, dict[str, object]]] = []

    def warning(self, message: str, **kwargs: object) -> None:
        self.records.append((message, kwargs))

    def error(self, message: str, **kwargs: object) -> None:
        self.records.append((message, kwargs))


def _record_with_message(
    records: list[tuple[str, dict[str, object]]],
    message: str,
) -> dict[str, object]:
    return next(fields for record_message, fields in records if record_message == message)


def test_spotify_retry_after_is_honored_before_exponential_fallback() -> None:
    clock = FakeClock()
    calls = 0
    policy = SpotifyRateLimitPolicy(
        backoff=BackoffConfig(max_attempts=2, initial_seconds=1, max_seconds=10),
        sleep=clock.sleep,
        random=lambda: 0.0,
    )

    def operation() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RateLimitExceeded(retry_after_seconds=7)
        return "ok"

    result = policy.execute("spotify search", operation)

    assert result == "ok"
    assert calls == 2
    assert clock.sleeps == [7]


def test_spotify_search_pacer_is_not_enabled_by_default() -> None:
    policy = SpotifyRateLimitPolicy()

    assert policy.search_pacer is None


def test_spotify_search_short_retry_after_retries_without_adaptive_slowdown() -> None:
    clock = FakeClock()
    calls = 0
    policy = SpotifyRateLimitPolicy(
        search_pacer=AdaptiveRequestPacer(
            baseline_interval_seconds=1,
            throttled_interval_seconds=2,
            clock=clock.monotonic,
            sleep=clock.sleep,
        ),
        backoff=BackoffConfig(max_attempts=2, initial_seconds=1, max_seconds=10),
        sleep=clock.sleep,
        random=lambda: 0.0,
    )

    def operation() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RateLimitExceeded(retry_after_seconds=1)
        return "ok"

    assert policy.execute("spotify track search", operation, request_kind="search") == "ok"
    assert policy.search_pacer.slowed is False
    assert policy.execute("spotify track search", lambda: "next", request_kind="search") == "next"
    assert calls == 2
    assert clock.sleeps == [1, 1]


def test_spotify_retry_budget_exhaustion_mentions_last_rate_limit_details() -> None:
    clock = FakeClock()
    policy = SpotifyRateLimitPolicy(
        backoff=BackoffConfig(max_attempts=2, initial_seconds=1, max_seconds=10),
        sleep=clock.sleep,
        random=lambda: 0.0,
    )

    def operation() -> str:
        raise RateLimitExceeded(
            "HTTP 429 for /v1/playlists/playlist-1/tracks",
            retry_after_seconds=7,
        )

    with pytest.raises(RetryBudgetExceeded) as exc_info:
        policy.execute("spotify playlist items", operation)

    message = str(exc_info.value)
    assert "spotify playlist items exhausted retry budget after 2 attempts" in message
    assert "last throttled error: HTTP 429 for /v1/playlists/playlist-1/tracks" in message
    assert "retry after: 7s" in message
    assert exc_info.value.retry_after_seconds == 7
    assert clock.sleeps == [7]


def test_spotify_long_retry_after_fails_without_day_long_sleep() -> None:
    clock = FakeClock()
    policy = SpotifyRateLimitPolicy(
        backoff=BackoffConfig(max_attempts=4, initial_seconds=1, max_seconds=30),
        sleep=clock.sleep,
        random=lambda: 0.0,
    )

    with pytest.raises(RetryBudgetExceeded) as exc_info:
        policy.execute(
            "spotify playlist items",
            lambda: (_ for _ in ()).throw(
                RateLimitExceeded(
                    "Your application has reached a rate/request limit",
                    retry_after_seconds=86400,
                )
            ),
        )

    message = str(exc_info.value)
    assert "retry after: 86400s" in message
    assert "retry after exceeds max retry delay: 30s" in message
    assert exc_info.value.retry_after_seconds == 86400
    assert clock.sleeps == []


def test_spotify_exponential_fallback_is_capped() -> None:
    clock = FakeClock()
    calls = 0
    policy = SpotifyRateLimitPolicy(
        backoff=BackoffConfig(
            max_attempts=4,
            initial_seconds=2,
            multiplier=3,
            max_seconds=5,
        ),
        sleep=clock.sleep,
        random=lambda: 0.0,
    )

    def operation() -> str:
        nonlocal calls
        calls += 1
        if calls < 4:
            raise TemporaryServerError()
        return "ok"

    assert policy.execute("spotify playlist fetch", operation) == "ok"
    assert clock.sleeps == [2, 5, 5]


def test_spotify_search_temporary_server_errors_below_window_retry_normally() -> None:
    clock = FakeClock()
    first_calls = 0
    second_calls = 0
    policy = SpotifyRateLimitPolicy(
        backoff=BackoffConfig(max_attempts=2, initial_seconds=1, max_seconds=10),
        search_server_error_threshold=2,
        search_server_error_window_seconds=10,
        clock=clock.monotonic,
        sleep=clock.sleep,
        random=lambda: 0.0,
    )

    def first_operation() -> str:
        nonlocal first_calls
        first_calls += 1
        if first_calls == 1:
            raise TemporaryServerError("spotify 502")
        return "first"

    def second_operation() -> str:
        nonlocal second_calls
        second_calls += 1
        if second_calls == 1:
            raise TemporaryServerError("spotify 502")
        return "second"

    assert policy.execute("spotify track search", first_operation, request_kind="search") == "first"
    clock.now = 12
    assert (
        policy.execute("spotify track search", second_operation, request_kind="search")
        == "second"
    )
    assert first_calls == 2
    assert second_calls == 2
    assert clock.sleeps == [1, 1]


def test_spotify_search_temporary_server_error_cluster_pauses() -> None:
    clock = FakeClock()
    calls = 0
    policy = SpotifyRateLimitPolicy(
        clock=clock.monotonic,
        sleep=clock.sleep,
        random=lambda: 0.0,
    )

    def operation() -> str:
        nonlocal calls
        calls += 1
        raise TemporaryServerError("spotify 502")

    with pytest.raises(TemporaryServerCircuitOpen) as exc_info:
        policy.execute("spotify track search", operation, request_kind="search")

    assert calls == 5
    assert clock.sleeps == [1, 2, 4, 8]
    assert exc_info.value.operation_name == "spotify track search"
    assert exc_info.value.failure_count == 5
    assert exc_info.value.retry_after_seconds == 900
    assert "temporary server errors reached pause threshold" in str(exc_info.value)


def test_spotify_rolling_window_limiter_waits_for_capacity() -> None:
    clock = FakeClock()
    limiter = RollingWindowLimiter(
        max_requests=2,
        window_seconds=30,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )

    limiter.wait_for_slot()
    limiter.wait_for_slot()
    limiter.wait_for_slot()

    assert clock.sleeps == [30]


def test_qq_circuit_breaker_pauses_after_repeated_failures() -> None:
    clock = FakeClock()
    calls = 0
    policy = QQMusicRateLimitPolicy(
        pacer=RequestPacer(read_interval_seconds=0, write_interval_seconds=0),
        backoff=BackoffConfig(max_attempts=4, initial_seconds=1, max_seconds=10),
        circuit_breaker_threshold=2,
        circuit_breaker_cooldown_seconds=45,
        clock=clock.monotonic,
        sleep=clock.sleep,
        random=lambda: 1.0,
    )

    def operation() -> str:
        nonlocal calls
        calls += 1
        raise TransientNetworkError()

    with pytest.raises(CircuitBreakerOpen) as exc_info:
        policy.execute("qqmusic search", operation)

    assert calls == 2
    assert clock.sleeps == [1]
    assert exc_info.value.retry_after_seconds == 45
    with pytest.raises(CircuitBreakerOpen):
        policy.execute("qqmusic search", lambda: "not called")


def test_qq_auth_failures_are_not_retried_or_counted_for_circuit_breaker() -> None:
    clock = FakeClock()
    calls = 0
    policy = QQMusicRateLimitPolicy(
        pacer=RequestPacer(read_interval_seconds=0, write_interval_seconds=0),
        circuit_breaker_threshold=2,
        clock=clock.monotonic,
        sleep=clock.sleep,
        random=lambda: 1.0,
    )

    def operation() -> str:
        nonlocal calls
        calls += 1
        raise AuthenticationFailure("cookie expired")

    with pytest.raises(AuthenticationFailure, match="cookie expired"):
        policy.execute("qqmusic playlist fetch", operation)

    assert calls == 1
    assert clock.sleeps == []
    assert policy.consecutive_failures == 0


def test_qq_retry_budget_exhaustion_preserves_capped_full_jitter() -> None:
    clock = FakeClock()
    policy = QQMusicRateLimitPolicy(
        pacer=RequestPacer(read_interval_seconds=0, write_interval_seconds=0),
        backoff=BackoffConfig(
            max_attempts=3,
            initial_seconds=2,
            multiplier=4,
            max_seconds=5,
        ),
        circuit_breaker_threshold=10,
        clock=clock.monotonic,
        sleep=clock.sleep,
        random=lambda: 0.5,
    )

    with pytest.raises(RetryBudgetExceeded):
        policy.execute("qqmusic write", lambda: (_ for _ in ()).throw(RateLimitExceeded()))

    assert clock.sleeps == [1, 2.5]


def test_qqmusic_search_throttle_log_includes_query_context(monkeypatch) -> None:
    logger = RecordingLogger()
    monkeypatch.setattr("playlist_porter.rate_limit.policies.logger", logger)
    clock = FakeClock()
    calls = 0
    policy = QQMusicRateLimitPolicy(
        pacer=RequestPacer(read_interval_seconds=0, write_interval_seconds=0),
        backoff=BackoffConfig(max_attempts=2, initial_seconds=1, max_seconds=10),
        circuit_breaker_threshold=5,
        clock=clock.monotonic,
        sleep=clock.sleep,
        random=lambda: 0.0,
    )

    def operation() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RateLimitExceeded("qqmusic 429", retry_after_seconds=3)
        return "ok"

    with rate_limit_context(
        destination_platform="qqmusic",
        query="song artist",
        query_index=1,
        query_budget=1,
        generated_query_count=4,
        per_query_limit=10,
    ):
        assert policy.execute("qqmusic track search", operation) == "ok"

    fields = _record_with_message(logger.records, "qqmusic search throttled")
    assert fields["operation"] == "qqmusic track search"
    assert fields["attempt"] == 1
    assert fields["retry_after_seconds"] == 3
    assert fields["action"] == "retry_with_budget"
    assert fields["consecutive_failures"] == 1
    assert fields["circuit_breaker_threshold"] == 5
    assert fields["destination_platform"] == "qqmusic"
    assert fields["query"] == "song artist"
    assert fields["query_index"] == 1
    assert fields["query_budget"] == 1
    assert fields["generated_query_count"] == 4
    assert fields["per_query_limit"] == 10


def test_qqmusic_search_long_retry_after_logs_pause_action(monkeypatch) -> None:
    logger = RecordingLogger()
    monkeypatch.setattr("playlist_porter.rate_limit.policies.logger", logger)
    clock = FakeClock()
    policy = QQMusicRateLimitPolicy(
        pacer=RequestPacer(read_interval_seconds=0, write_interval_seconds=0),
        backoff=BackoffConfig(max_attempts=4, initial_seconds=1, max_seconds=30),
        circuit_breaker_threshold=5,
        clock=clock.monotonic,
        sleep=clock.sleep,
        random=lambda: 0.0,
    )

    with pytest.raises(RetryBudgetExceeded):
        with rate_limit_context(destination_platform="qqmusic", query="song artist"):
            policy.execute(
                "qqmusic track search",
                lambda: (_ for _ in ()).throw(
                    RateLimitExceeded("qqmusic 429", retry_after_seconds=120)
                ),
            )

    fields = _record_with_message(logger.records, "qqmusic search throttled")
    assert fields["action"] == "pause_for_resume"
    assert fields["retry_after_seconds"] == 120
    assert fields["query"] == "song artist"
    assert clock.sleeps == []


def test_qqmusic_search_circuit_logs_context_and_failure_count(monkeypatch) -> None:
    logger = RecordingLogger()
    monkeypatch.setattr("playlist_porter.rate_limit.policies.logger", logger)
    clock = FakeClock()
    calls = 0
    policy = QQMusicRateLimitPolicy(
        pacer=RequestPacer(read_interval_seconds=0, write_interval_seconds=0),
        backoff=BackoffConfig(max_attempts=4, initial_seconds=1, max_seconds=10),
        circuit_breaker_threshold=2,
        circuit_breaker_cooldown_seconds=45,
        clock=clock.monotonic,
        sleep=clock.sleep,
        random=lambda: 0.0,
    )

    def operation() -> str:
        nonlocal calls
        calls += 1
        raise RateLimitExceeded("qqmusic 429")

    with pytest.raises(CircuitBreakerOpen):
        with rate_limit_context(destination_platform="qqmusic", query="song artist"):
            policy.execute("qqmusic track search", operation)

    throttle_records = [
        fields
        for message, fields in logger.records
        if message == "qqmusic search throttled"
    ]
    assert calls == 2
    assert throttle_records[-1]["action"] == "open_circuit"
    assert throttle_records[-1]["consecutive_failures"] == 2
    assert throttle_records[-1]["circuit_breaker_threshold"] == 2
    circuit_fields = _record_with_message(logger.records, "qqmusic circuit breaker opened")
    assert circuit_fields["consecutive_failures"] == 2
    assert circuit_fields["retry_after_seconds"] == 45
    assert circuit_fields["destination_platform"] == "qqmusic"
    assert circuit_fields["query"] == "song artist"
