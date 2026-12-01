"""Read a chat bot token from OpenBao (KV v2) with an AppRole login.

Standard library only. Used by the bridge when ``chat.<provider>.openbao_path``
is set; then OpenBao is the only token source and every failure is an error
(no fallback to the environment or the token file).

* The AppRole login (role_id, secret_id) is read from one private file,
  ``~/.config/specify/autopilot/openbao-approle.json`` (mode 600). Never from
  the environment, so it cannot collide with a project's own ``BAO_*``
  variables, never reaches the agents' environment, and a detached bridge does
  not depend on the shell that started it.
* Each fetch is login, KV read, then ``revoke-self``: no OpenBao token outlives
  the fetch. The bot token is kept only in the bridge's memory.
* Plain http only to a loopback address; redirects are refused; TLS is verified
  against the system CAs or ``chat.openbao.ca_cert``.
* No secret (secret_id, OpenBao token, bot token) is ever put into an error
  message, a log, the health file or a process argument.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any

from .connector import SECRETS_DIR, ConnectorError, Http, make_http, read_private_file

LOGIN_FILE = "openbao-approle.json"
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
PATH_RE = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
# Shapes of OpenBao/Vault tokens and accessors, masked in anything OpenBao says back.
_SECRETISH = re.compile(r"\b(?:hv[sbr]\.[\w-]+|[sb]\.[A-Za-z0-9]{20,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b")


@dataclass(frozen=True)
class Settings:
    address: str
    mount: str
    approle_mount: str
    namespace: str
    ca_cert: str


def describe(chat_config: dict[str, Any], provider: str) -> str:
    """Where the token comes from, without any value: for status and check output."""
    section = chat_config.get(provider, {})
    bao = chat_config.get("openbao", {})
    address = str(bao.get("address") or "").strip().rstrip("/")
    mount = str(bao.get("mount") or "secret").strip().strip("/") or "secret"  # as settings() reads it
    path = str(section.get("openbao_path") or "").strip().strip("/")
    return f"openbao {address} kv {mount}/{path}#{str(section.get('openbao_field') or 'token').strip()}"


def settings(chat_config: dict[str, Any]) -> Settings:
    bao = chat_config.get("openbao") or {}
    address = str(bao.get("address", "")).strip().rstrip("/")
    if not address:
        raise ConnectorError("chat.openbao.address is empty (for example http://127.0.0.1:8200)", fatal=True)
    try:
        parsed = urllib.parse.urlsplit(address)
        parsed.port  # noqa: B018 - raises on a malformed port
    except ValueError:
        raise ConnectorError("chat.openbao.address is not a valid URL", fatal=True) from None
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise ConnectorError("chat.openbao.address must be an https:// URL (http:// only for 127.0.0.1)", fatal=True)
    if parsed.scheme == "http" and parsed.hostname not in LOOPBACK_HOSTS:
        raise ConnectorError("chat.openbao.address uses plain http to a remote host: the login and the token would "
                             "cross the network unencrypted. Use https://", fatal=True)
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise ConnectorError("chat.openbao.address must be just scheme://host:port", fatal=True)
    values = {}
    for key, default in (("mount", "secret"), ("approle_mount", "approle"), ("namespace", "")):
        value = str(bao.get(key) or default).strip().strip("/")
        if value and (not PATH_RE.fullmatch(value) or ".." in value.split("/")):
            raise ConnectorError(f"chat.openbao.{key} must be a plain path like 'secret'", fatal=True)
        values[key] = value
    return Settings(address=f"{parsed.scheme}://{parsed.netloc}", ca_cert=str(bao.get("ca_cert") or "").strip(),
                    **values)


def _kv_path(chat_config: dict[str, Any], provider: str) -> tuple[str, str]:
    section = chat_config.get(provider, {})
    path = str(section.get("openbao_path", "")).strip().strip("/")
    field = str(section.get("openbao_field") or "token").strip()
    if not PATH_RE.fullmatch(path) or ".." in path.split("/"):
        raise ConnectorError(f"chat.{provider}.openbao_path must be a plain KV path like 'spec-kit/slack'", fatal=True)
    if not re.fullmatch(r"[A-Za-z0-9._-]+", field):
        raise ConnectorError(f"chat.{provider}.openbao_field must be a field name like 'token'", fatal=True)
    return path, field


def _login_secret() -> dict[str, str]:
    data = read_private_file(LOGIN_FILE, what="OpenBao AppRole login")
    try:
        login = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError):
        login = None  # never echo the file's content
    if not (isinstance(login, dict) and isinstance(login.get("role_id"), str) and login["role_id"].strip()
            and isinstance(login.get("secret_id"), str) and login["secret_id"].strip()):
        raise ConnectorError(f"{(SECRETS_DIR / LOGIN_FILE).expanduser()} must be JSON with the string fields "
                             "role_id and secret_id", fatal=True)
    return {"role_id": login["role_id"].strip(), "secret_id": login["secret_id"].strip()}


def _errors(raw: bytes) -> str:
    """OpenBao's own error strings, clipped and masked."""
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ""
    errors = data.get("errors") if isinstance(data, dict) else None
    if not isinstance(errors, list):
        return ""
    text = "; ".join(str(e) for e in errors if isinstance(e, str))
    return _SECRETISH.sub("***", " ".join(text.split()))[:200]


