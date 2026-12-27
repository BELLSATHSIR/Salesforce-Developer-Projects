"""A small in-memory Salesforce look-alike for local development, demos and tests."""
from .server import MockOrg, OrgState

__all__ = ["MockOrg", "OrgState"]
