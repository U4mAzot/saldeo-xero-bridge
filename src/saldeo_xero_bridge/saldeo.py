"""SaldeoSMART REST API-XML client and document parser.

Protocol (from the SaldeoSMART API specification, as implemented by the open-source
saldeosmart-mcp client):
- every request carries ``username``, ``req_id`` and ``req_sig``;
- ``req_sig`` = MD5( url_encode( concat(sorted "key=value" pairs) ) + api_token );
- structured requests send XML in a ``command`` form field, gzipped and base64-encoded;
- only one request per user may be in flight, and at most 20 requests per minute.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import logging
import threading
import time
import uuid
from collections.abc import Iterable
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import quote_plus
from xml.etree import ElementTree as ET

import httpx
from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeET

from saldeo_xero_bridge.config import SaldeoSettings
from saldeo_xero_bridge.errors import PermanentApiError, TransientApiError, ValidationError
from saldeo_xero_bridge.models import Contractor, Direction, Document, LineItem
from saldeo_xero_bridge.resilience import CircuitBreaker, RateLimiter, RetryPolicy
from saldeo_xero_bridge.tax import normalize_vat_rate
from saldeo_xero_bridge.transport import raise_for_status, send

logger = logging.getLogger(__name__)

SERVICE = "Saldeo"
GET_ID_LIST = "/api/xml/3.0/document/getidlist"
LIST_BY_ID = "/api/xml/3.0/document/listbyid"
BATCH_SIZE = 50

# Saldeo error codes that mean "try again later" rather than "your request is wrong".
TRANSIENT_ERROR_CODES = {"HTTP_429", "TOO_MANY_REQUESTS", "SERVICE_UNAVAILABLE", "CONCURRENT_REQUEST"}


def sign(params: dict[str, str], api_token: str) -> str:
    """Compute ``req_sig`` exactly as the SaldeoSMART spec describes."""
    for key, value in params.items():
        if not key or value in (None, ""):
            raise ValueError(f"Signature parameter {key!r} must not be empty")
    base = "".join(f"{k}={v}" for k, v in sorted(params.items()))
    # usedforsecurity=False: MD5 is mandated by the Saldeo spec as a request checksum.
    return hashlib.md5((quote_plus(base) + api_token).encode("utf-8"), usedforsecurity=False).hexdigest()


def encode_command(xml: str) -> str:
    return base64.b64encode(gzip.compress(xml.encode("utf-8"))).decode("ascii")


def new_req_id() -> str:
    return f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"


class SaldeoClient:
    def __init__(
        self,
        settings: SaldeoSettings,
        http_client: httpx.Client | None = None,
        retry: RetryPolicy | None = None,
        limiter: RateLimiter | None = None,
        breaker: CircuitBreaker | None = None,
    ):
        self.settings = settings
        self._http = http_client or httpx.Client(
            base_url=settings.base_url, timeout=settings.timeout_seconds, follow_redirects=True
        )
        self._retry = retry or RetryPolicy()
        self._limiter = limiter or RateLimiter(settings.requests_per_minute)
        self._breaker = breaker or CircuitBreaker(SERVICE, threshold=5)
        # The spec forbids concurrent requests for one user: serialise everything.
        self._single_flight = threading.Lock()

    def close(self) -> None:
        self._http.close()

    # ---- protocol -------------------------------------------------------------------

    def _post_command_once(self, path: str, xml: str, company_id: str) -> ET.Element:
        command = encode_command(xml)
        req_id = new_req_id()
        signed = {
            "username": self.settings.username,
            "req_id": req_id,
            "company_program_id": company_id,
            "command": command,
        }
        query = {
            "username": self.settings.username,
            "req_id": req_id,
            "company_program_id": company_id,
            "req_sig": sign(signed, self.settings.api_token),
        }
        request = self._http.build_request("POST", path, params=query, data={"command": command})
        with self._single_flight:
            self._limiter.acquire()
            response = send(SERVICE, self._http, request)
        return self._parse_response(response)

    def post_command(self, path: str, xml: str, company_id: str) -> ET.Element:
        return self._retry.call(
            lambda: self._breaker.call(lambda: self._post_command_once(path, xml, company_id)),
            description=f"Saldeo {path}",
        )

    @staticmethod
    def _parse_response(response: httpx.Response) -> ET.Element:
        try:
            # defusedxml blocks XXE, entity expansion ("billion laughs") and external DTDs.
            root = SafeET.fromstring(response.content)
        except DefusedXmlException as exc:
            raise PermanentApiError(SERVICE, f"Response rejected by the XML safety checks: {exc!r}") from exc
        except ET.ParseError:
            root = None
        if root is not None and (root.findtext("STATUS") or "").upper() == "ERROR":
            code = (root.findtext("ERROR_CODE") or "UNKNOWN").strip()
            message = (root.findtext("ERROR_MESSAGE") or "").strip()
            if code.upper() in TRANSIENT_ERROR_CODES or response.status_code in (429, 503):
                raise TransientApiError(SERVICE, f"{code}: {message}", response.status_code)
            raise PermanentApiError(SERVICE, f"{code}: {message}", response.status_code)
        raise_for_status(SERVICE, response)
        if root is None:
            # 2xx but not XML: usually an HTML page from a proxy in front of Saldeo.
            raise TransientApiError(SERVICE, "Response is not valid XML", response.status_code)
        return root

    # ---- operations -----------------------------------------------------------------

    def list_document_ids(self, company_id: str, year: int, month: int) -> dict[Direction, list[str]]:
        xml = f"<ROOT><FOLDER><YEAR>{year}</YEAR><MONTH>{month}</MONTH></FOLDER></ROOT>"
        root = self.post_command(GET_ID_LIST, xml, company_id)
        return {
            Direction.PURCHASE: _ids(root, "INVOICES_COST", "INVOICE_COST"),
            Direction.SALE: _ids(root, "INVOICES_SALE", "INVOICE_SALE"),
        }

    def fetch_documents(self, company_id: str, direction: Direction, ids: list[str]) -> list[ET.Element]:
        container, item = (
            ("INVOICES_COST", "INVOICE_COST")
            if direction is Direction.PURCHASE
            else (
                "INVOICES_SALE",
                "INVOICE_SALE",
            )
        )
        elements: list[ET.Element] = []
        for start in range(0, len(ids), BATCH_SIZE):
            chunk = ids[start : start + BATCH_SIZE]
            body = "".join(f"<{item}>{doc_id}</{item}>" for doc_id in chunk)
            root = self.post_command(LIST_BY_ID, f"<ROOT><{container}>{body}</{container}></ROOT>", company_id)
            found = root.find("DOCUMENTS")
            if found is not None:
                elements.extend(found.findall("DOCUMENT"))
        return elements

    def download(self, url: str) -> bytes:
        """Download a document's source file (PDF/image) for the Xero attachment."""

        def once() -> bytes:
            request = self._http.build_request("GET", url)
            with self._single_flight:
                self._limiter.acquire()
                response = send(SERVICE, self._http, request)
            raise_for_status(SERVICE, response)
            return response.content

        return self._retry.call(lambda: self._breaker.call(once), description="Saldeo file download")


