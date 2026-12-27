"""Bulk API 2.0: asynchronous ingest (insert / update / upsert / delete) and query jobs.

Use it through ``client.bulk``::

    result = client.bulk.ingest("Account", "insert", [{"Name": "Acme"}, {"Name": "Globex"}])
    print(result.num_processed, result.num_failed)
    for row in client.bulk.query("SELECT Id, Name FROM Account"):
        print(row["Id"], row["Name"])
"""
from __future__ import annotations

import csv
import io
import os
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Sequence

from .exceptions import SalesforceBulkError
from .utils import records_to_csv

if TYPE_CHECKING:  # pragma: no cover
    from .client import SalesforceClient

BULK_NULL = "#N/A"  # put this in a CSV cell to set a field to null (empty cells are ignored by Salesforce)
TERMINAL_STATES = {"JobComplete", "Failed", "Aborted"}
OPERATIONS = {"insert", "update", "upsert", "delete", "hardDelete"}


@dataclass
class BulkJobResult:
    """Final job info plus the per-record results. Result rows are dicts of strings (they come from CSV)."""

    job: dict[str, Any]
    successful: list[dict[str, str]] = field(default_factory=list)  # sf__Id, sf__Created, <your columns>
    failed: list[dict[str, str]] = field(default_factory=list)  # sf__Id, sf__Error, <your columns>
    unprocessed: list[dict[str, str]] = field(default_factory=list)

    @property
    def num_processed(self) -> int:
        return int(self.job.get("numberRecordsProcessed") or 0)

    @property
    def num_failed(self) -> int:
        return int(self.job.get("numberRecordsFailed") or 0)

    @property
    def ok(self) -> bool:
        return self.job.get("state") == "JobComplete" and not self.failed and not self.unprocessed


def _csv_payload(records: Any) -> bytes:
    """Accept a list of dicts, CSV text/bytes or a pathlib.Path to a CSV file; return clean UTF-8 LF bytes."""
    if isinstance(records, bytes):
        payload = records
    elif isinstance(records, str):
        payload = records.encode("utf-8")
    elif isinstance(records, os.PathLike):
        with open(records, "rb") as handle:
            payload = handle.read()
    else:
        rows = list(records)
        if not rows:
            raise ValueError("There are no records to send")
        payload = records_to_csv(rows).encode("utf-8")
    if payload.startswith(b"\xef\xbb\xbf"):  # Excel's UTF-8 byte order mark breaks the first column name
        payload = payload[3:]
    return payload.replace(b"\r\n", b"\n")


def _parse_csv(content: bytes) -> list[dict[str, str]]:
    # Decode explicitly: requests would guess ISO-8859-1 for a text/csv response without a charset.
    text = content.decode("utf-8-sig")
    if not text.strip():
        return []
    return list(csv.DictReader(io.StringIO(text, newline="")))


