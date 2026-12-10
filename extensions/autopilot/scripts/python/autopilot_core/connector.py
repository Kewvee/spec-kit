"""The interface every chat-app connector implements, and how one is chosen.

A connector knows one chat app's API (``slack.py``, ``discord.py``) and
nothing about the autopilot. The bridge talks to exactly one of them. Each is
standard library only, with HTTP injected so tests never touch the network.

Secrets: a connector gets its bot token from the bridge. With
``chat.<provider>.openbao_path`` set, the token is read from OpenBao and nowhere
else (``openbao.py``). Otherwise it comes from the environment variable named by
``chat.<provider>.token_env``, then from ``~/.config/specify/autopilot/<provider>-token``.
Tokens never appear in the config files, the journal or any output.
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import re
import ssl
import stat
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

PROVIDERS = ("slack", "discord")
# Status tags the bridge applies (Discord forum tags; Slack shows them in the header).
TAG_NAMES = ("run", "epic", "pending", "running", "needs-owner", "merged", "failed", "blocked", "landed")
SECRETS_DIR = Path("~/.config/specify/autopilot")
# Speaker names in the chat app. The conductor's older names ("lead", "autopilot") map to it.
DISPLAY = {"conductor": "Conductor", "lead": "Conductor", "autopilot": "Conductor", "reviewer": "Reviewer",
           "owner": "Product owner (via agent chat)"}

# (method, url, headers, body) -> (status, headers, body)
Http = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]


def display_name(author: str) -> str:
    if author.startswith("dev-"):
        return f"Developer {author[4:]}"
    return DISPLAY.get(author, author)


@dataclass(frozen=True)
class Caps:
    hidden_metadata: bool = False
    tags: bool = False
    edit_status: bool = False
    custom_names: bool = True
    top_level: bool = False
    max_text: int = 2000
    files: bool = False  # can upload a file into a thread


@dataclass
class Out:
    author: str
    text: str
    mention_owner: bool = False
    meta: dict[str, str] = field(default_factory=dict)
    # A status line: a thread reply that is also shown in the channel (Slack
    # "also send to channel"). Apps without that ignore it.
    broadcast: bool = False


@dataclass
class Inbound:
    ref: str
    author_id: str
    is_bot: bool
    text: str


class ConnectorError(RuntimeError):
    """A failed chat API call.

    ``retryable``: try again later (rate limit, outage), after ``retry_after``
    seconds when known. ``fatal``: credentials or permissions are wrong; stop
    delivering and report it instead of retrying in a loop.
    ``auth``: the token itself was rejected (fatal too); a token from OpenBao
    is read again once.
    """

    def __init__(self, message: str, *, retryable: bool = False, retry_after: float | None = None,
                 fatal: bool = False, auth: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after
        self.fatal = fatal or auth
        self.auth = auth  # the chat app rejected the token itself (revoked, expired, rotated)


class Connector(Protocol):
    name: str
    caps: Caps

    def check(self) -> dict[str, Any]: ...
    def open_thread(self, title: str, status: str, tags: list[str], first: Out) -> str: ...
    def post(self, thread: str, message: Out) -> list[str]: ...
    def set_status(self, thread: str, title: str, status: str, tags: list[str]) -> None: ...
    def fetch(self, thread: str, cursor: str | None) -> tuple[list[Inbound], str]: ...
    def fetch_top_level(self, cursor: str | None) -> tuple[list[Inbound], str]: ...
    def acknowledge(self, thread: str, ref: str, ok: bool) -> None: ...
    def react(self, thread: str, ref: str, name: str) -> None: ...
        # name: white_check_mark, eyes, warning, octagonal_sign, +1 or question


def split_text(text: str, limit: int) -> list[str]:
    """Split on line boundaries into chunks no longer than ``limit``."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    return [c.rstrip("\n") for c in chunks if c.strip()]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib re-sends every header, Authorization included, to wherever a redirect
    points (another host, or plain http). The chat APIs never redirect: refuse."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_http(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, dict[str, str], bytes]:
    return _open(_OPENER, method, url, headers, body)


def make_http(ca_cert: str | None = None) -> Http:
    """HTTP that never follows redirects; verified against ``ca_cert`` (a CA bundle) when given."""
    if not ca_cert:
        return urllib_http
    path = Path(ca_cert).expanduser()
    if not path.is_file():
        raise ConnectorError(f"chat.openbao.ca_cert: {path} is not a file", fatal=True)
    try:
        context = ssl.create_default_context(cafile=str(path))
    except (ssl.SSLError, OSError) as exc:
        raise ConnectorError(f"chat.openbao.ca_cert: cannot load {path} ({type(exc).__name__})", fatal=True) from None
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context))
    return lambda method, url, headers, body: _open(opener, method, url, headers, body)


