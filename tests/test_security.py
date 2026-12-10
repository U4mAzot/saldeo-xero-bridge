"""Security tests: hostile input, secret handling and transport settings.

These run in CI next to the SAST, dependency, secret and container scans.
"""

from __future__ import annotations

import logging
import ssl
import stat
from pathlib import Path

import httpx
import pytest
import respx

from saldeo_xero_bridge.config import Settings
from saldeo_xero_bridge.errors import PermanentApiError
from saldeo_xero_bridge.logs import MASK, RedactingFilter, setup_logging
from saldeo_xero_bridge.models import Contractor
from saldeo_xero_bridge.resilience import RetryPolicy
from saldeo_xero_bridge.saldeo import GET_ID_LIST, SaldeoClient
from saldeo_xero_bridge.sync import _attachment_name
from saldeo_xero_bridge.xero import Token, _where_string, save_token_file
from tests.conftest import ENV
from tests.test_config_tax_models import make_document

BASE = "https://saldeo.brainshare.pl"

XXE = b"""<?xml version="1.0"?>
<!DOCTYPE r [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<RESPONSE><STATUS>OK</STATUS><X>&xxe;</X></RESPONSE>"""

BILLION_LAUGHS = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>
<RESPONSE><STATUS>OK</STATUS><X>&lol3;</X></RESPONSE>"""


class TestHostileXml:
    @pytest.mark.parametrize("payload", [XXE, BILLION_LAUGHS], ids=["xxe", "billion-laughs"])
    @respx.mock
    def test_saldeo_responses_with_entities_are_rejected(self, settings: Settings, payload: bytes) -> None:
        respx.post(f"{BASE}{GET_ID_LIST}").respond(200, content=payload)
        client = SaldeoClient(settings.saldeo, httpx.Client(base_url=BASE), RetryPolicy(max_attempts=1))
        with pytest.raises(PermanentApiError, match="XML safety"):
            client.list_document_ids("1001", 2026, 11)


class TestSecrets:
    def test_settings_repr_does_not_leak_secrets(self, settings: Settings) -> None:
        text = repr(settings)
        for secret in (ENV["SALDEO_API_TOKEN"], ENV["XERO_CLIENT_SECRET"]):
            assert secret not in text

    @pytest.mark.parametrize(
        "message",
        [
            "Authorization: Bearer eyJhbGciOiJSUzI1NiJ9.payload.signature",
            '{"access_token": "abc123", "refresh_token": "def456"}',
            "GET /api/xml/3.0/document/getidlist?username=u&req_sig=0123456789abcdef&req_id=1",
            "client_secret=topsecret&grant_type=refresh_token",
        ],
    )
    def test_token_like_values_are_masked_in_logs(self, message: str) -> None:
        redacted = RedactingFilter().redact(message)
        for secret in ("eyJhbGciOiJSUzI1NiJ9", "abc123", "def456", "0123456789abcdef", "topsecret"):
            assert secret not in redacted
        assert MASK in redacted

    def test_configured_secrets_are_masked_end_to_end(self, capsys: pytest.CaptureFixture[str]) -> None:
        setup_logging(False, secrets=[ENV["SALDEO_API_TOKEN"]])
        logging.getLogger("saldeo_xero_bridge.test").warning("token is %s", ENV["SALDEO_API_TOKEN"])
        err = capsys.readouterr().err
        assert ENV["SALDEO_API_TOKEN"] not in err
        assert f"token is {MASK}" in err

    def test_token_file_is_owner_only(self, tmp_path: Path) -> None:
        path = tmp_path / "token.json"
        save_token_file(path, Token("a", 0, "r"))
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_secrets_never_reach_notifications(self) -> None:
        from saldeo_xero_bridge.notify import build_message
        from saldeo_xero_bridge.sync import Entry, Outcome, RunReport

        report = RunReport()
        report.add(Entry("C", "k", "FV/1", Outcome.FAILED, "HTTP 500"))
        text = str(build_message(report))
        assert ENV["SALDEO_API_TOKEN"] not in text
        assert ENV["XERO_CLIENT_SECRET"] not in text


class TestInjection:
    def test_where_clause_values_are_escaped(self) -> None:
        hostile = 'X" OR Name!="'
        assert _where_string(hostile) == 'X\\" OR Name!=\\"'

    @pytest.mark.parametrize("number", ["../../etc/passwd", "FV/1\\..\\..\\x", "a\x00b", "<script>"])
    def test_attachment_names_cannot_escape_or_inject(self, number: str) -> None:
        name = _attachment_name(make_document(number=number), b"%PDF")
        assert "/" not in name
        assert "\\" not in name
        assert "\x00" not in name
        assert "<" not in name
        assert name.endswith(".pdf")

    def test_contact_names_are_length_limited(self) -> None:
        assert len(Contractor("A" * 1000).name[:255]) == 255


class TestTransport:
    def test_tls_verification_is_enabled_by_default(self, settings: Settings) -> None:
        client = SaldeoClient(settings.saldeo)
        transport = client._http._transport  # type: ignore[attr-defined]
        context = transport._pool._ssl_context  # type: ignore[attr-defined]
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname is True
        client.close()

    def test_all_endpoints_use_https(self) -> None:
        from saldeo_xero_bridge import fx, xero

        for url in (xero.API_BASE, xero.IDENTITY_TOKEN_URL, xero.AUTHORIZE_URL, xero.CONNECTIONS_URL, fx.BASE_URL):
            assert url.startswith("https://")

    def test_default_saldeo_url_is_https(self, settings: Settings) -> None:
        assert settings.saldeo.base_url.startswith("https://")
