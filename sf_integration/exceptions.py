"""Exceptions raised by sf_integration."""
from __future__ import annotations

from typing import Any


class SalesforceError(Exception):
    """Base class for every error raised by this package.

    ``errors`` holds the error objects Salesforce returned
    (``errorCode`` / ``statusCode``, ``message``, ``fields``).
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        errors: list[dict[str, Any]] | None = None,
        url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.errors = errors or []
        self.url = url

    @property
    def error_code(self) -> str | None:
        for err in self.errors:
            code = err.get("errorCode") or err.get("statusCode")
            if code:
                return str(code)
        return None

    def __str__(self) -> str:
        bits = [f"HTTP {self.status_code}" if self.status_code else "", self.error_code or ""]
        details = ", ".join(b for b in bits if b)
        return f"{self.message} [{details}]" if details else self.message


class SalesforceConfigError(SalesforceError):
    """Missing or invalid configuration (environment variables, key files, ...)."""


class SalesforceAuthError(SalesforceError):
    """Login failed, or the session is invalid and could not be renewed."""


class SalesforceNotFound(SalesforceError):
    """The record or resource does not exist (HTTP 404)."""


class SalesforceMalformedQuery(SalesforceError):
    """The SOQL statement could not be parsed (MALFORMED_QUERY)."""


class SalesforceRateLimitError(SalesforceError):
    """API request limits were exceeded (HTTP 429 or REQUEST_LIMIT_EXCEEDED)."""


class SalesforceBulkError(SalesforceError):
    """A Bulk API 2.0 job failed, was aborted or timed out."""
