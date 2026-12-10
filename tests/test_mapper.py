from __future__ import annotations

from decimal import Decimal

import pytest

from saldeo_xero_bridge.config import Settings
from saldeo_xero_bridge.errors import ValidationError
from saldeo_xero_bridge.mapper import build_payload, validate
from saldeo_xero_bridge.models import Direction, LineItem
from tests.test_config_tax_models import make_document

TOLERANCE = Decimal("0.02")


class TestValidate:
    def test_accepts_matching_totals_and_rounding_within_tolerance(self) -> None:
        validate(make_document(), TOLERANCE)
        validate(make_document(gross_total=Decimal("1230.01")), TOLERANCE)

    def test_rejects_totals_that_do_not_add_up(self) -> None:
        with pytest.raises(ValidationError, match="difference 10"):
            validate(make_document(gross_total=Decimal("1240.00")), TOLERANCE)

    def test_rejects_zero_value_corrections_and_bad_currencies(self) -> None:
        zero = make_document(
            is_correction=True, gross_total=Decimal("0"), lines=(LineItem("x", Decimal(0), Decimal(0), "23"),)
        )
        with pytest.raises(ValidationError, match="zero-value correction"):
            validate(zero, TOLERANCE)
        with pytest.raises(ValidationError, match="currency"):
            validate(make_document(currency="EURO"), TOLERANCE)


class TestBuildPayload:
    def test_bill(self, settings: Settings) -> None:
        company = settings.companies[0]
        payload = build_payload(make_document(ksef_number="KSEF-1"), company, "c-1", "DRAFT", None)
        assert payload["Type"] == "ACCPAY"
        assert payload["InvoiceNumber"] == "FV/1/2026"
        assert payload["Reference"] == "KSeF KSEF-1"
        assert payload["LineAmountTypes"] == "Exclusive"
        assert payload["DueDate"] == "2026-11-14"
        assert "CurrencyRate" not in payload
        assert payload["LineItems"] == [
            {
                "Description": "IT",
                "Quantity": "1",
                "UnitAmount": "1000.0000",
                "AccountCode": "400",
                "TaxType": "INPUT23",
                "TaxAmount": "230.00",
            }
        ]

    def test_sales_invoice_uses_sale_accounts_and_tax_types(self, settings: Settings) -> None:
        payload = build_payload(make_document(direction=Direction.SALE), settings.companies[0], "c", "AUTHORISED", None)
        assert payload["Type"] == "ACCREC"
        assert payload["Status"] == "AUTHORISED"
        assert payload["LineItems"][0]["AccountCode"] == "200"
        assert payload["LineItems"][0]["TaxType"] == "OUTPUT23"
        assert payload["Reference"] == "Saldeo 501"

    def test_credit_note_has_positive_amounts(self, settings: Settings) -> None:
        document = make_document(
            is_correction=True,
            gross_total=Decimal("-123.00"),
            lines=(LineItem("Zwrot", Decimal("-100.00"), Decimal("-23.00"), "23"),),
        )
        payload = build_payload(document, settings.companies[0], "c", "DRAFT", None)
        assert payload["Type"] == "ACCPAYCREDIT"
        assert payload["CreditNoteNumber"] == "FV/1/2026"
        assert "InvoiceNumber" not in payload
        assert "DueDate" not in payload
        assert payload["LineItems"][0]["UnitAmount"] == "100.0000"
        assert payload["LineItems"][0]["TaxAmount"] == "23.00"

    def test_correction_that_raises_the_amount_is_a_bill(self, settings: Settings) -> None:
        document = make_document(is_correction=True)
        assert build_payload(document, settings.companies[0], "c", "DRAFT", None)["Type"] == "ACCPAY"

    def test_foreign_currency_carries_the_rate(self, settings: Settings) -> None:
        payload = build_payload(make_document(currency="EUR"), settings.companies[0], "c", "DRAFT", Decimal("0.235294"))
        assert payload["CurrencyCode"] == "EUR"
        assert payload["CurrencyRate"] == "0.235294"

    def test_category_accounts_and_quantities(self, settings: Settings) -> None:
        lines = (
            LineItem("Paliwo", Decimal("300.00"), Decimal("69.00"), "23", quantity=Decimal("3"), category="Fuel"),
            LineItem("Papier", Decimal("10.00"), Decimal("2.30"), "23", quantity=Decimal("3")),
        )
        payload = build_payload(
            make_document(lines=lines, gross_total=Decimal("381.30")), settings.companies[0], "c", "DRAFT", None
        )
        fuel, paper = payload["LineItems"]
        assert (fuel["AccountCode"], fuel["Quantity"], fuel["UnitAmount"]) == ("449", "3", "100.0000")
        # 10.00 / 3 is not exact: keep quantity 1 so Xero's line total matches the document
        assert (paper["Quantity"], paper["UnitAmount"], paper["Description"]) == ("1", "10.0000", "Papier (3 x)")

    def test_unknown_vat_rate_is_rejected(self, settings: Settings) -> None:
        document = make_document(lines=(LineItem("x", Decimal("100"), Decimal("5"), "5"),), gross_total=Decimal("105"))
        with pytest.raises(ValidationError, match="'5'"):
            build_payload(document, settings.companies[0], "c", "DRAFT", None)
