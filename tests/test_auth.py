import pytest

from sf_integration import (
    ClientCredentialsAuth,
    JWTBearerAuth,
    PasswordAuth,
    RefreshTokenAuth,
    SalesforceAuthError,
    SalesforceClient,
    SalesforceConfigError,
    Settings,
    StaticTokenAuth,
    build_authenticator,
)


@pytest.fixture(scope="module")
def private_key_pem():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def test_password_flow(org, make_auth):
    token = make_auth().get_token()
    assert token.access_token.startswith("00D")
    assert token.instance_url == org.url
    assert (token.org_id, token.user_id) == (org.state.org_id, org.state.user_id)


def test_security_token_is_appended_to_the_password(org, make_auth):
    assert make_auth(security_token=org.state.security_token).get_token().access_token


def test_wrong_password_is_rejected(make_auth):
    with pytest.raises(SalesforceAuthError) as exc:
        make_auth(password="wrong").get_token()
    assert exc.value.error_code == "invalid_grant"
    assert "authentication failure" in str(exc.value)


def test_unknown_client_id_is_rejected(make_auth):
    with pytest.raises(SalesforceAuthError) as exc:
        make_auth(client_id="nope").get_token()
    assert exc.value.error_code == "invalid_client_id"


def test_token_is_cached_until_invalidated(org, make_auth):
    auth = make_auth()
    assert auth.get_token() is auth.get_token()
    assert org.state.token_requests == 1
    auth.invalidate()
    auth.get_token()
    assert org.state.token_requests == 2


def test_refresh_token_flow(org):
    s = org.state
    auth = RefreshTokenAuth(
        login_url=org.url, client_id=s.client_id, client_secret=s.client_secret, refresh_token=s.refresh_token
    )
    token = auth.get_token()
    assert token.access_token and token.refresh_token == s.refresh_token


def test_revoked_refresh_token_is_rejected(org):
    auth = RefreshTokenAuth(login_url=org.url, client_id=org.state.client_id, refresh_token="revoked")
    with pytest.raises(SalesforceAuthError):
        auth.get_token()


def test_client_credentials_flow(org):
    s = org.state
    auth = ClientCredentialsAuth(login_url=org.url, client_id=s.client_id, client_secret=s.client_secret)
    assert auth.get_token().instance_url == org.url


def test_jwt_bearer_flow(org, private_key_pem):
    s = org.state
    auth = JWTBearerAuth(login_url=org.url, client_id=s.client_id, username=s.username, private_key=private_key_pem)
    assert auth.get_token().instance_url == org.url


def test_jwt_for_an_unapproved_user_is_rejected(org, private_key_pem):
    auth = JWTBearerAuth(
        login_url=org.url, client_id=org.state.client_id, username="stranger@example.com", private_key=private_key_pem
    )
    with pytest.raises(SalesforceAuthError) as exc:
        auth.get_token()
    assert "approved" in str(exc.value)


def test_jwt_with_an_unusable_key_is_a_config_error(org):
    auth = JWTBearerAuth(login_url=org.url, client_id="x", username="y", private_key="not a key")
    with pytest.raises(SalesforceConfigError):
        auth.get_token()


def test_static_token(org, make_auth):
    token = make_auth().get_token()
    auth = StaticTokenAuth(access_token=token.access_token, instance_url=token.instance_url)
    with SalesforceClient(auth, api_version="62.0") as client:
        assert "DailyApiRequests" in client.limits()


def test_expired_static_token_cannot_renew_itself(org, make_auth):
    token = make_auth().get_token()
    auth = StaticTokenAuth(access_token=token.access_token, instance_url=token.instance_url)
    client = SalesforceClient(auth, api_version="62.0")
    org.state.expire_tokens()
    with pytest.raises(SalesforceAuthError):
        client.limits()


