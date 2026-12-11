"""Team chat v2, step 4: Slack Socket Mode over a stdlib WebSocket client (design/team-chat-v2.md §4, §5)."""

from __future__ import annotations

import json
import socket
import struct

import pytest

from tests.extensions.autopilot.test_autopilot_chat import OWNER, FakeApp, _bridge, _enable_chat
from tests.extensions.autopilot.test_autopilot_driver import _epic, _plan, make_project  # noqa: F401

from autopilot_core import bridge as bridge_mod
from autopilot_core import chat, websocket
from autopilot_core.connector import ConnectorError
from autopilot_core.socketmode import FALLBACK_SECONDS, SocketMode


# ── the WebSocket client ─────────────────────────────────────────────────────


class FakeSock:
    def __init__(self, incoming: bytes = b"") -> None:
        self.incoming = incoming
        self.sent = b""
        self.timeout = None

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def recv(self, size: int) -> bytes:
        if not self.incoming:
            raise socket.timeout()
        chunk, self.incoming = self.incoming[:size], self.incoming[size:]
        return chunk

    def settimeout(self, value) -> None:
        self.timeout = value

    def close(self) -> None:
        pass


def frame(opcode: int, payload: bytes, fin: bool = True, masked: bool = False) -> bytes:
    head = bytes([(0x80 if fin else 0) | opcode])
    length = len(payload)
    if length < 126:
        head += bytes([(0x80 if masked else 0) | length])
    else:
        head += bytes([(0x80 if masked else 0) | 126]) + struct.pack(">H", length)
    return head + (b"\x00\x00\x00\x00" if masked else b"") + payload


def unmask(data: bytes) -> tuple[int, bytes]:
    opcode, second = data[0] & 0x0F, data[1]
    assert second & 0x80, "client frames must be masked"
    length, at = second & 0x7F, 2
    if length == 126:
        length, at = struct.unpack(">H", data[2:4])[0], 4
    mask = data[at:at + 4]
    body = data[at + 4:at + 4 + length]
    return opcode, bytes(b ^ mask[i % 4] for i, b in enumerate(body))


def _handshaken(extra: bytes = b"") -> tuple[websocket.WebSocket, FakeSock]:
    key = "dGhlIHNhbXBsZSBub25jZQ=="
    response = ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {websocket.accept_key(key)}\r\n\r\n").encode()
    sock = FakeSock(response + extra)
    ws = websocket.WebSocket(sock)
    ws.handshake("wss-primary.slack.com", "/link/?ticket=x", key=key)
    return ws, sock


def test_the_handshake_checks_the_servers_answer():
    ws, sock = _handshaken()
    assert sock.sent.startswith(b"GET /link/?ticket=x HTTP/1.1\r\nHost: wss-primary.slack.com\r\n")
    assert websocket.accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="  # RFC 6455's example
    bad = FakeSock(b"HTTP/1.1 101 OK\r\nUpgrade: websocket\r\nSec-WebSocket-Accept: wrong\r\n\r\n")
    with pytest.raises(websocket.WebSocketError, match="Accept"):
        websocket.WebSocket(bad).handshake("h", "/", key="dGhlIHNhbXBsZSBub25jZQ==")
    with pytest.raises(websocket.WebSocketError, match="refused"):
        websocket.WebSocket(FakeSock(b"HTTP/1.1 403 Forbidden\r\n\r\n")).handshake("h", "/")


def test_only_wss_urls_are_dialled():
    with pytest.raises(websocket.WebSocketError, match="wss://"):
        websocket.connect("ws://wss-primary.slack.com/link")


def test_text_fragments_pings_and_close():
    ws, sock = _handshaken(frame(websocket.OP_TEXT, b'{"type":', fin=False) + frame(websocket.OP_PING, b"hi")
                           + frame(websocket.OP_CONT, b'"hello"}') + frame(websocket.OP_CLOSE, b"\x03\xe8"))
    sock.sent = b""
    assert ws.recv_text(timeout=1) == '{"type":"hello"}'
    assert unmask(sock.sent) == (websocket.OP_PONG, b"hi")  # a ping is answered on the way
    with pytest.raises(websocket.Closed):
        ws.recv_text(timeout=1)
    assert ws.closed


