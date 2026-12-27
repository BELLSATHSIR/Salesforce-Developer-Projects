"""Salesforce REST API client: SOQL, CRUD, upsert, sObject Collections, describe and limits."""
from __future__ import annotations

import json as jsonlib
import logging
import random
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Sequence
from urllib.parse import quote
from uuid import UUID

import requests

from ._version import __version__
from .auth import Authenticator, build_authenticator
from .config import DEFAULT_API_VERSION, Settings
from .exceptions import (
    SalesforceAuthError,
    SalesforceError,
    SalesforceMalformedQuery,
    SalesforceNotFound,
    SalesforceRateLimitError,
)
from .utils import chunked

if TYPE_CHECKING:  # pragma: no cover
    from .bulk import BulkClient

log = logging.getLogger("sf_integration")

RETRY_STATUSES = {429, 500, 502, 503, 504}
IDEMPOTENT_METHODS = {"GET", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS"}
COLLECTION_LIMIT = 200  # records per sObject Collections request

_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_RECORD_ID = re.compile(r"^[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?$")
_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_SOQL_ESCAPES = {
    "\\": "\\\\", "'": "\\'", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f",
}


# ---------------------------------------------------------------------------------------------
# SOQL helpers
# ---------------------------------------------------------------------------------------------
def soql_escape(text: str) -> str:
    """Escape ``text`` for use inside a single-quoted SOQL string literal."""
    return "".join(_SOQL_ESCAPES.get(ch, ch) for ch in text)


def soql_literal(value: Any) -> str:
    """Render a Python value as a SOQL literal. Strings are quoted and escaped, lists become ``(a, b)``."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (list, tuple, set, frozenset)):
        return "(" + ", ".join(soql_literal(v) for v in value) + ")"
    return "'" + soql_escape(str(value)) + "'"


def soql(template: str, **params: Any) -> str:
    """Fill ``{name}`` placeholders with safely escaped literals (protects against SOQL injection).

    >>> soql("SELECT Id FROM Account WHERE Name = {name}", name="O'Brien")
    "SELECT Id FROM Account WHERE Name = 'O\\\\'Brien'"
    """

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in params:
            raise KeyError(f"soql(): no value supplied for {{{name}}}")
        return soql_literal(params[name])

    return _PLACEHOLDER.sub(replace, template)


# ---------------------------------------------------------------------------------------------
# internals
# ---------------------------------------------------------------------------------------------
def _identifier(name: str) -> str:
    if not _IDENTIFIER.match(name or ""):
        raise ValueError(f"Invalid Salesforce object or field name: {name!r}")
    return name


def _record_id(value: str) -> str:
    if not _RECORD_ID.match(value or ""):
        raise ValueError(f"Invalid Salesforce record Id: {value!r}")
    return value


def _normalize_version(value: str) -> str:
    text = str(value).strip().lstrip("vV")
    if text.lower() == "latest":
        return "latest"
    if re.fullmatch(r"\d+", text):
        text += ".0"
    if not re.fullmatch(r"\d+\.\d+", text):
        raise ValueError(f"Invalid API version {value!r}; use something like '67.0' or 'latest'")
    return text


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _parse_body(resp: requests.Response) -> Any:
    if resp.status_code == 204 or not resp.content:
        return None
    if "json" in resp.headers.get("Content-Type", ""):
        return resp.json()
    return resp.text


def error_from_response(resp: requests.Response) -> SalesforceError:
    """Translate an HTTP error response into the matching exception."""
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, list):
        errors = [e for e in body if isinstance(e, dict)]
    elif isinstance(body, dict):
        if "error" in body:  # OAuth style: {"error": ..., "error_description": ...}
            errors = [{"errorCode": body.get("error"), "message": body.get("error_description") or ""}]
        else:
            errors = [body]
    else:
        errors = []
    message = (
        "; ".join(str(e["message"]) for e in errors if e.get("message"))
        or (resp.text or "").strip()[:300]
        or resp.reason
        or "Salesforce request failed"
    )
    code = next((e.get("errorCode") for e in errors if e.get("errorCode")), None)
    details = {"status_code": resp.status_code, "errors": errors, "url": resp.url}
    if resp.status_code == 401 or code == "INVALID_SESSION_ID":
        return SalesforceAuthError(message, **details)
    if resp.status_code == 429 or code == "REQUEST_LIMIT_EXCEEDED":
        return SalesforceRateLimitError(message, **details)
    if code == "MALFORMED_QUERY":
        return SalesforceMalformedQuery(message, **details)
    if resp.status_code == 404:
        return SalesforceNotFound(message, **details)
    return SalesforceError(message, **details)


@dataclass
class UpsertResult:
    """Outcome of :meth:`SalesforceClient.upsert`. Salesforce only returns the Id when a record is created."""

    id: str | None
    created: bool


# ---------------------------------------------------------------------------------------------
# client
# ---------------------------------------------------------------------------------------------
class SalesforceClient:
    """Dependable wrapper over the Salesforce REST API.

    * logs in lazily and transparently re-authenticates once when a session expires (HTTP 401)
    * retries 429/5xx responses and network errors with exponential back-off (``Retry-After`` honoured);
      POST requests are only retried on 429/503 so records are never created twice by accident
    * raises typed exceptions (:mod:`sf_integration.exceptions`) carrying Salesforce's error details
    """

    def __init__(
        self,
        auth: Authenticator,
        *,
        api_version: str = DEFAULT_API_VERSION,
        timeout: float = 30.0,
        max_retries: int = 3,
        backoff: float = 0.5,
        session: requests.Session | None = None,
    ) -> None:
        self.auth = auth
        self._api_version = _normalize_version(api_version)
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff = backoff
        self.session = session or requests.Session()
        self.session.headers.update(
            {"User-Agent": f"sf-integration/{__version__}", "Sforce-Call-Options": "client=sf-integration"}
        )
        self._bulk: BulkClient | None = None

    # -- construction --------------------------------------------------------------------------
    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "SalesforceClient":
        settings = settings or Settings.from_env()
        return cls(
            build_authenticator(settings),
            api_version=settings.api_version,
            timeout=settings.timeout,
            max_retries=settings.max_retries,
        )

    @classmethod
    def from_env(cls) -> "SalesforceClient":
        """Build a client from ``SF_*`` environment variables (and a ``.env`` file if present)."""
        return cls.from_settings(Settings.from_env())

    def close(self) -> None:
        self.session.close()
        self.auth.session.close()

    def __enter__(self) -> "SalesforceClient":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # -- low level -----------------------------------------------------------------------------
    @property
    def api_version(self) -> str:
        """The REST API version in use; ``"latest"`` is resolved against the org on first use."""
        if self._api_version == "latest":
            versions = self.request("GET", "/services/data/")
            self._api_version = max((v["version"] for v in versions), key=float)
        return self._api_version

    def _url(self, path: str, instance_url: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        if path.startswith("/services/"):
            return instance_url + path
        if not path.startswith("/"):
            path = "/" + path
        return f"{instance_url}/services/data/v{self.api_version}{path}"

    def _pause(self, attempt: int, retry_after: str | None = None) -> None:
        delay: float | None = None
        if retry_after:
            try:
                delay = min(float(retry_after), 60.0)
            except ValueError:
                delay = None
        if delay is None:
            delay = min(self.backoff * (2 ** attempt) * random.uniform(0.75, 1.25), 60.0)
        time.sleep(delay)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        data: bytes | str | None = None,
        headers: Mapping[str, str] | None = None,
        raw: bool = False,
    ) -> Any:
        """Call any REST endpoint.

        ``path`` is relative to ``/services/data/vXX.X`` (e.g. ``/sobjects/Account``) or an absolute
        ``/services/...`` path such as a ``nextRecordsUrl``. Returns parsed JSON (``None`` for 204),
        or the :class:`requests.Response` when ``raw=True``.
        """
        method = method.upper()
        body: bytes | str | None = data
        extra = dict(headers or {})
        if json is not None:
            body = jsonlib.dumps(json, default=_json_default).encode("utf-8")
            extra.setdefault("Content-Type", "application/json")

        attempt = 0
        reauthenticated = False
        while True:
            token = self.auth.get_token()
            url = self._url(path, token.instance_url)
            hdrs = {"Authorization": f"{token.token_type} {token.access_token}", "Accept": "application/json", **extra}
            try:
                resp = self.session.request(method, url, params=params, data=body, headers=hdrs, timeout=self.timeout)
            except requests.RequestException as exc:
                safe_to_retry = method in IDEMPOTENT_METHODS or isinstance(exc, requests.ConnectTimeout)
                if safe_to_retry and attempt < self.max_retries:
                    log.warning("%s %s failed (%s); retrying", method, url, exc)
                    self._pause(attempt)
                    attempt += 1
                    continue
                raise SalesforceError(f"Network error calling {url}: {exc}", url=url) from exc

            log.debug("%s %s -> %s", method, url, resp.status_code)
            if resp.status_code == 401 and not reauthenticated:
                reauthenticated = True  # session expired: log in again, once
                self.auth.invalidate()
                continue
            retryable = resp.status_code in RETRY_STATUSES and (
                method in IDEMPOTENT_METHODS or resp.status_code in (429, 503)
            )
            if retryable and attempt < self.max_retries:
                log.warning("%s %s -> %s; retrying", method, url, resp.status_code)
                self._pause(attempt, resp.headers.get("Retry-After"))
                attempt += 1
                continue
            if resp.status_code >= 400:
                raise error_from_response(resp)
            return resp if raw else _parse_body(resp)

    # -- queries -------------------------------------------------------------------------------
    def query(self, soql_text: str, *, batch_size: int | None = None) -> Iterator[dict[str, Any]]:
        """Run a SOQL query and iterate over *all* matching records, following pagination.

        The first request is sent immediately, so syntax errors raise here rather than during iteration.
        Build statements containing user input with :func:`soql` to avoid injection.
        """
        headers = {"Sforce-Query-Options": f"batchSize={batch_size}"} if batch_size else None
        first = self.request("GET", "/query", params={"q": soql_text}, headers=headers)
        return self._iter_pages(first)

    def _iter_pages(self, page: dict[str, Any]) -> Iterator[dict[str, Any]]:
        while True:
            yield from page.get("records", [])
            next_url = page.get("nextRecordsUrl")
            if page.get("done", True) or not next_url:
                return
            page = self.request("GET", next_url)

    def query_all(self, soql_text: str, *, batch_size: int | None = None) -> list[dict[str, Any]]:
        """Like :meth:`query` but returns a list."""
        return list(self.query(soql_text, batch_size=batch_size))

    def query_one(self, soql_text: str) -> dict[str, Any] | None:
        """Return the first matching record, or ``None``."""
        return next(iter(self.query(soql_text)), None)

    def count(self, sobject: str, where: str | None = None) -> int:
        """``SELECT COUNT() FROM <sobject> [WHERE ...]``. Build ``where`` with :func:`soql` if it has user input."""
        text = f"SELECT COUNT() FROM {_identifier(sobject)}" + (f" WHERE {where}" if where else "")
        return int(self.request("GET", "/query", params={"q": text})["totalSize"])

    # -- single records ------------------------------------------------------------------------
    def create(self, sobject: str, data: Mapping[str, Any]) -> str:
        """Create a record and return its Id."""
        return self.request("POST", f"/sobjects/{_identifier(sobject)}", json=dict(data))["id"]

    def get(self, sobject: str, record_id: str, fields: Sequence[str] | None = None) -> dict[str, Any]:
        """Fetch one record by Id, optionally limited to ``fields``."""
        params = {"fields": ",".join(fields)} if fields else None
        return self.request("GET", f"/sobjects/{_identifier(sobject)}/{_record_id(record_id)}", params=params)

    def update(self, sobject: str, record_id: str, data: Mapping[str, Any]) -> None:
        """Update fields on a record (PATCH)."""
        self.request("PATCH", f"/sobjects/{_identifier(sobject)}/{_record_id(record_id)}", json=dict(data))

    def delete(self, sobject: str, record_id: str) -> None:
        self.request("DELETE", f"/sobjects/{_identifier(sobject)}/{_record_id(record_id)}")

    def upsert(
        self, sobject: str, external_id_field: str, external_id: Any, data: Mapping[str, Any]
    ) -> UpsertResult:
        """Create or update the record whose ``external_id_field`` equals ``external_id``.

        The external Id field is removed from the body (Salesforce takes it from the URL). Salesforce answers
        201 with the new Id on create and 204 on update, so ``UpsertResult.id`` is ``None`` for updates.
        """
        body = {k: v for k, v in dict(data).items() if k != external_id_field}
        path = (
            f"/sobjects/{_identifier(sobject)}/{_identifier(external_id_field)}/"
            f"{quote(str(external_id), safe='')}"
        )
        resp = self.request("PATCH", path, json=body, raw=True)
        if resp.status_code == 201:
            return UpsertResult(id=resp.json().get("id"), created=True)
        return UpsertResult(id=None, created=False)

    # -- sObject Collections (up to 200 records per call) -----------------------------------------
    def create_many(
        self, sobject: str, records: Sequence[Mapping[str, Any]], *, all_or_none: bool = False
    ) -> list[dict[str, Any]]:
        """Create many records. Returns one result per record: ``{"id", "success", "errors"}``.

        Sent in chunks of 200; ``all_or_none`` applies within each chunk.
        """
        _identifier(sobject)
        results: list[dict[str, Any]] = []
        for chunk in chunked(list(records), COLLECTION_LIMIT):
            payload = {
                "allOrNone": all_or_none,
                "records": [{"attributes": {"type": sobject}, **dict(r)} for r in chunk],
            }
            results.extend(self.request("POST", "/composite/sobjects", json=payload))
        return results

    def update_many(
        self, sobject: str, records: Sequence[Mapping[str, Any]], *, all_or_none: bool = False
    ) -> list[dict[str, Any]]:
        """Update many records; every record must contain its ``Id``."""
        _identifier(sobject)
        results: list[dict[str, Any]] = []
        for chunk in chunked(list(records), COLLECTION_LIMIT):
            prepared = []
            for rec in chunk:
                fields = dict(rec)
                rec_id = fields.pop("Id", None) or fields.pop("id", None)
                if not rec_id:
                    raise ValueError("update_many() needs an 'Id' in every record")
                prepared.append({"attributes": {"type": sobject}, "id": _record_id(rec_id), **fields})
            results.extend(self.request("PATCH", "/composite/sobjects", json={"allOrNone": all_or_none, "records": prepared}))
        return results

    def delete_many(self, ids: Sequence[str], *, all_or_none: bool = False) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for chunk in chunked([_record_id(i) for i in ids], COLLECTION_LIMIT):
            params = {"ids": ",".join(chunk), "allOrNone": str(all_or_none).lower()}
            results.extend(self.request("DELETE", "/composite/sobjects", params=params))
        return results

    # -- metadata & limits ---------------------------------------------------------------------
    def describe(self, sobject: str) -> dict[str, Any]:
        """Full metadata for an object (fields, types, picklists, ...)."""
        return self.request("GET", f"/sobjects/{_identifier(sobject)}/describe")

    def list_objects(self) -> list[dict[str, Any]]:
        return self.request("GET", "/sobjects")["sobjects"]

    def limits(self) -> dict[str, Any]:
        """Org limits such as ``DailyApiRequests`` (``Max`` / ``Remaining``)."""
        return self.request("GET", "/limits")

    def versions(self) -> list[dict[str, Any]]:
        """API versions the org supports."""
        return self.request("GET", "/services/data/")

    # -- bulk ----------------------------------------------------------------------------------
    @property
    def bulk(self) -> "BulkClient":
        """Bulk API 2.0 helper bound to this client."""
        if self._bulk is None:
            from .bulk import BulkClient

            self._bulk = BulkClient(self)
        return self._bulk
