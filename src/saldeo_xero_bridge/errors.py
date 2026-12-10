"""Error hierarchy. The split between transient and permanent errors drives the failover logic."""

from __future__ import annotations


class BridgeError(Exception):
    """Base class for all errors raised by the bridge."""


class ConfigError(BridgeError):
    """The configuration is invalid. Nothing is synchronised until it is fixed."""


class ValidationError(BridgeError):
    """A document cannot be mapped safely (unknown VAT rate, totals do not add up, ...).

    The document is parked for a human; retrying without changing data or config will not help.
    """


class ApiError(BridgeError):
    """An API call failed."""

    def __init__(self, service: str, message: str, status_code: int | None = None, retry_after: float | None = None):
        super().__init__(f"{service}: {message}")
        self.service = service
        self.status_code = status_code
        self.retry_after = retry_after


class TransientApiError(ApiError):
    """Temporary failure (timeout, connection reset, 429, 5xx). Safe to retry."""


class PermanentApiError(ApiError):
    """Request rejected (4xx validation error, not found). Retrying the same request will not help."""


class AuthError(PermanentApiError):
    """Credentials are invalid or expired and could not be refreshed. Stops the whole run."""


class CircuitOpenError(BridgeError):
    """Too many consecutive transient failures; the service is considered down for this run."""

    def __init__(self, service: str, failures: int):
        super().__init__(f"{service} looks unavailable after {failures} consecutive failures; stopping this run.")
        self.service = service


class LockError(BridgeError):
    """Another run is already in progress."""
