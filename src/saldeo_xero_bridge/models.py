"""Source-system-neutral document model used between the Saldeo reader and the Xero writer."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum


class Direction(StrEnum):
    """Whether the company bought (cost) or sold (sale)."""

    PURCHASE = "purchase"
    SALE = "sale"


class XeroDocumentType(StrEnum):
    """Xero object a Saldeo document becomes."""

    BILL = "ACCPAY"
    SALES_INVOICE = "ACCREC"
    BILL_CREDIT_NOTE = "ACCPAYCREDIT"
    SALES_CREDIT_NOTE = "ACCRECCREDIT"

    @property
    def is_credit_note(self) -> bool:
        return self in (XeroDocumentType.BILL_CREDIT_NOTE, XeroDocumentType.SALES_CREDIT_NOTE)


@dataclass(frozen=True)
class Contractor:
    name: str
    vat_number: str | None = None
    street: str | None = None
    city: str | None = None
    postal_code: str | None = None
    country: str | None = None

    @property
    def normalized_vat_number(self) -> str | None:
        """VAT number with spaces, dashes and a leading 'PL' removed, for matching."""
        if not self.vat_number:
            return None
        cleaned = "".join(ch for ch in self.vat_number.upper() if ch.isalnum())
        if cleaned.startswith("PL") and cleaned[2:].isdigit():
            cleaned = cleaned[2:]
        return cleaned or None


@dataclass(frozen=True)
class LineItem:
    description: str
    net: Decimal
    vat: Decimal
    vat_rate: str
    quantity: Decimal = Decimal("1")
    category: str | None = None

    @property
    def gross(self) -> Decimal:
        return self.net + self.vat


@dataclass(frozen=True)
class Document:
    """One invoice or correction as read from Saldeo."""

    company_id: str
    source_id: str
    direction: Direction
    number: str
    issue_date: date
    sale_date: date | None
    due_date: date | None
    currency: str
    gross_total: Decimal
    contractor: Contractor
    lines: tuple[LineItem, ...]
    is_correction: bool = False
    ksef_number: str | None = None
    source_url: str | None = None
    raw_type: str | None = None
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def net_total(self) -> Decimal:
        return sum((line.net for line in self.lines), Decimal("0"))

    @property
    def vat_total(self) -> Decimal:
        return sum((line.vat for line in self.lines), Decimal("0"))

    @property
    def tax_point(self) -> date:
        """Date that decides the exchange rate (Polish VAT: sale date if given, else issue date)."""
        return self.sale_date or self.issue_date

    @property
    def is_credit_note(self) -> bool:
        """A correction that lowers the amount becomes a credit note.

        A correction that *raises* the amount is booked in Xero as an additional bill/invoice.
        """
        return self.is_correction and self.gross_total < 0

    @property
    def xero_type(self) -> XeroDocumentType:
        if self.direction is Direction.PURCHASE:
            return XeroDocumentType.BILL_CREDIT_NOTE if self.is_credit_note else XeroDocumentType.BILL
        return XeroDocumentType.SALES_CREDIT_NOTE if self.is_credit_note else XeroDocumentType.SALES_INVOICE

    @property
    def key(self) -> str:
        """Stable identity of the document across runs."""
        return f"{self.company_id}:{self.direction.value}:{self.source_id}"

    def fingerprint(self) -> str:
        """Hash of the accounting content; changes when the document is edited in Saldeo."""
        payload = asdict(self)
        payload.pop("source_url", None)
        payload.pop("extra", None)
        text = json.dumps(payload, sort_keys=True, default=str)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
