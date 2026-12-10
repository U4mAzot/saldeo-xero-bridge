from __future__ import annotations

import base64
import gzip
import hashlib
from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, quote_plus
from xml.etree import ElementTree as ET

import httpx
import pytest
import respx

from saldeo_xero_bridge.config import Settings
from saldeo_xero_bridge.errors import PermanentApiError, TransientApiError, ValidationError
from saldeo_xero_bridge.models import Direction
from saldeo_xero_bridge.resilience import CircuitBreaker, RateLimiter, RetryPolicy
from saldeo_xero_bridge.saldeo import (
    GET_ID_LIST,
    LIST_BY_ID,
    SaldeoClient,
    encode_command,
    parse_document,
    sign,
)
from tests.conftest import FakeClock, document_xml, documents_response, id_list_response

BASE = "https://saldeo.brainshare.pl"
CORRECTION_TYPES = ("KOREKTA",)


def make_client(settings: Settings, clock: FakeClock) -> SaldeoClient:
    return SaldeoClient(
        settings.saldeo,
        http_client=httpx.Client(base_url=BASE),
        retry=RetryPolicy(max_attempts=3, sleep=clock.sleep),
        limiter=RateLimiter(1000, clock=clock, sleep=clock.sleep),
        breaker=CircuitBreaker("Saldeo", 10),
    )


def decode_command(request: httpx.Request) -> str:
    form = parse_qs(request.content.decode())
    return gzip.decompress(base64.b64decode(form["command"][0])).decode()


class TestSigning:
    def test_matches_the_reference_vector(self) -> None:
        # Same vector as the open-source saldeosmart-mcp client, so both implementations agree.
        assert sign({"username": "alice", "req_id": "abc"}, "tok") == "6b251312c323aee01827df308beb7083"

    def test_is_independent_of_parameter_order(self) -> None:
        a = sign({"username": "u", "req_id": "1", "command": "x y"}, "t")
        b = sign({"command": "x y", "req_id": "1", "username": "u"}, "t")
        expected = hashlib.md5((quote_plus("command=x yreq_id=1username=u") + "t").encode()).hexdigest()
        assert a == b == expected

    def test_rejects_empty_values(self) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            sign({"username": ""}, "t")

    def test_command_is_gzip_base64(self) -> None:
        assert gzip.decompress(base64.b64decode(encode_command("<ROOT/>"))) == b"<ROOT/>"


class TestClient:
    @respx.mock
    def test_lists_ids_with_a_valid_signature(self, settings: Settings, clock: FakeClock) -> None:
        route = respx.post(f"{BASE}{GET_ID_LIST}").respond(200, text=id_list_response(["1", "2"], ["9"]))
        ids = make_client(settings, clock).list_document_ids("1001", 2026, 11)

        assert ids == {Direction.PURCHASE: ["1", "2"], Direction.SALE: ["9"]}
        request = route.calls.last.request
        query = dict(request.url.params)
        form = parse_qs(request.content.decode())
        signed = {
            "username": "api-user",
            "req_id": query["req_id"],
            "company_program_id": "1001",
            "command": form["command"][0],
        }
        assert query["req_sig"] == sign(signed, settings.saldeo.api_token)
        assert "<YEAR>2026</YEAR><MONTH>11</MONTH>" in decode_command(request)

    @respx.mock
    def test_fetches_documents_in_batches_of_50(self, settings: Settings, clock: FakeClock) -> None:
        route = respx.post(f"{BASE}{LIST_BY_ID}").respond(200, text=documents_response(document_xml()))
        elements = make_client(settings, clock).fetch_documents("1001", Direction.SALE, [str(i) for i in range(120)])
        assert route.call_count == 3
        assert len(elements) == 3
        assert "<INVOICES_SALE><INVOICE_SALE>0</INVOICE_SALE>" in decode_command(route.calls[0].request)

    @respx.mock
    def test_retries_rate_limits_then_succeeds(self, settings: Settings, clock: FakeClock) -> None:
        respx.post(f"{BASE}{GET_ID_LIST}").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "3"}, text="slow down"),
                httpx.Response(200, text=id_list_response(["1"])),
            ]
        )
        assert make_client(settings, clock).list_document_ids("1001", 2026, 11)[Direction.PURCHASE] == ["1"]
        assert clock.sleeps == [3]

    @respx.mock
    def test_retries_network_errors(self, settings: Settings, clock: FakeClock) -> None:
        respx.post(f"{BASE}{GET_ID_LIST}").mock(
            side_effect=[httpx.ConnectTimeout("boom"), httpx.Response(200, text=id_list_response())]
        )
        assert make_client(settings, clock).list_document_ids("1001", 2026, 11) == {
            Direction.PURCHASE: [],
            Direction.SALE: [],
        }

    @respx.mock
    def test_html_from_a_proxy_is_treated_as_transient(self, settings: Settings, clock: FakeClock) -> None:
        respx.post(f"{BASE}{GET_ID_LIST}").respond(200, text="<html><body>Bad gateway")
        with pytest.raises(TransientApiError, match="not valid XML"):
            make_client(settings, clock).list_document_ids("1001", 2026, 11)

    @respx.mock
    def test_error_envelope_is_permanent(self, settings: Settings, clock: FakeClock) -> None:
        respx.post(f"{BASE}{GET_ID_LIST}").respond(
            200,
            text="<RESPONSE><STATUS>ERROR</STATUS><ERROR_CODE>4302</ERROR_CODE>"
            "<ERROR_MESSAGE>Company not found</ERROR_MESSAGE></RESPONSE>",
        )
        with pytest.raises(PermanentApiError, match="4302: Company not found"):
            make_client(settings, clock).list_document_ids("1001", 2026, 11)

    @respx.mock
    def test_downloads_source_files(self, settings: Settings, clock: FakeClock) -> None:
        respx.get("https://saldeo.example/files/1.pdf").respond(200, content=b"%PDF-1.7")
        assert make_client(settings, clock).download("https://saldeo.example/files/1.pdf") == b"%PDF-1.7"


