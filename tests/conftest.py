import os

import pytest

from mock_salesforce import MockOrg
from sf_integration import PasswordAuth, SalesforceClient

# Keep the suite hermetic: never route localhost traffic through a corporate proxy.
for _name in ("NO_PROXY", "no_proxy"):
    os.environ[_name] = ",".join(p for p in (os.environ.get(_name, ""), "127.0.0.1", "localhost") if p)


@pytest.fixture(scope="session")
def org():
    """One mock Salesforce org (real HTTP server on a free port) for the whole test session."""
    mock = MockOrg(port=0).start()
    yield mock
    mock.stop()


@pytest.fixture(autouse=True)
def fresh_org(org):
    org.reset()  # re-seed sample data, drop tokens, jobs and injected failures
    yield


@pytest.fixture
def make_auth(org):
    def factory(**overrides):
        s = org.state
        kwargs = dict(
            login_url=org.url, client_id=s.client_id, client_secret=s.client_secret,
            username=s.username, password=s.password,
        )
        kwargs.update(overrides)
        return PasswordAuth(**kwargs)

    return factory


@pytest.fixture
def sf(make_auth):
    client = SalesforceClient(make_auth(), api_version="62.0", backoff=0.0)
    client.bulk.poll_interval = 0.01
    yield client
    client.close()
