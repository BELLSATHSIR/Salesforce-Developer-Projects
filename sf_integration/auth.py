"""OAuth 2.0 authentication flows for Salesforce.

Every authenticator exposes ``get_token()`` and ``invalidate()``. Tokens are cached and thread-safe;
:class:`~sf_integration.client.SalesforceClient` renews them automatically when Salesforce answers 401.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

import requests

from .config import DEFAULT_LOGIN_URL, Settings
from .exceptions import SalesforceAuthError, SalesforceConfigError

TOKEN_PATH = "/services/oauth2/token"
JWT_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:jwt-bearer"


@dataclass
class Token:
    """An access token plus the instance URL it is valid for."""

    access_token: str
    instance_url: str
    token_type: str = "Bearer"
    refresh_token: str | None = None
    id_url: str | None = None
    scope: str | None = None
    issued_at: float = field(default_factory=time.time)
    expires_at: float | None = None  # Salesforce usually omits expiry; 401s trigger a refresh instead

    def is_expired(self, skew: float = 60.0) -> bool:
        return self.expires_at is not None and time.time() >= self.expires_at - skew

    @property
    def org_id(self) -> str | None:
        return self._id_parts()[0]

    @property
    def user_id(self) -> str | None:
        return self._id_parts()[1]

    def _id_parts(self) -> tuple[str | None, str | None]:
        # The identity URL looks like https://login.salesforce.com/id/<OrgId>/<UserId>
        if self.id_url:
            parts = self.id_url.rstrip("/").split("/")
            if len(parts) >= 2:
                return parts[-2], parts[-1]
        return None, None


class Authenticator:
    """Base class: obtains, caches and invalidates access tokens."""

    flow = "base"

    def __init__(
        self,
        login_url: str = DEFAULT_LOGIN_URL,
        *,
        session: requests.Session | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.login_url = login_url.rstrip("/")
        self.session = session or requests.Session()
        self.timeout = timeout
        self._token: Token | None = None
        self._lock = threading.RLock()

    def get_token(self, force: bool = False) -> Token:
        """Return a cached token, authenticating first if there is none (or ``force`` is set)."""
        with self._lock:
            if force or self._token is None or self._token.is_expired():
                self._token = self._authenticate()
            return self._token

    def invalidate(self) -> None:
        """Forget the cached token so the next ``get_token()`` logs in again."""
        with self._lock:
            self._token = None

    # -- hooks ---------------------------------------------------------------------------------
    def _payload(self) -> dict[str, str]:
        raise NotImplementedError

    def _authenticate(self) -> Token:
        return self._request_token(self._payload())

    # -- plumbing ------------------------------------------------------------------------------
    def _request_token(self, payload: dict[str, str]) -> Token:
        url = f"{self.login_url}{TOKEN_PATH}"
        try:
            resp = self.session.post(
                url, data=payload, headers={"Accept": "application/json"}, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise SalesforceAuthError(f"Could not reach the Salesforce login endpoint {url}: {exc}", url=url) from exc
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if resp.status_code != 200 or not body.get("access_token") or not body.get("instance_url"):
            code = body.get("error") or "AUTH_FAILED"
            detail = body.get("error_description") or body.get("error") or (resp.text or "")[:200] or resp.reason
            raise SalesforceAuthError(
                f"Salesforce rejected the '{self.flow}' login: {detail}",
                status_code=resp.status_code,
                errors=[{"errorCode": code, "message": detail}],
                url=url,
            )
        now = time.time()
        expires_in = body.get("expires_in")
        return Token(
            access_token=body["access_token"],
            instance_url=body["instance_url"].rstrip("/"),
            token_type=body.get("token_type") or "Bearer",
            refresh_token=body.get("refresh_token"),
            id_url=body.get("id"),
            scope=body.get("scope"),
            issued_at=now,
            expires_at=(now + float(expires_in)) if expires_in else None,
        )


class PasswordAuth(Authenticator):
    """OAuth username-password flow (legacy: often disabled in newer orgs, prefer JWT)."""

    flow = "password"

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        username: str,
        password: str,
        security_token: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.client_id = client_id
        self.client_secret = client_secret
        self.username = username
        self.password = password
        self.security_token = security_token

    def _payload(self) -> dict[str, str]:
        return {
            "grant_type": "password",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "username": self.username,
            "password": f"{self.password}{self.security_token}",
        }


class JWTBearerAuth(Authenticator):
    """OAuth JWT bearer flow: server-to-server login with a private key. No password, no refresh token."""

    flow = "jwt"

    def __init__(
        self,
        *,
        client_id: str,
        username: str,
        private_key: str,
        audience: str | None = None,
        lifetime: int = 180,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.client_id = client_id
        self.username = username
        self.private_key = private_key
        self.audience = (audience or self.login_url).rstrip("/")
        self.lifetime = lifetime

    def _assertion(self) -> str:
        try:
            import jwt  # PyJWT
        except ImportError as exc:  # pragma: no cover
            raise SalesforceConfigError("The JWT flow needs PyJWT with cryptography: pip install 'PyJWT[crypto]'") from exc
        now = int(time.time())
        claims = {"iss": self.client_id, "sub": self.username, "aud": self.audience, "exp": now + self.lifetime}
        try:
            signed = jwt.encode(claims, self.private_key, algorithm="RS256")
        except Exception as exc:  # unreadable / wrong kind of key
            raise SalesforceConfigError(f"Could not sign the JWT with the supplied private key: {exc}") from exc
        return signed.decode() if isinstance(signed, bytes) else signed

    def _payload(self) -> dict[str, str]:
        return {"grant_type": JWT_GRANT_TYPE, "assertion": self._assertion()}


class RefreshTokenAuth(Authenticator):
    """OAuth refresh-token flow: exchange a long-lived refresh token for access tokens."""

    flow = "refresh_token"

    def __init__(
        self, *, client_id: str, refresh_token: str, client_secret: str | None = None, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token

    def _payload(self) -> dict[str, str]:
        payload = {"grant_type": "refresh_token", "client_id": self.client_id, "refresh_token": self.refresh_token}
        if self.client_secret:
            payload["client_secret"] = self.client_secret
        return payload

    def _authenticate(self) -> Token:
        token = super()._authenticate()
        token.refresh_token = token.refresh_token or self.refresh_token
        return token


class ClientCredentialsAuth(Authenticator):
    """OAuth client-credentials flow. ``login_url`` must be your My Domain URL."""

    flow = "client_credentials"

    def __init__(self, *, client_id: str, client_secret: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.client_id = client_id
        self.client_secret = client_secret

    def _payload(self) -> dict[str, str]:
        return {
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }


class StaticTokenAuth(Authenticator):
    """Use an access token you already have (for example from ``sf org display``). Cannot renew itself."""

    flow = "token"

    def __init__(self, *, access_token: str, instance_url: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.access_token = access_token
        self.instance_url = instance_url.rstrip("/")

    def _authenticate(self) -> Token:
        return Token(access_token=self.access_token, instance_url=self.instance_url)


def build_authenticator(
    settings: Settings | None = None, *, session: requests.Session | None = None
) -> Authenticator:
    """Create the authenticator selected by ``SF_AUTH_FLOW`` and validate that its settings are present."""
    s = settings or Settings.from_env()
    flow = s.auth_flow.lower().replace("-", "_")
    common: dict[str, Any] = {"login_url": s.login_url, "timeout": s.timeout, "session": session}

    def require(values: dict[str, Any]) -> None:
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise SalesforceConfigError(
                f"SF_AUTH_FLOW={flow} needs these settings: {', '.join(missing)} "
                "(set them as environment variables or in a .env file)"
            )

    if flow == "password":
        require({
            "SF_CLIENT_ID": s.client_id, "SF_CLIENT_SECRET": s.client_secret,
            "SF_USERNAME": s.username, "SF_PASSWORD": s.password,
        })
        return PasswordAuth(
            client_id=s.client_id, client_secret=s.client_secret, username=s.username,
            password=s.password, security_token=s.security_token, **common,
        )
    if flow == "jwt":
        key = s.private_key_pem
        require({
            "SF_CLIENT_ID": s.client_id, "SF_USERNAME": s.username,
            "SF_PRIVATE_KEY or SF_PRIVATE_KEY_FILE": key,
        })
        return JWTBearerAuth(
            client_id=s.client_id, username=s.username, private_key=key, audience=s.jwt_audience, **common
        )
    if flow == "refresh_token":
        require({"SF_CLIENT_ID": s.client_id, "SF_REFRESH_TOKEN": s.refresh_token})
        return RefreshTokenAuth(
            client_id=s.client_id, client_secret=s.client_secret, refresh_token=s.refresh_token, **common
        )
    if flow == "client_credentials":
        require({"SF_CLIENT_ID": s.client_id, "SF_CLIENT_SECRET": s.client_secret})
        return ClientCredentialsAuth(client_id=s.client_id, client_secret=s.client_secret, **common)
    if flow == "token":
        require({"SF_ACCESS_TOKEN": s.access_token, "SF_INSTANCE_URL": s.instance_url})
        return StaticTokenAuth(access_token=s.access_token, instance_url=s.instance_url, **common)
    raise SalesforceConfigError(
        f"Unknown SF_AUTH_FLOW {s.auth_flow!r}. Use one of: password, jwt, refresh_token, client_credentials, token"
    )
