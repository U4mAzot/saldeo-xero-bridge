"""Xero Accounting API client: OAuth2 tokens, contacts, invoices, credit notes and attachments."""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from saldeo_xero_bridge.config import XeroSettings
from saldeo_xero_bridge.errors import AuthError, PermanentApiError, TransientApiError
from saldeo_xero_bridge.models import Contractor, XeroDocumentType
from saldeo_xero_bridge.resilience import CircuitBreaker, RateLimiter, RetryPolicy
from saldeo_xero_bridge.transport import raise_for_status, send

logger = logging.getLogger(__name__)

SERVICE = "Xero"
API_BASE = "https://api.xero.com/api.xro/2.0"
IDENTITY_TOKEN_URL = "https://identity.xero.com/connect/token"  # noqa: S105 - URL, not a secret
AUTHORIZE_URL = "https://login.xero.com/identity/connect/authorize"
CONNECTIONS_URL = "https://api.xero.com/connections"
REFRESH_MARGIN_SECONDS = 60


# ---- OAuth2 tokens -----------------------------------------------------------------------


@dataclass
class Token:
    access_token: str
    expires_at: float
    refresh_token: str | None = None

    def is_fresh(self, now: float) -> bool:
        return now < self.expires_at - REFRESH_MARGIN_SECONDS

    def __repr__(self) -> str:  # never print secrets
        return f"Token(expires_at={self.expires_at:.0f}, has_refresh_token={self.refresh_token is not None})"


class TokenProvider:
    """Hands out a valid access token, refreshing it when needed.

    - ``custom_connection``: client-credentials grant (Xero Custom Connections), no stored state.
    - ``refresh_token``: authorization-code flow. Xero rotates the refresh token on every
      refresh and the old one stops working immediately, so the new pair is written to disk
      atomically *before* it is used. A crash can therefore never lose the only valid token.
    """

    def __init__(
        self,
        settings: XeroSettings,
        http_client: httpx.Client | None = None,
        retry: RetryPolicy | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.settings = settings
        self._http = http_client or httpx.Client(timeout=settings.timeout_seconds)
        self._retry = retry or RetryPolicy(max_attempts=4)
        self._clock = clock
        self._token: Token | None = None
        self._lock = threading.Lock()

    def access_token(self) -> str:
        with self._lock:
            if self._token is None and self.settings.auth == "refresh_token":
                self._token = self._load()
            if self._token is None or not self._token.is_fresh(self._clock()):
                self._token = self._obtain()
            return self._token.access_token

    def invalidate(self) -> None:
        """Force a refresh on the next call (used after a 401)."""
        with self._lock:
            if self._token is not None:
                self._token.expires_at = 0

    def _obtain(self) -> Token:
        if self.settings.auth == "custom_connection":
            data = {"grant_type": "client_credentials", "scope": self.settings.scopes}
        else:
            if self._token is None or not self._token.refresh_token:
                raise AuthError(SERVICE, "No refresh token stored. Run 'saldeo-xero-bridge auth' first.")
            data = {"grant_type": "refresh_token", "refresh_token": self._token.refresh_token}
        token = self._retry.call(lambda: self._token_request(data), description="Xero token")
        if self.settings.auth == "refresh_token":
            self._save(token)
        return token

    def _token_request(self, data: dict[str, str]) -> Token:
        basic = base64.b64encode(f"{self.settings.client_id}:{self.settings.client_secret}".encode()).decode()
        request = self._http.build_request(
            "POST", IDENTITY_TOKEN_URL, data=data, headers={"Authorization": f"Basic {basic}"}
        )
        response = send(SERVICE, self._http, request)
        if response.status_code in (400, 401):
            # invalid_grant / invalid_client: the user must re-authorise; retrying cannot help.
            error = _safe_json(response).get("error", "invalid_grant")
            raise AuthError(
                SERVICE,
                f"Token request rejected ({error}). Re-run 'saldeo-xero-bridge auth'.",
                response.status_code,
            )
        raise_for_status(SERVICE, response)
        payload = response.json()
        return Token(
            access_token=payload["access_token"],
            expires_at=self._clock() + float(payload.get("expires_in", 1800)),
            refresh_token=payload.get("refresh_token") or (self._token.refresh_token if self._token else None),
        )

    def _load(self) -> Token | None:
        path = self.settings.token_file
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return Token(
            access_token=data["access_token"],
            expires_at=float(data["expires_at"]),
            refresh_token=data.get("refresh_token"),
        )

    def _save(self, token: Token) -> None:
        save_token_file(self.settings.token_file, token)

    # -- interactive authorisation (refresh_token mode) --

    def authorize_url(self, redirect_uri: str, state: str | None = None) -> tuple[str, str]:
        state = state or secrets.token_urlsafe(16)
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.settings.client_id,
                "redirect_uri": redirect_uri,
                "scope": self.settings.scopes,
                "state": state,
            }
        )
        return f"{AUTHORIZE_URL}?{query}", state

    def exchange_code(self, code: str, redirect_uri: str) -> Token:
        token = self._retry.call(
            lambda: self._token_request(
                {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri}
            ),
            description="Xero code exchange",
        )
        self._save(token)
        with self._lock:
            self._token = token
        return token

    def connections(self) -> list[dict[str, Any]]:
        """Organisations (tenants) this token can access - shows the tenant IDs for the config."""
        request = self._http.build_request(
            "GET", CONNECTIONS_URL, headers={"Authorization": f"Bearer {self.access_token()}"}
        )
        response = send(SERVICE, self._http, request)
        raise_for_status(SERVICE, response)
        result: list[dict[str, Any]] = response.json()
        return result