def test_a_quiet_socket_returns_none_and_client_frames_are_masked():
    ws, sock = _handshaken()
    assert ws.recv_text(timeout=0.1) is None
    sock.sent = b""
    ws.send_text('{"envelope_id":"e1"}')
    assert unmask(sock.sent) == (websocket.OP_TEXT, b'{"envelope_id":"e1"}')


@pytest.mark.parametrize("bad, why", [
    (frame(websocket.OP_TEXT, b"x", masked=True), "masked"),
    (bytes([0x81, 127]) + struct.pack(">Q", websocket.MAX_FRAME + 1), "limit"),
    (frame(websocket.OP_CONT, b"x"), "continuation"),
    (frame(websocket.OP_BINARY, b"x"), "binary"),
])
def test_protocol_errors_end_the_connection(bad, why):
    ws, _ = _handshaken(bad)
    with pytest.raises(websocket.WebSocketError, match=why):
        ws.recv_text(timeout=1)


# ── Socket Mode ──────────────────────────────────────────────────────────────


class FakeWS:
    def __init__(self, texts: list[str]) -> None:
        self.texts = list(texts)
        self.sent: list[str] = []
        self.closed = False

    def recv_text(self, timeout=None):
        if not self.texts:
            return None
        item = self.texts.pop(0)
        if item == "CLOSE":
            self.closed = True
            raise websocket.Closed("closed by the server")
        return item

    def send_text(self, text):
        self.sent.append(text)

    def ping(self):
        pass

    def close(self):
        self.closed = True


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        self.now += 0.01
        return self.now


def _open_http(url="wss://wss-primary.slack.com/link/?ticket=abc", ok=True, error="invalid_auth"):
    calls = []

    def http(method, target, headers, body):
        calls.append((target, headers.get("Authorization", "")))
        data = {"ok": True, "url": url} if ok else {"ok": False, "error": error}
        return 200, {}, json.dumps(data).encode()

    return http, calls


def envelope(eid: str, event: dict, event_id: str | None = None) -> str:
    return json.dumps({"envelope_id": eid, "type": "events_api",
                       "payload": {"event_id": event_id or f"Ev{eid}", "event": event}})


def test_events_are_acknowledged_first_and_deduplicated():
    http, calls = _open_http()
    sockets = []
    message = {"type": "message", "user": OWNER, "text": "hi", "ts": "1.1", "channel": "C1"}
    texts = [json.dumps({"type": "hello"}), envelope("e1", message), envelope("e2", message, event_id="Eve1")]

    def connect(url):
        sockets.append(FakeWS(texts))
        return sockets[-1]

    mode = SocketMode("test-app-token", http, connect=connect, clock=Clock())
    events = mode.poll(1)
    assert events == [message]  # the redelivery (same event_id) is dropped
    assert [json.loads(s)["envelope_id"] for s in sockets[0].sent] == ["e1", "e2"]  # both acknowledged
    assert calls[0][0].endswith("apps.connections.open") and calls[0][1] == "Bearer test-app-token"


def test_a_refresh_disconnect_reconnects_and_asks_for_a_catch_up():
    http, _ = _open_http()
    clock = Clock()
    batches = [[json.dumps({"type": "disconnect", "reason": "refresh_requested"})], []]
    mode = SocketMode("test-app-token", http, connect=lambda url: FakeWS(batches.pop(0)), clock=clock)
    mode.poll(1)
    assert mode.ws is None and "refresh" in mode.last_error
    clock.now += 5
    mode.poll(0.1)
    assert mode.ws is not None and mode.reconnects == 1 and mode.caught_up is False


