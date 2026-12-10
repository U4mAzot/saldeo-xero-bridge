"""Official NBP exchange rates for Xero's CurrencyRate.

Polish VAT rules convert foreign-currency invoices at the NBP average (table A) rate from
the last business day *before* the tax point. NBP publishes nothing on weekends and
holidays (its API answers 404 for those dates), so we ask for a date range and take the
latest rate in it. Exotic currencies are only in table B, which we try second.

Xero expects CurrencyRate as "document currency units per 1 unit of the organisation's
base currency", while NBP quotes "PLN per 1 unit of currency". So for any pair:
    CurrencyRate = mid(base) / mid(document)      with mid(PLN) = 1
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import httpx

from saldeo_xero_bridge.errors import PermanentApiError, ValidationError
from saldeo_xero_bridge.resilience import CircuitBreaker, RetryPolicy
from saldeo_xero_bridge.transport import raise_for_status, send

logger = logging.getLogger(__name__)

SERVICE = "NBP"
BASE_URL = "https://api.nbp.pl/api/exchangerates/rates"


@dataclass(frozen=True)
class NbpRate:
    currency: str
    mid: Decimal
    effective_date: date
    table_no: str


class NbpRates:
    def __init__(
        self,
        http_client: httpx.Client | None = None,
        retry: RetryPolicy | None = None,
        breaker: CircuitBreaker | None = None,
        max_lookback_days: int = 10,
    ):
        self._http = http_client or httpx.Client(timeout=30, headers={"Accept": "application/json"})
        self._retry = retry or RetryPolicy()
        self._breaker = breaker or CircuitBreaker(SERVICE, threshold=5)
        self.max_lookback_days = max_lookback_days
        self._cache: dict[tuple[str, date], NbpRate] = {}

    def close(self) -> None:
        self._http.close()

    def rate_before(self, currency: str, tax_point: date) -> NbpRate:
        """NBP mid rate from the last business day before `tax_point`."""
        currency = currency.upper()
        if currency == "PLN":
            return NbpRate("PLN", Decimal("1"), tax_point - timedelta(days=1), "-")
        key = (currency, tax_point)
        if key in self._cache:
            return self._cache[key]

        end = tax_point - timedelta(days=1)
        start = end - timedelta(days=self.max_lookback_days - 1)
        for table in ("a", "b"):
            rate = self._fetch_latest(table, currency, start, end)
            if rate is not None:
                self._cache[key] = rate
                return rate
        raise ValidationError(
            f"No NBP rate for {currency} between {start} and {end} (tables A and B). "
            "Check the currency code or increase fx.max_lookback_days."
        )

    def _fetch_latest(self, table: str, currency: str, start: date, end: date) -> NbpRate | None:
        url = f"{BASE_URL}/{table}/{currency.lower()}/{start.isoformat()}/{end.isoformat()}/"

        def once() -> NbpRate | None:
            response = send(SERVICE, self._http, self._http.build_request("GET", url, params={"format": "json"}))
            if response.status_code == 404:  # no table in this range, or currency not in this table
                return None
            raise_for_status(SERVICE, response)
            try:
                payload = response.json()
                latest = max(payload["rates"], key=lambda r: r["effectiveDate"])
                return NbpRate(
                    currency=currency,
                    mid=Decimal(str(latest["mid"])),
                    effective_date=date.fromisoformat(latest["effectiveDate"]),
                    table_no=str(latest["no"]),
                )
            except (ValueError, KeyError, TypeError) as exc:
                raise PermanentApiError(SERVICE, f"Unexpected response format: {exc!r}") from exc

        return self._retry.call(lambda: self._breaker.call(once), description=f"NBP rate {currency}")

    def xero_currency_rate(self, document_currency: str, base_currency: str, tax_point: date) -> Decimal | None:
        """CurrencyRate for Xero, or None when the document is in the base currency."""
        if document_currency.upper() == base_currency.upper():
            return None
        doc_rate = self.rate_before(document_currency, tax_point)
        base_rate = self.rate_before(base_currency, tax_point)
        rate = (base_rate.mid / doc_rate.mid).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        logger.debug(
            "CurrencyRate %s->%s = %s (NBP %s/%s)",
            base_currency,
            document_currency,
            rate,
            doc_rate.table_no,
            doc_rate.effective_date,
        )
        return rate
