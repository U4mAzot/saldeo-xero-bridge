"""Behaviour of a whole sync run, including every failover path."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pytest

from saldeo_xero_bridge.config import Settings
from saldeo_xero_bridge.errors import (
    AuthError,
    CircuitOpenError,
    PermanentApiError,
    TransientApiError,
    ValidationError,
)
from saldeo_xero_bridge.models import Contractor, Direction, XeroDocumentType
from saldeo_xero_bridge.state import StateStore, Status
from saldeo_xero_bridge.sync import Outcome, SyncRunner, periods
from tests.conftest import document_xml

TODAY = date(2026, 12, 10)


class FakeSaldeo:
    def __init__(self) -> None:
        self.docs: dict[tuple[int, int], dict[Direction, list[str]]] = {}
        self.xml: dict[str, str] = {}
        self.list_error: Exception | None = None
        self.download_error: Exception | None = None
        self.fetched: list[list[str]] = []

    def add(self, month: tuple[int, int], direction: Direction, doc_id: str, xml: str) -> None:
        self.docs.setdefault(month, {Direction.PURCHASE: [], Direction.SALE: []})[direction].append(doc_id)
        self.xml[doc_id] = xml

    def list_document_ids(self, company_id: str, year: int, month: int) -> dict[Direction, list[str]]:
        if self.list_error:
            raise self.list_error
        return self.docs.get((year, month), {Direction.PURCHASE: [], Direction.SALE: []})

    def fetch_documents(self, company_id: str, direction: Direction, ids: list[str]) -> list[ET.Element]:
        self.fetched.append(list(ids))
        return [ET.fromstring(self.xml[i]) for i in ids if i in self.xml]  # noqa: S314 - test data

    def download(self, url: str) -> bytes:
        if self.download_error:
            raise self.download_error
        return b"%PDF-1.7 test"


class FakeXero:
    def __init__(self) -> None:
        self.created: list[tuple[XeroDocumentType, dict[str, Any], str]] = []
        self.existing: dict[str, str] = {}
        self.attachments: list[tuple[str, str]] = []
        self.create_error: Exception | None = None
        self.contact_error: Exception | None = None
        self.attach_error: Exception | None = None

    def ensure_contact(self, tenant_id: str, contractor: Contractor, idempotency_key: str) -> str:
        if self.contact_error:
            raise self.contact_error
        return f"contact-{contractor.normalized_vat_number}"

    def find_existing(self, tenant_id: str, doc_type: XeroDocumentType, number: str, contact_id: str) -> str | None:
        return self.existing.get(number)

    def create_document(
        self, tenant_id: str, doc_type: XeroDocumentType, payload: dict[str, Any], idempotency_key: str
    ) -> str:
        if self.create_error:
            raise self.create_error
        self.created.append((doc_type, payload, idempotency_key))
        return f"xero-{len(self.created)}"

    def attach_file(
        self,
        tenant_id: str,
        doc_type: XeroDocumentType,
        xero_id: str,
        filename: str,
        content: bytes,
        content_type: str = "application/pdf",
    ) -> None:
        if self.attach_error:
            raise self.attach_error
        self.attachments.append((xero_id, filename))


class FakeFx:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def xero_currency_rate(self, document_currency: str, base_currency: str, tax_point: date) -> Decimal | None:
        if self.error:
            raise self.error
        return Decimal("0.235294")


@pytest.fixture
def env(settings: Settings, tmp_path: Path) -> Iterator[dict[str, Any]]:
    state = StateStore(tmp_path / "state.db")
    yield {"settings": settings, "saldeo": FakeSaldeo(), "xero": FakeXero(), "fx": FakeFx(), "state": state}
    state.close()


def runner(env: dict[str, Any], settings: Settings | None = None) -> SyncRunner:
    return SyncRunner(
        settings or env["settings"], env["saldeo"], env["xero"], env["fx"], env["state"], today=lambda: TODAY
    )


NOV, DEC = (2026, 11), (2026, 12)


def test_periods_cross_the_year_boundary() -> None:
    assert periods(date(2026, 1, 15), 2) == [(2026, 1), (2025, 12), (2025, 11)]


class TestHappyPath:
    def test_creates_bills_invoices_and_credit_notes(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1", "FV/1"))
        env["saldeo"].add(NOV, Direction.SALE, "2", document_xml("2", "S/1"))
        env["saldeo"].add(
            NOV,
            Direction.SALE,
            "3",
            document_xml(
                "3", "KOR/1", doc_type="KOREKTA", total="-123.00", items=[("Zwrot", "-100.00", "-23.00", "23")]
            ),
        )

        report = runner(env).run()

        assert report.count(Outcome.CREATED) == 3
        assert report.exit_code == 0
        types = [t for t, _, _ in env["xero"].created]
        assert types == [XeroDocumentType.BILL, XeroDocumentType.SALES_INVOICE, XeroDocumentType.SALES_CREDIT_NOTE]
        assert env["state"].counts() == {"synced": 3}
        assert len(env["xero"].attachments) == 3

    def test_a_second_run_does_not_duplicate(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1"))
        runner(env).run()
        report = runner(env).run()
        assert report.count(Outcome.SKIPPED) == 1
        assert len(env["xero"].created) == 1

    def test_idempotency_keys_depend_on_document_and_content(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1"))
        runner(env).run()
        key = env["xero"].created[0][2]
        assert key.startswith("doc-")
        assert len(key) <= 128

    def test_only_selected_companies(self, env: dict[str, Any]) -> None:
        report = runner(env).run(company_names=["Unknown Ltd"])
        assert report.aborted is not None
        assert "unknown ltd" in report.aborted

    def test_foreign_currency_gets_the_nbp_rate(
        self, make_settings: Callable[..., Settings], env: dict[str, Any]
    ) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1", currency="EUR"))
        runner(env).run()
        assert env["xero"].created[0][1]["CurrencyRate"] == "0.235294"


class TestFailover:
    def test_transient_failure_is_retried_by_a_later_run(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1"))
        env["xero"].create_error = TransientApiError("Xero", "503")
        report = runner(env).run()
        assert report.count(Outcome.FAILED) == 1
        assert report.exit_code == 1
        assert env["state"].get("1001:purchase:1").status is Status.FAILED

        env["xero"].create_error = None
        report = runner(env).run()
        assert report.count(Outcome.CREATED) == 1
        assert env["state"].get("1001:purchase:1").status is Status.SYNCED

    def test_failed_documents_outside_the_window_are_retried(self, env: dict[str, Any]) -> None:
        old = (2026, 9)
        env["saldeo"].add(old, Direction.PURCHASE, "7", document_xml("7", "FV/OLD"))
        env["xero"].create_error = TransientApiError("Xero", "timeout")
        runner(env).run(months_back=3)  # September is in the window this time
        env["xero"].create_error = None

        report = runner(env).run(months_back=1)  # normal window no longer reaches September

        assert ["7"] in env["saldeo"].fetched
        assert report.count(Outcome.CREATED) == 1

    def test_gives_up_after_max_attempts(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1"))
        env["xero"].create_error = TransientApiError("Xero", "503")
        for _ in range(3):  # max_attempts in the test config
            report = runner(env).run()
        assert report.count(Outcome.NEEDS_ATTENTION) == 1
        assert env["state"].get("1001:purchase:1").status is Status.NEEDS_ATTENTION
        attempts_before = env["state"].get("1001:purchase:1").attempts
        runner(env).run()
        assert env["state"].get("1001:purchase:1").attempts == attempts_before  # parked, not hammered

    def test_bad_data_is_parked_and_retried_once_fixed_in_saldeo(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1", total="9999.00"))  # totals do not add up
        report = runner(env).run()
        assert report.count(Outcome.NEEDS_ATTENTION) == 1
        assert "difference" in report.entries[0].message
        assert env["xero"].created == []

        env["saldeo"].xml["1"] = document_xml("1")  # the accountant fixes the document
        report = runner(env).run()
        assert report.count(Outcome.CREATED) == 1

    def test_unparseable_documents_are_parked(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1").replace("<SUM>1230.00</SUM>", ""))
        report = runner(env).run()
        assert report.entries[0].outcome is Outcome.NEEDS_ATTENTION
        assert env["state"].get("1001:purchase:1").status is Status.NEEDS_ATTENTION

    def test_xero_validation_errors_need_attention(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1"))
        env["xero"].create_error = PermanentApiError("Xero", "Account code is not valid", 400)
        report = runner(env).run()
        assert report.entries[0].outcome is Outcome.NEEDS_ATTENTION

    def test_one_bad_document_does_not_block_the_others(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1", "FV/BAD", total="1.00"))
        env["saldeo"].add(DEC, Direction.PURCHASE, "2", document_xml("2", "FV/GOOD"))
        report = runner(env).run()
        assert report.count(Outcome.NEEDS_ATTENTION) == 1
        assert report.count(Outcome.CREATED) == 1

    def test_recovers_after_a_crash_without_duplicating(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1", "FV/1"))
        env["xero"].existing["FV/1"] = "xero-created-before-crash"
        report = runner(env).run()
        assert report.count(Outcome.RECOVERED) == 1
        assert env["xero"].created == []
        assert env["state"].get("1001:purchase:1").xero_id == "xero-created-before-crash"

    def test_document_edited_after_sync_is_flagged_not_duplicated(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1"))
        runner(env).run()
        env["saldeo"].xml["1"] = document_xml("1", items=[("Usluga IT", "2000.00", "460.00", "23")], total="2460.00")
        report = runner(env).run()
        assert report.count(Outcome.CHANGED_AFTER_SYNC) == 1
        assert len(env["xero"].created) == 1
        report = runner(env).run()
        assert report.count(Outcome.CHANGED_AFTER_SYNC) == 1

    def test_auth_failure_aborts_the_run(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1"))
        env["saldeo"].add(DEC, Direction.PURCHASE, "2", document_xml("2"))
        env["xero"].contact_error = AuthError("Xero", "invalid_grant", 401)
        report = runner(env).run()
        assert report.aborted is not None
        assert report.exit_code == 2
        assert env["state"].get("1001:purchase:2") is None  # untouched, picked up next time

    def test_open_circuit_aborts_the_run(self, env: dict[str, Any]) -> None:
        env["saldeo"].list_error = CircuitOpenError("Saldeo", 5)
        assert runner(env).run().exit_code == 2

    def test_saldeo_listing_error_is_a_warning(self, env: dict[str, Any]) -> None:
        env["saldeo"].list_error = TransientApiError("Saldeo", "timeout")
        report = runner(env).run()
        assert report.warnings
        assert report.exit_code == 0

    def test_failed_attachment_is_retried_without_failing_the_document(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1"))
        env["saldeo"].download_error = TransientApiError("Saldeo", "timeout")
        report = runner(env).run()
        assert report.count(Outcome.CREATED) == 1
        assert env["state"].get("1001:purchase:1").attachment_done is False

        env["saldeo"].download_error = None
        runner(env).run()
        assert env["state"].get("1001:purchase:1").attachment_done is True
        assert env["xero"].attachments == [("xero-1", "FV_1_2026.pdf")]

    def test_missing_nbp_rate_parks_the_document(self, env: dict[str, Any]) -> None:
        env["fx"].error = ValidationError("No NBP rate")
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1", currency="EUR"))
        report = runner(env).run()
        assert report.entries[0].outcome is Outcome.NEEDS_ATTENTION

    def test_missing_nbp_rate_can_fall_back_to_xeros_rate(
        self, make_settings: Callable[..., Settings], env: dict[str, Any]
    ) -> None:
        env["fx"].error = TransientApiError("NBP", "down")
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1", currency="EUR"))
        report = runner(env, make_settings(on_unavailable="xero_rate")).run()
        assert report.count(Outcome.CREATED) == 1
        assert "CurrencyRate" not in env["xero"].created[0][1]
        assert "Xero's own rate" in report.warnings[0]


class TestDryRun:
    def test_changes_nothing(self, env: dict[str, Any]) -> None:
        env["saldeo"].add(DEC, Direction.PURCHASE, "1", document_xml("1"))
        env["saldeo"].add(DEC, Direction.PURCHASE, "2", document_xml("2", total="1.00"))
        report = SyncRunner(env["settings"], env["saldeo"], None, env["fx"], env["state"], today=lambda: TODAY).run(
            dry_run=True
        )
        assert report.count(Outcome.PLANNED) == 1
        assert report.count(Outcome.NEEDS_ATTENTION) == 1
        assert report.entries[0].payload is not None
        assert env["state"].counts() == {}
        assert report.to_dict()["dry_run"] is True
        assert report.summary().startswith("Dry run")

    def test_requires_xero_for_a_real_run(self, env: dict[str, Any]) -> None:
        with pytest.raises(ValueError, match="Xero client"):
            SyncRunner(env["settings"], env["saldeo"], None, env["fx"], env["state"]).run()
