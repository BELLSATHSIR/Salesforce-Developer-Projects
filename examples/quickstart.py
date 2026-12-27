"""A guided tour of the library. Try it against the mock org:

    python -m mock_salesforce          # terminal 1
    cp .env.example .env               # once
    python examples/quickstart.py      # terminal 2

Against a real org, configure .env for your auth flow first. Step 5 (upsert) needs a custom Account field
called External_Id__c (Text, "External ID"); the script says so and carries on if it is missing.
Everything it creates is deleted again at the end.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run from a checkout without `pip install -e .`

from sf_integration import SalesforceClient, SalesforceError, soql  # noqa: E402
from sf_integration.utils import strip_attributes  # noqa: E402


def main() -> None:
    cleanup: list[tuple[str, str]] = []  # (sobject, Id) to delete at the end

    with SalesforceClient.from_env() as sf:
        sf.bulk.poll_interval = 0.5  # check bulk jobs twice a second (the default is gentler: 2 s)
        daily = sf.limits()["DailyApiRequests"]
        print(f"Connected (API v{sf.api_version}). Daily API requests left: {daily['Remaining']} of {daily['Max']}\n")

        print("1. Create and read a record")
        account_id = sf.create("Account", {"Name": "Quickstart Co", "Industry": "Technology"})
        cleanup.append(("Account", account_id))
        print("  ", strip_attributes(sf.get("Account", account_id, fields=["Name", "Industry"])))

        print("\n2. Create several records in one call (sObject Collections)")
        results = sf.create_many("Contact", [
            {"FirstName": "Quinn", "LastName": "Starter", "AccountId": account_id},
            {"FirstName": "Robin", "LastName": "Starter", "AccountId": account_id},
        ])
        cleanup += [("Contact", r["id"]) for r in results if r["success"]]
        print("  ", [r["success"] for r in results])

        print("\n3. Query with safely escaped values and a parent field")
        query = soql(
            "SELECT FirstName, LastName, Account.Name FROM Contact WHERE AccountId = {id} ORDER BY FirstName",
            id=account_id,
        )
        for row in sf.query(query):
            print(f"   {row['FirstName']} {row['LastName']} works at {row['Account']['Name']}")

        print("\n4. Update a record")
        sf.update("Account", account_id, {"Phone": "+1 555 0100", "NumberOfEmployees": 25})
        print("  ", strip_attributes(sf.get("Account", account_id, fields=["Phone", "NumberOfEmployees"])))

        print("\n5. Upsert by external Id")
        try:
            first = sf.upsert("Account", "External_Id__c", "QUICKSTART-1", {"Name": "Quickstart Upsert Co"})
            second = sf.upsert("Account", "External_Id__c", "QUICKSTART-1", {"Name": "Quickstart Upsert Co (renamed)"})
            print(f"   first call created={first.created}, second call created={second.created}")
            found = sf.query_one(soql("SELECT Id FROM Account WHERE External_Id__c = {e}", e="QUICKSTART-1"))
            cleanup.append(("Account", found["Id"]))
        except SalesforceError as exc:
            print(f"   skipped: {exc}\n   (does Account have an External ID field named External_Id__c?)")

        print("\n6. Bulk API 2.0: load a few rows, one of them invalid, then read them back")
        result = sf.bulk.ingest("Account", "insert", [
            {"Name": "Quickstart Bulk 1", "Industry": "Retail"},
            {"Name": "Quickstart Bulk 2", "Industry": "Retail"},
            {"Industry": "Retail"},  # no Name -> reported in result.failed
        ])
        cleanup += [("Account", r["sf__Id"]) for r in result.successful]
        print(f"   processed={result.num_processed} failed={result.num_failed}")
        for row in result.failed:
            print("   failed row:", row["sf__Error"])
        for row in sf.bulk.query("SELECT Id, Name FROM Account WHERE Name LIKE 'Quickstart Bulk%' ORDER BY Name"):
            print("  ", row["Name"])

        print("\nCleaning up")
        for sobject in ("Contact", "Account"):  # children first
            ids = [record_id for kind, record_id in cleanup if kind == sobject]
            if ids:
                deleted = sf.delete_many(ids)
                print(f"   deleted {sum(r['success'] for r in deleted)} {sobject} record(s)")


if __name__ == "__main__":
    main()
