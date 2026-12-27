"""In-memory imitation of a Salesforce org: OAuth 2.0, REST API, sObject Collections and Bulk API 2.0.

It lets you run, demo and test the integration without a Salesforce account. It is deliberately small:
it implements the behaviour this project relies on, not the whole platform.

    python -m mock_salesforce            # serves http://127.0.0.1:8080
"""
from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import random
import re
import secrets
import string
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from . import soql as soql_engine
from .soql import SoqlError

API_VERSIONS = [f"{v}.0" for v in range(58, 69)]  # 58.0 ... 68.0
JWT_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
READ_ONLY = {"Id", "IsDeleted", "CreatedDate", "LastModifiedDate", "SystemModstamp"}
COMPUTED_NAME = {"Contact", "Lead"}  # Name = FirstName + LastName
STD_FIELDS: dict[str, tuple[str, int]] = {
    "Id": ("id", 18),
    "IsDeleted": ("boolean", 0),
    "CreatedDate": ("datetime", 0),
    "LastModifiedDate": ("datetime", 0),
    "SystemModstamp": ("datetime", 0),
}
_EXT = ("string", 50)
SOBJECTS: dict[str, dict[str, Any]] = {
    "Account": {
        "prefix": "001",
        "required": ["Name"],
        "fields": {
            "Name": ("string", 255), "Industry": ("picklist", 40), "Type": ("picklist", 40),
            "Phone": ("phone", 40), "Website": ("url", 255), "BillingCity": ("string", 40),
            "BillingCountry": ("string", 80), "AnnualRevenue": ("currency", 18),
            "NumberOfEmployees": ("int", 8), "Description": ("textarea", 32000), "External_Id__c": _EXT,
        },
    },
    "Contact": {
        "prefix": "003",
        "required": ["LastName"],
        "fields": {
            "FirstName": ("string", 40), "LastName": ("string", 80), "Name": ("string", 121),
            "Email": ("email", 80), "Phone": ("phone", 40), "Title": ("string", 128),
            "AccountId": ("reference", 18), "External_Id__c": _EXT,
        },
    },
    "Lead": {
        "prefix": "00Q",
        "required": ["LastName", "Company"],
        "fields": {
            "FirstName": ("string", 40), "LastName": ("string", 80), "Name": ("string", 121),
            "Company": ("string", 255), "Email": ("email", 80), "Phone": ("phone", 40),
            "Status": ("picklist", 40), "LeadSource": ("picklist", 40), "External_Id__c": _EXT,
        },
    },
    "Opportunity": {
        "prefix": "006",
        "required": ["Name", "StageName", "CloseDate"],
        "fields": {
            "Name": ("string", 120), "StageName": ("picklist", 40), "CloseDate": ("date", 0),
            "Amount": ("currency", 18), "AccountId": ("reference", 18), "External_Id__c": _EXT,
        },
    },
}
SOBJECT_LOOKUP = {name.lower(): name for name in SOBJECTS}
PREFIXES = {meta["prefix"]: name for name, meta in SOBJECTS.items()}
_DEFAULT_ERRORS = {
    429: ("REQUEST_LIMIT_EXCEEDED", "Too many requests"),
    500: ("UNKNOWN_EXCEPTION", "An unexpected error occurred"),
    502: ("BAD_GATEWAY", "Bad gateway"),
    503: ("SERVER_UNAVAILABLE", "Server unavailable"),
    504: ("GATEWAY_TIMEOUT", "Gateway timeout"),
}


@lru_cache(maxsize=None)
def all_fields(sobject: str) -> dict[str, tuple[str, int]]:
    return {**STD_FIELDS, **SOBJECTS[sobject]["fields"]}


@lru_cache(maxsize=None)
def field_map(sobject: str) -> dict[str, str]:
    return {name.lower(): name for name in all_fields(sobject)}


_ALNUM = string.ascii_letters + string.digits
_CHECK = "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"


def make_id(prefix: str) -> str:
    """An 18-character Salesforce-style Id (15 characters plus the real case-safety suffix)."""
    body = prefix + "".join(random.choices(_ALNUM, k=12))
    suffix = "".join(
        _CHECK[sum(1 << i for i, ch in enumerate(body[n:n + 5]) if ch.isupper())] for n in range(0, 15, 5)
    )
    return body + suffix


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def coerce(sobject: str, name: str, value: Any) -> Any:
    if value in (None, ""):
        return None
    ftype = all_fields(sobject)[name][0]
    try:
        if ftype == "int":
            return int(float(value))
        if ftype in ("currency", "double", "percent"):
            return float(value)
        if ftype == "boolean":
            return value if isinstance(value, bool) else str(value).strip().lower() in ("true", "1", "yes")
    except (TypeError, ValueError):
        raise ApiError(
            400, "INVALID_TYPE_ON_FIELD_IN_RECORD", f"{name}: value not of required type: {value}", [name]
        ) from None
    return value if isinstance(value, (str, int, float, bool)) else str(value)


