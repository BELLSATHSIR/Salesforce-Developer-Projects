from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from sf_integration import (
    SalesforceClient,
    SalesforceError,
    SalesforceMalformedQuery,
    SalesforceNotFound,
    SalesforceRateLimitError,
    StaticTokenAuth,
    soql,
    soql_literal,
)

NAMES_BY_NAME = "SELECT Name FROM Account ORDER BY Name"


# -- records -----------------------------------------------------------------------------------
def test_crud_roundtrip(sf):
    record_id = sf.create("Account", {"Name": "Acme Test", "Industry": "Energy"})
    assert len(record_id) == 18 and record_id.startswith("001")
    assert sf.get("Account", record_id)["Name"] == "Acme Test"

    sf.update("Account", record_id, {"Industry": "Technology"})
    assert sf.get("Account", record_id, fields=["Industry"])["Industry"] == "Technology"

    sf.delete("Account", record_id)
    with pytest.raises(SalesforceNotFound):
        sf.get("Account", record_id)


def test_get_with_fields_returns_only_those(sf):
    record_id = sf.create("Account", {"Name": "Narrow", "Industry": "Retail", "Phone": "555"})
    record = sf.get("Account", record_id, fields=["Name"])
    assert set(record) == {"attributes", "Id", "Name"}


def test_required_field_error_is_mapped(sf):
    with pytest.raises(SalesforceError) as exc:
        sf.create("Account", {"Industry": "Energy"})
    assert exc.value.status_code == 400
    assert exc.value.error_code == "REQUIRED_FIELD_MISSING"
    assert exc.value.errors[0]["fields"] == ["Name"]


def test_unknown_field_error(sf):
    with pytest.raises(SalesforceError) as exc:
        sf.create("Account", {"Name": "x", "Nope__c": 1})
    assert exc.value.error_code == "INVALID_FIELD"


def test_read_only_fields_cannot_be_written(sf):
    with pytest.raises(SalesforceError) as exc:
        sf.create("Contact", {"LastName": "Smith", "Name": "Overridden"})
    assert exc.value.error_code == "INVALID_FIELD_FOR_INSERT_UPDATE"


def test_python_types_are_serialised(sf):
    account_id = sf.create("Account", {"Name": "Typed"})
    opp_id = sf.create("Opportunity", {
        "Name": "Dated", "StageName": "Prospecting", "AccountId": account_id,
        "CloseDate": date(2027, 1, 31), "Amount": Decimal("1234.50"),
    })
    record = sf.get("Opportunity", opp_id)
    assert record["CloseDate"] == "2027-01-31" and record["Amount"] == 1234.5


def test_unicode_survives_the_round_trip(sf):
    name = "Café Müller 株式会社"
    record_id = sf.create("Account", {"Name": name})
    assert sf.get("Account", record_id)["Name"] == name
    assert sf.query_one(soql("SELECT Id FROM Account WHERE Name = {n}", n=name))["Id"] == record_id


def test_identifiers_are_validated_before_any_request(sf, org):
    for call in (
        lambda: sf.get("Account", "123"),
        lambda: sf.get("Account/../Contact", "001000000000000AAA"),
        lambda: sf.create("Acc ount", {"Name": "x"}),
        lambda: sf.count("Account; DROP"),
    ):
        with pytest.raises(ValueError):
            call()
    assert org.state.api_calls == 0


# -- upsert ------------------------------------------------------------------------------------
def test_upsert_creates_then_updates(sf):
    first = sf.upsert("Account", "External_Id__c", "NEW-1", {"Name": "Upserted"})
    assert first.created and first.id.startswith("001")

    second = sf.upsert("Account", "External_Id__c", "NEW-1", {"Name": "Upserted v2", "External_Id__c": "NEW-1"})
    assert not second.created and second.id is None
    rows = sf.query_all("SELECT Id, Name FROM Account WHERE External_Id__c = 'NEW-1'")
    assert [(r["Id"], r["Name"]) for r in rows] == [(first.id, "Upserted v2")]


def test_upsert_value_is_url_encoded(sf):
    result = sf.upsert("Account", "External_Id__c", "A/B C", {"Name": "Slash"})
    assert result.created
    assert sf.count("Account", "External_Id__c = 'A/B C'") == 1


def test_upsert_on_a_non_external_field_fails(sf):
    with pytest.raises(SalesforceNotFound):
        sf.upsert("Account", "Name", "x", {"Industry": "y"})


