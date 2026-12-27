import pytest

from sf_integration import BULK_NULL, SalesforceBulkError
from sf_integration.bulk import _csv_payload
from sf_integration.utils import chunked, flatten_record, records_to_csv


def test_insert_with_partial_failure(sf):
    rows = [
        {"Name": "Bulk One", "Industry": "Retail"},
        {"Industry": "Retail"},  # no Name -> fails
        {"Name": "Bulk Three", "NumberOfEmployees": 25},
    ]
    result = sf.bulk.ingest("Account", "insert", rows)

    assert result.job["state"] == "JobComplete"
    assert (result.num_processed, result.num_failed) == (3, 1)
    assert not result.ok
    assert [r["Name"] for r in result.successful] == ["Bulk One", "Bulk Three"]
    assert all(r["sf__Created"] == "true" and r["sf__Id"].startswith("001") for r in result.successful)
    assert len(result.failed) == 1
    assert result.failed[0]["sf__Error"].startswith("REQUIRED_FIELD_MISSING")
    assert sf.count("Account", "Name LIKE 'Bulk%'") == 2
    assert sf.get("Account", result.successful[1]["sf__Id"])["NumberOfEmployees"] == 25


def test_clean_load_is_ok(sf):
    result = sf.bulk.ingest("Contact", "insert", [{"LastName": "A"}, {"LastName": "B"}])
    assert result.ok and result.num_processed == 2 and not result.failed


def test_upsert_uses_the_external_id(sf):
    sf.create("Account", {"Name": "Old Name", "External_Id__c": "BULK-1"})
    result = sf.bulk.ingest(
        "Account", "upsert",
        [{"External_Id__c": "BULK-1", "Name": "New Name"}, {"External_Id__c": "BULK-2", "Name": "Brand New"}],
        external_id_field="External_Id__c",
    )
    assert [r["sf__Created"] for r in result.successful] == ["false", "true"]
    assert sf.query_one("SELECT Name FROM Account WHERE External_Id__c = 'BULK-1'")["Name"] == "New Name"
    assert sf.count("Account", "External_Id__c = 'BULK-2'") == 1


def test_update_ignores_blanks_and_nulls_with_the_marker(sf):
    first = sf.create("Account", {"Name": "BU One", "Industry": "Retail", "Phone": "111"})
    second = sf.create("Account", {"Name": "BU Two", "Industry": "Retail", "Phone": "222"})
    result = sf.bulk.ingest("Account", "update", [
        {"Id": first, "Industry": "Media", "Phone": ""},  # blank: Phone is left alone
        {"Id": second, "Industry": BULK_NULL, "Phone": "333"},  # marker: Industry is set to null
    ])
    assert result.ok
    assert sf.get("Account", first, fields=["Industry"])["Industry"] == "Media"
    assert sf.get("Account", first, fields=["Phone"])["Phone"] == "111"
    record = sf.get("Account", second, fields=["Industry", "Phone"])
    assert record["Industry"] is None and record["Phone"] == "333"


def test_delete(sf):
    ids = [sf.create("Account", {"Name": f"BD {i}"}) for i in range(2)]
    result = sf.bulk.ingest("Account", "delete", [{"Id": i} for i in ids])
    assert result.ok and sf.count("Account", "Name LIKE 'BD %'") == 0


def test_csv_text_and_files_are_accepted(sf, tmp_path):
    text_result = sf.bulk.ingest("Account", "insert", "Name,Industry\nFrom Text,Retail\n")
    assert text_result.ok

    path = tmp_path / "accounts.csv"
    path.write_bytes(b"\xef\xbb\xbfName,Industry\r\nFrom File,Retail\r\n")  # Excel-style: BOM + CRLF
    assert sf.bulk.ingest("Account", "insert", path).ok
    assert sf.count("Account", "Name LIKE 'From %'") == 2


def test_unicode_round_trip(sf):
    name = "Café Müller 株式会社"
    result = sf.bulk.ingest("Account", "insert", [{"Name": name}])
    assert result.successful[0]["Name"] == name
    assert next(r["Name"] for r in sf.bulk.query("SELECT Name FROM Account WHERE Name LIKE 'Caf%'")) == name


def test_query_pages_through_results(sf, org):
    sf.bulk.page_size = 2
    rows = list(sf.bulk.query("SELECT Id, Name, Industry FROM Account ORDER BY Name"))
    assert [r["Name"] for r in rows][:2] == ["Acme Corporation", "Globex Industries"]
    assert len(rows) == 5 and rows[0]["Industry"] == "Manufacturing"
    assert len([p for _, p in org.state.request_log if p.endswith("/results")]) == 3  # 2 + 2 + 1


def test_query_supports_relationship_columns(sf):
    rows = list(sf.bulk.query("SELECT LastName, Account.Name FROM Contact WHERE LastName = 'Hopper'"))
    assert rows == [{"LastName": "Hopper", "Account.Name": "Acme Corporation"}]


def test_query_of_nothing_yields_no_rows(sf):
    assert list(sf.bulk.query("SELECT Id FROM Account WHERE Name = 'Nobody'")) == []


def test_argument_validation(sf):
    with pytest.raises(ValueError):
        sf.bulk.ingest("Account", "explode", [{"Name": "x"}])
    with pytest.raises(ValueError):
        sf.bulk.ingest("Account", "upsert", [{"Name": "x"}])  # needs external_id_field
    with pytest.raises(ValueError):
        sf.bulk.ingest("Account", "insert", [])
    sf.bulk.max_upload_bytes = 10
    with pytest.raises(ValueError):
        sf.bulk.ingest("Account", "insert", [{"Name": "this is longer than ten bytes"}])


def test_waiting_gives_up_after_the_timeout(sf):
    sf.bulk.timeout = 0
    with pytest.raises(SalesforceBulkError) as exc:
        sf.bulk.ingest("Account", "insert", [{"Name": "Too slow"}])
    assert "did not finish" in str(exc.value)


def test_aborted_jobs_raise(sf):
    job = sf.bulk.submit_ingest("Account", "insert", [{"Name": "Never"}])
    sf.bulk.abort(job["id"])
    with pytest.raises(SalesforceBulkError) as exc:
        sf.bulk.wait_for_ingest(job["id"])
    assert "Aborted" in str(exc.value)


# -- helpers -----------------------------------------------------------------------------------
def test_csv_payload_normalises_excel_exports():
    assert _csv_payload(b"\xef\xbb\xbfName,Industry\r\nAcme,Retail\r\n") == b"Name,Industry\nAcme,Retail\n"


def test_records_to_csv_formats_values():
    text = records_to_csv([{"a": True, "b": None}, {"a": False, "c": "x,y"}])
    assert text == 'a,b,c\ntrue,,\nfalse,,"x,y"\n'


def test_flatten_and_chunk():
    record = {"attributes": {"type": "Contact"}, "Name": "A", "Account": {"attributes": {}, "Name": "B"}, "Owner": None}
    assert flatten_record(record) == {"Name": "A", "Account.Name": "B", "Owner": None}
    assert [list(c) for c in chunked([1, 2, 3, 4, 5], 2)] == [[1, 2], [3, 4], [5]]
    with pytest.raises(ValueError):
        list(chunked([1], 0))