def test_expired_session_is_renewed_transparently(org, sf):
    sf.limits()
    org.state.expire_tokens()
    assert "DailyApiRequests" in sf.limits()  # 401 -> log in again -> retry, invisibly
    assert org.state.token_requests == 2


def test_unreachable_login_url_is_an_auth_error():
    auth = PasswordAuth(
        login_url="http://127.0.0.1:1", client_id="a", client_secret="b", username="c", password="d", timeout=2
    )
    with pytest.raises(SalesforceAuthError) as exc:
        auth.get_token()
    assert "Could not reach" in str(exc.value)


def test_missing_settings_are_listed_by_name():
    with pytest.raises(SalesforceConfigError) as exc:
        build_authenticator(Settings(auth_flow="jwt", client_id="abc"))
    assert "SF_USERNAME" in str(exc.value) and "SF_PRIVATE_KEY" in str(exc.value)


def test_unknown_flow_is_rejected():
    with pytest.raises(SalesforceConfigError) as exc:
        build_authenticator(Settings(auth_flow="telepathy"))
    assert "Unknown SF_AUTH_FLOW" in str(exc.value)


def test_flow_is_chosen_from_settings():
    s = Settings(auth_flow="client-credentials", client_id="id", client_secret="secret")
    assert isinstance(build_authenticator(s), ClientCredentialsAuth)
    s = Settings(client_id="id", client_secret="secret", username="u", password="p")
    assert isinstance(build_authenticator(s), PasswordAuth)


def test_settings_from_an_env_mapping():
    s = Settings.from_env({
        "SF_AUTH_FLOW": "JWT", "SF_LOGIN_URL": "https://test.salesforce.com/",
        "SF_PRIVATE_KEY": "line1\\nline2", "SF_TIMEOUT": "12", "SF_MAX_RETRIES": "5",
    })
    assert s.auth_flow == "jwt"
    assert s.login_url == "https://test.salesforce.com"
    assert s.private_key_pem == "line1\nline2"
    assert (s.timeout, s.max_retries) == (12.0, 5)


def test_non_numeric_timeout_is_a_config_error():
    with pytest.raises(SalesforceConfigError):
        Settings.from_env({"SF_TIMEOUT": "fast"})


def test_jwt_flow_built_from_settings_with_a_key_file(org, private_key_pem, tmp_path):
    key_file = tmp_path / "server.key"
    key_file.write_text(private_key_pem)
    s = org.state
    settings = Settings(
        auth_flow="jwt", login_url=org.url, client_id=s.client_id, username=s.username,
        private_key_file=str(key_file),
    )
    with SalesforceClient(build_authenticator(settings), api_version="62.0") as client:
        assert "DailyApiRequests" in client.limits()


def test_jwt_private_key_may_be_given_on_one_line(org, private_key_pem):
    s = org.state
    settings = Settings(
        auth_flow="jwt", login_url=org.url, client_id=s.client_id, username=s.username,
        private_key=private_key_pem.strip().replace("\n", "\\n"),
    )
    assert build_authenticator(settings).get_token().access_token


def test_unreadable_key_file_is_a_config_error(tmp_path):
    settings = Settings(auth_flow="jwt", client_id="x", username="y", private_key_file=str(tmp_path / "missing.key"))
    with pytest.raises(SalesforceConfigError) as exc:
        build_authenticator(settings)
    assert "SF_PRIVATE_KEY_FILE" in str(exc.value)


def test_dotenv_file_is_loaded_but_never_overrides_the_environment(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("SF_CLIENT_ID=from-dotenv\nSF_USERNAME=dotenv-user\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SF_CLIENT_ID", "placeholder")
    monkeypatch.delenv("SF_CLIENT_ID")  # leaves it unset, and makes monkeypatch clean up what load_dotenv sets
    monkeypatch.setenv("SF_USERNAME", "real-env-user")
    s = Settings.from_env()
    assert s.client_id == "from-dotenv"
    assert s.username == "real-env-user"
