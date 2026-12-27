"""FastAPI service: a small, guarded REST facade in front of Salesforce.

Run it with ``sfi serve`` or ``uvicorn sf_integration.api:app``. Interactive docs are served at ``/docs``.

Safety rails: only objects in ``SF_API_ALLOWED_OBJECTS`` are exposed, names and filters are validated and
escaped, no raw SOQL endpoint exists, and setting ``API_KEY`` requires an ``X-API-Key`` header on ``/api/*``.
"""
from __future__ import annotations

import os
import re
import secrets
from typing import Any

from fastapi import APIRouter, Body, Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse, RedirectResponse

from ._version import __version__
from .client import SalesforceClient, soql_literal
from .config import load_env
from .exceptions import (
    SalesforceAuthError,
    SalesforceError,
    SalesforceMalformedQuery,
    SalesforceNotFound,
    SalesforceRateLimitError,
)
from .utils import strip_attributes

DEFAULT_OBJECTS = "Account,Contact,Lead,Opportunity,Case"
DESCRIBE_KEYS = ("name", "label", "type", "length", "nillable", "createable", "updateable", "externalId")
JOB_KEYS = ("id", "operation", "object", "state", "numberRecordsProcessed", "numberRecordsFailed")
_FIELD_PATH = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*$")


def _status_for(exc: SalesforceError) -> int:
    if isinstance(exc, SalesforceNotFound):
        return 404
    if isinstance(exc, SalesforceRateLimitError):
        return 429
    if isinstance(exc, SalesforceMalformedQuery):
        return 400
    if isinstance(exc, SalesforceAuthError):
        return 502  # our credentials for Salesforce are the problem, not the caller's
    if exc.status_code and 400 <= exc.status_code < 500:
        return exc.status_code
    return 502


def _check_fields(names: list[str], what: str) -> None:
    bad = [n for n in names if not _FIELD_PATH.match(n)]
    if bad:
        raise HTTPException(status_code=422, detail=f"Invalid {what}: {', '.join(bad)}")