class BulkClient:
    """Create, monitor and read Bulk API 2.0 jobs through an existing :class:`SalesforceClient`."""

    def __init__(
        self,
        client: "SalesforceClient",
        *,
        poll_interval: float = 2.0,
        timeout: float = 900.0,
        page_size: int = 50_000,
        max_upload_bytes: int = 100_000_000,
    ) -> None:
        self.client = client
        self.poll_interval = poll_interval  # seconds between status checks (grows up to 10 s)
        self.timeout = timeout  # give up waiting for a job after this many seconds
        self.page_size = page_size  # rows per request when downloading query results
        self.max_upload_bytes = max_upload_bytes  # Salesforce accepts at most 150 MB per job upload

    # -- ingest --------------------------------------------------------------------------------
    def submit_ingest(
        self,
        sobject: str,
        operation: str,
        records: Any,
        *,
        external_id_field: str | None = None,
    ) -> dict[str, Any]:
        """Create a job, upload the data and close the job. Returns the job info without waiting.

        ``records`` may be a list of dicts, CSV text/bytes, or a ``pathlib.Path`` to a CSV file.
        """
        if operation not in OPERATIONS:
            raise ValueError(f"operation must be one of {sorted(OPERATIONS)}, got {operation!r}")
        if operation == "upsert" and not external_id_field:
            raise ValueError("upsert needs external_id_field")
        payload = _csv_payload(records)
        if len(payload) > self.max_upload_bytes:
            raise ValueError(
                f"The CSV is {len(payload):,} bytes; split it into chunks smaller than {self.max_upload_bytes:,} bytes"
            )
        spec: dict[str, Any] = {"object": sobject, "operation": operation, "contentType": "CSV", "lineEnding": "LF"}
        if external_id_field:
            spec["externalIdFieldName"] = external_id_field
        job = self.client.request("POST", "/jobs/ingest", json=spec)
        job_id = job["id"]
        try:
            self.client.request(
                "PUT", f"/jobs/ingest/{job_id}/batches", data=payload, headers={"Content-Type": "text/csv"}, raw=True
            )
            return self.client.request("PATCH", f"/jobs/ingest/{job_id}", json={"state": "UploadComplete"})
        except Exception:
            try:
                self.abort(job_id)
            except Exception:  # best effort: report the original error
                pass
            raise

    def wait_for_ingest(self, job_id: str) -> BulkJobResult:
        """Block until the job finishes, then download its success / failure / unprocessed rows."""
        job = self._wait("ingest", job_id)
        state = job.get("state")
        if state != "JobComplete":
            raise SalesforceBulkError(
                f"Bulk job {job_id} ended in state {state}: {job.get('errorMessage') or 'no error message'}",
                errors=[job],
            )
        base = f"/jobs/ingest/{job_id}"
        return BulkJobResult(
            job=job,
            successful=self._results(f"{base}/successfulResults"),
            failed=self._results(f"{base}/failedResults"),
            unprocessed=self._results(f"{base}/unprocessedrecords"),
        )

    def ingest(
        self,
        sobject: str,
        operation: str,
        records: Any,
        *,
        external_id_field: str | None = None,
    ) -> BulkJobResult:
        """Submit an ingest job and wait for the outcome."""
        job = self.submit_ingest(sobject, operation, records, external_id_field=external_id_field)
        return self.wait_for_ingest(job["id"])

    def abort(self, job_id: str) -> dict[str, Any]:
        return self.client.request("PATCH", f"/jobs/ingest/{job_id}", json={"state": "Aborted"})

    # -- query ---------------------------------------------------------------------------------
    def query(self, soql_text: str) -> Iterator[dict[str, str]]:
        """Run a Bulk API 2.0 query job and stream the rows (all values are strings, as in the CSV)."""
        spec = {"operation": "query", "query": soql_text, "contentType": "CSV", "lineEnding": "LF"}
        job = self.client.request("POST", "/jobs/query", json=spec)
        job = self._wait("query", job["id"])
        if job.get("state") != "JobComplete":
            raise SalesforceBulkError(
                f"Bulk query job {job['id']} ended in state {job.get('state')}: "
                f"{job.get('errorMessage') or 'no error message'}",
                errors=[job],
            )
        return self._iter_query_results(job["id"])

    def _iter_query_results(self, job_id: str) -> Iterator[dict[str, str]]:
        locator: str | None = None
        while True:
            params: dict[str, Any] = {"maxRecords": self.page_size}
            if locator:
                params["locator"] = locator
            resp = self.client.request(
                "GET", f"/jobs/query/{job_id}/results", params=params, headers={"Accept": "text/csv"}, raw=True
            )
            yield from _parse_csv(resp.content)
            locator = resp.headers.get("Sforce-Locator")
            if not locator or locator.lower() == "null":
                return

    # -- plumbing ------------------------------------------------------------------------------
    def _wait(self, kind: str, job_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + self.timeout
        interval = self.poll_interval
        while True:
            job = self.client.request("GET", f"/jobs/{kind}/{job_id}")
            if job.get("state") in TERMINAL_STATES:
                return job
            if time.monotonic() >= deadline:
                raise SalesforceBulkError(
                    f"Bulk {kind} job {job_id} did not finish within {self.timeout:.0f}s (state: {job.get('state')})",
                    errors=[job],
                )
            time.sleep(interval)
            interval = min(interval * 1.5, max(self.poll_interval, 10.0))

    def _results(self, path: str) -> list[dict[str, str]]:
        resp = self.client.request("GET", path, headers={"Accept": "text/csv"}, raw=True)
        return _parse_csv(resp.content)