def test_a_socket_url_off_slack_is_refused_and_failures_fall_back_to_polling():
    http, _ = _open_http(url="wss://evil.example/link")
    clock = Clock()
    mode = SocketMode("test-app-token", http, connect=lambda url: FakeWS([]), clock=clock)
    for _ in range(3):
        clock.now = mode.retry_at + 1 if mode.retry_at else clock.now
        assert mode.poll(0.1) == []
    assert "unexpected socket URL" in mode.last_error
    assert mode.retry_at >= clock.now + FALLBACK_SECONDS - 5  # polling for 10 minutes before trying again


def test_a_bad_app_token_stays_on_polling():
    http, _ = _open_http(ok=False, error="invalid_auth")
    mode = SocketMode("test-app-token", http, connect=lambda url: FakeWS([]), clock=Clock())
    assert mode.poll(0.1) == [] and mode.retry_at == float("inf")


# ── pushed events: the owner check, in code (§5) ─────────────────────────────


@pytest.fixture
def pushed(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    bridge, app = _bridge(root)
    app.channel = "C1"
    bridge.tick()
    return root, run, bridge, app


def _event(**fields) -> dict:
    return {"type": "message", "user": OWNER, "channel": "C1", "text": "hello", "ts": "9.1", **fields}


def test_only_the_owners_own_written_messages_count(pushed):
    root, run, bridge, _ = pushed
    for event in (_event(user="U0SOMEONE"), _event(bot_id="B1"), _event(subtype="message_changed"),
                  _event(subtype="message_deleted"), _event(channel="C0OTHER"), {"type": "reaction_added"}):
        assert bridge.on_event(event) is False
    assert bridge.on_event(_event(text="Keep it simple.", ts="9.2")) is True
    [note] = [m for m in chat.load_thread(root, chat.run_thread(run)) if m["author"] == "owner"]
    assert note["text"] == "Keep it simple." and note["origin"]["ref"] == "9.2"


def test_a_pushed_reply_lands_in_its_thread_once(pushed):
    root, run, bridge, app = pushed
    key = chat.run_thread(run)
    ref = bridge.state["threads"][key]["ref"]
    assert bridge.on_event(_event(text="status", ts="9.3", thread_ts=ref)) is True
    app.say(ref, "status")
    app.typed[ref][-1].ref = "9.3"  # the same message, seen again by a catch-up poll
    bridge.tick()
    commands = [m for m in chat.load_thread(root, key) if m["author"] == "owner"]
    assert len(commands) == 1
    assert bridge.on_event(_event(text="x", ts="9.4", thread_ts="123.456")) is False  # not the team's thread


def test_another_workspace_with_the_same_user_id_does_not_count(pushed):
    _, _, bridge, _ = pushed
    bridge.owner_team = "T0MINE"
    assert bridge.on_event(_event(team="T0OTHER", ts="9.5")) is False
    assert bridge.on_event(_event(team="T0MINE", ts="9.6")) is True


def test_a_direct_message_is_for_the_conductor(pushed):
    root, run, bridge, _ = pushed
    bridge.roles = {"developer": FakeApp()}
    bridge.bot_roles = {}
    assert bridge.on_event(_event(channel="D0DM", channel_type="im", text="How is E1 going?", ts="9.7")) is True
    [note] = [m for m in chat.load_thread(root, chat.run_thread(run)) if m["author"] == "owner"]
    assert note["meta"]["to"] == "conductor"


def test_health_reports_the_transport_without_tokens(pushed):
    root, _, bridge, _ = pushed
    http, _ = _open_http()
    bridge.socket = SocketMode("test-app-token", http, connect=lambda url: FakeWS([]), clock=Clock())
    bridge.socket.poll(0.1)
    bridge.write_health()
    health = json.loads((root / ".specify/autopilot/chat/health.json").read_text())
    assert health["transport"]["mode"] == "socket" and health["transport"]["connected"] is True
    assert "test-app-token" not in json.dumps(health)


def test_a_bridge_given_an_app_never_opens_a_real_socket(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    monkeypatch.setenv("SLACK_APP_TOKEN", "test-app-token")
    opened = []
    monkeypatch.setattr(bridge_mod, "_socket_mode", lambda config, bridge: opened.append(1))
    bridge_mod.serve(root, _enable_chat(root), FakeApp(), once=True, sleep=lambda s: None)
    assert opened == []
    assert isinstance(ConnectorError("x"), Exception)


# ── review findings: regressions ─────────────────────────────────────────────


class LiveWS(FakeWS):
    """A quiet link that still answers: every poll sees a control frame (a pong) but no text."""

    def __init__(self) -> None:
        super().__init__([])
        self.frames = 0
        self.pings = 0

    def recv_text(self, timeout=None):
        self.frames += 1
        return None

    def ping(self):
        self.pings += 1


def test_a_quiet_but_answering_link_is_kept_and_pinged_sparingly():
    http, _ = _open_http()
    clock = Clock()
    ws = LiveWS()
    mode = SocketMode("test-app-token", http, connect=lambda url: ws, clock=clock)
    for _ in range(400):
        clock.now += 1
        mode.poll(0.05)
    assert mode.ws is ws and mode.reconnects == 0  # pongs count as traffic
    quiet = LiveWS()
    quiet.recv_text = lambda timeout=None: None  # truly silent: no frames at all
    mode2 = SocketMode("test-app-token", http, connect=lambda url: quiet, clock=clock)
    for _ in range(100):
        clock.now += 1
        mode2.poll(0.05)
    assert quiet.pings == 1  # one ping while it is unanswered, not one per second


def test_a_failed_send_reconnects_instead_of_crashing():
    http, _ = _open_http()
    ws = FakeWS([envelope("e1", {"type": "message", "user": OWNER})])

    def broken(text):
        raise BrokenPipeError("pipe")

    ws.send_text = broken
    mode = SocketMode("test-app-token", http, connect=lambda url: ws, clock=Clock())
    assert mode.poll(1) == [] and mode.ws is None and "connection error" in mode.last_error


def test_a_frame_split_by_a_timeout_is_not_lost():
    payload = json.dumps({"type": "events_api", "data": "x" * 300}).encode()
    whole = frame(websocket.OP_TEXT, payload)
    ws, sock = _handshaken(whole[:50])
    assert ws.recv_text(timeout=0.1) is None  # the rest has not arrived yet
    sock.incoming += whole[50:]
    assert ws.recv_text(timeout=0.1) == payload.decode()


def test_a_failed_handshake_closes_the_socket(monkeypatch):
    closed = []

    class Bad(FakeSock):
        def close(self):
            closed.append(True)

    sock = Bad(b"HTTP/1.1 400 Bad Request\r\n\r\n")
    monkeypatch.setattr(websocket.socket, "create_connection", lambda *a, **k: sock)

    class Ctx:
        def wrap_socket(self, raw, server_hostname=None):
            return raw

    with pytest.raises(websocket.WebSocketError):
        websocket.connect("wss://wss-primary.slack.com/link", context=Ctx())
    assert closed == [True]


def test_a_skipped_catch_up_is_not_marked_done(pushed):
    _, _, bridge, _ = pushed
    bridge.backoff_until = bridge.clock() + 60
    assert bridge.tick(listen=True)["listened"] is False


def test_a_failed_identity_lookup_is_asked_again(pushed):
    _, _, bridge, _ = pushed
    calls = []

    class Flaky(FakeApp):
        def whoami(self):
            calls.append(1)
            if len(calls) == 1:
                raise ConnectorError("slack auth.test: HTTP 503", retryable=True)
            return "UREV00001"

    bridge.roles = {"reviewer": Flaky()}
    bridge.bot_roles = None
    assert "UREV00001" not in bridge._bot_roles()
    assert bridge._bot_roles().get("UREV00001") == "reviewer"