# -- SOQL --------------------------------------------------------------------------------------
def test_query_filter_and_order(sf):
    rows = sf.query_all(
        "SELECT Name, AnnualRevenue FROM Account WHERE Industry = 'technology' ORDER BY AnnualRevenue DESC"
    )
    assert [r["Name"] for r in rows] == ["Globex Industries", "Initech Software"]
    assert rows[0]["AnnualRevenue"] == 98_000_000
    assert rows[0]["attributes"]["type"] == "Account"


@pytest.mark.parametrize("where, expected", [
    ("Name LIKE 'g%'", {"Globex Industries"}),
    ("Industry IN ('Healthcare', 'Manufacturing')", {"Umbrella Health", "Acme Corporation"}),
    ("NumberOfEmployees > 1000 AND Industry != 'Healthcare'", {"Globex Industries"}),
    ("NOT (NumberOfEmployees > 200)", {"Initech Software"}),
    ("Industry = 'Technology' OR BillingCity = 'Toronto'", {"Globex Industries", "Initech Software", "Umbrella Health"}),
    ("Website = null AND NumberOfEmployees < 200", {"Initech Software"}),
])
def test_where_clauses(sf, where, expected):
    assert {r["Name"] for r in sf.query_all(f"SELECT Name FROM Account WHERE {where}")} == expected


def test_limit_and_offset(sf):
    rows = sf.query_all(f"{NAMES_BY_NAME} LIMIT 2 OFFSET 1")
    assert [r["Name"] for r in rows] == ["Globex Industries", "Initech Software"]


def test_parent_relationship_fields(sf):
    rows = sf.query_all(
        "SELECT LastName, Account.Name FROM Contact WHERE Account.Industry = 'Technology' ORDER BY LastName"
    )
    assert [(r["LastName"], r["Account"]["Name"]) for r in rows] == [
        ("Lovelace", "Globex Industries"), ("Torvalds", "Initech Software"), ("Turing", "Globex Industries"),
    ]


def test_query_follows_pagination(sf, org):
    sf.create_many("Contact", [{"LastName": f"Paged{i}"} for i in range(7)])
    records = list(sf.query("SELECT Id, LastName FROM Contact", batch_size=3))
    assert len(records) == 13 and len({r["Id"] for r in records}) == 13
    follow_ups = [path for _, path in org.state.request_log if "/query/" in path]
    assert len(follow_ups) == 4  # pages of 3, 3, 3, 3, 1


def test_count_and_query_one(sf):
    assert sf.count("Account") == 5
    assert sf.count("Account", "Industry = 'Technology'") == 2
    assert sf.query_one("SELECT Name FROM Account WHERE Name = 'Nobody'") is None


def test_syntax_errors_raise_immediately(sf):
    with pytest.raises(SalesforceMalformedQuery):
        sf.query("SELEC Id FROM Account")  # no iteration needed: the first page is fetched eagerly


def test_unknown_columns_are_reported(sf):
    with pytest.raises(SalesforceError) as exc:
        sf.query_all("SELECT Bogus FROM Account")
    assert exc.value.error_code == "INVALID_FIELD"


def test_soql_literals():
    assert soql_literal("O'Brien") == "'O\\'Brien'"
    assert soql_literal(None) == "null" and soql_literal(True) == "true" and soql_literal(5) == "5"
    assert soql_literal(date(2027, 1, 2)) == "2027-01-02"
    assert soql_literal(datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)) == "2027-01-02T03:04:05Z"
    assert soql_literal(["a", 1]) == "('a', 1)"


def test_soql_template_escapes_values():
    text = soql("SELECT Id FROM Account WHERE Name = {name} AND Id IN {ids}", name="A'B\\", ids=["x", "y"])
    assert text == "SELECT Id FROM Account WHERE Name = 'A\\'B\\\\' AND Id IN ('x', 'y')"
    with pytest.raises(KeyError):
        soql("SELECT Id FROM Account WHERE Name = {missing}")


def test_soql_injection_is_neutralised(sf):
    evil = "x' OR Name != '"
    assert sf.query_all(soql("SELECT Id FROM Account WHERE Name = {n}", n=evil)) == []
    assert len(sf.query_all("SELECT Id FROM Account WHERE Name = '" + evil + "'")) == 5  # what unescaped input does


# -- sObject Collections -----------------------------------------------------------------------
def test_create_many_reports_each_record(sf):
    results = sf.create_many("Account", [{"Name": "A1"}, {"Industry": "none"}, {"Name": "A3"}])
    assert [r["success"] for r in results] == [True, False, True]
    assert results[1]["errors"][0]["statusCode"] == "REQUIRED_FIELD_MISSING"
    assert sf.count("Account", "Name IN ('A1', 'A3')") == 2


