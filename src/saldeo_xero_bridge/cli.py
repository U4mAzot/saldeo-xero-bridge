"""Command line interface.

Exit codes: 0 = all good, 1 = some documents need attention, 2 = run aborted
(service down or credentials rejected), 3 = configuration or lock problem.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from saldeo_xero_bridge import __version__
from saldeo_xero_bridge.config import Settings, load_settings
from saldeo_xero_bridge.errors import ApiError, BridgeError, ConfigError, LockError
from saldeo_xero_bridge.fx import NbpRates
from saldeo_xero_bridge.logs import setup_logging
from saldeo_xero_bridge.notify import send_notification
from saldeo_xero_bridge.resilience import CircuitBreaker, RateLimiter, RetryPolicy, RunLock
from saldeo_xero_bridge.saldeo import SaldeoClient
from saldeo_xero_bridge.state import StateStore, Status
from saldeo_xero_bridge.sync import SyncRunner
from saldeo_xero_bridge.xero import TokenProvider, XeroClient

logger = logging.getLogger("saldeo_xero_bridge")

EXIT_OK, EXIT_ATTENTION, EXIT_ABORTED, EXIT_CONFIG = 0, 1, 2, 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="saldeo-xero-bridge",
        description="Sync KSeF invoices from SaldeoSMART to Xero.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-c", "--config", type=Path, default=Path("config.yaml"), help="configuration file")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    sync = sub.add_parser("sync", help="synchronise documents")
    sync.add_argument("--company", action="append", help="only this company (repeatable)")
    sync.add_argument("--months-back", type=int, help="previous months to scan (default from config)")
    sync.add_argument("--dry-run", action="store_true", help="read Saldeo and NBP, show what would be sent")
    sync.add_argument("--report", type=Path, help="write a JSON report to this file")

    auth = sub.add_parser("auth", help="authorise Xero (refresh_token mode) and list organisations")
    auth.add_argument("--redirect-uri", default="http://localhost:8080/callback")

    sub.add_parser("check", help="preflight: verify credentials, tax types, accounts and currencies")

    sub.add_parser("status", help="show documents that failed or need attention")

    retry = sub.add_parser("retry", help="allow parked documents to be retried on the next run")
    retry.add_argument("doc_keys", nargs="*", help="document keys from 'status'")
    retry.add_argument("--all", action="store_true", help="every document that needs attention")
    return parser


def _clients(settings: Settings) -> tuple[SaldeoClient, NbpRates, TokenProvider, XeroClient]:
    threshold = settings.sync.circuit_breaker_threshold
    saldeo = SaldeoClient(
        settings.saldeo,
        retry=RetryPolicy(max_attempts=5),
        limiter=RateLimiter(settings.saldeo.requests_per_minute),
        breaker=CircuitBreaker("Saldeo", threshold),
    )
    fx = NbpRates(
        retry=RetryPolicy(max_attempts=4),
        breaker=CircuitBreaker("NBP", threshold),
        max_lookback_days=settings.fx.max_lookback_days,
    )
    tokens = TokenProvider(settings.xero)
    xero = XeroClient(
        settings.xero,
        tokens,
        retry=RetryPolicy(max_attempts=5),
        limiter=RateLimiter(settings.xero.requests_per_minute),
        breaker=CircuitBreaker("Xero", threshold),
    )
    return saldeo, fx, tokens, xero


def cmd_sync(args: argparse.Namespace, settings: Settings) -> int:
    saldeo, fx, _, xero = _clients(settings)
    try:
        with RunLock(settings.sync.lock_file):
            state = StateStore(settings.sync.state_file)
            try:
                runner = SyncRunner(settings, saldeo, None if args.dry_run else xero, fx, state)
                report = runner.run(args.company, args.months_back, dry_run=args.dry_run)
            finally:
                state.close()
    finally:
        saldeo.close()
        fx.close()
        xero.close()

    print(report.summary())
    for warning in report.warnings:
        print(f"warning: {warning}")
    if args.dry_run:
        for entry in report.entries:
            print(f"  [{entry.company}] {entry.number}: {entry.outcome.value} {entry.message}")
    if args.report:
        args.report.write_text(json.dumps(report.to_dict(), indent=2, default=str), encoding="utf-8")
    if not args.dry_run:
        send_notification(settings.notify, report)
    return report.exit_code


def cmd_auth(args: argparse.Namespace, settings: Settings) -> int:
    tokens = TokenProvider(settings.xero)
    if settings.xero.auth == "refresh_token":
        url, state = tokens.authorize_url(args.redirect_uri)
        print("1. Open this URL, sign in to Xero and allow access:\n")
        print(f"   {url}\n")
        print("2. Paste the full address you were redirected to:")
        redirected = input("> ").strip()
        query = parse_qs(urlparse(redirected).query)
        if query.get("state", [""])[0] != state:
            print("The 'state' value does not match - possible tampering. Start again.", file=sys.stderr)
            return EXIT_CONFIG
        code = query.get("code", [""])[0]
        if not code:
            print("No 'code' in the address.", file=sys.stderr)
            return EXIT_CONFIG
        tokens.exchange_code(code, args.redirect_uri)
        print(f"Saved the token to {settings.xero.token_file}")
    print("Organisations available to this connection (use the tenant id in config.yaml):")
    for connection in tokens.connections():
        print(f"  {connection.get('tenantId')}  {connection.get('tenantName')}")
    return EXIT_OK


def cmd_check(settings: Settings) -> int:
    saldeo, fx, _, xero = _clients(settings)
    problems: list[str] = []
    today = date.today()
    try:
        for company in settings.companies:
            print(f"== {company.name}")
            try:
                ids = saldeo.list_document_ids(company.saldeo_company_id, today.year, today.month)
                print(f"   Saldeo: OK ({sum(len(v) for v in ids.values())} documents this month)")
            except ApiError as exc:
                problems.append(f"{company.name}: Saldeo - {exc}")
            try:
                tax_types = xero.tax_types(company.xero_tenant_id)
                accounts = xero.account_codes(company.xero_tenant_id)
                currencies = xero.currencies(company.xero_tenant_id)
            except ApiError as exc:
                problems.append(f"{company.name}: Xero - {exc}")
                continue
            print("   Xero: OK")
            for direction, table in company.tax_types.items():
                for rate, tax_type in table.items():
                    if tax_type not in tax_types:
                        problems.append(f"{company.name}: tax type '{tax_type}' ({direction} {rate}) not in Xero")
            wanted_accounts = {
                company.purchase_account,
                company.sale_account,
                *company.category_accounts.values(),
            }
            problems.extend(
                f"{company.name}: account '{code}' does not exist in Xero"
                for code in sorted(wanted_accounts - accounts)
            )
            if company.base_currency not in currencies:
                problems.append(f"{company.name}: base currency {company.base_currency} not enabled in Xero")
        try:
            fx.rate_before("EUR", today)
            print("== NBP: OK")
        except (ApiError, BridgeError) as exc:
            problems.append(f"NBP - {exc}")
    finally:
        saldeo.close()
        fx.close()
        xero.close()
    if problems:
        print("\nProblems found:")
        for problem in problems:
            print(f"  - {problem}")
        return EXIT_ATTENTION
    print("\nEverything looks good.")
    return EXIT_OK


def cmd_status(settings: Settings) -> int:
    state = StateStore(settings.sync.state_file)
    try:
        counts = state.counts()
        print("Documents: " + (", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "none yet"))
        records = state.by_status(Status.NEEDS_ATTENTION, Status.FAILED, Status.CHANGED_AFTER_SYNC)
        for record in records:
            print(
                f"  {record.status.value:<19} {record.doc_key:<40} {record.number:<20} "
                f"attempts={record.attempts}  {record.last_error or ''}"
            )
        return EXIT_ATTENTION if records else EXIT_OK
    finally:
        state.close()


def cmd_retry(args: argparse.Namespace, settings: Settings) -> int:
    state = StateStore(settings.sync.state_file)
    try:
        keys = list(args.doc_keys)
        if args.all:
            keys += [r.doc_key for r in state.by_status(Status.NEEDS_ATTENTION)]
        if not keys:
            print("Nothing to retry. Pass document keys or --all.")
            return EXIT_OK
        reset = [k for k in keys if state.reset(k)]
        print(f"{len(reset)} document(s) will be retried on the next sync.")
        return EXIT_OK
    finally:
        state.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose)
    try:
        settings = load_settings(args.config)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    setup_logging(
        args.verbose,
        secrets=[settings.saldeo.api_token, settings.xero.client_secret, settings.notify.webhook_url or ""],
    )
    try:
        if args.command == "sync":
            return cmd_sync(args, settings)
        if args.command == "auth":
            return cmd_auth(args, settings)
        if args.command == "check":
            return cmd_check(settings)
        if args.command == "status":
            return cmd_status(settings)
        return cmd_retry(args, settings)
    except LockError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_CONFIG
    except BridgeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_ABORTED