def save_token_file(path: Path, token: Token) -> None:
    """Write the token pair atomically with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    payload = json.dumps(
        {
            "access_token": token.access_token,
            "refresh_token": token.refresh_token,
            "expires_at": token.expires_at,
        }
    )
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _safe_json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _validation_message(response: httpx.Response) -> str:
    """Pull the human-readable validation errors out of a Xero 400 response."""
    data = _safe_json(response)
    messages: list[str] = []
    for element in data.get("Elements", []) or []:
        for error in element.get("ValidationErrors", []) or []:
            if error.get("Message"):
                messages.append(str(error["Message"]))
    if not messages and data.get("Message"):
        messages.append(str(data["Message"]))
    return "; ".join(messages) or response.text[:300]


def _where_string(value: str) -> str:
    """Escape a value for use inside a Xero `where` clause string literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


# ---- API client -----------------------------------------------------------------------------


class XeroClient:
    def __init__(
        self,
        settings: XeroSettings,
        tokens: TokenProvider,
        http_client: httpx.Client | None = None,
        retry: RetryPolicy | None = None,
        limiter: RateLimiter | None = None,
        breaker: CircuitBreaker | None = None,
    ):
        self.settings = settings
        self.tokens = tokens
        self._http = http_client or httpx.Client(timeout=settings.timeout_seconds)
        self._retry = retry or RetryPolicy()
        self._limiter = limiter or RateLimiter(settings.requests_per_minute)
        self._breaker = breaker or CircuitBreaker(SERVICE, threshold=5)
        # Xero allows at most 5 concurrent calls per organisation.
        self._concurrency = threading.BoundedSemaphore(4)

    def close(self) -> None:
        self._http.close()

    def _request_once(
        self,
        method: str,
        path: str,
        tenant_id: str,
        *,
        params: dict[str, str] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        content_type: str | None = None,
        idempotency_key: str | None = None,
    ) -> httpx.Response:
        for auth_attempt in (1, 2):
            headers = {
                "Authorization": f"Bearer {self.tokens.access_token()}",
                "Xero-Tenant-Id": tenant_id,
                "Accept": "application/json",
            }
            if idempotency_key:
                headers["Idempotency-Key"] = idempotency_key
            if content_type:
                headers["Content-Type"] = content_type
            request = self._http.build_request(
                method, f"{API_BASE}{path}", params=params, json=json_body, content=content, headers=headers
            )
            with self._concurrency:
                self._limiter.acquire()
                response = send(SERVICE, self._http, request)
            if response.status_code == 401 and auth_attempt == 1:
                logger.info("Xero returned 401 - refreshing the access token once")
                self.tokens.invalidate()
                continue
            if response.status_code == 429:
                problem = response.headers.get("X-Rate-Limit-Problem", "minute")
                raise TransientApiError(
                    SERVICE,
                    f"Rate limit reached ({problem})",
                    429,
                    _retry_after(response, daily=problem.lower() == "day"),
                )
            if response.status_code == 400:
                raise PermanentApiError(SERVICE, _validation_message(response), 400)
            raise_for_status(SERVICE, response)
            return response
        raise AuthError(SERVICE, "Access token rejected even after a refresh.", 401)  # pragma: no cover

    def request(self, method: str, path: str, tenant_id: str, **kwargs: Any) -> httpx.Response:
        return self._retry.call(
            lambda: self._breaker.call(lambda: self._request_once(method, path, tenant_id, **kwargs)),
            description=f"Xero {method} {path.split('?', maxsplit=1)[0]}",
        )

    # -- contacts --

    def find_contact(self, tenant_id: str, contractor: Contractor) -> str | None:
        vat = contractor.normalized_vat_number
        filters = []
        if vat:
            filters.append(f'TaxNumber=="{_where_string(vat)}"')
            if contractor.vat_number and contractor.vat_number != vat:
                filters.append(f'TaxNumber=="{_where_string(contractor.vat_number)}"')
        filters.append(f'Name=="{_where_string(contractor.name)}"')
        for where in filters:
            data = self.request("GET", "/Contacts", tenant_id, params={"where": where}).json()
            contacts = [c for c in data.get("Contacts", []) if c.get("ContactStatus") != "ARCHIVED"]
            if contacts:
                contact_id: str = contacts[0]["ContactID"]
                return contact_id
        return None

    def create_contact(self, tenant_id: str, contractor: Contractor, idempotency_key: str) -> str:
        contact: dict[str, Any] = {"Name": contractor.name[:255]}
        if contractor.vat_number:
            contact["TaxNumber"] = contractor.normalized_vat_number or contractor.vat_number
        if contractor.street or contractor.city:
            contact["Addresses"] = [
                {
                    "AddressType": "POBOX",
                    "AddressLine1": contractor.street or "",
                    "City": contractor.city or "",
                    "PostalCode": contractor.postal_code or "",
                    "Country": contractor.country or "",
                }
            ]
        try:
            data = self.request(
                "PUT",
                "/Contacts",
                tenant_id,
                json_body={"Contacts": [contact]},
                idempotency_key=idempotency_key,
            ).json()
        except PermanentApiError as exc:
            # A contact with the same name may have been created meanwhile (or by a human).
            if "already" in str(exc).lower():
                existing = self.find_contact(tenant_id, contractor)
                if existing:
                    return existing
            raise
        contact_id: str = data["Contacts"][0]["ContactID"]
        return contact_id

    def ensure_contact(self, tenant_id: str, contractor: Contractor, idempotency_key: str) -> str:
        return self.find_contact(tenant_id, contractor) or self.create_contact(tenant_id, contractor, idempotency_key)

    # -- invoices and credit notes --

    def find_existing(self, tenant_id: str, doc_type: XeroDocumentType, number: str, contact_id: str) -> str | None:
        """Look for a document already in Xero (e.g. created by a run that crashed before saving state)."""
        number_field = "CreditNoteNumber" if doc_type.is_credit_note else "InvoiceNumber"
        endpoint = "/CreditNotes" if doc_type.is_credit_note else "/Invoices"
        where = (
            f'Type=="{doc_type.value}" AND {number_field}=="{_where_string(number)}" '
            f'AND Contact.ContactID==guid("{contact_id}") AND Status!="DELETED" AND Status!="VOIDED"'
        )
        data = self.request("GET", endpoint, tenant_id, params={"where": where}).json()
        items = data.get("CreditNotes" if doc_type.is_credit_note else "Invoices", [])
        if not items:
            return None
        found: str = items[0]["CreditNoteID" if doc_type.is_credit_note else "InvoiceID"]
        return found

    def create_document(
        self, tenant_id: str, doc_type: XeroDocumentType, payload: dict[str, Any], idempotency_key: str
    ) -> str:
        if doc_type.is_credit_note:
            data = self.request(
                "PUT",
                "/CreditNotes",
                tenant_id,
                json_body={"CreditNotes": [payload]},
                idempotency_key=idempotency_key,
            ).json()
            credit_id: str = data["CreditNotes"][0]["CreditNoteID"]
            return credit_id
        data = self.request(
            "PUT", "/Invoices", tenant_id, json_body={"Invoices": [payload]}, idempotency_key=idempotency_key
        ).json()
        invoice_id: str = data["Invoices"][0]["InvoiceID"]
        return invoice_id

    def attach_file(
        self,
        tenant_id: str,
        doc_type: XeroDocumentType,
        xero_id: str,
        filename: str,
        content: bytes,
        content_type: str = "application/pdf",
    ) -> None:
        endpoint = "/CreditNotes" if doc_type.is_credit_note else "/Invoices"
        self.request(
            "PUT",
            f"{endpoint}/{xero_id}/Attachments/{quote(filename)}",
            tenant_id,
            content=content,
            content_type=content_type,
            idempotency_key=f"att-{xero_id}-{filename}"[:128],
        )

    # -- preflight --

    def tax_types(self, tenant_id: str) -> set[str]:
        data = self.request("GET", "/TaxRates", tenant_id).json()
        return {r["TaxType"] for r in data.get("TaxRates", []) if r.get("Status") == "ACTIVE"}

    def account_codes(self, tenant_id: str) -> set[str]:
        data = self.request("GET", "/Accounts", tenant_id).json()
        return {a["Code"] for a in data.get("Accounts", []) if a.get("Code") and a.get("Status") == "ACTIVE"}

    def currencies(self, tenant_id: str) -> set[str]:
        data = self.request("GET", "/Currencies", tenant_id).json()
        return {c["Code"] for c in data.get("Currencies", [])}


def _retry_after(response: httpx.Response, daily: bool) -> float:
    header = response.headers.get("Retry-After")
    try:
        seconds = float(header) if header else 60.0
    except ValueError:
        seconds = 60.0
    # The daily limit resets in hours: report it as a long wait so the retry policy defers it.
    return max(seconds, 3600.0) if daily else seconds
