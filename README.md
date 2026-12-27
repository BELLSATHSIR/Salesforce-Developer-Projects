# Salesforce API Integration

A complete Python toolkit for integrating with Salesforce: a resilient **REST + Bulk API 2.0 client**, a **command-line tool**, and a small **REST service**, plus a **local mock Salesforce org** so you can run, demo and test everything without a Salesforce account.

- **Authentication**: OAuth 2.0 JWT bearer, client credentials, refresh token, username-password, or an access token you already hold. Tokens are cached and expired sessions are renewed automatically.
- **REST API**: SOQL with automatic pagination, create / read / update / delete, upsert by external Id, sObject Collections (batches of 200), describe, limits.
- **Bulk API 2.0**: ingest jobs (insert / update / upsert / delete) from lists of dicts or CSV files with per-row results, and query jobs for large result sets.
- **Resilience**: retries with back-off for 429 / 5xx / network errors (`Retry-After` honoured, POSTs retried only when that cannot create duplicates) and typed exceptions that carry Salesforce's error codes.
- **Safety**: `soql()` escapes values (no SOQL injection), identifiers are validated, and the REST service has an object allow-list and an optional API key.
- **Tested**: a pytest suite exercises all of it over real HTTP against the mock org.

```
 your code / CLI / REST service
              │
     SalesforceClient ── BulkClient          retries · re-login on 401 · typed errors
              │
        Authenticator                        jwt · client_credentials · refresh_token · password · token
              │
   Salesforce  (or the bundled mock org)
```

## Quick start (no Salesforce account needed)

Requires Python 3.10 or newer.

```bash
python -m venv .venv
source .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                   # Windows: copy .env.example .env
```

The default `.env` points at the mock org. In one terminal start it:

```bash
python -m mock_salesforce              # http://127.0.0.1:8080, seeded with sample accounts, contacts, ...
```

In another terminal use it:

```bash
python -m sf_integration auth-test
python -m sf_integration query "SELECT Name, Industry FROM Account ORDER BY Name"
python -m sf_integration create Account --set Name="Acme" --set Industry=Technology
python -m sf_integration bulk-load Account upsert examples/accounts.csv --external-id-field External_Id__c
python examples/quickstart.py          # a guided tour of the library
```

