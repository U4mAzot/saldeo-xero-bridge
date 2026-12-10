from __future__ import annotations

import base64
import json
import stat
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from saldeo_xero_bridge.config import Settings
from saldeo_xero_bridge.errors import AuthError, PermanentApiError, TransientApiError
from saldeo_xero_bridge.models import Contractor, XeroDocumentType
from saldeo_xero_bridge.resilience import CircuitBreaker, RateLimiter, RetryPolicy
from saldeo_xero_bridge.xero import (
    API_BASE,
    CONNECTIONS_URL,
    IDENTITY_TOKEN_URL,
    Token,
    TokenProvider,
    XeroClient,
    save_token_file,
)
from tests.conftest import FakeClock

TENANT = "tenant-1"


def token_response(access: str = "access-1", refresh: str | None = None, expires_in: int = 1800) -> dict[str, object]:
    body: dict[str, object] = {"access_token": access, "expires_in": expires_in, "token_type": "Bearer"}
    if refresh:
        body["refresh_token"] = refresh
    return body


def make_tokens(settings: Settings, clock: FakeClock) -> TokenProvider:
    return TokenProvider(settings.xero, httpx.Client(), RetryPolicy(max_attempts=2, sleep=clock.sleep), clock=clock)


def make_xero(settings: Settings, clock: FakeClock, tokens: TokenProvider | None = None) -> XeroClient:
    return XeroClient(
        settings.xero,
        tokens or make_tokens(settings, clock),
        http_client=httpx.Client(),
        retry=RetryPolicy(max_attempts=3, sleep=clock.sleep),
        limiter=RateLimiter(1000, clock=clock, sleep=clock.sleep),
        breaker=CircuitBreaker("Xero", 10),
    )


class TestTokens:
    @respx.mock
    def test_custom_connection_uses_client_credentials(self, settings: Settings, clock: FakeClock) -> None:
        route = respx.post(IDENTITY_TOKEN_URL).respond(200, json=token_response())
        tokens = make_tokens(settings, clock)
        assert tokens.access_token() == "access-1"
        assert tokens.access_token() == "access-1"
        assert route.call_count == 1  # cached while fresh
        request = route.calls.last.request
        expected = base64.b64encode(b"client-id-abc:xero-client-secret-xyz").decode()
        assert request.headers["Authorization"] == f"Basic {expected}"
        assert parse_qs(request.content.decode())["grant_type"] == ["client_credentials"]

    @respx.mock
    def test_refreshes_shortly_before_expiry(self, settings: Settings, clock: FakeClock) -> None:
        route = respx.post(IDENTITY_TOKEN_URL).mock(
            side_effect=[httpx.Response(200, json=token_response("a1")), httpx.Response(200, json=token_response("a2"))]
        )
        tokens = make_tokens(settings, clock)
        assert tokens.access_token() == "a1"
        clock.now += 1800 - 30  # inside the 60 s safety margin
        assert tokens.access_token() == "a2"
        assert route.call_count == 2

    @respx.mock
    def test_rotated_refresh_token_is_saved_before_use(
        self, make_settings: Callable[..., Settings], clock: FakeClock
    ) -> None:
        settings = make_settings(auth="refresh_token")
        save_token_file(settings.xero.token_file, Token("old-access", 0, "refresh-1"))
        route = respx.post(IDENTITY_TOKEN_URL).respond(200, json=token_response("access-2", "refresh-2"))

        assert make_tokens(settings, clock).access_token() == "access-2"
        assert parse_qs(route.calls.last.request.content.decode())["refresh_token"] == ["refresh-1"]
        saved = json.loads(settings.xero.token_file.read_text())
        assert saved["refresh_token"] == "refresh-2"
        assert stat.S_IMODE(settings.xero.token_file.stat().st_mode) == 0o600
        assert not settings.xero.token_file.with_suffix(".json.tmp").exists()

    @respx.mock
    def test_rejected_refresh_token_is_an_auth_error(
        self, make_settings: Callable[..., Settings], clock: FakeClock
    ) -> None:
        settings = make_settings(auth="refresh_token")
        save_token_file(settings.xero.token_file, Token("old", 0, "expired"))
        respx.post(IDENTITY_TOKEN_URL).respond(400, json={"error": "invalid_grant"})
        with pytest.raises(AuthError, match="invalid_grant"):
            make_tokens(settings, clock).access_token()

    def test_refresh_mode_without_a_stored_token(
        self, make_settings: Callable[..., Settings], clock: FakeClock
    ) -> None:
        with pytest.raises(AuthError, match="saldeo-xero-bridge auth"):
            make_tokens(make_settings(auth="refresh_token"), clock).access_token()

    @respx.mock
    def test_authorisation_code_flow(self, make_settings: Callable[..., Settings], clock: FakeClock) -> None:
        settings = make_settings(auth="refresh_token")
        tokens = make_tokens(settings, clock)
        url, state = tokens.authorize_url("http://localhost:8080/callback")
        assert "response_type=code" in url
        assert f"state={state}" in url
        respx.post(IDENTITY_TOKEN_URL).respond(200, json=token_response("a", "r"))
        tokens.exchange_code("the-code", "http://localhost:8080/callback")
        assert json.loads(settings.xero.token_file.read_text())["refresh_token"] == "r"
        respx.get(CONNECTIONS_URL).respond(200, json=[{"tenantId": "t1", "tenantName": "Contoso"}])
        assert tokens.connections()[0]["tenantId"] == "t1"

    def test_token_repr_hides_secrets(self) -> None:
        assert "secret" not in repr(Token("secret-access", 0, "secret-refresh"))