def _ids(root: ET.Element, container: str, item: str) -> list[str]:
    parent = root.find(container)
    if parent is None:
        return []
    return [text.strip() for el in parent.findall(item) if (text := el.text) and text.strip()]


# ---- parsing --------------------------------------------------------------------------


def _text(el: ET.Element | None, *tags: str) -> str | None:
    if el is None:
        return None
    for tag in tags:
        value = el.findtext(tag)
        if value is not None and value.strip():
            return value.strip()
    return None


def _decimal(value: str | None, field_name: str, doc: str) -> Decimal:
    if value is None:
        raise ValidationError(f"{doc}: missing amount '{field_name}'.")
    try:
        return Decimal(value.replace(" ", "").replace(",", "."))
    except InvalidOperation as exc:
        raise ValidationError(f"{doc}: '{field_name}' is not a number: {value!r}.") from exc


def _date(value: str | None, field_name: str, doc: str, required: bool = True) -> date | None:
    if not value:
        if required:
            raise ValidationError(f"{doc}: missing date '{field_name}'.")
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError as exc:
        raise ValidationError(f"{doc}: '{field_name}' is not a date: {value!r}.") from exc


def _ksef_number(el: ET.Element) -> str | None:
    direct = _text(el, "KSEF_NUMBER", "KSEF_ID", "NUMBER_KSEF", "KSEF_REFERENCE_NUMBER")
    if direct:
        return direct
    nested = el.find("KSEF")
    return _text(nested, "NUMBER", "KSEF_NUMBER", "KSEF_ID", "REFERENCE_NUMBER")


