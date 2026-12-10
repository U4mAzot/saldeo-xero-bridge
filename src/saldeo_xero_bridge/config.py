"""Configuration: a YAML file for settings and environment variables for secrets.

Secrets (Saldeo API token, Xero client secret, webhook URL) are never read from the YAML
file, only from environment variables, so the config file can be committed safely.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

from saldeo_xero_bridge.errors import ConfigError
from saldeo_xero_bridge.tax import normalize_vat_rate

DEFAULT_CORRECTION_TYPES = ("KOREKTA", "FAKTURA_KORYGUJACA", "CORRECTION", "CORRECTIVE")
DEFAULT_XERO_SCOPES = (
    "offline_access accounting.invoices accounting.contacts accounting.attachments accounting.settings.read"
)


@dataclass(frozen=True)
class SaldeoSettings:
    username: str
    api_token: str = field(repr=False)
    base_url: str = "https://saldeo.brainshare.pl"
    requests_per_minute: int = 18
    timeout_seconds: float = 60.0
    correction_types: tuple[str, ...] = DEFAULT_CORRECTION_TYPES


@dataclass(frozen=True)
class XeroSettings:
    client_id: str
    client_secret: str = field(repr=False)
    auth: str = "custom_connection"  # or "refresh_token"
    token_file: Path = Path("state/xero-token.json")
    scopes: str = DEFAULT_XERO_SCOPES
    requests_per_minute: int = 55
    timeout_seconds: float = 60.0
    status: str = "DRAFT"  # DRAFT is the safe default: an accountant approves in Xero
    attach_pdf: bool = True


@dataclass(frozen=True)
class FxSettings:
    source: str = "nbp"  # "nbp" = official Polish rate, "xero" = let Xero apply its own XE rate
    max_lookback_days: int = 10
    on_unavailable: str = "fail"  # "fail" = park the document, "xero_rate" = fall back to Xero's rate


@dataclass(frozen=True)
class CompanySettings:
    name: str
    saldeo_company_id: str
    xero_tenant_id: str
    base_currency: str
    purchase_account: str
    sale_account: str
    tax_types: dict[str, dict[str, str]]
    category_accounts: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SyncSettings:
    state_file: Path = Path("state/bridge.db")
    lock_file: Path = Path("state/bridge.lock")
    months_back: int = 1
    max_attempts: int = 5
    circuit_breaker_threshold: int = 5
    amount_tolerance: Decimal = Decimal("0.02")


@dataclass(frozen=True)
class NotifySettings:
    webhook_url: str | None = field(default=None, repr=False)
    when: str = "failures"  # "failures" | "always" | "never"


@dataclass(frozen=True)
class Settings:
    saldeo: SaldeoSettings
    xero: XeroSettings
    fx: FxSettings
    sync: SyncSettings
    notify: NotifySettings
    companies: tuple[CompanySettings, ...]


def _require(mapping: dict[str, Any], key: str, where: str) -> Any:
    value = mapping.get(key)
    if value in (None, ""):
        raise ConfigError(f"Missing required setting '{where}.{key}'.")
    return value


def _secret(env: dict[str, str], name: str, setting: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"Environment variable {name} is not set (needed for {setting}).")
    return value


def _choice(value: str, allowed: tuple[str, ...], where: str) -> str:
    if value not in allowed:
        raise ConfigError(f"'{where}' must be one of {', '.join(allowed)}, got '{value}'.")
    return value


def _positive_int(value: Any, where: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"'{where}' must be a whole number.") from exc
    if number < 1:
        raise ConfigError(f"'{where}' must be at least 1.")
    return number


def _parse_tax_types(raw: Any, where: str) -> dict[str, dict[str, str]]:
    if not isinstance(raw, dict):
        raise ConfigError(f"'{where}' must map 'purchase' and 'sale' to VAT-rate tables.")
    result: dict[str, dict[str, str]] = {}
    for direction in ("purchase", "sale"):
        table = raw.get(direction)
        if not isinstance(table, dict) or not table:
            raise ConfigError(f"'{where}.{direction}' must map VAT rates (23, 8, 5, 0, zw, np, oo) to Xero tax types.")
        result[direction] = {normalize_vat_rate(str(rate)): str(tax_type) for rate, tax_type in table.items()}
    return result


def _parse_company(raw: dict[str, Any], index: int) -> CompanySettings:
    where = f"companies[{index}]"
    accounts = raw.get("accounts") or {}
    return CompanySettings(
        name=str(_require(raw, "name", where)),
        saldeo_company_id=str(_require(raw, "saldeo_company_id", where)),
        xero_tenant_id=str(_require(raw, "xero_tenant_id", where)),
        base_currency=str(_require(raw, "base_currency", where)).upper(),
        purchase_account=str(_require(accounts, "purchase", f"{where}.accounts")),
        sale_account=str(_require(accounts, "sale", f"{where}.accounts")),
        tax_types=_parse_tax_types(raw.get("tax_types"), f"{where}.tax_types"),
        category_accounts={str(k): str(v) for k, v in (raw.get("category_accounts") or {}).items()},
    )


def load_settings(path: Path, env: dict[str, str] | None = None) -> Settings:
    """Load and validate the configuration file. Raises ConfigError with a clear message."""
    env = dict(os.environ) if env is None else env
    if not path.is_file():
        raise ConfigError(f"Configuration file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Configuration file is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("Configuration file must contain a YAML mapping.")

    saldeo_raw = raw.get("saldeo") or {}
    xero_raw = raw.get("xero") or {}
    fx_raw = raw.get("fx") or {}
    sync_raw = raw.get("sync") or {}
    notify_raw = raw.get("notify") or {}
    base_dir = path.parent

    saldeo = SaldeoSettings(
        username=str(_require(saldeo_raw, "username", "saldeo")),
        api_token=_secret(env, str(saldeo_raw.get("api_token_env", "SALDEO_API_TOKEN")), "saldeo"),
        base_url=str(saldeo_raw.get("base_url", SaldeoSettings.base_url)).rstrip("/"),
        requests_per_minute=_positive_int(saldeo_raw.get("requests_per_minute", 18), "saldeo.requests_per_minute"),
        timeout_seconds=float(saldeo_raw.get("timeout_seconds", 60)),
        correction_types=tuple(str(t).upper() for t in saldeo_raw.get("correction_types", DEFAULT_CORRECTION_TYPES)),
    )

    auth = _choice(str(xero_raw.get("auth", "custom_connection")), ("custom_connection", "refresh_token"), "xero.auth")
    status = _choice(str(xero_raw.get("status", "DRAFT")).upper(), ("DRAFT", "SUBMITTED", "AUTHORISED"), "xero.status")
    xero = XeroSettings(
        client_id=_secret(env, str(xero_raw.get("client_id_env", "XERO_CLIENT_ID")), "xero"),
        client_secret=_secret(env, str(xero_raw.get("client_secret_env", "XERO_CLIENT_SECRET")), "xero"),
        auth=auth,
        token_file=base_dir / str(xero_raw.get("token_file", "state/xero-token.json")),
        scopes=str(xero_raw.get("scopes", DEFAULT_XERO_SCOPES)),
        requests_per_minute=_positive_int(xero_raw.get("requests_per_minute", 55), "xero.requests_per_minute"),
        timeout_seconds=float(xero_raw.get("timeout_seconds", 60)),
        status=status,
        attach_pdf=bool(xero_raw.get("attach_pdf", True)),
    )

    fx = FxSettings(
        source=_choice(str(fx_raw.get("source", "nbp")), ("nbp", "xero"), "fx.source"),
        max_lookback_days=_positive_int(fx_raw.get("max_lookback_days", 10), "fx.max_lookback_days"),
        on_unavailable=_choice(str(fx_raw.get("on_unavailable", "fail")), ("fail", "xero_rate"), "fx.on_unavailable"),
    )

    try:
        tolerance = Decimal(str(sync_raw.get("amount_tolerance", "0.02")))
    except InvalidOperation as exc:
        raise ConfigError("'sync.amount_tolerance' must be a number.") from exc
    sync = SyncSettings(
        state_file=base_dir / str(sync_raw.get("state_file", "state/bridge.db")),
        lock_file=base_dir / str(sync_raw.get("lock_file", "state/bridge.lock")),
        months_back=int(sync_raw.get("months_back", 1)),
        max_attempts=_positive_int(sync_raw.get("max_attempts", 5), "sync.max_attempts"),
        circuit_breaker_threshold=_positive_int(
            sync_raw.get("circuit_breaker_threshold", 5), "sync.circuit_breaker_threshold"
        ),
        amount_tolerance=tolerance,
    )
    if sync.months_back < 0:
        raise ConfigError("'sync.months_back' must not be negative.")

    webhook_env = str(notify_raw.get("webhook_url_env", "BRIDGE_WEBHOOK_URL"))
    notify = NotifySettings(
        webhook_url=env.get(webhook_env) or None,
        when=_choice(str(notify_raw.get("when", "failures")), ("failures", "always", "never"), "notify.when"),
    )

    companies_raw = raw.get("companies")
    if not isinstance(companies_raw, list) or not companies_raw:
        raise ConfigError("Configure at least one entry under 'companies'.")
    companies = tuple(_parse_company(c, i) for i, c in enumerate(companies_raw))
    ids = [c.saldeo_company_id for c in companies]
    if len(ids) != len(set(ids)):
        raise ConfigError("Each 'saldeo_company_id' may appear only once.")

    return Settings(saldeo=saldeo, xero=xero, fx=fx, sync=sync, notify=notify, companies=companies)
