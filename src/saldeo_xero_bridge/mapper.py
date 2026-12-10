"""Turn a Saldeo document into a Xero invoice / bill / credit note payload.

Every rule that could book a wrong amount raises ValidationError instead of guessing:
totals that do not add up, VAT rates without a configured tax type, zero-value corrections.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from saldeo_xero_bridge.config import CompanySettings
from saldeo_xero_bridge.errors import ValidationError
from saldeo_xero_bridge.models import Direction, Document, LineItem
from saldeo_xero_bridge.tax import tax_type_for

CENT = Decimal("0.01")


def _money(value: Decimal) -> str:
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def validate(document: Document, tolerance: Decimal) -> None:
    """Integrity checks before anything is sent to Xero."""
    label = f"{document.number} ({document.direction.value})"
    if len(document.currency) != 3 or not document.currency.isalpha():
        raise ValidationError(f"{label}: invalid currency code '{document.currency}'.")
    if document.is_correction and document.gross_total == 0:
        raise ValidationError(f"{label}: zero-value correction (only descriptive changes) - nothing to book.")
    computed = document.net_total + document.vat_total
    difference = abs(computed - document.gross_total)
    if difference > tolerance:
        raise ValidationError(
            f"{label}: net {document.net_total} + VAT {document.vat_total} = {computed}, "
            f"but the document total is {document.gross_total} (difference {difference}). "
            "Check the document in Saldeo."
        )


def _account_for(line: LineItem, document: Document, company: CompanySettings) -> str:
    if line.category and line.category in company.category_accounts:
        return company.category_accounts[line.category]
    return company.purchase_account if document.direction is Direction.PURCHASE else company.sale_account


def _line(line: LineItem, document: Document, company: CompanySettings, sign: int) -> dict[str, Any]:
    net = line.net * sign
    vat = line.vat * sign
    quantity = line.quantity if line.quantity > 0 else Decimal("1")
    unit = net / quantity
    description = line.description
    # Use the real quantity only when the unit price is exact; otherwise Xero would recompute
    # a slightly different line total. Fall back to quantity 1 and keep the quantity in the text.
    if quantity != 1 and unit != unit.quantize(Decimal("0.0001")):
        description = f"{description} ({quantity} x)"
        quantity, unit = Decimal("1"), net
    return {
        "Description": description[:4000],
        "Quantity": str(quantity.normalize()),
        "UnitAmount": str(unit.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
        "AccountCode": _account_for(line, document, company),
        "TaxType": tax_type_for(line.vat_rate, document.direction.value, company.tax_types),
        "TaxAmount": _money(vat),
    }


def build_payload(
    document: Document,
    company: CompanySettings,
    contact_id: str,
    status: str,
    currency_rate: Decimal | None,
) -> dict[str, Any]:
    """Xero JSON for one document. Credit notes carry positive amounts (signs are flipped)."""
    sign = -1 if document.is_credit_note else 1
    reference = f"KSeF {document.ksef_number}" if document.ksef_number else f"Saldeo {document.source_id}"
    payload: dict[str, Any] = {
        "Type": document.xero_type.value,
        "Contact": {"ContactID": contact_id},
        "Date": document.issue_date.isoformat(),
        "LineAmountTypes": "Exclusive",
        "CurrencyCode": document.currency,
        "Status": status,
        "Reference": reference[:255],
        "LineItems": [_line(line, document, company, sign) for line in document.lines],
    }
    if document.is_credit_note:
        payload["CreditNoteNumber"] = document.number
    else:
        payload["InvoiceNumber"] = document.number
        payload["DueDate"] = (document.due_date or document.issue_date).isoformat()
    if currency_rate is not None:
        payload["CurrencyRate"] = str(currency_rate)
    return payload
