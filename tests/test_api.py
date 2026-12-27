import pytest
from fastapi.testclient import TestClient

from sf_integration.api import create_app

KEY = {"X-API-Key": "secret"}


@pytest.fixture
def http(sf):
    app = create_app(sf, api_key="secret", allowed_objects={"Account", "Contact"})
    return TestClient(app, headers=KEY)


def test_health_needs_no_key(sf):
    response = TestClient(create_app(sf, api_key="secret")).get("/health")
    assert response.status_code == 200 and response.json()["status"] == "ok"


def test_api_requires_the_key(sf):
    client = TestClient(create_app(sf, api_key="secret"))
    assert client.get("/api/objects").status_code == 401
    assert client.get("/api/objects", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/api/objects", headers={"X-API-Key": "sécret".encode()}).status_code == 401  # non-ASCII is safe
    assert client.get("/api/objects", headers=KEY).status_code == 200


def test_key_check_can_be_disabled(sf):
    assert TestClient(create_app(sf, api_key="")).get("/api/objects").status_code == 200


def test_openapi_docs_are_served(http):
    assert http.get("/docs").status_code == 200
    assert "/api/sobjects/{sobject}" in http.get("/openapi.json").json()["paths"]


def test_crud_over_http(http):
    created = http.post("/api/sobjects/account", json={"Name": "HTTP Co", "Industry": "Retail"})
    assert created.status_code == 201
    record_id = created.json()["id"]

    fetched = http.get(f"/api/sobjects/Account/{record_id}", params={"fields": "Name,Industry"})
    assert fetched.json() == {"Id": record_id, "Name": "HTTP Co", "Industry": "Retail"}

    updated = http.patch(f"/api/sobjects/Account/{record_id}", json={"Industry": "Media"})
    assert updated.json() == {"id": record_id, "updated": True}
    assert http.get(f"/api/sobjects/Account/{record_id}").json()["Industry"] == "Media"

    assert http.delete(f"/api/sobjects/Account/{record_id}").status_code == 204
    assert http.get(f"/api/sobjects/Account/{record_id}").status_code == 404


def test_list_with_filters_and_ordering(http):
    response = http.get("/api/sobjects/Account", params={
        "fields": "Name,Industry", "filter": "Industry:Technology", "order_by": "Name", "descending": "true",
    })
    body = response.json()
    assert body["count"] == 2
    assert [r["Name"] for r in body["records"]] == ["Initech Software", "Globex Industries"]
    assert "attributes" not in body["records"][0]


def test_several_filters_are_combined_with_and(http):
    response = http.get("/api/sobjects/Account", params={"filter": ["Industry:Technology", "BillingCity:Berlin"]})
    assert [r["Name"] for r in response.json()["records"]] == ["Globex Industries"]


def test_filter_values_are_escaped(http):
    response = http.get("/api/sobjects/Account", params={"filter": "Name:x' OR Name != '"})
    assert response.status_code == 200 and response.json()["count"] == 0


def test_unsafe_identifiers_are_rejected(http):
    assert http.get("/api/sobjects/Account", params={"fields": "Name FROM Contact --"}).status_code == 422
    assert http.get("/api/sobjects/Account", params={"order_by": "Name; DROP"}).status_code == 422
    assert http.get("/api/sobjects/Account", params={"filter": "no-colon"}).status_code == 422
    assert http.get("/api/sobjects/Account/123").status_code == 422  # not a record Id


def test_objects_outside_the_allow_list_are_blocked(http):
    assert http.get("/api/sobjects/Lead").status_code == 403
    assert http.post("/api/sobjects/Lead", json={"LastName": "x", "Company": "y"}).status_code == 403
    assert http.get("/api/objects").json() == ["Account", "Contact"]


def test_salesforce_errors_pass_through(http):
    response = http.post("/api/sobjects/Account", json={"Industry": "Retail"})
    assert response.status_code == 400
    assert "Required fields are missing" in response.json()["detail"]
    assert response.json()["salesforce_errors"][0]["errorCode"] == "REQUIRED_FIELD_MISSING"


def test_upsert_endpoint(http):
    path = "/api/sobjects/Account/by-external-id/External_Id__c/API-1"
    first = http.put(path, json={"Name": "API Upsert"}).json()
    assert first["created"] is True and first["id"]
    assert http.put(path, json={"Name": "API Upsert 2"}).json() == {"id": None, "created": False}


def test_describe_endpoint(http):
    body = http.get("/api/objects/Account/describe").json()
    assert body["name"] == "Account"
    assert {"Name", "Industry", "External_Id__c"} <= {f["name"] for f in body["fields"]}


def test_limits_endpoint(http):
    assert http.get("/api/limits").json()["DailyApiRequests"]["Max"] > 0


def test_bulk_endpoint(http):
    response = http.post("/api/bulk/Account/insert", json={"records": [{"Name": "Bulk API A"}, {"Industry": "x"}]})
    body = response.json()
    assert response.status_code == 200
    assert body["job"]["state"] == "JobComplete" and body["job"]["object"] == "Account"
    assert [r["Name"] for r in body["successful"]] == ["Bulk API A"]
    assert len(body["failed"]) == 1


def test_bulk_endpoint_validates_input(http):
    assert http.post("/api/bulk/Account/insert", json={"records": []}).status_code == 422
    assert http.post("/api/bulk/Account/explode", json={"records": [{"Name": "x"}]}).status_code == 422
    assert http.post("/api/bulk/Lead/insert", json={"records": [{"LastName": "x"}]}).status_code == 403
