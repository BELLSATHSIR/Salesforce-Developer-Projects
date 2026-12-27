import json

import pytest

from sf_integration.cli import main


@pytest.fixture
def cli_env(monkeypatch, org):
    s = org.state
    for name, value in {
        "SF_AUTH_FLOW": "password", "SF_LOGIN_URL": org.url, "SF_API_VERSION": "62.0",
        "SF_CLIENT_ID": s.client_id, "SF_CLIENT_SECRET": s.client_secret,
        "SF_USERNAME": s.username, "SF_PASSWORD": s.password,
    }.items():
        monkeypatch.setenv(name, value)


def run(capsys, *argv):
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_auth_test_prints_the_connection(cli_env, capsys, org):
    code, out, _ = run(capsys, "auth-test")
    assert code == 0
    assert org.url in out and org.state.org_id in out and "62.0" in out


def test_query_as_json(cli_env, capsys):
    code, out, _ = run(capsys, "query", "SELECT Name FROM Account WHERE Industry = 'Healthcare'", "--format", "json")
    assert code == 0 and json.loads(out) == [{"Name": "Umbrella Health"}]


def test_query_as_a_table_and_as_csv(cli_env, capsys):
    soql_text = "SELECT Name, Industry FROM Account ORDER BY Name LIMIT 2"
    _, table, _ = run(capsys, "query", soql_text)
    lines = table.splitlines()
    assert lines[0].split() == ["Name", "Industry"]
    assert lines[2].startswith("Acme Corporation") and lines[-1] == "2 rows"

    _, csv_text, _ = run(capsys, "query", soql_text, "--format", "csv")
    assert csv_text.splitlines() == ["Name,Industry", "Acme Corporation,Manufacturing", "Globex Industries,Technology"]


def test_query_to_a_file_with_relationship_columns(cli_env, capsys, tmp_path):
    target = tmp_path / "out.csv"
    code, out, _ = run(
        capsys, "query", "SELECT LastName, Account.Name FROM Contact WHERE LastName = 'Hopper'",
        "--format", "csv", "-o", str(target),
    )
    assert code == 0 and "Wrote" in out
    assert target.read_text(encoding="utf-8").splitlines() == ["LastName,Account.Name", "Hopper,Acme Corporation"]


def test_create_get_update_upsert_delete(cli_env, capsys):
    code, out, _ = run(capsys, "create", "Account", "--set", "Name=CLI Co", "--set", "Industry=Retail")
    assert code == 0
    record_id = out.split()[-1]

    _, out, _ = run(capsys, "get", "Account", record_id, "--fields", "Name,Industry")
    assert json.loads(out) == {"Id": record_id, "Name": "CLI Co", "Industry": "Retail"}

    run(capsys, "update", "Account", record_id, "--json", '{"NumberOfEmployees": 42}')
    _, out, _ = run(capsys, "get", "Account", record_id, "--fields", "NumberOfEmployees")
    assert json.loads(out)["NumberOfEmployees"] == 42

    _, out, _ = run(capsys, "upsert", "Account", "External_Id__c", "CLI-1", "--set", "Name=Upserted")
    assert out.startswith("Created Account ")
    _, out, _ = run(capsys, "upsert", "Account", "External_Id__c", "CLI-1", "--set", "Name=Upserted again")
    assert out.startswith("Updated Account")

    code, out, _ = run(capsys, "delete", "Account", record_id)
    assert code == 0 and "Deleted" in out


def test_errors_exit_with_code_1(cli_env, capsys):
    code, _, err = run(capsys, "get", "Account", "001000000000000AAA")
    assert code == 1 and err.startswith("Error:")
    code, _, err = run(capsys, "create", "Account", "--set", "Industry=Retail")
    assert code == 1 and "REQUIRED_FIELD_MISSING" in err


def test_bad_arguments_exit_with_a_message(cli_env, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["create", "Account"])
    assert "Nothing to send" in str(exc.value)
    with pytest.raises(SystemExit) as exc:
        main(["create", "Account", "--set", "oops"])
    assert "Field=Value" in str(exc.value)


def test_bulk_load_writes_failed_rows_to_a_file(cli_env, capsys, tmp_path):
    source = tmp_path / "accounts.csv"
    source.write_text("Name,Industry\nCLI Bulk A,Retail\n,Retail\n", encoding="utf-8")
    code, out, _ = run(capsys, "bulk-load", "Account", "insert", str(source), "--poll-interval", "0.01")
    assert code == 1 and "2 processed, 1 failed" in out
    assert "REQUIRED_FIELD_MISSING" in (tmp_path / "accounts.errors.csv").read_text(encoding="utf-8")


def test_bulk_upsert_and_bulk_query(cli_env, capsys, tmp_path):
    source = tmp_path / "upsert.csv"
    source.write_text("External_Id__c,Name\nCLI-B1,Bulk Upsert One\nCLI-B2,Bulk Upsert Two\n", encoding="utf-8")
    code, out, _ = run(capsys, "bulk-load", "Account", "upsert", str(source),
                       "--external-id-field", "External_Id__c", "--poll-interval", "0.01")
    assert code == 0 and "2 processed, 0 failed" in out

    code, out, _ = run(capsys, "bulk-query", "SELECT Name FROM Account WHERE Name LIKE 'Bulk Upsert%' ORDER BY Name",
                       "--poll-interval", "0.01", "--format", "json")
    assert code == 0 and [r["Name"] for r in json.loads(out)] == ["Bulk Upsert One", "Bulk Upsert Two"]


def test_bulk_load_reports_a_missing_file(cli_env, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["bulk-load", "Account", "insert", "does-not-exist.csv"])
    assert "File not found" in str(exc.value)


def test_limits_objects_and_describe(cli_env, capsys):
    _, out, _ = run(capsys, "limits")
    assert "DailyApiRequests" in out
    _, out, _ = run(capsys, "objects", "--search", "opp")
    assert "Opportunity" in out and "Account" not in out
    _, out, _ = run(capsys, "describe", "Account", "--format", "csv")
    assert "External_Id__c" in out


def test_missing_configuration_is_reported(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env here
    for name in ("SF_CLIENT_ID", "SF_CLIENT_SECRET", "SF_USERNAME", "SF_PASSWORD", "SF_AUTH_FLOW"):
        monkeypatch.delenv(name, raising=False)
    code, _, err = run(capsys, "limits")
    assert code == 1 and "SF_CLIENT_ID" in err
