"""Configuration loaded from environment variables (and an optional .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, TypeVar

from .exceptions import SalesforceConfigError

DEFAULT_LOGIN_URL = "https://login.salesforce.com"
# Summer '26. Set SF_API_VERSION=68.0 (Winter '27) or "latest" to move forward.
DEFAULT_API_VERSION = "67.0"

T = TypeVar("T")


def load_env() -> None:
    """Load a ``.env`` file (searched upwards from the working directory) if python-dotenv is installed."""
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:  # python-dotenv is optional
        return
    path = find_dotenv(usecwd=True)
    if path:
        load_dotenv(path, override=False)


@dataclass(frozen=True)
class Settings:
    """Everything needed to build a client. Usually created with :meth:`Settings.from_env`."""

    auth_flow: str = "password"  # password | jwt | refresh_token | client_credentials | token
    login_url: str = DEFAULT_LOGIN_URL
    api_version: str = DEFAULT_API_VERSION
    client_id: str | None = None
    client_secret: str | None = None
    username: str | None = None
    password: str | None = None
    security_token: str = ""
    private_key: str | None = None
    private_key_file: str | None = None
    jwt_audience: str | None = None
    refresh_token: str | None = None
    access_token: str | None = None
    instance_url: str | None = None
    timeout: float = 30.0
    max_retries: int = 3

    @property
    def private_key_pem(self) -> str | None:
        """The PEM private key for the JWT flow, from ``SF_PRIVATE_KEY`` or ``SF_PRIVATE_KEY_FILE``."""
        if self.private_key:
            return self.private_key.replace("\\n", "\n")  # allow single-line keys in env files
        if self.private_key_file:
            path = Path(self.private_key_file).expanduser()
            try:
                return path.read_text(encoding="utf-8")
            except OSError as exc:
                raise SalesforceConfigError(f"Cannot read SF_PRIVATE_KEY_FILE '{path}': {exc}") from exc
        return None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        if env is None:
            load_env()
            env = os.environ

        def get(name: str, default: str | None = None) -> str | None:
            value = env.get(name)
            return value if value not in (None, "") else default

        def number(name: str, cast: Callable[[str], T], default: T) -> T:
            raw = get(name)
            if raw is None:
                return default
            try:
                return cast(raw)
            except ValueError as exc:
                raise SalesforceConfigError(f"{name} must be a number, got {raw!r}") from exc

        return cls(
            auth_flow=(get("SF_AUTH_FLOW", "password") or "password").lower(),
            login_url=(get("SF_LOGIN_URL", DEFAULT_LOGIN_URL) or DEFAULT_LOGIN_URL).rstrip("/"),
            api_version=get("SF_API_VERSION", DEFAULT_API_VERSION) or DEFAULT_API_VERSION,
            client_id=get("SF_CLIENT_ID"),
            client_secret=get("SF_CLIENT_SECRET"),
            username=get("SF_USERNAME"),
            password=get("SF_PASSWORD"),
            security_token=get("SF_SECURITY_TOKEN", "") or "",
            private_key=get("SF_PRIVATE_KEY"),
            private_key_file=get("SF_PRIVATE_KEY_FILE"),
            jwt_audience=get("SF_JWT_AUDIENCE"),
            refresh_token=get("SF_REFRESH_TOKEN"),
            access_token=get("SF_ACCESS_TOKEN"),
            instance_url=get("SF_INSTANCE_URL"),
            timeout=number("SF_TIMEOUT", float, 30.0),
            max_retries=number("SF_MAX_RETRIES", int, 3),
        )
