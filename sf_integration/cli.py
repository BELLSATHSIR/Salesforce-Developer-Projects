"""Command line interface: ``sfi`` (or ``python -m sf_integration``).

Examples::

    sfi auth-test
    sfi query "SELECT Id, Name, Industry FROM Account ORDER BY Name LIMIT 10"
    sfi create Account --set Name="Acme" --set Industry=Technology
    sfi bulk-load Account upsert examples/accounts.csv --external-id-field External_Id__c
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

from ._version import __version__
from .client import SalesforceClient
from .exceptions import SalesforceError
from .utils import flatten_record, records_to_csv, strip_attributes

FORMATS = ("table", "json", "csv")
BULK_OPERATIONS = ("insert", "update", "upsert", "delete", "hardDelete")


# -- helpers --------------------------------------------------------------------------------------
def _parse_assignments(pairs: list[str] | None) -> dict[str, str]:
    data: dict[str, str] = {}
    for item in pairs or []:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise SystemExit(f"--set expects Field=Value, got {item!r}")
        data[key.strip()] = value
    return data


def _payload(args: argparse.Namespace) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if args.json:
        loaded = json.loads(args.json)
        if not isinstance(loaded, dict):
            raise SystemExit("--json must be a JSON object")
        data.update(loaded)
    data.update(_parse_assignments(args.set))
    if not data:
        raise SystemExit("Nothing to send: use --set Field=Value and/or --json '{...}'")
    return data


def _render_table(rows: list[dict[str, Any]], max_width: int = 40) -> str:
    if not rows:
        return "(no rows)"
    columns = list(dict.fromkeys(key for row in rows for key in row))

    def cell(value: Any) -> str:
        text = "" if value is None else str(value).replace("\n", " ")
        return text if len(text) <= max_width else text[: max_width - 3] + "..."

    table = [[cell(row.get(col)) for col in columns] for row in rows]
    widths = [max(len(col), *(len(r[i]) for r in table)) for i, col in enumerate(columns)]

    def line(cells: list[str]) -> str:
        return "  ".join(c.ljust(w) for c, w in zip(cells, widths)).rstrip()

    out = [line(columns), line(["-" * w for w in widths]), *(line(r) for r in table)]
    out.append(f"\n{len(rows)} row{'s' if len(rows) != 1 else ''}")
    return "\n".join(out)


def _render(rows: list[dict[str, Any]], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(rows, indent=2, ensure_ascii=False, default=str)
    if fmt == "csv":
        return records_to_csv(rows).rstrip("\n")
    return _render_table(rows)


def _emit(text: str, output: str | None) -> None:
    if output:
        Path(output).write_text(text + "\n", encoding="utf-8")
        print(f"Wrote {output}")
    else:
        print(text)


# -- commands -------------------------------------------------------------------------------------
def cmd_auth_test(sf: SalesforceClient, args: argparse.Namespace) -> int:
    token = sf.auth.get_token()
    print(f"Authenticated with the '{sf.auth.flow}' flow")
    print(f"  instance URL : {token.instance_url}")
    print(f"  org Id       : {token.org_id or 'n/a'}")
    print(f"  user Id      : {token.user_id or 'n/a'}")
    print(f"  API version  : {sf.api_version}")
    daily = sf.limits().get("DailyApiRequests")
    if daily:
        print(f"  API requests : {daily.get('Remaining')} of {daily.get('Max')} remaining")
    return 0


def cmd_limits(sf: SalesforceClient, args: argparse.Namespace) -> int:
    rows = [
        {"limit": name, "max": v.get("Max"), "remaining": v.get("Remaining")}
        for name, v in sorted(sf.limits().items())
        if isinstance(v, dict) and "Max" in v
    ]
    print(_render(rows, "table"))
    return 0


def cmd_objects(sf: SalesforceClient, args: argparse.Namespace) -> int:
    needle = (args.search or "").lower()
    rows = [
        {"name": o["name"], "label": o.get("label"), "custom": o.get("custom"), "queryable": o.get("queryable")}
        for o in sf.list_objects()
        if needle in o["name"].lower()
    ]
    print(_render(rows, args.format))
    return 0


def cmd_describe(sf: SalesforceClient, args: argparse.Namespace) -> int:
    keys = ("name", "label", "type", "length", "nillable", "createable", "externalId")
    rows = [{k: f.get(k) for k in keys} for f in sf.describe(args.sobject)["fields"]]
    print(_render(rows, args.format))
    return 0


def cmd_query(sf: SalesforceClient, args: argparse.Namespace) -> int:
    rows = [flatten_record(r) for r in sf.query(args.soql, batch_size=args.batch_size)]
    _emit(_render(rows, args.format), args.output)
    return 0


def cmd_get(sf: SalesforceClient, args: argparse.Namespace) -> int:
    fields = [f.strip() for f in args.fields.split(",")] if args.fields else None
    print(json.dumps(strip_attributes(sf.get(args.sobject, args.record_id, fields)), indent=2, ensure_ascii=False))
    return 0


def cmd_create(sf: SalesforceClient, args: argparse.Namespace) -> int:
    print(f"Created {args.sobject} {sf.create(args.sobject, _payload(args))}")
    return 0


def cmd_update(sf: SalesforceClient, args: argparse.Namespace) -> int:
    sf.update(args.sobject, args.record_id, _payload(args))
    print(f"Updated {args.sobject} {args.record_id}")
    return 0


def cmd_upsert(sf: SalesforceClient, args: argparse.Namespace) -> int:
    result = sf.upsert(args.sobject, args.external_id_field, args.external_id, _payload(args))
    if result.created:
        print(f"Created {args.sobject} {result.id}")
    else:
        print(f"Updated {args.sobject} where {args.external_id_field} = {args.external_id}")
    return 0


def cmd_delete(sf: SalesforceClient, args: argparse.Namespace) -> int:
    sf.delete(args.sobject, args.record_id)
    print(f"Deleted {args.sobject} {args.record_id}")
    return 0


def cmd_bulk_load(sf: SalesforceClient, args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.is_file():
        raise SystemExit(f"File not found: {path}")
    sf.bulk.poll_interval = args.poll_interval
    result = sf.bulk.ingest(args.sobject, args.operation, path, external_id_field=args.external_id_field)
    print(f"Bulk job {result.job['id']} finished: {result.num_processed} processed, {result.num_failed} failed")
    if result.failed:
        errors_file = Path(args.errors_file) if args.errors_file else path.with_suffix(".errors.csv")
        errors_file.write_text(records_to_csv(result.failed), encoding="utf-8")
        print(f"Failed rows written to {errors_file}")
        return 1
    return 0


def cmd_bulk_query(sf: SalesforceClient, args: argparse.Namespace) -> int:
    sf.bulk.poll_interval = args.poll_interval
    rows = list(sf.bulk.query(args.soql))
    _emit(_render(rows, args.format), args.output)
    return 0


def cmd_serve(_sf: None, args: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError:
        raise SystemExit("uvicorn is not installed: pip install fastapi uvicorn") from None
    uvicorn.run("sf_integration.api:app", host=args.host, port=args.port, reload=args.reload)
    return 0


def cmd_mock(_sf: None, args: argparse.Namespace) -> int:
    from mock_salesforce.server import main as mock_main

    argv = ["--host", args.host, "--port", str(args.port)]
    if args.no_seed:
        argv.append("--no-seed")
    return mock_main(argv)


# -- parser ---------------------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sfi", description="Salesforce API integration toolkit.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every HTTP call (put before the command)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name: str, func: Any, help_text: str, needs_client: bool = True) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(func=func, needs_client=needs_client)
        return p

    def with_format(p: argparse.ArgumentParser, output: bool = False) -> None:
        p.add_argument("--format", choices=FORMATS, default="table", help="output format (default: table)")
        if output:
            p.add_argument("-o", "--output", help="write the result to this file instead of the terminal")

    def with_fields(p: argparse.ArgumentParser) -> None:
        p.add_argument("--set", action="append", metavar="Field=Value", help="a field value (repeatable)")
        p.add_argument("--json", help="fields as a JSON object (use for numbers, booleans, null)")

    add("auth-test", cmd_auth_test, "Log in and show the connection details")
    add("limits", cmd_limits, "Show the org's API limits")

    p = add("objects", cmd_objects, "List the org's sObjects")
    p.add_argument("--search", help="only objects whose name contains this text")
    with_format(p)

    p = add("describe", cmd_describe, "List the fields of an sObject")
    p.add_argument("sobject")
    with_format(p)

    p = add("query", cmd_query, "Run a SOQL query (all pages)")
    p.add_argument("soql")
    p.add_argument("--batch-size", type=int, help="records per page requested from Salesforce")
    with_format(p, output=True)

    p = add("get", cmd_get, "Fetch one record as JSON")
    p.add_argument("sobject")
    p.add_argument("record_id")
    p.add_argument("--fields", help="comma-separated field names")

    p = add("create", cmd_create, "Create a record")
    p.add_argument("sobject")
    with_fields(p)

    p = add("update", cmd_update, "Update a record")
    p.add_argument("sobject")
    p.add_argument("record_id")
    with_fields(p)

    p = add("upsert", cmd_upsert, "Create or update a record by external Id")
    p.add_argument("sobject")
    p.add_argument("external_id_field")
    p.add_argument("external_id")
    with_fields(p)

    p = add("delete", cmd_delete, "Delete a record")
    p.add_argument("sobject")
    p.add_argument("record_id")

    p = add("bulk-load", cmd_bulk_load, "Load a CSV file with Bulk API 2.0")
    p.add_argument("sobject")
    p.add_argument("operation", choices=BULK_OPERATIONS)
    p.add_argument("file", help="CSV file with a header row")
    p.add_argument("--external-id-field", help="required for upsert")
    p.add_argument("--errors-file", help="where to write failed rows (default: <file>.errors.csv)")
    p.add_argument("--poll-interval", type=float, default=2.0, help="seconds between job status checks")

    p = add("bulk-query", cmd_bulk_query, "Run a SOQL query as a Bulk API 2.0 job (for large result sets)")
    p.add_argument("soql")
    p.add_argument("--poll-interval", type=float, default=2.0)
    with_format(p, output=True)

    p = add("serve", cmd_serve, "Start the REST service (Swagger UI at /docs)", needs_client=False)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--reload", action="store_true", help="auto-reload on code changes (development)")

    p = add("mock", cmd_mock, "Start the local mock Salesforce org", needs_client=False)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--no-seed", action="store_true", help="start with an empty org")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s"
    )
    try:  # make non-ASCII data printable on consoles that default to a legacy code page
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError, OSError):
        pass
    try:
        if args.needs_client:
            with SalesforceClient.from_env() as sf:
                return args.func(sf, args) or 0
        return args.func(None, args) or 0
    except SalesforceError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