def parse(xml: str, direction: Direction = Direction.PURCHASE):  # type: ignore[no-untyped-def]
    return parse_document(ET.fromstring(xml), "1001", direction, CORRECTION_TYPES)  # noqa: S314 - test data


class TestParser:
    def test_parses_a_cost_invoice_with_items(self) -> None:
        doc = parse(
            document_xml(
                items=[("Laptop", "1000.00", "230.00", "23%"), ("Kabel", "100.00", "8.00", "8")], total="1338.00"
            )
        )
        assert doc.number == "FV/1/2026"
        assert doc.issue_date == date(2026, 11, 14)
        assert doc.ksef_number == "5250000000-20261114-ABCDEF-01"
        assert doc.contractor.normalized_vat_number == "5250000000"
        assert [(line.description, line.vat_rate) for line in doc.lines] == [("Laptop", "23"), ("Kabel", "8")]
        assert doc.net_total == Decimal("1100.00")
        assert not doc.is_correction

    def test_falls_back_to_vat_registries(self) -> None:
        doc = parse(
            document_xml(items=[], registries=[("23", "100.00", "23.00"), ("zw", "50.00", "0")], total="173.00")
        )
        assert [(line.vat_rate, line.net, line.vat) for line in doc.lines] == [
            ("23", Decimal("100.00"), Decimal("23.00")),
            ("zw", Decimal("50.00"), Decimal("0")),
        ]
        assert "VAT 23%" in doc.lines[0].description

    def test_computes_vat_from_gross_when_missing(self) -> None:
        xml = document_xml().replace("<VAT>230.00</VAT>", "<GROSS>1230.00</GROSS>")
        assert parse(xml).lines[0].vat == Decimal("230.00")

    def test_detects_corrections_by_type_and_by_sign(self) -> None:
        assert parse(document_xml(doc_type="KOREKTA")).is_correction
        negative = document_xml(total="-123.00", items=[("Zwrot", "-100.00", "-23.00", "23")])
        assert parse(negative).is_credit_note

    def test_reads_a_nested_ksef_number(self) -> None:
        xml = document_xml(ksef=None).replace("</DOCUMENT>", "<KSEF><NUMBER>KSEF-123</NUMBER></KSEF></DOCUMENT>")
        assert parse(xml).ksef_number == "KSEF-123"

    def test_defaults_to_pln_and_accepts_comma_decimals(self) -> None:
        xml = document_xml(total="1230,00").replace("<CURRENCY_ISO4217>PLN</CURRENCY_ISO4217>", "")
        doc = parse(xml)
        assert doc.currency == "PLN"
        assert doc.gross_total == Decimal("1230.00")

    @pytest.mark.parametrize(
        ("mutation", "message"),
        [
            (lambda x: x.replace("<FULL_NAME>Dostawca Sp. z o.o.</FULL_NAME>", ""), "contractor name"),
            (lambda x: x.replace("<SUM>1230.00</SUM>", "<SUM>abc</SUM>"), "not a number"),
            (lambda x: x.replace("<ISSUE_DATE>2026-11-14</ISSUE_DATE>", ""), "missing date"),
            (
                lambda x: x.replace("<ISSUE_DATE>2026-11-14</ISSUE_DATE>", "<ISSUE_DATE>14.11</ISSUE_DATE>"),
                "not a date",
            ),
            (lambda x: x.replace("<DOCUMENT_ID>501</DOCUMENT_ID>", ""), "DOCUMENT_ID"),
        ],
    )
    def test_rejects_incomplete_documents(self, mutation, message: str) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(ValidationError, match=message):
            parse(mutation(document_xml()))

    def test_rejects_documents_without_lines(self) -> None:
        with pytest.raises(ValidationError, match="neither line items"):
            parse(document_xml(items=[], registries=[]))