Run the REST service (interactive docs at <http://127.0.0.1:8000/docs>):

```bash
python -m sf_integration serve
curl "http://127.0.0.1:8000/api/sobjects/Account?fields=Name,Industry&filter=Industry:Technology"
```

Run the tests:

```bash
python -m pytest
```

> Tip: `pip install -e .` also installs the shorter commands `sfi` (same as `python -m sf_integration`) and `sfi-mock`.

## Connect a real org

1. Don't have one? A free Developer Edition org is available at <https://developer.salesforce.com/signup>.
2. Pick an auth flow and put its settings in `.env` (see the comments in [`.env.example`](.env.example)):

| `SF_AUTH_FLOW` | Best for | Settings it needs |
|---|---|---|
| `jwt` | servers, CI, scheduled jobs (recommended) | `SF_CLIENT_ID`, `SF_USERNAME`, `SF_PRIVATE_KEY_FILE` (or `SF_PRIVATE_KEY`) |
| `client_credentials` | server-to-server with a dedicated "run as" user | `SF_LOGIN_URL` (your My Domain URL), `SF_CLIENT_ID`, `SF_CLIENT_SECRET` |
| `refresh_token` | you already ran an interactive OAuth flow | `SF_CLIENT_ID`, `SF_REFRESH_TOKEN` (+ `SF_CLIENT_SECRET` if the app requires it) |
| `password` | quick experiments; legacy, often blocked by default in newer orgs | `SF_CLIENT_ID`, `SF_CLIENT_SECRET`, `SF_USERNAME`, `SF_PASSWORD` (+ `SF_SECURITY_TOKEN`) |
| `token` | an access token you already have, e.g. from `sf org display` | `SF_ACCESS_TOKEN`, `SF_INSTANCE_URL` |

`SF_LOGIN_URL` is `https://login.salesforce.com` for production and Developer Edition orgs, `https://test.salesforce.com` for sandboxes, or your My Domain URL.

**Setting up JWT bearer** (the details of the Setup screens change between releases, so follow the current Salesforce documentation for your org):

```bash
mkdir certs && openssl req -x509 -nodes -newkey rsa:2048 -days 365 \
  -keyout certs/server.key -out certs/server.crt -subj "/CN=sf-integration"
```

- In Setup, create an app that allows OAuth: an *External Client App*, or a *Connected App* if your org still offers them (Salesforce is steering new integrations towards External Client Apps). Give it the `api` scope, enable the JWT bearer flow, and upload `certs/server.crt`.
- Make sure the integration user is allowed to use the app (pre-authorised through a profile or permission set). Use a dedicated user with only the permissions the integration needs.
- Put the app's consumer key in `SF_CLIENT_ID`, the user's username in `SF_USERNAME`, and `SF_PRIVATE_KEY_FILE=./certs/server.key` in `.env`. Check it with `python -m sf_integration auth-test`.

Upserts need an *External ID* field. The examples use a custom Account field `External_Id__c` (Text, External ID, Unique): create it in Setup before running them against a real org.

The default API version is `67.0`. Set `SF_API_VERSION=68.0` (Winter '27) or `SF_API_VERSION=latest` to use something newer; pinning is the safer choice for production.

## Using the library

```python
from sf_integration import SalesforceClient, soql

with SalesforceClient.from_env() as sf:            # reads SF_* variables and .env
    account_id = sf.create("Account", {"Name": "Acme", "Industry": "Technology"})
    sf.update("Account", account_id, {"Phone": "+1 555 0100"})
    print(sf.get("Account", account_id, fields=["Name", "Phone"]))

    # SOQL: every page is fetched for you; soql() escapes the values
    query = soql("SELECT Id, Name FROM Account WHERE Industry = {industry} ORDER BY Name", industry="Technology")
    for record in sf.query(query):
        print(record["Id"], record["Name"])

    # Upsert on an external Id (the Id is only returned when a record is created)
    result = sf.upsert("Account", "External_Id__c", "ERP-1001", {"Name": "Acme"})
    print("created" if result.created else "updated")

    # Many records per call (chunks of 200), one result per record
    results = sf.create_many("Contact", [{"LastName": "Lovelace", "AccountId": account_id}])

    # Bulk API 2.0 for large loads: dicts, CSV text or a pathlib.Path
    job = sf.bulk.ingest("Account", "insert", [{"Name": "Bulk A"}, {"Name": "Bulk B"}])
    print(job.num_processed, job.num_failed, job.failed)     # failed rows keep your columns plus sf__Error
    for row in sf.bulk.query("SELECT Id, Name FROM Account"):  # rows are dicts of strings (CSV)
        print(row["Name"])
```

Handling errors:

```python
from sf_integration import SalesforceError, SalesforceNotFound

try:
    sf.create("Account", {"Industry": "Retail"})
except SalesforceError as exc:
    print(exc.status_code, exc.error_code, exc.message)   # 400 REQUIRED_FIELD_MISSING Required fields are missing: [Name]
```

Other exceptions: `SalesforceAuthError`, `SalesforceNotFound`, `SalesforceMalformedQuery`, `SalesforceRateLimitError`, `SalesforceBulkError`, `SalesforceConfigError`; all derive from `SalesforceError`.

Building the client yourself instead of using the environment:

```python
from sf_integration import JWTBearerAuth, SalesforceClient

auth = JWTBearerAuth(client_id="3MVG...", username="integration@example.com",
                     private_key=open("certs/server.key").read(), login_url="https://login.salesforce.com")
sf = SalesforceClient(auth, api_version="67.0", max_retries=5)
```

Bulk API notes: empty CSV cells leave a field untouched on update/upsert; use `BULK_NULL` (`"#N/A"`) to set a field to null. Uploads are limited to 100 MB per job by default (Salesforce's limit is 150 MB), so split very large files.

## Command line

Run `python -m sf_integration --help` (or `sfi --help`) and `... <command> --help`.

| Command | What it does |
|---|---|
| `auth-test` | log in and show instance URL, org / user Id, API version, remaining API calls |
| `limits` | the org's API limits |
| `objects [--search TEXT]` | list sObjects |
| `describe <Object>` | fields, types, lengths, external-Id flags |
| `query "<SOQL>" [--format table\|json\|csv] [-o FILE]` | run a query, all pages |
| `get <Object> <Id> [--fields A,B]` | one record as JSON |
| `create <Object> --set Field=Value ... [--json '{...}']` | create a record |
| `update <Object> <Id> --set ...` | update a record |
| `upsert <Object> <ExternalIdField> <value> --set ...` | create or update by external Id |
| `delete <Object> <Id>` | delete a record |
| `bulk-load <Object> <insert\|update\|upsert\|delete\|hardDelete> <file.csv> [--external-id-field F]` | Bulk API 2.0 load; failed rows go to `<file>.errors.csv` and the exit code is 1 |
| `bulk-query "<SOQL>" [--format ...] [-o FILE]` | Bulk API 2.0 query for big result sets |
| `serve [--host H] [--port P]` | start the REST service |
| `mock [--port P]` | start the mock org |

`--set` values are sent as strings, which Salesforce converts; use `--json` when you want exact types. Add `-v` before the command to log every HTTP call.

## REST service

`python -m sf_integration serve` starts a FastAPI app (Swagger UI at `/docs`) that exposes a guarded subset of Salesforce so other systems can integrate with it without holding Salesforce credentials.

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | liveness (does not call Salesforce; never needs the API key) |
| GET | `/api/limits` | org limits |
| GET | `/api/objects` | objects this service exposes |
| GET | `/api/objects/{sobject}/describe` | field metadata |
| GET | `/api/sobjects/{sobject}?fields=Id,Name&filter=Field:Value&order_by=Name&descending=false&limit=25` | list records; `filter` is repeatable, exact text match |
| POST | `/api/sobjects/{sobject}` | create (JSON body of fields) |
| GET / PATCH / DELETE | `/api/sobjects/{sobject}/{id}` | read (`?fields=`) / update / delete |
| PUT | `/api/sobjects/{sobject}/by-external-id/{field}/{value}` | upsert |
| POST | `/api/bulk/{sobject}/{operation}` | Bulk API job from `{"records": [...], "external_id_field": "..."}`; waits for the result |

Safety rails: only objects listed in `SF_API_ALLOWED_OBJECTS` are reachable (default `Account,Contact,Lead,Opportunity,Case`); field names, order-by and filters are validated and escaped; there is no raw-SOQL endpoint; when `API_KEY` is set every `/api/*` call needs an `X-API-Key` header. Salesforce errors are passed through (`{"detail": ..., "salesforce_errors": [...]}`) with a matching status code (400, 404, 429; 502 for upstream auth or server failures). Put the service behind HTTPS before exposing it beyond your machine.

With Docker: `docker compose up --build` starts the mock org on :8080 and the service on :8000.

## Configuration reference

| Variable | Default | Meaning |
|---|---|---|
| `SF_AUTH_FLOW` | `password` | `jwt`, `client_credentials`, `refresh_token`, `password` or `token` |
| `SF_LOGIN_URL` | `https://login.salesforce.com` | login endpoint / My Domain URL |
| `SF_API_VERSION` | `67.0` | REST / Bulk API version, or `latest` |
| `SF_CLIENT_ID`, `SF_CLIENT_SECRET` | | the app's consumer key and secret |
| `SF_USERNAME`, `SF_PASSWORD`, `SF_SECURITY_TOKEN` | | user credentials (password flow; username also for JWT) |
| `SF_PRIVATE_KEY_FILE` / `SF_PRIVATE_KEY` | | RSA private key for JWT (file path, or PEM text with `\n` for newlines) |
| `SF_JWT_AUDIENCE` | `SF_LOGIN_URL` | JWT `aud` claim if it must differ (e.g. an Experience Cloud site URL) |
| `SF_REFRESH_TOKEN` | | refresh-token flow |
| `SF_ACCESS_TOKEN`, `SF_INSTANCE_URL` | | token flow |
| `SF_TIMEOUT` | `30` | seconds per HTTP request |
| `SF_MAX_RETRIES` | `3` | retries for 429 / 5xx / network errors |
| `API_KEY` | | require `X-API-Key` on `/api/*` |
| `SF_API_ALLOWED_OBJECTS` | `Account,Contact,Lead,Opportunity,Case` | objects the REST service exposes |

Real environment variables win over `.env`.

## How it works

Every call goes through `SalesforceClient.request()`: get the cached token (log in if needed), send the request, and then:

- **401**: the session expired, so the authenticator logs in again and the call is repeated once;
- **429 / 500 / 502 / 503 / 504 and network errors**: exponential back-off with jitter, up to `max_retries`, honouring `Retry-After`. A POST is only repeated after 429 or 503 (or a failed connect), so a request that may have reached Salesforce can't create a record twice;
- **any other 4xx / 5xx**: a typed exception with the status code and Salesforce's `errorCode`, `message` and `fields`.

SOQL results are paged lazily by following `nextRecordsUrl`. Bulk jobs are created, filled with CSV, closed, polled (with growing intervals) and their success / failure / unprocessed rows downloaded.

## The mock org

`python -m mock_salesforce` is a few hundred lines of standard-library Python that imitate the parts of Salesforce this project uses, so the CLI, service and tests run offline and deterministically.

- **OAuth**: password, refresh-token, client-credentials and JWT-bearer grants (the JWT signature is not verified, its claims are).
- **REST**: Account, Contact, Lead and Opportunity with required-field and read-only-field validation, CRUD, upsert on `External_Id__c`, `describe`, `limits`, sObject Collections with `allOrNone`.
- **SOQL**: `WHERE` with `AND` / `OR` / `NOT`, comparisons, `LIKE`, `IN`, `null`; `ORDER BY`, `LIMIT`, `OFFSET`, `COUNT()`, parent fields such as `Account.Name`, and pagination.
- **Bulk API 2.0**: ingest and query jobs that move through `UploadComplete` → `InProgress` → `JobComplete` as you poll.
- **Test hooks** (used by the suite): `org.state.expire_tokens()` and `org.state.fail_next(status, count)`.

It does not implement SOSL, `GROUP BY` / aggregates beyond `COUNT()`, subqueries, date literals such as `TODAY`, permissions, validation rules or triggers. It follows Salesforce's documented request and response shapes, but it is a stand-in: try your integration against a sandbox before you rely on it in production.

## Project layout

```
sf_integration/        the package
  auth.py              OAuth flows + token cache
  client.py            REST client, SOQL helpers, error mapping
  bulk.py              Bulk API 2.0
  config.py            settings from the environment / .env
  cli.py               the `sfi` command
  api.py               FastAPI service
  exceptions.py  utils.py
mock_salesforce/       the local mock org (server.py) and its tiny SOQL engine (soql.py)
tests/                 pytest suite (runs against the mock over HTTP)
examples/              quickstart.py, accounts.csv
Dockerfile · docker-compose.yml · .github/workflows/ci.yml · .env.example
```

## Security notes

- `.env`, `*.key` and `certs/` are git-ignored. Never commit credentials, and rotate anything that leaks.
- Prefer JWT bearer or client credentials with a dedicated integration user that has only the permissions it needs. Avoid the username-password flow in production.
- Build SOQL containing external input with `soql()` (or pass values through the REST service's `filter` parameter), never with string concatenation.
- Set `API_KEY` and serve over HTTPS if the REST service is reachable by anything other than you.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `invalid_grant: authentication failure` (password flow) | wrong password or missing security token, IP restrictions, or the username-password flow is disabled in the org |
| `invalid_grant: user hasn't approved this consumer` (JWT) | the user isn't pre-authorised for the app, or the certificate uploaded to the app doesn't match your private key |
| `invalid_client_id` | wrong consumer key, or `SF_LOGIN_URL` points at the wrong environment (production vs sandbox vs My Domain) |
| `INVALID_FIELD ... External_Id__c` | create the External ID custom field the examples assume |
| `REQUEST_LIMIT_EXCEEDED` | daily API limit reached: check `sfi limits`; use Bulk API for large volumes |
| `Network error` calling `127.0.0.1` behind a corporate proxy | set `NO_PROXY=127.0.0.1,localhost` |
| garbled non-ASCII text in a Windows terminal | use Windows Terminal or run `chcp 65001`; files and API calls are UTF-8 regardless |
