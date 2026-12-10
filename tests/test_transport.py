from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from saldeo_xero_bridge.errors import AuthError, PermanentApiError, TransientApiError
from saldeo_xero_bridge.transport import parse_retry_after, raise_for_status, send


class TestRetryAfter:
    def test_seconds(self) -> None:
        assert parse_retry_after("12") == 12
        assert parse_retry_after("-5") == 0

    def test_http_date(self) -> None:
        when = format_datetime(datetime.now(UTC) + timedelta(seconds=90), usegmt=True)
        assert 80 <= (parse_retry_after(when) or 0) <= 90

    @pytest.mark.parametrize("value", [None, "", "soon"])
    def test_missing_or_invalid(self, value: str | None) -> None:
        assert parse_retry_after(value) is None


def response(status: int, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, headers=headers, text="body", request=httpx.Request("GET", "https://x"))


class TestClassification:
    @pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
    def test_transient_statuses(self, status: int) -> None:
        with pytest.raises(TransientApiError):
            raise_for_status("X", response(status, {"Retry-After": "4"}))

    @pytest.mark.parametrize("status", [401, 403])
    def test_auth_statuses(self, status: int) -> None:
        with pytest.raises(AuthError):
            raise_for_status("X", response(status))

    def test_other_client_errors_are_permanent(self) -> None:
        with pytest.raises(PermanentApiError):
            raise_for_status("X", response(404))

    def test_success_passes(self) -> None:
        raise_for_status("X", response(204))

    @pytest.mark.parametrize(
        "error", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("reset")]
    )
    def test_network_errors_become_transient(self, error: Exception) -> None:
        def boom(request: httpx.Request) -> httpx.Response:
            raise error

        client = httpx.Client(transport=httpx.MockTransport(boom))
        with pytest.raises(TransientApiError, match=type(error).__name__):
            send("X", client, client.build_request("GET", "https://x"))