def _lines_from_items(el: ET.Element, doc: str) -> list[LineItem] | None:
    container = el.find("DOCUMENT_ITEMS")
    tag = "DOCUMENT_ITEM"
    if container is None:
        container = el.find("ITEMS")
        tag = "ITEM"
    if container is None:
        return None
    lines: list[LineItem] = []
    for item in container.findall(tag):
        rate = _text(item, "RATE", "VAT_RATE")
        net_raw = _text(item, "NETTO", "NET")
        if rate is None or net_raw is None:
            return None  # incomplete items: fall back to the VAT registries
        net = _decimal(net_raw, "NETTO", doc)
        vat_raw = _text(item, "VAT")
        gross_raw = _text(item, "GROSS", "BRUTTO")
        if vat_raw is not None:
            vat = _decimal(vat_raw, "VAT", doc)
        elif gross_raw is not None:
            vat = _decimal(gross_raw, "GROSS", doc) - net
        else:
            return None
        quantity_raw = _text(item, "AMOUNT", "QUANTITY")
        lines.append(
            LineItem(
                description=_text(item, "NAME", "DESCRIPTION") or doc,
                net=net,
                vat=vat,
                vat_rate=normalize_vat_rate(rate),
                quantity=_decimal(quantity_raw, "AMOUNT", doc) if quantity_raw else Decimal("1"),
                category=_text(item, "CATEGORY"),
            )
        )
    return lines or None


def _lines_from_registries(el: ET.Element, doc: str, number: str) -> list[LineItem]:
    container = el.find("VAT_REGISTRIES")
    if container is None:
        return []
    lines = []
    for registry in container.findall("VAT_REGISTRY"):
        rate = _text(registry, "RATE", "VAT_RATE")
        if rate is None:
            raise ValidationError(f"{doc}: VAT registry entry without a rate.")
        code = normalize_vat_rate(rate)
        lines.append(
            LineItem(
                description=f"{number} - VAT {code}{'%' if code.isdigit() else ''}",
                net=_decimal(_text(registry, "NETTO"), "NETTO", doc),
                vat=_decimal(_text(registry, "VAT") or "0", "VAT", doc),
                vat_rate=code,
                category=_text(registry, "CATEGORY"),
            )
        )
    return lines


def parse_document(el: ET.Element, company_id: str, direction: Direction, correction_types: Iterable[str]) -> Document:
    """Convert one Saldeo <DOCUMENT> element into the neutral Document model."""
    source_id = _text(el, "DOCUMENT_ID", "INVOICE_ID", "GUID")
    number = _text(el, "NUMBER") or "?"
    doc = f"Saldeo document {number} (id {source_id})"
    if not source_id:
        raise ValidationError(f"{doc}: has no DOCUMENT_ID.")

    contractor_el = el.find("CONTRACTOR")
    name = _text(contractor_el, "FULL_NAME", "SHORT_NAME", "NAME")
    if not name:
        raise ValidationError(f"{doc}: contractor name is missing.")
    contractor = Contractor(
        name=name,
        vat_number=_text(contractor_el, "VAT_NUMBER", "NIP"),
        street=_text(contractor_el, "STREET", "ADDRESS"),
        city=_text(contractor_el, "CITY"),
        postal_code=_text(contractor_el, "POSTCODE", "POSTAL_CODE"),
        country=_text(contractor_el, "COUNTRY", "COUNTRY_ISO3166A2"),
    )

    lines = _lines_from_items(el, doc) or _lines_from_registries(el, doc, number)
    if not lines:
        raise ValidationError(f"{doc}: has neither line items nor VAT registries.")

    raw_type = _text(el, "TYPE")
    gross = _decimal(_text(el, "SUM", "GROSS", "VALUE_GROSS"), "SUM", doc)
    types = {t.upper() for t in correction_types}
    is_correction = (raw_type or "").upper() in types or gross < 0

    return Document(
        company_id=company_id,
        source_id=source_id,
        direction=direction,
        number=number,
        issue_date=_date(_text(el, "ISSUE_DATE"), "ISSUE_DATE", doc) or date.min,
        sale_date=_date(_text(el, "SALE_DATE"), "SALE_DATE", doc, required=False),
        due_date=_date(_text(el, "PAYMENT_DATE", "PAYMENT_DUE_DATE"), "PAYMENT_DATE", doc, required=False),
        currency=(_text(el, "CURRENCY_ISO4217", "CURRENCY") or "PLN").upper(),
        gross_total=gross,
        contractor=contractor,
        lines=tuple(lines),
        is_correction=is_correction,
        ksef_number=_ksef_number(el),
        source_url=_text(el, "SOURCE_URL", "SOURCE"),
        raw_type=raw_type,
    )
