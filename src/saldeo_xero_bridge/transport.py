"""Shared HTTP plumbing: classify responses and network errors as transient or permanent."""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from saldeo_xero_bridge.errors import AuthError, PermanentApiError, TransientApiError

TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}


def parse_retry_after(value: str | None) -> float | None:
    """Retry-After may be a number of seconds or an HTTP date."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(float(value), 0.0)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)


def raise_for_status(service: str, response: httpx.Response) -> None:
    """Translate an HTTP error status into the bridge's transient/permanent error types."""
    if response.is_success:
        return
    status = response.status_code
    snippet = response.text[:300].replace("\n", " ")
    message = f"HTTP {status} {response.reason_phrase}: {snippet}"
    if status in TRANSIENT_STATUS:
        raise TransientApiError(service, message, status, parse_retry_after(response.headers.get("Retry-After")))
    if status in (401, 403):
        raise AuthError(service, message, status)
    raise PermanentApiError(service, message, status)


def send(service: str, client: httpx.Client, request: httpx.Request) -> httpx.Response:
    """Send a request, turning network-level failures into TransientApiError."""
    try:
        return client.send(request)
    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
        raise TransientApiError(service, f"{type(exc).__name__}: {exc}") from exc