def _open(opener: urllib.request.OpenerDirector, method: str, url: str, headers: dict[str, str],
          body: bytes | None) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with opener.open(request, timeout=30) as response:  # noqa: S310 - fixed https API hosts
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise ConnectorError(f"unexpected redirect (HTTP {exc.code}), not followed", retryable=True) from None
        return exc.code, dict(exc.headers.items()) if exc.headers else {}, exc.read() or b""
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        # HTTPException: a truncated or garbled response (IncompleteRead) is an outage, not a crash.
        raise ConnectorError(f"network error: {type(exc).__name__}: {exc}", retryable=True) from None


def read_private_file(name: str, *, what: str, missing_ok: bool = False) -> str | None:
    """A secret file in ``SECRETS_DIR``: a regular file (never a symlink), owned by
    this user and readable by nobody else. Its content never appears in an error."""
    path = (SECRETS_DIR / name).expanduser()
    try:
        # O_NONBLOCK: a FIFO planted here must not hang the bridge before the S_ISREG check.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        if missing_ok:
            return None
        raise ConnectorError(f"no {what}: create {path} (mode 600)", fatal=True) from None
    except OSError as exc:
        if exc.errno == errno.ELOOP or path.is_symlink():
            raise ConnectorError(f"{path} is a symbolic link; secret files must be plain files "
                                 "(copy the secret into it instead of linking)", fatal=True) from None
        raise ConnectorError(f"cannot open {path} ({type(exc).__name__}: {exc.strerror})", fatal=True) from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ConnectorError(f"{path} is not a regular file", fatal=True)
        if os.name != "nt":
            if info.st_mode & 0o077:
                raise ConnectorError(f"{path} can be read by other users of this machine: run `chmod 600 {path}` "
                                     "(and revoke the secret if they may have read it)", fatal=True)
            if hasattr(os, "getuid") and info.st_uid != os.getuid():
                raise ConnectorError(f"{path} belongs to another user", fatal=True)
        raw = handle.read(64 * 1024)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ConnectorError(f"{path} is not UTF-8 text", fatal=True) from None


def uses_openbao(provider: str, chat_config: dict[str, Any]) -> bool:
    return bool(str(chat_config.get(provider, {}).get("openbao_path") or "").strip())


def token_source(provider: str, chat_config: dict[str, Any]) -> str:
    """Where the bot token comes from, without any value."""
    if uses_openbao(provider, chat_config):
        from .openbao import describe

        return describe(chat_config, provider)
    env_name = str(chat_config.get(provider, {}).get("token_env") or "").strip()
    return f"${env_name} or {(SECRETS_DIR / f'{provider}-token').expanduser()}"


def resolve_token(provider: str, chat_config: dict[str, Any], bao_http: Http | None = None) -> tuple[str, str]:
    """(bot token, warning). With ``openbao_path`` set, OpenBao is the only source and
    a failure is an error; otherwise the environment variable, then the token file."""
    if uses_openbao(provider, chat_config):
        from .openbao import fetch_token

        return fetch_token(chat_config, provider, bao_http)
    return read_token(provider, chat_config), ""


def read_token(provider: str, chat_config: dict[str, Any]) -> str:
    """The bot token: the configured environment variable, else the private token file."""
    env_name = str(chat_config.get(provider, {}).get("token_env") or "").strip()
    if env_name and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
        raise ConnectorError(f"chat.{provider}.token_env must name an environment variable", fatal=True)
    if env_name and os.environ.get(env_name, "").strip():
        return os.environ[env_name].strip()
    path = (SECRETS_DIR / f"{provider}-token").expanduser()
    token = (read_private_file(f"{provider}-token", what=f"{provider} bot token", missing_ok=True) or "").strip()
    if token:
        return token
    raise ConnectorError(
        f"no {provider} bot token: set ${env_name or 'the token_env variable'} or write it to {path} (mode 600)",
        fatal=True,
    )


