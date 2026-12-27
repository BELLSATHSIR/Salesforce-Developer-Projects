"""Salesforce API integration: OAuth 2.0, REST API, sObject Collections and Bulk API 2.0.

    from sf_integration import SalesforceClient, soql

    with SalesforceClient.from_env() as sf:
        account_id = sf.create("Account", {"Name": "Acme"})
        for rec in sf.query(soql("SELECT Id, Name FROM Account WHERE Name = {n}", n="Acme")):
            print(rec["Id"], rec["Name"])
"""
from ._version import __version__
from .auth import (
    Authenticator,
    ClientCredentialsAuth,
    JWTBearerAuth,
    PasswordAuth,
    RefreshTokenAuth,
    StaticTokenAuth,
    Token,
    build_authenticator,
)
from .bulk import BULK_NULL, BulkClient, BulkJobResult
from .client import SalesforceClient, UpsertResult, soql, soql_escape, soql_literal
from .config import Settings
from .exceptions import (
    SalesforceAuthError,
    SalesforceBulkError,
    SalesforceConfigError,
    SalesforceError,
    SalesforceMalformedQuery,
    SalesforceNotFound,
    SalesforceRateLimitError,
)

__all__ = [
    "__version__",
    "Authenticator", "ClientCredentialsAuth", "JWTBearerAuth", "PasswordAuth", "RefreshTokenAuth",
    "StaticTokenAuth", "Token", "build_authenticator",
    "BULK_NULL", "BulkClient", "BulkJobResult",
    "SalesforceClient", "UpsertResult", "soql", "soql_escape", "soql_literal",
    "Settings",
    "SalesforceAuthError", "SalesforceBulkError", "SalesforceConfigError", "SalesforceError",
    "SalesforceMalformedQuery", "SalesforceNotFound", "SalesforceRateLimitError",
]
