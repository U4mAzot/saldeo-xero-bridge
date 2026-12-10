from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from saldeo_xero_bridge.config import Settings, load_settings

ENV = {
    "SALDEO_API_TOKEN": "saldeo-secret-token-123",
    "XERO_CLIENT_ID": "client-id-abc",
    "XERO_CLIENT_SECRET": "xero-client-secret-xyz",
}

CONFIG_YAML = """
saldeo:
  username: api-user
xero:
  auth: {auth}
  status: DRAFT
fx:
  source: nbp
  on_unavailable: {on_unavailable}
sync:
  months_back: 1
  max_attempts: 3
companies:
  - name: Contoso PL
    saldeo_company_id: "1001"
    xero_tenant_id: tenant-1
    base_currency: {base_currency}
    accounts:
      purchase: "400"
      sale: "200"
    category_accounts:
      Fuel: "449"
    tax_types:
      purchase: {{"23": INPUT23, "8": INPUT8, "0": ZERORATEDINPUT, "zw": EXEMPTEXPENSES, "np": NONE}}
      sale: {{"23": OUTPUT23, "8": OUTPUT8, "0": ZERORATEDOUTPUT, "zw": EXEMPTOUTPUT, "np": NONE}}
"""


@pytest.fixture
def write_config(tmp_path: Path) -> Callable[..., Path]:
    def _write(
        auth: str = "custom_connection", base_currency: str = "PLN", on_unavailable: str = "fail", extra: str = ""
    ) -> Path:
        path = tmp_path / "config.yaml"
        text = CONFIG_YAML.format(auth=auth, base_currency=base_currency, on_unavailable=on_unavailable)
        path.write_text(text + extra, encoding="utf-8")
        return path

    return _write


@pytest.fixture
def settings(write_config: Callable[..., Path]) -> Settings:
    return load_settings(write_config(), env=dict(ENV))


@pytest.fixture
def make_settings(write_config: Callable[..., Path]) -> Callable[..., Settings]:
    def _make(**kwargs: Any) -> Settings:
        return load_settings(write_config(**kwargs), env=dict(ENV))

    return _make


def document_xml(
    doc_id: str = "501",
    number: str = "FV/1/2026",
    doc_type: str = "FAKTURA",
    issue_date: str = "2026-11-14",
    sale_date: str | None = "2026-11-14",
    currency: str = "PLN",
    total: str = "1230.00",
    items: list[tuple[str, str, str, str]] | None = None,
    registries: list[tuple[str, str, str]] | None = None,
    contractor_name: str = "Dostawca Sp. z o.o.",
    vat_number: str | None = "PL 525-000-00-00",
    ksef: str | None = "5250000000-20261114-ABCDEF-01",
    source_url: str | None = "https://saldeo.example/files/501.pdf",
) -> str:
    """Build a Saldeo <DOCUMENT> element. items: (name, net, vat, rate); registries: (rate, net, vat)."""
    parts = [
        "<DOCUMENT>",
        f"<DOCUMENT_ID>{doc_id}</DOCUMENT_ID>",
        f"<NUMBER>{number}</NUMBER>",
        f"<TYPE>{doc_type}</TYPE>",
        f"<ISSUE_DATE>{issue_date}</ISSUE_DATE>",
    ]
    if sale_date:
        parts.append(f"<SALE_DATE>{sale_date}</SALE_DATE>")
    parts += [
        "<PAYMENT_DATE>2026-11-28</PAYMENT_DATE>",
        f"<CURRENCY_ISO4217>{currency}</CURRENCY_ISO4217>",
        f"<SUM>{total}</SUM>",
    ]
    if ksef:
        parts.append(f"<KSEF_NUMBER>{ksef}</KSEF_NUMBER>")
    if source_url:
        parts.append(f"<SOURCE_URL>{source_url}</SOURCE_URL>")
    parts.append("<CONTRACTOR>")
    parts.append(f"<FULL_NAME>{contractor_name}</FULL_NAME>")
    if vat_number:
        parts.append(f"<VAT_NUMBER>{vat_number}</VAT_NUMBER>")
    parts.append("<STREET>Prosta 1</STREET><CITY>Warszawa</CITY><POSTCODE>00-001</POSTCODE></CONTRACTOR>")
    if items is None and registries is None:
        items = [("Usluga IT", "1000.00", "230.00", "23")]
    if items:
        parts.append("<DOCUMENT_ITEMS>")
        for name, net, vat, rate in items:
            parts.append(
                f"<DOCUMENT_ITEM><NAME>{name}</NAME><AMOUNT>1</AMOUNT><NETTO>{net}</NETTO>"
                f"<VAT>{vat}</VAT><RATE>{rate}</RATE></DOCUMENT_ITEM>"
            )
        parts.append("</DOCUMENT_ITEMS>")
    if registries:
        parts.append("<VAT_REGISTRIES>")
        for rate, net, vat in registries:
            parts.append(f"<VAT_REGISTRY><RATE>{rate}</RATE><NETTO>{net}</NETTO><VAT>{vat}</VAT></VAT_REGISTRY>")
        parts.append("</VAT_REGISTRIES>")
    parts.append("</DOCUMENT>")
    return "".join(parts)


def documents_response(*documents: str) -> str:
    return f"<RESPONSE><STATUS>OK</STATUS><DOCUMENTS>{''.join(documents)}</DOCUMENTS></RESPONSE>"


def id_list_response(cost: list[str] = (), sale: list[str] = ()) -> str:  # type: ignore[assignment]
    cost_xml = "".join(f"<INVOICE_COST>{i}</INVOICE_COST>" for i in cost)
    sale_xml = "".join(f"<INVOICE_SALE>{i}</INVOICE_SALE>" for i in sale)
    return (
        f"<RESPONSE><STATUS>OK</STATUS><INVOICES_COST>{cost_xml}</INVOICES_COST>"
        f"<INVOICES_SALE>{sale_xml}</INVOICES_SALE></RESPONSE>"
    )


class FakeClock:
    """Deterministic clock: sleeping just moves time forward."""

    def __init__(self, start: float = 1_000_000.0):
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