def role_token(role: str, chat_config: dict[str, Any], bao_http: Http | None = None) -> str | None:
    """A Slack role app's own bot token, or None when that role has none (it then posts
    through the Conductor's app). Same sources as the main token, per role:
    ``roles.<role>.openbao_path`` (then the only source), ``roles.<role>.token_env``,
    or ``~/.config/specify/autopilot/slack-<role>-token``."""
    section = chat_config.get("slack", {}).get("roles", {}).get(role) or {}
    if str(section.get("openbao_path") or "").strip():
        from .openbao import fetch_token

        borrowed = {**chat_config, "slack": {**chat_config.get("slack", {}),
                                             "openbao_path": section["openbao_path"],
                                             "openbao_field": section.get("openbao_field") or "token"}}
        token, _ = fetch_token(borrowed, "slack", bao_http)
        return token
    env_name = str(section.get("token_env") or "").strip()
    if env_name and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name) and os.environ.get(env_name, "").strip():
        return os.environ[env_name].strip()
    token = (read_private_file(f"slack-{role}-token", what=f"slack {role} bot token", missing_ok=True) or "").strip()
    return token or None


def app_token(chat_config: dict[str, Any], bao_http: Http | None = None) -> str | None:
    """The Conductor app's app-level token for Socket Mode, or None (then the bridge polls)."""
    slack = chat_config.get("slack", {})
    if str(slack.get("app_openbao_path") or "").strip():
        from .openbao import fetch_token

        borrowed = {**chat_config, "slack": {**slack, "openbao_path": slack["app_openbao_path"],
                                             "openbao_field": slack.get("app_openbao_field") or "app_token"}}
        token, _ = fetch_token(borrowed, "slack", bao_http)
        return token
    env_name = str(slack.get("app_token_env") or "").strip()
    if env_name and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name) and os.environ.get(env_name, "").strip():
        return os.environ[env_name].strip()
    return (read_private_file("slack-app-token", what="slack app-level token", missing_ok=True) or "").strip() or None


def role_token_source(role: str, chat_config: dict[str, Any]) -> str:
    section = chat_config.get("slack", {}).get("roles", {}).get(role) or {}
    if str(section.get("openbao_path") or "").strip():
        from .openbao import describe

        return describe({**chat_config, "slack": {"openbao_path": section["openbao_path"],
                                                  "openbao_field": section.get("openbao_field") or "token"}}, "slack")
    return f"${section.get('token_env') or '-'} or {(SECRETS_DIR / f'slack-{role}-token').expanduser()}"


def make_role_connectors(config: dict[str, Any], http: Http | None = None,
                         bao_http: Http | None = None) -> dict[str, Connector]:
    """The Reviewer's and the Developer's own Slack apps, where they have a token."""
    chat = config["chat"]
    if chat["provider"] != "slack":
        return {}
    found: dict[str, Connector] = {}
    for role in ("reviewer", "developer"):
        token = role_token(role, chat, bao_http)
        if token:
            found[role] = _build("slack", chat, token, http)
    return found


def secret_file(name: str) -> Path:
    path = (SECRETS_DIR / name).expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def write_secret(name: str, data: dict[str, Any]) -> None:
    path = secret_file(name)
    # Never follow a planted symlink; tighten a file that already existed with a looser mode.
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        problem = "it is a symbolic link" if exc.errno == errno.ELOOP else exc.strerror
        raise ConnectorError(f"cannot write {path} ({problem})", fatal=True) from None
    if hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle)


def forget_secret(name: str) -> None:
    secret_file(name).unlink(missing_ok=True)


def read_secret(name: str) -> dict[str, Any] | None:
    """A stored secret, or None when missing or unsafe (a link, readable by others): then it is replaced."""
    try:
        raw = read_private_file(name, what=name, missing_ok=True)
        data = json.loads(raw) if raw else None
    except (ConnectorError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def make_connector(config: dict[str, Any], http: Http | None = None, token: str | None = None,
                   bao_http: Http | None = None) -> Connector:
    chat = config["chat"]
    provider = chat["provider"]
    if provider not in PROVIDERS:
        raise ConnectorError(f"chat.provider is {provider!r}; set slack or discord", fatal=True)
    warning = ""
    if not token:
        token, warning = resolve_token(provider, chat, bao_http)
    connector = _build(provider, chat, token, http)
    connector.token_warning = warning  # type: ignore[attr-defined]
    return connector


def _build(provider: str, chat: dict[str, Any], token: str, http: Http | None) -> Connector:
    if provider == "slack":
        from .slack import SlackConnector

        return SlackConnector(chat["slack"], token, http or urllib_http)
    from .discord import DiscordConnector

    return DiscordConnector(chat["discord"], token, http or urllib_http)
