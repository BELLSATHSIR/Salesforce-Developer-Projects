"""Small helpers shared by the client, the CLI and the API."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime
from typing import Any, Iterator, Mapping, Sequence, TypeVar

T = TypeVar("T")


def chunked(items: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    """Yield successive ``size``-sized slices of ``items``."""
    if size < 1:
        raise ValueError("size must be >= 1")
    for start in range(0, len(items), size):
        yield items[start:start + size]


def strip_attributes(value: Any) -> Any:
    """Recursively drop Salesforce's ``attributes`` envelope from a record (or a list of records)."""
    if isinstance(value, Mapping):
        return {k: strip_attributes(v) for k, v in value.items() if k != "attributes"}
    if isinstance(value, list):
        return [strip_attributes(v) for v in value]
    return value


def flatten_record(record: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    """Flatten relationship sub-records: ``{"Account": {"Name": "x"}}`` -> ``{"Account.Name": "x"}``."""
    flat: dict[str, Any] = {}
    for key, value in record.items():
        if key == "attributes":
            continue
        if isinstance(value, Mapping):
            flat.update(flatten_record(value, f"{prefix}{key}."))
        else:
            flat[f"{prefix}{key}"] = value
    return flat


def _csv_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def records_to_csv(records: Sequence[Mapping[str, Any]], fieldnames: Sequence[str] | None = None) -> str:
    """Render dict records as CSV text (header row, LF line endings, union of all keys by default)."""
    if fieldnames is None:
        fieldnames = list(dict.fromkeys(key for rec in records for key in rec))
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(fieldnames), lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    for rec in records:
        writer.writerow({name: _csv_value(rec.get(name)) for name in fieldnames})
    return buffer.getvalue()
