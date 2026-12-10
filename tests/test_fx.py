from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import pytest
import respx

from saldeo_xero_bridge.errors import ValidationError
from saldeo_xero_bridge.fx import BASE_URL, NbpRates
from saldeo_xero_bridge.resilience import CircuitBreaker, RetryPolicy
from tests.conftest import FakeClock


def rates(*entries: tuple[str, str, float]) -> dict[str, object]:
    return {"rates": [{"no": no, "effectiveDate": day, "mid": mid} for no, day, mid in entries]}


def make(clock: FakeClock) -> NbpRates:
    return NbpRates(httpx.Client(), RetryPolicy(max_attempts=3, sleep=clock.sleep), CircuitBreaker("NBP", 10), 10)


class TestNbpRates:
    def test_pln_needs_no_request(self, clock: FakeClock) -> None:
        assert make(clock).rate_before("PLN", date(2026, 11, 16)).mid == 1

    @respx.mock
    def test_takes_the_last_business_day_before_the_tax_point(self, clock: FakeClock) -> None:
        # Tax point Monday 16 Nov: the weekend has no table, so Friday 13 Nov applies.
        route = respx.get(f"{BASE_URL}/a/eur/2026-11-06/2026-11-15/").respond(
            200, json=rates(("219/A/NBP/2026", "2026-11-12", 4.21), ("220/A/NBP/2026", "2026-11-13", 4.2312))
        )
        rate = make(clock).rate_before("eur", date(2026, 11, 16))
        assert rate.mid == Decimal("4.2312")
        assert rate.effective_date == date(2026, 11, 13)
        assert rate.table_no == "220/A/NBP/2026"
        assert route.call_count == 1

    @respx.mock
    def test_falls_back_to_table_b_for_exotic_currencies(self, clock: FakeClock) -> None:
        respx.get(f"{BASE_URL}/a/xof/2026-11-06/2026-11-15/").respond(404, text="NotFound - Brak danych")
        respx.get(f"{BASE_URL}/b/xof/2026-11-06/2026-11-15/").respond(
            200, json=rates(("045/B/NBP/2026", "2026-11-12", 0.0065))
        )
        assert make(clock).rate_before("XOF", date(2026, 11, 16)).table_no == "045/B/NBP/2026"

    @respx.mock
    def test_reports_a_missing_rate(self, clock: FakeClock) -> None:
        respx.get(url__regex=r".*/(a|b)/zzz/.*").respond(404)
        with pytest.raises(ValidationError, match="No NBP rate for ZZZ"):
            make(clock).rate_before("ZZZ", date(2026, 11, 16))

    @respx.mock
    def test_caches_rates_and_retries_outages(self, clock: FakeClock) -> None:
        route = respx.get(f"{BASE_URL}/a/usd/2026-11-06/2026-11-15/").mock(
            side_effect=[httpx.Response(503), httpx.Response(200, json=rates(("1", "2026-11-13", 3.9)))]
        )
        nbp = make(clock)
        nbp.rate_before("USD", date(2026, 11, 16))
        nbp.rate_before("USD", date(2026, 11, 16))
        assert route.call_count == 2  # one failure + one success, then served from the cache
        assert len(clock.sleeps) == 1

    @respx.mock
    def test_xero_currency_rate_uses_base_per_document_units(self, clock: FakeClock) -> None:
        respx.get(f"{BASE_URL}/a/eur/2026-11-06/2026-11-15/").respond(200, json=rates(("1", "2026-11-13", 4.25)))
        respx.get(f"{BASE_URL}/a/usd/2026-11-06/2026-11-15/").respond(200, json=rates(("1", "2026-11-13", 4.0)))
        nbp = make(clock)
        tax_point = date(2026, 11, 16)
        assert nbp.xero_currency_rate("EUR", "EUR", tax_point) is None
        # PLN organisation, EUR bill: EUR per 1 PLN
        assert nbp.xero_currency_rate("EUR", "PLN", tax_point) == Decimal("0.235294")
        # EUR organisation, PLN invoice: PLN per 1 EUR
        assert nbp.xero_currency_rate("PLN", "EUR", tax_point) == Decimal("4.250000")
        # EUR organisation, USD invoice: USD per 1 EUR, crossed through PLN
        assert nbp.xero_currency_rate("USD", "EUR", tax_point) == Decimal("1.062500")