class TestXeroClient:
    @pytest.fixture(autouse=True)
    def _token(self) -> None:
        respx.post(IDENTITY_TOKEN_URL).respond(200, json=token_response())

    @respx.mock
    def test_sends_tenant_and_bearer_headers(self, settings: Settings, clock: FakeClock) -> None:
        route = respx.get(f"{API_BASE}/TaxRates").respond(
            200,
            json={"TaxRates": [{"TaxType": "INPUT23", "Status": "ACTIVE"}, {"TaxType": "OLD", "Status": "DELETED"}]},
        )
        assert make_xero(settings, clock).tax_types(TENANT) == {"INPUT23"}
        headers = route.calls.last.request.headers
        assert headers["Xero-Tenant-Id"] == TENANT
        assert headers["Authorization"] == "Bearer access-1"

    @respx.mock
    def test_refreshes_the_token_once_after_a_401(self, settings: Settings, clock: FakeClock) -> None:
        respx.get(f"{API_BASE}/Accounts").mock(
            side_effect=[
                httpx.Response(401),
                httpx.Response(200, json={"Accounts": [{"Code": "400", "Status": "ACTIVE"}]}),
            ]
        )
        assert make_xero(settings, clock).account_codes(TENANT) == {"400"}

    @respx.mock
    def test_minute_limit_waits_retry_after(self, settings: Settings, clock: FakeClock) -> None:
        respx.get(f"{API_BASE}/Currencies").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "5", "X-Rate-Limit-Problem": "minute"}),
                httpx.Response(200, json={"Currencies": [{"Code": "EUR"}]}),
            ]
        )
        assert make_xero(settings, clock).currencies(TENANT) == {"EUR"}
        assert clock.sleeps == [5]

    @respx.mock
    def test_daily_limit_is_deferred_not_waited_for(self, settings: Settings, clock: FakeClock) -> None:
        respx.get(f"{API_BASE}/Currencies").respond(429, headers={"X-Rate-Limit-Problem": "day"})
        with pytest.raises(TransientApiError, match="day"):
            make_xero(settings, clock).currencies(TENANT)
        assert clock.sleeps == []

    @respx.mock
    def test_validation_errors_are_permanent_and_readable(self, settings: Settings, clock: FakeClock) -> None:
        respx.put(f"{API_BASE}/Invoices").respond(
            400,
            json={
                "Type": "ValidationException",
                "Elements": [{"ValidationErrors": [{"Message": "Account code '999' is not a valid code"}]}],
            },
        )
        with pytest.raises(PermanentApiError, match="Account code '999'"):
            make_xero(settings, clock).create_document(TENANT, XeroDocumentType.BILL, {}, "key-1")

    @respx.mock
    def test_finds_contacts_by_vat_number_then_name(self, settings: Settings, clock: FakeClock) -> None:
        route = respx.get(f"{API_BASE}/Contacts").mock(
            side_effect=[
                httpx.Response(200, json={"Contacts": []}),
                httpx.Response(200, json={"Contacts": []}),
                httpx.Response(200, json={"Contacts": [{"ContactID": "c-9", "ContactStatus": "ACTIVE"}]}),
            ]
        )
        contractor = Contractor('Firma "Alfa"', "PL5250000000")
        assert make_xero(settings, clock).find_contact(TENANT, contractor) == "c-9"
        wheres = [call.request.url.params["where"] for call in route.calls]
        assert wheres == ['TaxNumber=="5250000000"', 'TaxNumber=="PL5250000000"', 'Name=="Firma \\"Alfa\\""']

    @respx.mock
    def test_creates_a_contact_with_an_idempotency_key(self, settings: Settings, clock: FakeClock) -> None:
        respx.get(f"{API_BASE}/Contacts").respond(200, json={"Contacts": []})
        route = respx.put(f"{API_BASE}/Contacts").respond(200, json={"Contacts": [{"ContactID": "c-new"}]})
        contractor = Contractor("Beta", "5250000000", "Prosta 1", "Warszawa", "00-001", "PL")
        assert make_xero(settings, clock).ensure_contact(TENANT, contractor, "contact-key") == "c-new"
        request = route.calls.last.request
        assert request.headers["Idempotency-Key"] == "contact-key"
        body = json.loads(request.content)["Contacts"][0]
        assert body["TaxNumber"] == "5250000000"
        assert body["Addresses"][0]["City"] == "Warszawa"

    @respx.mock
    def test_contact_created_meanwhile_is_reused(self, settings: Settings, clock: FakeClock) -> None:
        respx.get(f"{API_BASE}/Contacts").respond(200, json={"Contacts": [{"ContactID": "c-1"}]})
        respx.put(f"{API_BASE}/Contacts").respond(
            400, json={"Elements": [{"ValidationErrors": [{"Message": "The contact name Gamma is already assigned"}]}]}
        )
        assert make_xero(settings, clock).create_contact(TENANT, Contractor("Gamma"), "k") == "c-1"

    @respx.mock
    def test_finds_existing_documents(self, settings: Settings, clock: FakeClock) -> None:
        invoices = respx.get(f"{API_BASE}/Invoices").respond(200, json={"Invoices": [{"InvoiceID": "inv-1"}]})
        credits_ = respx.get(f"{API_BASE}/CreditNotes").respond(200, json={"CreditNotes": []})
        xero = make_xero(settings, clock)
        assert xero.find_existing(TENANT, XeroDocumentType.BILL, 'FV/"1"', "c-1") == "inv-1"
        assert xero.find_existing(TENANT, XeroDocumentType.BILL_CREDIT_NOTE, "KOR/1", "c-1") is None
        where = invoices.calls.last.request.url.params["where"]
        assert 'InvoiceNumber=="FV/\\"1\\""' in where
        assert 'Contact.ContactID==guid("c-1")' in where
        assert 'Type=="ACCPAYCREDIT"' in credits_.calls.last.request.url.params["where"]

    @respx.mock
    def test_creates_invoices_and_credit_notes_on_their_endpoints(self, settings: Settings, clock: FakeClock) -> None:
        respx.put(f"{API_BASE}/Invoices").respond(200, json={"Invoices": [{"InvoiceID": "inv-1"}]})
        credit = respx.put(f"{API_BASE}/CreditNotes").respond(200, json={"CreditNotes": [{"CreditNoteID": "cn-1"}]})
        xero = make_xero(settings, clock)
        assert xero.create_document(TENANT, XeroDocumentType.SALES_INVOICE, {"Type": "ACCREC"}, "k1") == "inv-1"
        assert (
            xero.create_document(TENANT, XeroDocumentType.SALES_CREDIT_NOTE, {"Type": "ACCRECCREDIT"}, "k2") == "cn-1"
        )
        assert json.loads(credit.calls.last.request.content) == {"CreditNotes": [{"Type": "ACCRECCREDIT"}]}
        assert credit.calls.last.request.headers["Idempotency-Key"] == "k2"

    @respx.mock
    def test_uploads_attachments(self, settings: Settings, clock: FakeClock) -> None:
        route = respx.put(f"{API_BASE}/Invoices/inv-1/Attachments/FV_1.pdf").respond(200, json={})
        make_xero(settings, clock).attach_file(TENANT, XeroDocumentType.BILL, "inv-1", "FV_1.pdf", b"%PDF")
        request = route.calls.last.request
        assert request.content == b"%PDF"
        assert request.headers["Content-Type"] == "application/pdf"

    @respx.mock
    def test_server_errors_are_retried(self, settings: Settings, clock: FakeClock, tmp_path: Path) -> None:
        respx.get(f"{API_BASE}/Currencies").mock(
            side_effect=[httpx.Response(503), httpx.ReadTimeout("slow"), httpx.Response(200, json={"Currencies": []})]
        )
        assert make_xero(settings, clock).currencies(TENANT) == set()
        assert len(clock.sleeps) == 2