def _sort_key(value: Any) -> tuple[bool, Any]:
    if isinstance(value, str):
        value = value.lower()
    return (value is not None, "" if value is None else value)  # nulls first when ascending, like SOQL


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _csv_text(header: list[str], rows: list[Any]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, quoting=csv.QUOTE_ALL, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow([row.get(h, "") for h in header] if isinstance(row, dict) else row)
    return buffer.getvalue()


# ---------------------------------------------------------------------------------------------
# HTTP plumbing
# ---------------------------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(
        self, status: int, code: str, message: str, fields: list[str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.fields = fields or []
        self.headers = headers or {}

    def body(self) -> list[dict[str, Any]]:
        error: dict[str, Any] = {"message": self.message, "errorCode": self.code}
        if self.fields:
            error["fields"] = self.fields
        return [error]


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, str]
    headers: Any
    body: bytes
    base_url: str
    state: "OrgState"
    version: str = ""

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8") or "null")
        except ValueError as exc:
            raise ApiError(400, "JSON_PARSER_ERROR", f"Malformed JSON body: {exc}") from None

    def form(self) -> dict[str, str]:
        return {k: v[0] for k, v in parse_qs(self.body.decode("utf-8"), keep_blank_values=True).items()}


@dataclass
class Response:
    status: int = 200
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    content_type: str = "application/json;charset=UTF-8"

    def encode(self) -> bytes:
        if self.body is None:
            return b""
        if isinstance(self.body, bytes):
            return self.body
        if isinstance(self.body, str):
            return self.body.encode("utf-8")
        return json.dumps(self.body).encode("utf-8")


def _as_dict(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ApiError(400, "JSON_PARSER_ERROR", "Expected a JSON object in the request body")
    return body


# ---------------------------------------------------------------------------------------------
# org state
# ---------------------------------------------------------------------------------------------
class OrgState:
    client_id = "mock-client-id"
    client_secret = "mock-client-secret"
    username = "demo@example.com"
    password = "demo-password"
    security_token = "MOCKTOKEN"
    refresh_token = "mock-refresh-token"
    org_id = "00D000000000001AAA"
    user_id = "005000000000001AAA"
    versions = API_VERSIONS
    page_size = 2000

    def __init__(self, seed: bool = True) -> None:
        self.seeded = seed
        self.lock = threading.RLock()
        self.reset()

    # -- lifecycle & test hooks -----------------------------------------------------------------
    def reset(self) -> None:
        with self.lock:
            self.data: dict[str, dict[str, dict[str, Any]]] = {name: {} for name in SOBJECTS}
            self.tokens: set[str] = set()
            self.cursors: dict[str, tuple[list[dict[str, Any]], int]] = {}
            self.jobs: dict[str, dict[str, Any]] = {}
            self.failures: deque[tuple[int, str | None, str | None]] = deque()
            self.api_calls = 0
            self.token_requests = 0
            self.request_log: list[tuple[str, str]] = []
            if self.seeded:
                self.seed()

    def expire_tokens(self) -> None:
        """Invalidate every issued access token (simulates a session timeout)."""
        self.tokens.clear()

    def fail_next(self, status: int = 503, count: int = 1, code: str | None = None, message: str | None = None) -> None:
        """Make the next ``count`` authenticated API calls fail with ``status``."""
        for _ in range(count):
            self.failures.append((status, code, message))

    def issue_token(self) -> str:
        token = f"00D{secrets.token_hex(4)}!{secrets.token_urlsafe(32)}"
        self.tokens.add(token)
        self.token_requests += 1
        return token

    def authenticate(self, header: str | None) -> None:
        scheme, _, token = (header or "").partition(" ")
        if scheme.lower() != "bearer" or token not in self.tokens:
            raise ApiError(401, "INVALID_SESSION_ID", "Session expired or invalid")

    # -- objects & records ----------------------------------------------------------------------
    def require_sobject(self, name: str) -> str:
        found = SOBJECT_LOOKUP.get((name or "").lower())
        if found is None:
            raise ApiError(404, "NOT_FOUND", "The requested resource does not exist")
        return found

    def _prepare(self, sobject: str, payload: dict[str, Any]) -> dict[str, Any]:
        fmap = field_map(sobject)
        prepared: dict[str, Any] = {}
        for key, value in payload.items():
            if key == "attributes":
                continue
            name = fmap.get(str(key).lower())
            if name is None:
                raise ApiError(400, "INVALID_FIELD", f"No such column '{key}' on sobject of type {sobject}")
            if name in READ_ONLY or (name == "Name" and sobject in COMPUTED_NAME):
                raise ApiError(
                    400, "INVALID_FIELD_FOR_INSERT_UPDATE",
                    f"Unable to create/update fields: {name}. Please check the security settings of this "
                    "field and verify that it is read-only for you.", [name],
                )
            value = coerce(sobject, name, value)
            if value and all_fields(sobject)[name][0] == "reference" and value not in self.data["Account"]:
                raise ApiError(400, "INVALID_CROSS_REFERENCE_KEY", "invalid cross reference id", [name])
            prepared[name] = value
        return prepared

    @staticmethod
    def _set_name(sobject: str, rec: dict[str, Any]) -> None:
        if sobject in COMPUTED_NAME:
            rec["Name"] = " ".join(p for p in (rec.get("FirstName"), rec.get("LastName")) if p)

    def plan_create(self, sobject: str, payload: dict[str, Any]) -> Callable[[], dict[str, Any]]:
        """Validate now, return a callable that performs the insert (so all-or-none can pre-validate)."""
        fields = self._prepare(sobject, payload)
        missing = [f for f in SOBJECTS[sobject]["required"] if fields.get(f) in (None, "")]
        if missing:
            raise ApiError(400, "REQUIRED_FIELD_MISSING", f"Required fields are missing: [{', '.join(missing)}]", missing)

        def apply() -> dict[str, Any]:
            now = now_iso()
            rec: dict[str, Any] = {name: None for name in all_fields(sobject)}
            rec.update(Id=make_id(SOBJECTS[sobject]["prefix"]), IsDeleted=False,
                       CreatedDate=now, LastModifiedDate=now, SystemModstamp=now)
            rec.update(fields)
            self._set_name(sobject, rec)
            self.data[sobject][rec["Id"]] = rec
            return rec

        return apply

    def plan_update(self, sobject: str, rec_id: str, payload: dict[str, Any]) -> Callable[[], dict[str, Any]]:
        rec = self.data[sobject].get(rec_id)
        if rec is None:
            raise ApiError(404, "ENTITY_IS_DELETED", "entity is deleted")
        fields = self._prepare(sobject, payload)
        empty = [f for f in SOBJECTS[sobject]["required"] if f in fields and fields[f] in (None, "")]
        if empty:
            raise ApiError(400, "REQUIRED_FIELD_MISSING", f"Required fields are missing: [{', '.join(empty)}]", empty)

        def apply() -> dict[str, Any]:
            rec.update(fields)
            rec["LastModifiedDate"] = rec["SystemModstamp"] = now_iso()
            self._set_name(sobject, rec)
            return rec

        return apply

    def plan_delete(self, sobject: str, rec_id: str) -> Callable[[], dict[str, Any]]:
        rec = self.data[sobject].get(rec_id)
        if rec is None:
            raise ApiError(404, "ENTITY_IS_DELETED", "entity is deleted")

        def apply() -> dict[str, Any]:
            return self.data[sobject].pop(rec_id)

        return apply

    def find_by_field(self, sobject: str, name: str, value: Any) -> dict[str, Any] | None:
        canonical = field_map(sobject).get(name.lower())
        if canonical != "External_Id__c":
            raise ApiError(404, "NOT_FOUND", f"Provided external ID field does not exist or is not accessible: {name}")
        for rec in self.data[sobject].values():
            if rec.get(canonical) is not None and str(rec[canonical]) == str(value):
                return rec
        return None

    # -- SOQL -----------------------------------------------------------------------------------
    def _parent(self, sobject: str, rec: dict[str, Any], rel: str) -> tuple[str, dict[str, Any] | None]:
        parent_type = SOBJECT_LOOKUP.get(rel.lower())
        lookup = f"{parent_type}Id" if parent_type else None
        if not parent_type or lookup not in all_fields(sobject):
            raise SoqlError(f"Didn't understand relationship '{rel}' in field path.", "INVALID_FIELD")
        return parent_type, self.data[parent_type].get(rec.get(lookup))

    def validate_path(self, sobject: str, path: str) -> None:
        head, _, rest = path.partition(".")
        if not rest:
            if head.lower() not in field_map(sobject):
                raise SoqlError(
                    f"No such column '{head}' on entity '{sobject}'. If you are attempting to use a custom field, "
                    "be sure to append '__c' after the custom field name.", "INVALID_FIELD",
                )
            return
        parent_type, _ = self._parent(sobject, {}, head)
        self.validate_path(parent_type, rest)

    def value(self, sobject: str, rec: dict[str, Any], path: str) -> Any:
        head, _, rest = path.partition(".")
        if not rest:
            return rec.get(field_map(sobject)[head.lower()])
        parent_type, parent = self._parent(sobject, rec, head)
        return None if parent is None else self.value(parent_type, parent, rest)

    def _project(self, out: dict[str, Any], sobject: str, rec: dict[str, Any], path: str, version: str) -> None:
        head, _, rest = path.partition(".")
        if not rest:
            canonical = field_map(sobject)[head.lower()]
            out[canonical] = rec.get(canonical)
            return
        parent_type, parent = self._parent(sobject, rec, head)
        if parent is None:
            out[parent_type] = None
            return
        node = out.get(parent_type)
        if node is None:
            node = out[parent_type] = {"attributes": {
                "type": parent_type, "url": f"/services/data/v{version}/sobjects/{parent_type}/{parent['Id']}"}}
        self._project(node, parent_type, parent, rest, version)

    def record_json(self, sobject: str, rec: dict[str, Any], paths: list[str], version: str) -> dict[str, Any]:
        out: dict[str, Any] = {"attributes": {
            "type": sobject, "url": f"/services/data/v{version}/sobjects/{sobject}/{rec['Id']}"}}
        for path in paths:
            self._project(out, sobject, rec, path, version)
        return out

    def run_query(self, text: str) -> tuple[soql_engine.Query, str, list[dict[str, Any]]]:
        query = soql_engine.parse(text)
        sobject = SOBJECT_LOOKUP.get(query.sobject.lower())
        if sobject is None:
            raise ApiError(400, "INVALID_TYPE", f"sObject type '{query.sobject}' is not supported.")
        for path in [*query.fields, *(p for p, _ in query.order_by), *soql_engine.fields_in(query.where)]:
            self.validate_path(sobject, path)
        rows = list(self.data[sobject].values())
        if query.where is not None:
            rows = [r for r in rows if soql_engine.evaluate(query.where, lambda p, r=r: self.value(sobject, r, p))]
        for path, descending in reversed(query.order_by):
            rows.sort(key=lambda r, p=path: _sort_key(self.value(sobject, r, p)), reverse=descending)
        rows = rows[query.offset:]
        if query.limit is not None:
            rows = rows[: query.limit]
        return query, sobject, rows

    def describe(self, sobject: str) -> dict[str, Any]:
        meta = SOBJECTS[sobject]
        fields = []
        for name, (ftype, length) in all_fields(sobject).items():
            writable = name not in READ_ONLY and not (name == "Name" and sobject in COMPUTED_NAME)
            fields.append({
                "name": name,
                "label": re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name.replace("__c", "").replace("_", " ")).strip(),
                "type": ftype, "length": length,
                "nillable": name not in meta["required"] and name != "Id",
                "createable": writable, "updateable": writable,
                "externalId": name == "External_Id__c", "custom": name.endswith("__c"),
            })
        return {
            "name": sobject, "label": sobject, "labelPlural": f"{sobject}s", "keyPrefix": meta["prefix"],
            "custom": False, "queryable": True, "createable": True, "updateable": True, "deletable": True,
            "fields": fields,
        }

    # -- Bulk API 2.0 ---------------------------------------------------------------------------
    def new_job(self, kind: str, version: str, **extra: Any) -> dict[str, Any]:
        now = now_iso()
        job: dict[str, Any] = {
            "id": make_id("750"), "operation": "query", "object": None, "createdById": self.user_id,
            "createdDate": now, "systemModstamp": now, "state": "Open", "concurrencyMode": "Parallel",
            "contentType": "CSV", "apiVersion": float(version), "lineEnding": "LF", "columnDelimiter": "COMMA",
            "numberRecordsProcessed": 0, "numberRecordsFailed": 0, "retries": 0, "totalProcessingTime": 0,
        }
        job.update(extra)
        job["_kind"] = kind
        job["_processed"] = 0
        job["_failed"] = 0
        self.jobs[job["id"]] = job
        return job

    def process_ingest(self, job: dict[str, Any]) -> None:
        text = job.get("_csv")
        if not text:
            raise ApiError(400, "InvalidJob", "Job has no data: upload a CSV before closing the job")
        reader = csv.DictReader(io.StringIO(text, newline=""))
        columns = list(reader.fieldnames or [])
        ok: list[dict[str, str]] = []
        bad: list[dict[str, str]] = []
        for row in reader:
            original = {c: (row.get(c) or "") for c in columns}
            try:
                created, rec_id = self._ingest_row(job["object"], job["operation"], job.get("externalIdFieldName"), row)
                ok.append({"sf__Id": rec_id, "sf__Created": "true" if created else "false", **original})
            except ApiError as exc:
                bad.append({"sf__Id": "", "sf__Error": f"{exc.code}:{exc.message}:{','.join(exc.fields)} --", **original})
        job.update(_columns=columns, _ok=ok, _bad=bad, _processed=len(ok) + len(bad), _failed=len(bad))

    def _ingest_row(self, sobject: str, op: str, ext_field: str | None, row: dict[str, Any]) -> tuple[bool, str]:
        # Bulk API 2.0 semantics: an empty cell leaves the field untouched, #N/A sets it to null.
        payload = {k: (None if v == "#N/A" else v) for k, v in row.items() if k is not None and v not in ("", None)}
        if op == "insert":
            return True, self.plan_create(sobject, payload)()["Id"]
        if op in ("update", "delete", "hardDelete"):
            id_key = next((k for k in payload if k.lower() == "id"), None)
            if id_key is None:
                raise ApiError(400, "MISSING_ARGUMENT", "Id not specified in an update call")
            rec_id = str(payload.pop(id_key))
            (self.plan_update(sobject, rec_id, payload) if op == "update" else self.plan_delete(sobject, rec_id))()
            return False, rec_id
        key = next((k for k in payload if k.lower() == (ext_field or "").lower()), None)  # upsert
        if key is None:
            raise ApiError(400, "MISSING_ARGUMENT", f"External id field {ext_field} not specified in the row")
        existing = self.find_by_field(sobject, key, payload[key])
        if existing is not None:
            self.plan_update(sobject, existing["Id"], payload)()
            return False, existing["Id"]
        return True, self.plan_create(sobject, payload)()["Id"]

    @staticmethod
    def advance_job(job: dict[str, Any]) -> None:
        """Each status poll moves a job forward: UploadComplete -> InProgress -> JobComplete."""
        if job["state"] == "UploadComplete":
            job["state"] = "InProgress"
        elif job["state"] == "InProgress":
            job["state"] = "JobComplete"
            job["numberRecordsProcessed"] = job["_processed"]
            job["numberRecordsFailed"] = job["_failed"]

    # -- sample data ----------------------------------------------------------------------------
    def seed(self) -> None:
        def make(sobject: str, **fields: Any) -> dict[str, Any]:
            return self.plan_create(sobject, fields)()

        accounts: dict[str, str] = {}
        for name, industry, city, revenue, staff, ext in [
            ("Acme Corporation", "Manufacturing", "San Francisco", 12_500_000, 480, "ACME-001"),
            ("Globex Industries", "Technology", "Berlin", 98_000_000, 2300, "GLOBEX-001"),
            ("Initech Software", "Technology", "Austin", 4_300_000, 120, "INITECH-001"),
            ("Umbrella Health", "Healthcare", "Toronto", 56_000_000, 1500, "UMBRELLA-001"),
            ("Stark Logistics", "Transportation", "Singapore", 23_000_000, 760, "STARK-001"),
        ]:
            accounts[name] = make("Account", Name=name, Industry=industry, BillingCity=city,
                                  AnnualRevenue=revenue, NumberOfEmployees=staff, External_Id__c=ext)["Id"]
        for first, last, account, title in [
            ("Ada", "Lovelace", "Globex Industries", "CTO"),
            ("Alan", "Turing", "Globex Industries", "Research Lead"),
            ("Grace", "Hopper", "Acme Corporation", "VP Engineering"),
            ("Linus", "Torvalds", "Initech Software", "Principal Engineer"),
            ("Margaret", "Hamilton", "Umbrella Health", "Head of Safety"),
            ("Katherine", "Johnson", "Stark Logistics", "Analyst"),
        ]:
            make("Contact", FirstName=first, LastName=last, Title=title, AccountId=accounts[account],
                 Email=f"{first.lower()}@{account.split()[0].lower()}.example")
        for name, stage, amount, close, account in [
            ("Acme - Platform renewal", "Negotiation/Review", 250_000, "2027-03-31", "Acme Corporation"),
            ("Globex - Data lake", "Prospecting", 480_000, "2027-06-30", "Globex Industries"),
            ("Initech - Support plan", "Closed Won", 36_000, "2026-11-15", "Initech Software"),
            ("Umbrella - Compliance suite", "Proposal/Price Quote", 120_000, "2027-02-28", "Umbrella Health"),
        ]:
            make("Opportunity", Name=name, StageName=stage, Amount=amount, CloseDate=close, AccountId=accounts[account])
        make("Lead", FirstName="Edsger", LastName="Dijkstra", Company="Dijkstra Labs",
             Status="Open - Not Contacted", Email="edsger@dijkstra.example")
        make("Lead", FirstName="Barbara", LastName="Liskov", Company="Liskov Systems",
             Status="Working - Contacted", Email="barbara@liskov.example")


# ---------------------------------------------------------------------------------------------
# routing
# ---------------------------------------------------------------------------------------------
_ROUTES: list[tuple[str, re.Pattern[str], Callable[[Request, re.Match[str]], Response]]] = []
_ID = r"(?P<id>[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?)"


def rest(method: str, pattern: str) -> Callable[[Callable[..., Response]], Callable[..., Response]]:
    compiled = re.compile(pattern)

    def decorator(fn: Callable[..., Response]) -> Callable[..., Response]:
        _ROUTES.append((method, compiled, fn))
        return fn

    return decorator


def public_job(job: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in job.items() if not k.startswith("_")}


def _jwt_claims(assertion: str) -> dict[str, Any] | None:
    try:
        payload = assertion.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return claims if isinstance(claims, dict) else None
    except (IndexError, ValueError):
        return None


def handle_token(req: Request) -> Response:
    s = req.state
    form = req.form()
    grant = form.get("grant_type")

    def oauth_error(error: str, description: str) -> Response:
        return Response(400, {"error": error, "error_description": description})

    if grant == JWT_GRANT:
        claims = _jwt_claims(form.get("assertion", ""))
        if claims is None:
            return oauth_error("invalid_grant", "invalid assertion")
        if claims.get("iss") != s.client_id:
            return oauth_error("invalid_client_id", "client identifier invalid")
        if claims.get("sub") != s.username:
            return oauth_error("invalid_grant", "user hasn't approved this consumer")
        try:
            expires = float(claims.get("exp", 0))
        except (TypeError, ValueError):
            expires = 0.0
        if expires < time.time():
            return oauth_error("invalid_grant", "expired authorization code")
    elif grant in ("password", "refresh_token", "client_credentials"):
        if form.get("client_id") != s.client_id:
            return oauth_error("invalid_client_id", "client identifier invalid")
        secret = form.get("client_secret")
        if grant == "refresh_token":
            if secret not in (None, s.client_secret):
                return oauth_error("invalid_client", "invalid client credentials")
            if form.get("refresh_token") != s.refresh_token:
                return oauth_error("invalid_grant", "expired access/refresh token")
        else:
            if secret != s.client_secret:
                return oauth_error("invalid_client", "invalid client credentials")
            if grant == "password" and (
                form.get("username") != s.username
                or form.get("password") not in (s.password, s.password + s.security_token)
            ):
                return oauth_error("invalid_grant", "authentication failure")
    else:
        return oauth_error("unsupported_grant_type", "grant type not supported")

    return Response(200, {
        "access_token": s.issue_token(),
        "instance_url": req.base_url,
        "id": f"{req.base_url}/id/{s.org_id}/{s.user_id}",
        "token_type": "Bearer",
        "issued_at": str(int(time.time() * 1000)),
        "signature": "mock",
    })


def handle(req: Request) -> Response:
    path = req.path.rstrip("/") or "/"
    state = req.state
    if req.method == "POST" and path == "/services/oauth2/token":
        return handle_token(req)
    if req.method == "GET" and path == "/services/data":
        return Response(200, [{"label": f"Release {v}", "url": f"/services/data/v{v}", "version": v}
                              for v in state.versions])
    match = re.fullmatch(r"/services/data/v(\d+\.\d+)(/.*)?", path)
    if not match:
        raise ApiError(404, "NOT_FOUND", "The requested resource does not exist")
    req.version = match.group(1)
    rest_path = match.group(2) or "/"

    state.authenticate(req.headers.get("Authorization"))
    state.api_calls += 1
    state.request_log.append((req.method, path))
    if state.failures:
        status, code, message = state.failures.popleft()
        default_code, default_message = _DEFAULT_ERRORS.get(status, ("UNKNOWN_EXCEPTION", "Injected failure"))
        raise ApiError(status, code or default_code, message or default_message,
                       headers={"Retry-After": "0"} if status in (429, 503) else None)
    if req.version not in state.versions:
        raise ApiError(404, "NOT_FOUND", "The requested resource does not exist")
    for method, pattern, fn in _ROUTES:
        found = pattern.fullmatch(rest_path)
        if found and method == req.method:
            return fn(req, found)
    raise ApiError(404, "NOT_FOUND", "The requested resource does not exist")


# -- core REST ----------------------------------------------------------------------------------
@rest("GET", r"/")
def h_resources(req: Request, m: re.Match[str]) -> Response:
    base = f"/services/data/v{req.version}"
    return Response(200, {"sobjects": f"{base}/sobjects", "query": f"{base}/query", "limits": f"{base}/limits",
                          "composite": f"{base}/composite"})


@rest("GET", r"/limits")
def h_limits(req: Request, m: re.Match[str]) -> Response:
    used = req.state.api_calls
    return Response(200, {
        "DailyApiRequests": {"Max": 15000, "Remaining": max(0, 15000 - used)},
        "DailyBulkV2QueryJobs": {"Max": 10000, "Remaining": 10000},
        "DataStorageMB": {"Max": 5, "Remaining": 5},
    })


@rest("GET", r"/sobjects")
def h_sobjects(req: Request, m: re.Match[str]) -> Response:
    return Response(200, {"encoding": "UTF-8", "maxBatchSize": 200, "sobjects": [
        {"name": name, "label": name, "keyPrefix": meta["prefix"], "custom": False, "queryable": True,
         "createable": True, "updateable": True, "deletable": True} for name, meta in SOBJECTS.items()]})


@rest("GET", r"/sobjects/(?P<t>\w+)/describe")
def h_describe(req: Request, m: re.Match[str]) -> Response:
    return Response(200, req.state.describe(req.state.require_sobject(m["t"])))


@rest("POST", r"/sobjects/(?P<t>\w+)")
def h_create(req: Request, m: re.Match[str]) -> Response:
    s = req.state
    rec = s.plan_create(s.require_sobject(m["t"]), _as_dict(req.json()))()
    return Response(201, {"id": rec["Id"], "success": True, "errors": []})


@rest("GET", rf"/sobjects/(?P<t>\w+)/{_ID}")
def h_get(req: Request, m: re.Match[str]) -> Response:
    s = req.state
    sobject = s.require_sobject(m["t"])
    rec = s.data[sobject].get(m["id"])
    if rec is None:
        raise ApiError(404, "NOT_FOUND", "The requested resource does not exist")
    names = list(all_fields(sobject))
    if req.query.get("fields"):
        names = ["Id"]
        for requested in req.query["fields"].split(","):
            canonical = field_map(sobject).get(requested.strip().lower())
            if canonical is None:
                raise ApiError(400, "INVALID_FIELD", f"No such column '{requested.strip()}' on sobject of type {sobject}")
            if canonical not in names:
                names.append(canonical)
    body: dict[str, Any] = {"attributes": {
        "type": sobject, "url": f"/services/data/v{req.version}/sobjects/{sobject}/{rec['Id']}"}}
    body.update({n: rec.get(n) for n in names})
    return Response(200, body)


@rest("PATCH", rf"/sobjects/(?P<t>\w+)/{_ID}")
def h_update(req: Request, m: re.Match[str]) -> Response:
    s = req.state
    s.plan_update(s.require_sobject(m["t"]), m["id"], _as_dict(req.json()))()
    return Response(204)


@rest("DELETE", rf"/sobjects/(?P<t>\w+)/{_ID}")
def h_delete(req: Request, m: re.Match[str]) -> Response:
    s = req.state
    s.plan_delete(s.require_sobject(m["t"]), m["id"])()
    return Response(204)


@rest("PATCH", r"/sobjects/(?P<t>\w+)/(?P<field>\w+)/(?P<value>[^/]+)")
def h_upsert(req: Request, m: re.Match[str]) -> Response:
    s = req.state
    sobject = s.require_sobject(m["t"])
    value = unquote(m["value"])
    payload = _as_dict(req.json())
    existing = s.find_by_field(sobject, m["field"], value)
    if existing is not None:
        s.plan_update(sobject, existing["Id"], payload)()
        return Response(204)
    rec = s.plan_create(sobject, {**payload, m["field"]: value})()
    return Response(201, {"id": rec["Id"], "success": True, "errors": []})


# -- SOQL ---------------------------------------------------------------------------------------
@rest("GET", r"/query")
def h_query(req: Request, m: re.Match[str]) -> Response:
    s = req.state
    text = req.query.get("q")
    if not text:
        raise ApiError(400, "MALFORMED_QUERY", "Missing the 'q' query parameter")
    query, sobject, rows = s.run_query(text)
    if query.is_count:
        return Response(200, {"totalSize": len(rows), "done": True, "records": []})
    batch = s.page_size
    options = re.search(r"batchSize=(\d+)", req.headers.get("Sforce-Query-Options") or "")
    if options:
        batch = max(1, int(options.group(1)))
    records = [s.record_json(sobject, r, query.fields, req.version) for r in rows]
    if len(records) <= batch:
        return Response(200, {"totalSize": len(records), "done": True, "records": records})
    cursor = "01g" + "".join(random.choices(string.ascii_letters + string.digits, k=12)) + "AAA"
    s.cursors[cursor] = (records, batch)
    return Response(200, {
        "totalSize": len(records), "done": False,
        "nextRecordsUrl": f"/services/data/v{req.version}/query/{cursor}-{batch}",
        "records": records[:batch],
    })


@rest("GET", r"/query/(?P<token>[A-Za-z0-9]+-\d+)")
def h_query_more(req: Request, m: re.Match[str]) -> Response:
    cursor, _, offset_text = m["token"].rpartition("-")
    entry = req.state.cursors.get(cursor)
    if entry is None:
        raise ApiError(404, "NOT_FOUND", "The requested resource does not exist")
    records, batch = entry
    start = int(offset_text)
    end = start + batch
    body: dict[str, Any] = {"totalSize": len(records), "done": end >= len(records), "records": records[start:end]}
    if end < len(records):
        body["nextRecordsUrl"] = f"/services/data/v{req.version}/query/{cursor}-{end}"
    return Response(200, body)


# -- sObject Collections ------------------------------------------------------------------------
def _failure(code: str, message: str, fields: list[str] | None = None) -> dict[str, Any]:
    return {"success": False, "errors": [{"statusCode": code, "message": message, "fields": fields or []}]}


def _run_collection(items: list[Any], plan_item: Callable[[Any], Callable[[], dict[str, Any]]], all_or_none: bool) -> Response:
    plans: list[Callable[[], dict[str, Any]] | None] = []
    errors: list[ApiError | None] = []
    for item in items:
        try:
            plans.append(plan_item(item))
            errors.append(None)
        except ApiError as exc:
            plans.append(None)
            errors.append(exc)
    if all_or_none and any(errors):
        rolled_back = "Record rolled back because not all records were valid and the request was using AllOrNone header"
        return Response(200, [_failure(e.code, e.message, e.fields) if e else
                              _failure("ALL_OR_NONE_OPERATION_ROLLED_BACK", rolled_back) for e in errors])
    results = []
    for plan, err in zip(plans, errors):
        results.append(_failure(err.code, err.message, err.fields) if err or plan is None
                       else {"id": plan()["Id"], "success": True, "errors": []})
    return Response(200, results)


def _collection_items(req: Request) -> tuple[list[Any], bool]:
    body = _as_dict(req.json())
    items = body.get("records")
    if not isinstance(items, list):
        raise ApiError(400, "JSON_PARSER_ERROR", "'records' must be a list")
    if len(items) > 200:
        raise ApiError(400, "EXCEEDED_ID_LIMIT", "Too many records: at most 200 per request")
    return items, bool(body.get("allOrNone"))


def _item_type(s: OrgState, item: Any) -> str:
    sobject_type = (_as_dict(item).get("attributes") or {}).get("type")
    if not sobject_type:
        raise ApiError(400, "INVALID_INPUT", "Each record needs attributes.type")
    return s.require_sobject(str(sobject_type))


@rest("POST", r"/composite/sobjects")
def h_collection_create(req: Request, m: re.Match[str]) -> Response:
    s = req.state
    items, all_or_none = _collection_items(req)
    return _run_collection(items, lambda item: s.plan_create(_item_type(s, item), item), all_or_none)


@rest("PATCH", r"/composite/sobjects")
def h_collection_update(req: Request, m: re.Match[str]) -> Response:
    s = req.state

    def plan(item: Any) -> Callable[[], dict[str, Any]]:
        sobject = _item_type(s, item)
        rec_id = item.get("id") or item.get("Id")
        if not rec_id:
            raise ApiError(400, "MISSING_ARGUMENT", "Id not specified in an update call")
        return s.plan_update(sobject, rec_id, {k: v for k, v in item.items() if k not in ("id", "Id")})

    items, all_or_none = _collection_items(req)
    return _run_collection(items, plan, all_or_none)


@rest("DELETE", r"/composite/sobjects")
def h_collection_delete(req: Request, m: re.Match[str]) -> Response:
    s = req.state
    ids = [i for i in req.query.get("ids", "").split(",") if i]

    def plan(rec_id: str) -> Callable[[], dict[str, Any]]:
        sobject = PREFIXES.get(rec_id[:3])
        if sobject is None:
            raise ApiError(404, "ENTITY_IS_DELETED", "entity is deleted")
        return s.plan_delete(sobject, rec_id)

    return _run_collection(ids, plan, req.query.get("allOrNone", "false").lower() == "true")


# -- Bulk API 2.0 -------------------------------------------------------------------------------
def _get_job(req: Request, job_id: str, kind: str) -> dict[str, Any]:
    job = req.state.jobs.get(job_id)
    if job is None or job["_kind"] != kind:
        raise ApiError(404, "NOT_FOUND", "The requested resource does not exist")
    return job


@rest("POST", r"/jobs/ingest")
def h_ingest_create(req: Request, m: re.Match[str]) -> Response:
    s = req.state
    spec = _as_dict(req.json())
    sobject = s.require_sobject(str(spec.get("object", "")))
    operation = spec.get("operation")
    if operation not in ("insert", "update", "upsert", "delete", "hardDelete"):
        raise ApiError(400, "InvalidJob", f"Unsupported operation: {operation}")
    if operation == "upsert" and not spec.get("externalIdFieldName"):
        raise ApiError(400, "InvalidJob", "externalIdFieldName is required for upsert jobs")
    job = s.new_job("ingest", req.version, object=sobject, operation=operation)
    if spec.get("externalIdFieldName"):
        job["externalIdFieldName"] = spec["externalIdFieldName"]
    job["contentUrl"] = f"services/data/v{req.version}/jobs/ingest/{job['id']}/batches"
    return Response(200, public_job(job))


@rest("PUT", r"/jobs/ingest/(?P<job>\w+)/batches")
def h_ingest_upload(req: Request, m: re.Match[str]) -> Response:
    job = _get_job(req, m["job"], "ingest")
    if job["state"] != "Open":
        raise ApiError(400, "InvalidJob", f"Job state {job['state']} does not accept uploads")
    job["_csv"] = req.body.decode("utf-8-sig")
    return Response(201)


@rest("PATCH", r"/jobs/ingest/(?P<job>\w+)")
def h_ingest_state(req: Request, m: re.Match[str]) -> Response:
    job = _get_job(req, m["job"], "ingest")
    wanted = _as_dict(req.json()).get("state")
    if wanted == "UploadComplete":
        if job["state"] != "Open":
            raise ApiError(400, "InvalidJob", f"Job is already {job['state']}")
        req.state.process_ingest(job)
        job["state"] = "UploadComplete"
    elif wanted == "Aborted":
        job["state"] = "Aborted"
    else:
        raise ApiError(400, "InvalidJob", f"Cannot change the job state to {wanted}")
    return Response(200, public_job(job))


@rest("GET", r"/jobs/ingest/(?P<job>\w+)")
def h_ingest_get(req: Request, m: re.Match[str]) -> Response:
    job = _get_job(req, m["job"], "ingest")
    req.state.advance_job(job)
    return Response(200, public_job(job))


@rest("GET", r"/jobs/ingest/(?P<job>\w+)/(?P<kind>successfulResults|failedResults|unprocessedrecords)")
def h_ingest_results(req: Request, m: re.Match[str]) -> Response:
    job = _get_job(req, m["job"], "ingest")
    if job["state"] != "JobComplete":
        raise ApiError(400, "InvalidJob", "Job is not complete")
    columns = job["_columns"]
    if m["kind"] == "successfulResults":
        header, rows = ["sf__Id", "sf__Created", *columns], job["_ok"]
    elif m["kind"] == "failedResults":
        header, rows = ["sf__Id", "sf__Error", *columns], job["_bad"]
    else:
        header, rows = columns, []
    return Response(200, _csv_text(header, rows), content_type="text/csv;charset=UTF-8")


@rest("DELETE", r"/jobs/ingest/(?P<job>\w+)")
def h_ingest_delete(req: Request, m: re.Match[str]) -> Response:
    _get_job(req, m["job"], "ingest")
    del req.state.jobs[m["job"]]
    return Response(204)


@rest("POST", r"/jobs/query")
def h_bulk_query_create(req: Request, m: re.Match[str]) -> Response:
    s = req.state
    query, sobject, rows = s.run_query(str(_as_dict(req.json()).get("query", "")))
    if query.is_count:
        raise ApiError(400, "InvalidJob", "COUNT() is not supported by Bulk API 2.0 query jobs")
    job = s.new_job("query", req.version, object=sobject, operation="query", state="UploadComplete")
    job["_header"] = list(query.fields)
    job["_rows"] = [[_cell(s.value(sobject, r, p)) for p in query.fields] for r in rows]
    job["_processed"] = len(rows)
    return Response(200, public_job(job))


@rest("GET", r"/jobs/query/(?P<job>\w+)")
def h_bulk_query_get(req: Request, m: re.Match[str]) -> Response:
    job = _get_job(req, m["job"], "query")
    req.state.advance_job(job)
    return Response(200, public_job(job))


@rest("GET", r"/jobs/query/(?P<job>\w+)/results")
def h_bulk_query_results(req: Request, m: re.Match[str]) -> Response:
    job = _get_job(req, m["job"], "query")
    if job["state"] != "JobComplete":
        raise ApiError(400, "InvalidJob", "Job is not complete")
    rows = job["_rows"]
    size = int(req.query.get("maxRecords") or 50_000)
    start = int(req.query.get("locator") or 0)
    chunk = rows[start:start + size]
    locator = str(start + size) if start + size < len(rows) else "null"
    return Response(200, _csv_text(job["_header"], chunk), content_type="text/csv;charset=UTF-8",
                    headers={"Sforce-Locator": locator, "Sforce-NumberOfRecords": str(len(chunk))})


# ---------------------------------------------------------------------------------------------
# server
# ---------------------------------------------------------------------------------------------
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MockSalesforce/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    def _dispatch(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""  # always drain the body (keep-alive safety)
        parts = urlsplit(self.path)
        host = self.headers.get("Host") or "%s:%s" % self.server.server_address[:2]
        req = Request(
            method=self.command,
            path=parts.path,
            query={k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()},
            headers=self.headers,
            body=body,
            base_url=f"http://{host}",
            state=self.server.state,  # type: ignore[attr-defined]
        )
        try:
            with req.state.lock:
                resp = handle(req)
        except ApiError as exc:
            resp = Response(exc.status, exc.body(), headers=exc.headers)
        except SoqlError as exc:
            resp = Response(400, [{"message": exc.message, "errorCode": exc.code}])
        except Exception as exc:  # keep the mock alive whatever the request was
            resp = Response(500, [{"message": f"Mock server error: {exc}", "errorCode": "UNKNOWN_EXCEPTION"}])
        self._send(resp)

    def _send(self, resp: Response) -> None:
        payload = resp.encode()
        self.send_response(resp.status)
        self.send_header("Content-Type", resp.content_type)
        if resp.status != 204:
            self.send_header("Content-Length", str(len(payload)))
        for key, value in resp.headers.items():
            self.send_header(key, value)
        self.end_headers()
        if resp.status != 204:
            self.wfile.write(payload)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _dispatch


class MockOrg:
    """A running mock org. ``port=0`` picks a free port (handy in tests)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8080, seed: bool = True, verbose: bool = False) -> None:
        self.state = OrgState(seed=seed)
        self.httpd = ThreadingHTTPServer((host, port), _Handler)
        self.httpd.state = self.state  # type: ignore[attr-defined]
        self.httpd.verbose = verbose  # type: ignore[attr-defined]
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "MockOrg":
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def reset(self) -> None:
        self.state.reset()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mock-salesforce", description="Run a local mock Salesforce org.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--no-seed", action="store_true", help="start with an empty org")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every request")
    args = parser.parse_args(argv)

    org = MockOrg(args.host, args.port, seed=not args.no_seed, verbose=args.verbose)
    s = org.state
    print(
        f"Mock Salesforce org listening on {org.url}\n"
        f"  sample data        : {'seeded' if s.seeded else 'empty'}\n"
        f"  username           : {s.username}\n"
        f"  password           : {s.password}   (a security token, if used: {s.security_token})\n"
        f"  client id / secret : {s.client_id} / {s.client_secret}\n"
        f"  refresh token      : {s.refresh_token}\n\n"
        f"Use it with:  SF_AUTH_FLOW=password  SF_LOGIN_URL={org.url}\n"
        "Press Ctrl+C to stop.",
        flush=True,
    )
    try:
        org.httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        org.httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
