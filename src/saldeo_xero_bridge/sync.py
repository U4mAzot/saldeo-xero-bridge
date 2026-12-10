"""Orchestrates one synchronisation run: Saldeo -> (validate, FX, map) -> Xero.

Failover rules, in one place:
- each document is processed and committed on its own: one bad document never blocks the rest;
- transient errors (timeouts, 429, 5xx) mark the document FAILED; the next run retries it,
  even if it is outside the normal date window (dead-letter retry);
- validation problems and Xero 400s mark it NEEDS_ATTENTION straight away; if the document
  is later fixed in Saldeo (its fingerprint changes) it is retried automatically;
- before creating anything the bridge looks for the document in Xero, so a run that crashed
  after Xero accepted a document but before the state was saved cannot create a duplicate;
- requests carry Idempotency-Key headers derived from the document and its content;
- an authentication failure or an open circuit breaker stops the run; untouched documents
  are simply picked up next time;
- a failed attachment upload never fails the document: it is retried on later runs.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any
from xml.etree import ElementTree as ET

from saldeo_xero_bridge.config import CompanySettings, Settings
from saldeo_xero_bridge.errors import (
    ApiError,
    AuthError,
    CircuitOpenError,
    PermanentApiError,
    TransientApiError,
    ValidationError,
)
from saldeo_xero_bridge.fx import NbpRates
from saldeo_xero_bridge.mapper import build_payload, validate
from saldeo_xero_bridge.models import Direction, Document
from saldeo_xero_bridge.saldeo import SaldeoClient, parse_document
from saldeo_xero_bridge.state import StateStore, Status
from saldeo_xero_bridge.xero import XeroClient

logger = logging.getLogger(__name__)


class Outcome(StrEnum):
    CREATED = "created"
    RECOVERED = "recovered"  # already in Xero (e.g. after a crash) - state repaired, nothing duplicated
    PLANNED = "planned"  # dry run
    SKIPPED = "skipped"  # already synced and unchanged
    FAILED = "failed"  # transient - will be retried
    NEEDS_ATTENTION = "needs_attention"
    CHANGED_AFTER_SYNC = "changed_after_sync"


@dataclass
class Entry:
    company: str
    doc_key: str
    number: str
    outcome: Outcome
    message: str = ""
    payload: dict[str, Any] | None = None


@dataclass
class RunReport:
    dry_run: bool = False
    entries: list[Entry] = field(default_factory=list)
    aborted: str | None = None
    warnings: list[str] = field(default_factory=list)

    def add(self, entry: Entry) -> None:
        self.entries.append(entry)
        log = logger.warning if entry.outcome in (Outcome.FAILED, Outcome.NEEDS_ATTENTION) else logger.info
        log("%s %s %s %s", entry.company, entry.number, entry.outcome.value, entry.message)

    def count(self, outcome: Outcome) -> int:
        return sum(1 for e in self.entries if e.outcome is outcome)

    @property
    def has_failures(self) -> bool:
        return any(
            e.outcome in (Outcome.FAILED, Outcome.NEEDS_ATTENTION, Outcome.CHANGED_AFTER_SYNC) for e in self.entries
        )

    @property
    def exit_code(self) -> int:
        if self.aborted:
            return 2
        return 1 if self.has_failures else 0

    def summary(self) -> str:
        parts = [f"{o.value}: {self.count(o)}" for o in Outcome if self.count(o)]
        head = "Dry run" if self.dry_run else "Sync"
        text = f"{head} finished - " + (", ".join(parts) or "nothing to do")
        if self.aborted:
            text += f". ABORTED: {self.aborted}"
        return text

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "aborted": self.aborted,
            "summary": self.summary(),
            "warnings": self.warnings,
            "entries": [
                {
                    "company": e.company,
                    "doc_key": e.doc_key,
                    "number": e.number,
                    "outcome": e.outcome.value,
                    "message": e.message,
                    "payload": e.payload,
                }
                for e in self.entries
            ],
        }


class AbortRun(Exception):
    """Internal signal: stop the whole run (auth failure, service down)."""


def periods(today: date, months_back: int) -> list[tuple[int, int]]:
    """(year, month) folders to scan: the current month and `months_back` previous ones."""
    result = []
    year, month = today.year, today.month
    for _ in range(months_back + 1):
        result.append((year, month))
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return result


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class SyncRunner:
    def __init__(
        self,
        settings: Settings,
        saldeo: SaldeoClient,
        xero: XeroClient | None,
        fx: NbpRates,
        state: StateStore,
        today: Callable[[], date] = date.today,
    ):
        self.settings = settings
        self.saldeo = saldeo
        self.xero = xero
        self.fx = fx
        self.state = state
        self.today = today

    # ---- entry point --------------------------------------------------------------------

    def run(
        self,
        company_names: Iterable[str] | None = None,
        months_back: int | None = None,
        dry_run: bool = False,
    ) -> RunReport:
        report = RunReport(dry_run=dry_run)
        if not dry_run and self.xero is None:
            raise ValueError("A Xero client is required unless dry_run=True")
        wanted = {n.lower() for n in company_names} if company_names else None
        companies = [c for c in self.settings.companies if wanted is None or c.name.lower() in wanted]
        if wanted and not companies:
            report.aborted = f"No configured company matches {sorted(wanted)}"
            return report
        months = self.settings.sync.months_back if months_back is None else months_back

        try:
            for company in companies:
                seen: set[str] = set()
                for year, month in periods(self.today(), months):
                    self._sync_period(company, year, month, report, seen, dry_run)
                if not dry_run:
                    self._retry_dead_letters(company, report, seen)
        except AbortRun as exc:
            report.aborted = str(exc)
            logger.error("Run aborted: %s", exc)
        return report

    # ---- reading from Saldeo ------------------------------------------------------------

    def _sync_period(
        self,
        company: CompanySettings,
        year: int,
        month: int,
        report: RunReport,
        seen: set[str],
        dry_run: bool,
    ) -> None:
        try:
            ids = self.saldeo.list_document_ids(company.saldeo_company_id, year, month)
        except CircuitOpenError as exc:
            raise AbortRun(str(exc)) from exc
        except AuthError as exc:
            raise AbortRun(f"Saldeo rejected the credentials: {exc}") from exc
        except ApiError as exc:
            report.warnings.append(f"{company.name} {year}-{month:02d}: could not list documents ({exc})")
            return
        for direction, doc_ids in ids.items():
            if doc_ids:
                self._sync_ids(company, direction, doc_ids, report, seen, dry_run)

    def _sync_ids(
        self,
        company: CompanySettings,
        direction: Direction,
        doc_ids: list[str],
        report: RunReport,
        seen: set[str],
        dry_run: bool,
    ) -> None:
        try:
            elements = self.saldeo.fetch_documents(company.saldeo_company_id, direction, doc_ids)
        except CircuitOpenError as exc:
            raise AbortRun(str(exc)) from exc
        except AuthError as exc:
            raise AbortRun(f"Saldeo rejected the credentials: {exc}") from exc
        except ApiError as exc:
            report.warnings.append(
                f"{company.name}: could not fetch {len(doc_ids)} {direction.value} documents ({exc})"
            )
            return
        for element in elements:
            self._handle_element(company, direction, element, report, seen, dry_run)

    def _handle_element(
        self,
        company: CompanySettings,
        direction: Direction,
        element: ET.Element,
        report: RunReport,
        seen: set[str],
        dry_run: bool,
    ) -> None:
        try:
            document = parse_document(
                element, company.saldeo_company_id, direction, self.settings.saldeo.correction_types
            )
        except ValidationError as exc:
            source_id = element.findtext("DOCUMENT_ID") or element.findtext("INVOICE_ID") or "unknown"
            number = element.findtext("NUMBER") or "?"
            key = f"{company.saldeo_company_id}:{direction.value}:{source_id}"
            seen.add(key)
            fingerprint = _short_hash(ET.tostring(element, encoding="unicode"))
            if not dry_run:
                self._park(company, key, number, "?", fingerprint, str(exc), permanent=True)
            report.add(Entry(company.name, key, number, Outcome.NEEDS_ATTENTION, str(exc)))
            return
        seen.add(document.key)
        self.process_document(company, document, report, dry_run)

    # ---- one document ---------------------------------------------------------------------

    def process_document(self, company: CompanySettings, document: Document, report: RunReport, dry_run: bool) -> None:
        fingerprint = document.fingerprint()
        record = self.state.get(document.key)

        if record is not None:
            if record.status is Status.SYNCED:
                if record.fingerprint != fingerprint:
                    if not dry_run:
                        self.state.mark_changed_after_sync(document.key, fingerprint)
                    report.add(
                        Entry(
                            company.name,
                            document.key,
                            document.number,
                            Outcome.CHANGED_AFTER_SYNC,
                            "Edited in Saldeo after it was sent to Xero - review it in Xero.",
                        )
                    )
                    return
                if not record.attachment_done and not dry_run:
                    self._attach(company, document, record.xero_id)
                report.add(Entry(company.name, document.key, document.number, Outcome.SKIPPED, "already in Xero"))
                return
            if record.status is Status.CHANGED_AFTER_SYNC:
                report.add(
                    Entry(
                        company.name,
                        document.key,
                        document.number,
                        Outcome.CHANGED_AFTER_SYNC,
                        record.last_error or "",
                    )
                )
                return
            if record.status is Status.NEEDS_ATTENTION and record.fingerprint == fingerprint:
                report.add(
                    Entry(
                        company.name,
                        document.key,
                        document.number,
                        Outcome.NEEDS_ATTENTION,
                        f"waiting for a fix: {record.last_error}",
                    )
                )
                return

        doc_type = document.xero_type.value
        try:
            validate(document, self.settings.sync.amount_tolerance)
            currency_rate = self._currency_rate(company, document, report)
            if dry_run:
                payload = build_payload(document, company, "DRY-RUN", self.settings.xero.status, currency_rate)
                report.add(
                    Entry(
                        company.name,
                        document.key,
                        document.number,
                        Outcome.PLANNED,
                        f"{doc_type} {document.gross_total} {document.currency}",
                        payload,
                    )
                )
                return
            xero_id, outcome = self._push(company, document, fingerprint, currency_rate)
        except (AuthError, CircuitOpenError) as exc:
            if not dry_run:
                self._park(company, document.key, document.number, doc_type, fingerprint, str(exc), permanent=False)
            raise AbortRun(str(exc)) from exc
        except (ValidationError, PermanentApiError) as exc:
            if not dry_run:
                self._park(company, document.key, document.number, doc_type, fingerprint, str(exc), permanent=True)
            report.add(Entry(company.name, document.key, document.number, Outcome.NEEDS_ATTENTION, str(exc)))
            return
        except TransientApiError as exc:
            if dry_run:
                report.add(Entry(company.name, document.key, document.number, Outcome.FAILED, str(exc)))
                return
            status = self._park(
                company, document.key, document.number, doc_type, fingerprint, str(exc), permanent=False
            )
            outcome_type = Outcome.NEEDS_ATTENTION if status is Status.NEEDS_ATTENTION else Outcome.FAILED
            report.add(Entry(company.name, document.key, document.number, outcome_type, str(exc)))
            return

        self.state.mark_synced(document.key, document.company_id, document.number, doc_type, fingerprint, xero_id)
        report.add(Entry(company.name, document.key, document.number, outcome, f"{doc_type} {xero_id}"))
        self._attach(company, document, xero_id)

    def _currency_rate(self, company: CompanySettings, document: Document, report: RunReport) -> Decimal | None:
        if self.settings.fx.source == "xero" or document.currency == company.base_currency:
            return None
        try:
            return self.fx.xero_currency_rate(document.currency, company.base_currency, document.tax_point)
        except (ValidationError, TransientApiError, CircuitOpenError) as exc:
            if self.settings.fx.on_unavailable == "xero_rate":
                report.warnings.append(f"{document.number}: NBP rate unavailable ({exc}); Xero's own rate used.")
                return None
            if isinstance(exc, CircuitOpenError):
                raise TransientApiError("NBP", str(exc)) from exc
            raise

    def _push(
        self, company: CompanySettings, document: Document, fingerprint: str, currency_rate: Decimal | None
    ) -> tuple[str, Outcome]:
        if self.xero is None:
            raise RuntimeError("Xero client missing outside a dry run")
        tenant = company.xero_tenant_id
        contact_key = document.contractor.normalized_vat_number or document.contractor.name
        contact_id = self.xero.ensure_contact(
            tenant, document.contractor, idempotency_key=f"contact-{_short_hash(tenant + contact_key)}"
        )
        existing = self.xero.find_existing(tenant, document.xero_type, document.number, contact_id)
        if existing:
            logger.info(
                "%s is already in Xero (%s) - repairing local state, not creating a duplicate",
                document.number,
                existing,
            )
            return existing, Outcome.RECOVERED
        payload = build_payload(document, company, contact_id, self.settings.xero.status, currency_rate)
        xero_id = self.xero.create_document(
            tenant,
            document.xero_type,
            payload,
            idempotency_key=f"doc-{_short_hash(document.key)}-{fingerprint[:24]}",
        )
        return xero_id, Outcome.CREATED

    def _attach(self, company: CompanySettings, document: Document, xero_id: str | None) -> None:
        if not (self.settings.xero.attach_pdf and document.source_url and xero_id and self.xero):
            return
        try:
            content = self.saldeo.download(document.source_url)
            filename = _attachment_name(document, content)
            self.xero.attach_file(
                company.xero_tenant_id,
                document.xero_type,
                xero_id,
                filename,
                content,
                _content_type(filename),
            )
        except (ApiError, CircuitOpenError) as exc:
            logger.warning("Attachment for %s not uploaded yet (%s); will retry on the next run", document.number, exc)
            return
        self.state.mark_attachment_done(document.key)

    def _park(
        self,
        company: CompanySettings,
        key: str,
        number: str,
        doc_type: str,
        fingerprint: str,
        error: str,
        permanent: bool,
    ) -> Status:
        return self.state.mark_failed(
            key,
            company.saldeo_company_id,
            number,
            doc_type,
            fingerprint,
            error,
            self.settings.sync.max_attempts,
            permanent=permanent,
        )

    # ---- dead-letter retry ---------------------------------------------------------------

    def _retry_dead_letters(self, company: CompanySettings, report: RunReport, seen: set[str]) -> None:
        """Retry FAILED documents that are no longer in the scanned months."""
        pending: dict[Direction, list[str]] = {Direction.PURCHASE: [], Direction.SALE: []}
        for record in self.state.by_status(Status.FAILED):
            if record.company_id != company.saldeo_company_id or record.doc_key in seen:
                continue
            _, direction, source_id = record.doc_key.split(":", 2)
            pending[Direction(direction)].append(source_id)
        for direction, ids in pending.items():
            if ids:
                logger.info(
                    "Retrying %d earlier failed %s document(s) for %s",
                    len(ids),
                    direction.value,
                    company.name,
                )
                self._sync_ids(company, direction, ids, report, seen, dry_run=False)


def _attachment_name(document: Document, content: bytes) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in document.number)[:80] or "document"
    if content.startswith(b"%PDF"):
        extension = "pdf"
    elif content[:3] == b"\xff\xd8\xff":
        extension = "jpg"
    elif content.startswith(b"\x89PNG"):
        extension = "png"
    else:
        extension = "pdf"
    return f"{safe}.{extension}"


def _content_type(filename: str) -> str:
    return {"jpg": "image/jpeg", "png": "image/png"}.get(filename.rsplit(".", 1)[-1], "application/pdf")
