"""Slack Socket Mode: the owner's messages pushed to the bridge within a second.

The bridge dials out (``apps.connections.open`` with the Conductor app's
app-level token, then ``wss://``), so nothing on this machine listens and there
is no public URL. Every envelope is acknowledged at once, before any work.
Events are deduplicated (Slack redelivers what was not acknowledged). On a
``disconnect`` (Slack refreshes connections every few hours), a close or a
network error, the bridge reconnects with back-off and catches up by polling,
so nothing is lost. After 3 failed connects in a row it polls only, and tries
Socket Mode again 10 minutes later.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

from . import websocket
from .connector import ConnectorError, Http

OPEN_URL = "https://slack.com/api/apps.connections.open"
SOCKET_HOST_SUFFIX = ".slack.com"
FALLBACK_SECONDS = 600
PING_SECONDS = 60
DEAD_SECONDS = 150
SEEN_LIMIT = 2000


class SocketMode:
    def __init__(self, app_token: str, http: Http, connect: Callable[..., Any] = websocket.connect,
                 clock: Callable[[], float] = time.time) -> None:
        self.app_token = app_token
        self.http = http
        self._connect = connect
        self.clock = clock
        self.ws: Any = None
        self.connected_since: float | None = None
        self.last_event_at: float | None = None
        self.last_traffic = 0.0
        self.reconnects = 0
        self.failures = 0
        self.retry_at = 0.0
        self.backoff = 1.0
        self.seen: list[str] = []
        self.last_error = ""
        self.caught_up = False  # the bridge polls once after every (re)connect
        self.frames_seen = 0
        self.ping_sent_at: float | None = None

    # ── connection ───────────────────────────────────────────────────────

    def _open_url(self) -> str:
        status, headers, body = self.http("POST", OPEN_URL, {"Authorization": f"Bearer {self.app_token}",
                                                            "Content-Type": "application/x-www-form-urlencoded"}, b"")
        if status == 429 or status >= 500:
            raise ConnectorError(f"slack apps.connections.open: HTTP {status}", retryable=True)
        try:
            data = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConnectorError("slack apps.connections.open: unreadable response", retryable=True) from exc
        if not data.get("ok"):
            error = str(data.get("error", f"HTTP {status}"))
            raise ConnectorError(f"slack apps.connections.open: {error}",
                                 fatal=error in ("invalid_auth", "not_authed", "not_allowed_token_type"))
        url = str(data.get("url", ""))
        host = url.split("/", 3)[2] if url.startswith("wss://") and url.count("/") >= 2 else ""
        if not host.split(":")[0].endswith(SOCKET_HOST_SUFFIX):
            raise ConnectorError("slack apps.connections.open: unexpected socket URL")
        return url

    def ensure(self) -> bool:
        """Connected, or trying again when it is time. False while it waits (the bridge polls)."""
        if self.ws is not None and not self.ws.closed:
            if self.clock() - self.last_traffic > DEAD_SECONDS:
                self.drop("no traffic for too long")
            else:
                return True
        if self.clock() < self.retry_at:
            return False
        try:
            self.ws = self._connect(self._open_url())
        except (ConnectorError, websocket.WebSocketError, OSError) as exc:
            self.ws = None
            self.failures += 1
            self.last_error = str(exc)[:300]
            if isinstance(exc, ConnectorError) and exc.fatal:
                self.retry_at = float("inf")  # a bad app token: stay on polling until restarted
            elif self.failures >= 3:
                self.retry_at = self.clock() + FALLBACK_SECONDS
            else:
                self.retry_at = self.clock() + self.backoff
                self.backoff = min(self.backoff * 2, 300)
            return False
        if self.connected_since is not None:
            self.reconnects += 1
        self.connected_since = self.last_traffic = self.clock()
        self.failures, self.backoff, self.last_error = 0, 1.0, ""
        self.frames_seen, self.ping_sent_at = 0, None
        self.caught_up = False
        return True

    def drop(self, why: str) -> None:
        self.last_error = why
        if self.ws is not None:
            self.ws.close()
        self.ws = None
        self.retry_at = self.clock() + self.backoff
        self.backoff = min(self.backoff * 2, 300)

    # ── events ───────────────────────────────────────────────────────────

    def poll(self, seconds: float) -> list[dict[str, Any]]:
        """The Slack events that arrive within ``seconds`` (acknowledged, deduplicated)."""
        if not self.ensure():
            return []
        events: list[dict[str, Any]] = []
        deadline = self.clock() + seconds
        while self.ws is not None:
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            try:
                text = self.ws.recv_text(timeout=min(remaining, 1.0))
                self._saw_traffic()
                if text is not None:
                    self.last_traffic = self.clock()
                if text is None:
                    self._keepalive()
                    continue
                event = self._envelope(text)
            except websocket.Closed as exc:
                self.drop(str(exc))
                break
            except websocket.WebSocketError as exc:
                self.drop(f"protocol error: {exc}")
                break
            except OSError as exc:  # a send (ack, pong, ping) on a dead link: reconnect, never crash
                self.drop(f"connection error: {exc}")
                break
            if event == "disconnect":
                self.drop("refresh requested by Slack")
                break
            if event:
                events.append(event)
        return events

    def _saw_traffic(self) -> None:
        """Any frame, pongs and Slack's own pings included, shows the link is alive."""
        frames = int(getattr(self.ws, "frames", 0) or 0)
        if frames != self.frames_seen:
            self.frames_seen = frames
            self.last_traffic = self.clock()

    def _keepalive(self) -> None:
        """One ping after a quiet minute; another only once something came back."""
        quiet = self.clock() - self.last_traffic
        outstanding = self.ping_sent_at is not None and self.ping_sent_at >= self.last_traffic
        if quiet > PING_SECONDS and not outstanding:
            self.ws.ping()
            self.ping_sent_at = self.clock()

    def _envelope(self, text: str) -> dict[str, Any] | str | None:
        try:
            envelope = json.loads(text)
        except json.JSONDecodeError:
            return None
        if not isinstance(envelope, dict):
            return None
        if envelope.get("envelope_id"):
            # Acknowledge first: Slack expects it within 3 seconds, whatever happens next.
            self.ws.send_text(json.dumps({"envelope_id": envelope["envelope_id"]}))
        kind = envelope.get("type")
        if kind == "disconnect":
            return "disconnect"
        if kind != "events_api":
            return None
        payload = envelope.get("payload") or {}
        event_id = str(payload.get("event_id") or envelope.get("envelope_id") or "")
        if event_id in self.seen:
            return None
        self.seen = [*self.seen[-(SEEN_LIMIT - 1):], event_id]
        event = payload.get("event")
        if not isinstance(event, dict):
            return None
        self.last_event_at = self.clock()
        return event

    def health(self) -> dict[str, Any]:
        def iso(ts: float | None) -> str | None:
            if ts is None:
                return None
            from datetime import datetime, timezone

            return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")

        return {"mode": "socket" if self.ws is not None and not self.ws.closed else "poll (socket reconnecting)",
                "connected": self.ws is not None and not self.ws.closed, "since": iso(self.connected_since),
                "last_event_at": iso(self.last_event_at), "reconnects": self.reconnects,
                "last_error": self.last_error or None}

    def close(self) -> None:
        if self.ws is not None:
            self.ws.close()
            self.ws = None