def test_all_or_none_rolls_everything_back(sf):
    before = sf.count("Account")
    results = sf.create_many("Account", [{"Name": "ok"}, {"Industry": "bad"}], all_or_none=True)
    assert not any(r["success"] for r in results)
    assert results[0]["errors"][0]["statusCode"] == "ALL_OR_NONE_OPERATION_ROLLED_BACK"
    assert sf.count("Account") == before


def test_more_than_200_records_are_chunked(sf, org):
    results = sf.create_many("Lead", [{"LastName": f"L{i}", "Company": "Bulk Co"} for i in range(450)])
    assert len(results) == 450 and all(r["success"] for r in results)
    posts = [p for m, p in org.state.request_log if m == "POST" and p.endswith("/composite/sobjects")]
    assert len(posts) == 3  # 200 + 200 + 50


def test_update_many_and_delete_many(sf):
    ids = [sf.create("Lead", {"LastName": f"L{i}", "Company": "Tmp Co"}) for i in range(3)]
    updated = sf.update_many("Lead", [{"Id": i, "Status": "Working - Contacted"} for i in ids])
    assert all(r["success"] for r in updated)
    assert sf.count("Lead", "Status = 'Working - Contacted' AND Company = 'Tmp Co'") == 3

    with pytest.raises(ValueError):
        sf.update_many("Lead", [{"Status": "no id"}])

    deleted = sf.delete_many(ids)
    assert all(r["success"] for r in deleted)
    assert sf.count("Lead", "Company = 'Tmp Co'") == 0
    again = sf.delete_many(ids[:1])
    assert again[0]["errors"][0]["statusCode"] == "ENTITY_IS_DELETED"


# -- metadata ----------------------------------------------------------------------------------
def test_describe_limits_and_objects(sf):
    fields = {f["name"]: f for f in sf.describe("Account")["fields"]}
    assert fields["External_Id__c"]["externalId"] and not fields["Id"]["createable"]
    assert sf.limits()["DailyApiRequests"]["Max"] > 0
    assert {"Account", "Contact", "Lead", "Opportunity"} <= {o["name"] for o in sf.list_objects()}
    with pytest.raises(SalesforceNotFound):
        sf.describe("Imaginary__c")


def test_latest_api_version_is_discovered(org, make_auth):
    with SalesforceClient(make_auth(), api_version="latest") as client:
        assert client.api_version == org.state.versions[-1]
        assert client.limits()
    with SalesforceClient(make_auth(), api_version="v62") as client:  # "v62" is normalised to "62.0"
        assert client.api_version == "62.0"
    with pytest.raises(ValueError):
        SalesforceClient(make_auth(), api_version="sixty-two")


# -- resilience --------------------------------------------------------------------------------
def test_transient_errors_are_retried(sf, org):
    org.state.fail_next(503, count=2)
    assert "DailyApiRequests" in sf.limits()
    assert len([1 for m, p in org.state.request_log if p.endswith("/limits")]) == 3


def test_retries_give_up_eventually(sf, org):
    org.state.fail_next(503, count=10)
    with pytest.raises(SalesforceError) as exc:
        sf.limits()
    assert exc.value.status_code == 503 and exc.value.error_code == "SERVER_UNAVAILABLE"
    assert len(org.state.request_log) == 4  # the first attempt plus max_retries=3


def test_a_server_error_on_post_is_not_retried(sf, org):
    org.state.fail_next(500)
    with pytest.raises(SalesforceError):
        sf.create("Account", {"Name": "Only once"})
    assert [m for m, _ in org.state.request_log].count("POST") == 1
    assert sf.count("Account", "Name = 'Only once'") == 0


def test_a_503_on_post_is_retried(sf, org):
    org.state.fail_next(503)
    assert sf.create("Account", {"Name": "Second time lucky"})
    assert sf.count("Account", "Name = 'Second time lucky'") == 1


def test_rate_limit_error_is_typed_and_not_retried(sf, org):
    org.state.fail_next(403, code="REQUEST_LIMIT_EXCEEDED", message="TotalRequests Limit exceeded.")
    with pytest.raises(SalesforceRateLimitError):
        sf.limits()
    assert len(org.state.request_log) == 1


def test_network_failures_become_salesforce_errors():
    client = SalesforceClient(
        StaticTokenAuth(access_token="x", instance_url="http://127.0.0.1:1"),
        api_version="62.0", max_retries=1, backoff=0.0, timeout=2,
    )
    with pytest.raises(SalesforceError) as exc:
        client.limits()
    assert "Network error" in str(exc.value)
