from __future__ import annotations

import random
from pathlib import Path

import pytest

from saldeo_xero_bridge.errors import CircuitOpenError, LockError, PermanentApiError, TransientApiError
from saldeo_xero_bridge.resilience import CircuitBreaker, RateLimiter, RetryPolicy, RunLock
from saldeo_xero_bridge.state import StateStore, Status
from tests.conftest import FakeClock


def flaky(failures: int, error: Exception, result: str = "ok") -> tuple[list[int], object]:
    calls: list[int] = []

    def operation() -> str:
        calls.append(1)
        if len(calls) <= failures:
            raise error
        return result

    return calls, operation


class TestRetryPolicy:
    def test_retries_transient_errors_then_succeeds(self, clock: FakeClock) -> None:
        calls, operation = flaky(2, TransientApiError("X", "timeout"))
        policy = RetryPolicy(max_attempts=5, sleep=clock.sleep, rng=random.Random(1))
        assert policy.call(operation) == "ok"  # type: ignore[arg-type]
        assert len(calls) == 3
        assert len(clock.sleeps) == 2

    def test_gives_up_after_max_attempts(self, clock: FakeClock) -> None:
        calls, operation = flaky(10, TransientApiError("X", "503"))
        policy = RetryPolicy(max_attempts=3, sleep=clock.sleep)
        with pytest.raises(TransientApiError):
            policy.call(operation)  # type: ignore[arg-type]
        assert len(calls) == 3

    def test_does_not_retry_permanent_errors(self, clock: FakeClock) -> None:
        calls, operation = flaky(1, PermanentApiError("X", "400"))
        with pytest.raises(PermanentApiError):
            RetryPolicy(sleep=clock.sleep).call(operation)  # type: ignore[arg-type]
        assert len(calls) == 1

    def test_honours_retry_after(self, clock: FakeClock) -> None:
        _, operation = flaky(1, TransientApiError("X", "429", 429, retry_after=7))
        RetryPolicy(sleep=clock.sleep).call(operation)  # type: ignore[arg-type]
        assert clock.sleeps == [7]

    def test_defers_very_long_waits_to_a_later_run(self, clock: FakeClock) -> None:
        calls, operation = flaky(1, TransientApiError("X", "daily limit", 429, retry_after=3600))
        with pytest.raises(TransientApiError):
            RetryPolicy(max_retry_after=120, sleep=clock.sleep).call(operation)  # type: ignore[arg-type]
        assert len(calls) == 1
        assert clock.sleeps == []

    def test_backoff_grows_and_is_capped(self) -> None:
        policy = RetryPolicy(base_delay=1, max_delay=8, rng=random.Random(0))
        for attempt in range(1, 10):
            assert 0 <= policy.delay_for(attempt) <= min(8, 2 ** (attempt - 1))


class TestRateLimiter:
    def test_waits_when_the_window_is_full(self, clock: FakeClock) -> None:
        limiter = RateLimiter(3, clock=clock, sleep=clock.sleep)
        for _ in range(3):
            limiter.acquire()
        assert clock.sleeps == []
        limiter.acquire()
        assert clock.sleeps == [60]

    def test_rejects_a_zero_limit(self) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            RateLimiter(0)


class TestCircuitBreaker:
    def test_opens_after_consecutive_failures_and_resets_on_success(self) -> None:
        breaker = CircuitBreaker("Xero", threshold=2)

        def fail() -> None:
            raise TransientApiError("Xero", "down")

        with pytest.raises(TransientApiError):
            breaker.call(fail)
        assert breaker.call(lambda: "ok") == "ok"
        assert breaker.consecutive_failures == 0
        for _ in range(2):
            with pytest.raises(TransientApiError):
                breaker.call(fail)
        with pytest.raises(CircuitOpenError, match="Xero"):
            breaker.call(lambda: "never called")

    def test_permanent_errors_do_not_trip_the_breaker(self) -> None:
        breaker = CircuitBreaker("Xero", threshold=1)

        def bad() -> None:
            raise PermanentApiError("Xero", "400")

        with pytest.raises(PermanentApiError):
            breaker.call(bad)
        assert not breaker.is_open


class TestRunLock:
    def test_second_run_is_refused_and_lock_is_released(self, tmp_path: Path) -> None:
        path = tmp_path / "run.lock"
        with RunLock(path), pytest.raises(LockError, match="already in progress"):
            RunLock(path).acquire()
        with RunLock(path):
            pass


class TestStateStore:
    def test_tracks_the_document_lifecycle(self, tmp_path: Path) -> None:
        store = StateStore(tmp_path / "s.db")
        key = "1001:purchase:1"
        assert store.mark_failed(key, "1001", "FV/1", "ACCPAY", "fp1", "timeout", max_attempts=3) is Status.FAILED
        assert store.mark_failed(key, "1001", "FV/1", "ACCPAY", "fp1", "timeout", max_attempts=3) is Status.FAILED
        assert store.mark_failed(key, "1001", "FV/1", "ACCPAY", "fp1", "timeout", max_attempts=3) is (
            Status.NEEDS_ATTENTION
        )
        record = store.get(key)
        assert record is not None
        assert record.attempts == 3
        assert store.reset(key)
        assert store.get(key).status is Status.FAILED  # type: ignore[union-attr]
        store.mark_synced(key, "1001", "FV/1", "ACCPAY", "fp1", "xero-1")
        synced = store.get(key)
        assert synced is not None
        assert synced.status is Status.SYNCED
        assert synced.last_error is None
        assert not store.reset(key)  # synced documents cannot be reset
        assert [r.doc_key for r in store.pending_attachments()] == [key]
        store.mark_attachment_done(key)
        assert store.pending_attachments() == []
        store.mark_changed_after_sync(key, "fp2")
        assert store.get(key).status is Status.CHANGED_AFTER_SYNC  # type: ignore[union-attr]
        assert store.counts() == {"changed_after_sync": 1}
        store.close()

    def test_permanent_failures_need_attention_immediately(self, tmp_path: Path) -> None:
        store = StateStore(tmp_path / "s.db")
        status = store.mark_failed("k", "1", "N", "ACCPAY", "fp", "bad VAT", max_attempts=5, permanent=True)
        assert status is Status.NEEDS_ATTENTION
        assert [r.doc_key for r in store.by_status(Status.NEEDS_ATTENTION)] == ["k"]
        store.close()

    def test_survives_a_restart(self, tmp_path: Path) -> None:
        path = tmp_path / "s.db"
        first = StateStore(path)
        first.mark_synced("k", "1", "N", "ACCPAY", "fp", "x1")
        first.close()
        second = StateStore(path)
        assert second.get("k").xero_id == "x1"  # type: ignore[union-attr]
        second.close()