def create_app(
    client: SalesforceClient | None = None,
    *,
    api_key: str | None = None,
    allowed_objects: set[str] | None = None,
) -> FastAPI:
    """Build the application. Pass ``client`` to inject one (tests); otherwise it is created from the environment
    on first use. ``api_key=""`` disables the API-key check regardless of the environment."""
    load_env()
    key = api_key if api_key is not None else os.getenv("API_KEY", "")
    if allowed_objects is None:
        allowed_objects = {
            o.strip() for o in os.getenv("SF_API_ALLOWED_OBJECTS", DEFAULT_OBJECTS).split(",") if o.strip()
        }
    allowed = {name.lower(): name for name in allowed_objects}
    holder: dict[str, SalesforceClient | None] = {"client": client}

    def sf() -> SalesforceClient:
        if holder["client"] is None:
            holder["client"] = SalesforceClient.from_env()
        return holder["client"]

    def require_key(x_api_key: str | None = Header(default=None)) -> None:
        if key and not (x_api_key and secrets.compare_digest(x_api_key.encode(), key.encode())):
            raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key header")

    def sobject_name(sobject: str) -> str:
        name = allowed.get(sobject.lower())
        if name is None:
            raise HTTPException(
                status_code=403,
                detail=f"Object '{sobject}' is not exposed by this service. Allowed: {', '.join(sorted(allowed.values()))}",
            )
        return name

    app = FastAPI(
        title="Salesforce API Integration",
        version=__version__,
        description="A guarded REST facade over the Salesforce REST and Bulk APIs.",
    )
    router = APIRouter(prefix="/api", dependencies=[Depends(require_key)], tags=["salesforce"])

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/docs")

    @app.get("/health", tags=["meta"], summary="Liveness check (does not call Salesforce)")
    def health():
        return {"status": "ok", "version": __version__}

    @router.get("/limits", summary="Org API limits")
    def limits():
        return sf().limits()

    @router.get("/objects", summary="Objects exposed by this service")
    def objects():
        return sorted(allowed.values())

    @router.get("/objects/{sobject}/describe", summary="Field metadata for an object")
    def describe(sobject: str):
        meta = sf().describe(sobject_name(sobject))
        return {
            "name": meta["name"],
            "label": meta["label"],
            "fields": [{k: f.get(k) for k in DESCRIBE_KEYS} for f in meta["fields"]],
        }

    @router.get("/sobjects/{sobject}", summary="List or filter records")
    def list_records(
        sobject: str,
        fields: str = Query("Id,Name", description="Comma-separated field names"),
        limit: int = Query(25, ge=1, le=200),
        order_by: str | None = Query(None, description="Field to sort by"),
        descending: bool = False,
        filters: list[str] = Query(
            default=[], alias="filter", description="Exact text match, repeatable: Field:Value (e.g. Industry:Technology)"
        ),
    ):
        name = sobject_name(sobject)
        columns = [c.strip() for c in fields.split(",") if c.strip()]
        _check_fields(columns, "field")
        clauses = []
        for item in filters:
            field, sep, value = item.partition(":")
            if not sep:
                raise HTTPException(status_code=422, detail=f"filter must look like Field:Value, got {item!r}")
            _check_fields([field], "filter field")
            clauses.append(f"{field} = {soql_literal(value)}")
        text = f"SELECT {', '.join(columns)} FROM {name}"
        if clauses:
            text += " WHERE " + " AND ".join(clauses)
        if order_by:
            _check_fields([order_by], "order_by field")
            text += f" ORDER BY {order_by} {'DESC' if descending else 'ASC'}"
        text += f" LIMIT {limit}"
        records = strip_attributes(sf().query_all(text))
        return {"count": len(records), "records": records}

    @router.post("/sobjects/{sobject}", status_code=201, summary="Create a record")
    def create_record(sobject: str, body: dict[str, Any] = Body(...)):
        return {"id": sf().create(sobject_name(sobject), body)}

    @router.get("/sobjects/{sobject}/{record_id}", summary="Fetch one record")
    def get_record(sobject: str, record_id: str, fields: str | None = None):
        columns = [c.strip() for c in fields.split(",") if c.strip()] if fields else None
        if columns:
            _check_fields(columns, "field")
        return strip_attributes(sf().get(sobject_name(sobject), record_id, columns))

    @router.patch("/sobjects/{sobject}/{record_id}", summary="Update a record")
    def update_record(sobject: str, record_id: str, body: dict[str, Any] = Body(...)):
        sf().update(sobject_name(sobject), record_id, body)
        return {"id": record_id, "updated": True}

    @router.delete("/sobjects/{sobject}/{record_id}", status_code=204, summary="Delete a record")
    def delete_record(sobject: str, record_id: str):
        sf().delete(sobject_name(sobject), record_id)
        return Response(status_code=204)

    @router.put("/sobjects/{sobject}/by-external-id/{field}/{value}", summary="Create or update by external Id")
    def upsert_record(sobject: str, field: str, value: str, body: dict[str, Any] = Body(...)):
        _check_fields([field], "external Id field")
        result = sf().upsert(sobject_name(sobject), field, value, body)
        return {"id": result.id, "created": result.created}

    @router.post("/bulk/{sobject}/{operation}", summary="Run a Bulk API 2.0 job and wait for it")
    def bulk_job(sobject: str, operation: str, body: dict[str, Any] = Body(...)):
        records = body.get("records")
        if not isinstance(records, list) or not records:
            raise HTTPException(status_code=422, detail="'records' must be a non-empty list of objects")
        result = sf().bulk.ingest(
            sobject_name(sobject), operation, records, external_id_field=body.get("external_id_field")
        )
        return {
            "job": {k: result.job.get(k) for k in JOB_KEYS},
            "successful": result.successful,
            "failed": result.failed,
        }

    app.include_router(router)

    @app.exception_handler(SalesforceError)
    async def salesforce_error_handler(_request, exc: SalesforceError):
        return JSONResponse(
            status_code=_status_for(exc), content={"detail": exc.message, "salesforce_errors": exc.errors}
        )

    @app.exception_handler(ValueError)
    async def value_error_handler(_request, exc: ValueError):
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    return app


app = create_app()