class OpenBao:
    def __init__(self, config: Settings, http: Http | None = None) -> None:
        self.config = config
        self.http = http or make_http(config.ca_cert or None)

    def _call(self, step: str, method: str, path: str, token: str | None = None,
              payload: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {"Accept": "application/json"}
        if token:
            headers["X-Vault-Token"] = token
        if self.config.namespace:
            headers["X-Vault-Namespace"] = self.config.namespace
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        try:
            status, _headers, raw = self.http(method, f"{self.config.address}/v1/{path}", headers, body)
        except ConnectorError as exc:
            raise ConnectorError(f"openbao {step}: {exc}", retryable=exc.retryable, fatal=exc.fatal) from None
        if status >= 300:
            detail = _errors(raw)
            hint = {400: "check the role_id and secret_id (expired or used up?)",
                    403: "permission denied: check the policy and the secret_id's CIDR binding",
                    404: "not found: check the mount and path",
                    503: "OpenBao is sealed or unavailable"}.get(status, "")
            text = f"openbao {step}: HTTP {status}" + (f" ({detail})" if detail else "") + (f"; {hint}" if hint else "")
            raise ConnectorError(text, retryable=status >= 500 or status == 429, fatal=status < 500 and status != 429)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ConnectorError(f"openbao {step}: the response is not JSON", retryable=True) from None
        return data if isinstance(data, dict) else {}

    def read_token(self, path: str, field: str) -> tuple[str, str]:
        """(bot token, warning). The warning reports a failed revoke without secrets."""
        login = self._call("login", "POST", f"auth/{self.config.approle_mount}/login", payload=_login_secret())
        auth = login.get("auth")
        client_token = auth.get("client_token") if isinstance(auth, dict) else None
        if not isinstance(client_token, str) or not client_token:
            raise ConnectorError("openbao login: no client token in the response", fatal=True)
        warning = ""
        try:
            secret = self._call("read", "GET", f"{self.config.mount}/data/{path}", token=client_token)
        finally:
            try:
                self._call("revoke", "POST", "auth/token/revoke-self", token=client_token)
            except ConnectorError as exc:
                # The token read is still good; the login token simply expires by its TTL.
                warning = (f"{exc}; the login token was not revoked and expires by its TTL "
                           "(allow update on auth/token/revoke-self in the policy)")
        outer = secret.get("data")
        values = outer.get("data") if isinstance(outer, dict) else None
        if not isinstance(values, dict):
            raise ConnectorError(f"openbao read: {self.config.mount}/{path} is not a KV v2 secret "
                                 "(check chat.openbao.mount)", fatal=True)
        token = values.get(field)
        if not isinstance(token, str) or not token.strip():
            raise ConnectorError(f"openbao read: {self.config.mount}/{path} has no string field '{field}'", fatal=True)
        return token.strip(), warning


def fetch_token(chat_config: dict[str, Any], provider: str, http: Http | None = None) -> tuple[str, str]:
    path, field = _kv_path(chat_config, provider)
    return OpenBao(settings(chat_config), http).read_token(path, field)
