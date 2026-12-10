"""Failover building blocks: retries with backoff, rate limiting, a circuit breaker and a run lock.

Time and sleeping are injectable so the behaviour can be tested without waiting.
"""

from __future__ import annotations

import logging
import os
import random
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import IO, TypeVar

from saldeo_xero_bridge.errors import CircuitOpenError, LockError, TransientApiError

logger = logging.getLogger(__name__)

T = TypeVar("T")
Sleep = Callable[[float], None]
Clock = Callable[[], float]


@dataclass
class RetryPolicy:
    """Retry transient failures with exponential backoff and full jitter.

    A server-provided Retry-After always wins over the computed delay, so we never
    retry earlier than the API asked us to.
    """

    max_attempts: int = 5
    base_delay: float = 1.0
    max_delay: float = 60.0
    # If the server asks us to wait longer than this (e.g. Xero's daily limit), give up for
    # now instead of blocking the run for hours; the document is retried by a later run.
    max_retry_after: float = 120.0
    sleep: Sleep = time.sleep
    rng: random.Random = field(default_factory=random.Random)

    def delay_for(self, attempt: int, retry_after: float | None = None) -> float:
        if retry_after is not None and retry_after >= 0:
            return retry_after
        ceiling = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
        return self.rng.uniform(0, ceiling)

    def call(self, operation: Callable[[], T], description: str = "request") -> T:
        attempt = 1
        while True:
            try:
                return operation()
            except TransientApiError as exc:
                if attempt >= self.max_attempts:
                    logger.warning("%s failed after %d attempts: %s", description, attempt, exc)
                    raise
                if exc.retry_after is not None and exc.retry_after > self.max_retry_after:
                    logger.warning(
                        "%s: server asked to wait %.0fs (over %.0fs) - deferring to a later run",
                        description,
                        exc.retry_after,
                        self.max_retry_after,
                    )
                    raise
                delay = self.delay_for(attempt, exc.retry_after)
                logger.info(
                    "%s failed (attempt %d/%d): %s - retrying in %.1fs",
                    description,
                    attempt,
                    self.max_attempts,
                    exc,
                    delay,
                )
                self.sleep(delay)
                attempt += 1


class RateLimiter:
    """Sliding-window limiter: at most `per_minute` calls in any 60-second window.

    Keeps us under the documented limits (Saldeo 20/min, Xero 60/min) instead of
    discovering them through HTTP 429 responses.
    """

    def __init__(self, per_minute: int, clock: Clock = time.monotonic, sleep: Sleep = time.sleep):
        if per_minute < 1:
            raise ValueError("per_minute must be at least 1")
        self.per_minute = per_minute
        self._clock = clock
        self._sleep = sleep
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        with self._lock:
            while True:
                now = self._clock()
                while self._calls and now - self._calls[0] >= 60:
                    self._calls.popleft()
                if len(self._calls) < self.per_minute:
                    self._calls.append(now)
                    return
                wait = 60 - (now - self._calls[0])
                logger.debug("Rate limit reached, waiting %.1fs", wait)
                self._sleep(max(wait, 0.01))


class CircuitBreaker:
    """Stops calling a service after `threshold` consecutive transient failures.

    When Saldeo or Xero is down, every remaining document would otherwise burn its full
    retry budget. Opening the circuit ends the run early; untouched documents stay pending
    and are picked up by the next run.
    """

    def __init__(self, service: str, threshold: int):
        self.service = service
        self.threshold = threshold
        self.consecutive_failures = 0

    @property
    def is_open(self) -> bool:
        return self.consecutive_failures >= self.threshold

    def check(self) -> None:
        if self.is_open:
            raise CircuitOpenError(self.service, self.consecutive_failures)

    def record_success(self) -> None:
        self.consecutive_failures = 0

    def record_failure(self) -> None:
        self.consecutive_failures += 1

    def call(self, operation: Callable[[], T]) -> T:
        self.check()
        try:
            result = operation()
        except TransientApiError:
            self.record_failure()
            raise
        self.record_success()
        return result


class RunLock:
    """Exclusive, crash-safe lock so overlapping scheduled runs cannot sync the same documents twice.

    Uses an OS-level file lock, which the operating system releases automatically if the
    process dies, so a crashed run never leaves a stale lock behind.
    """

    def __init__(self, path: Path):
        self.path = path
        self._handle: IO[str] | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+", encoding="utf-8")
        try:
            _lock_file(handle)
        except OSError as exc:
            handle.close()
            raise LockError(f"Another run is already in progress (lock: {self.path}).") from exc
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        self._handle = handle

    def release(self) -> None:
        if self._handle is not None:
            _unlock_file(self._handle)
            self._handle.close()
            self._handle = None

    def __enter__(self) -> RunLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


if sys.platform == "win32":  # pragma: no cover - exercised only on Windows
    import msvcrt

    def _lock_file(handle: IO[str]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock_file(handle: IO[str]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock_file(handle: IO[str]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_file(handle: IO[str]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
