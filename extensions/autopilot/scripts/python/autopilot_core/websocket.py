"""A minimal WebSocket client (RFC 6455) for Slack Socket Mode, standard library only.

Outbound only: it dials ``wss://`` over TLS with certificates verified, so nothing
listens on this machine. It speaks just what Socket Mode needs: text frames (also
fragmented), ping/pong and close. Server frames must be unmasked and at most
``MAX_FRAME`` bytes; anything else is a protocol error and ends the connection.
"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
import urllib.parse
from typing import Protocol

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME = 1024 * 1024
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class WebSocketError(RuntimeError):
    pass


class Closed(WebSocketError):
    """The server closed the connection (or it dropped)."""


class Sock(Protocol):
    def sendall(self, data: bytes) -> None: ...
    def recv(self, size: int) -> bytes: ...
    def settimeout(self, value: float | None) -> None: ...
    def close(self) -> None: ...


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


def connect(url: str, timeout: float = 15.0, context: ssl.SSLContext | None = None) -> "WebSocket":
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "wss" or not parts.hostname:
        raise WebSocketError("only wss:// URLs are allowed")
    port = parts.port or 443
    raw = socket.create_connection((parts.hostname, port), timeout=timeout)
    try:
        sock = (context or ssl.create_default_context()).wrap_socket(raw, server_hostname=parts.hostname)
    except (OSError, ssl.SSLError):
        raw.close()
        raise
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    ws = WebSocket(sock)
    try:
        ws.handshake(parts.hostname, path)
    except BaseException:
        sock.close()  # never leak a socket per failed attempt
        raise
    return ws


class WebSocket:
    def __init__(self, sock: Sock) -> None:
        self.sock = sock
        self.buffer = b""
        self.closed = False
        self.frames = 0  # every frame received, control frames included: proof the link is alive
        self.last_pong: bytes = b""

    # ── handshake ────────────────────────────────────────────────────────

    def handshake(self, host: str, path: str, key: str | None = None) -> None:
        key = key or base64.b64encode(os.urandom(16)).decode()
        request = (f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(request.encode())
        while b"\r\n\r\n" not in self.buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise Closed("connection closed during the handshake")
            self.buffer += chunk
            if len(self.buffer) > 16384:
                raise WebSocketError("handshake response too large")
        head, self.buffer = self.buffer.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if not lines[0].startswith("HTTP/1.1 101"):
            raise WebSocketError(f"handshake refused: {lines[0][:60]}")
        headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}
        if headers.get("sec-websocket-accept") != accept_key(key):
            raise WebSocketError("handshake: wrong Sec-WebSocket-Accept")
        if headers.get("upgrade", "").lower() != "websocket":
            raise WebSocketError("handshake: not a websocket upgrade")

    # ── frames ───────────────────────────────────────────────────────────

    def _fill(self, size: int) -> None:
        """Buffer at least ``size`` bytes without consuming any: a timeout keeps what arrived."""
        while len(self.buffer) < size:
            chunk = self.sock.recv(max(4096, size - len(self.buffer)))
            if not chunk:
                self.closed = True
                raise Closed("connection dropped")
            self.buffer += chunk

    def _frame(self) -> tuple[bool, int, bytes]:
        """The next whole frame. Nothing is consumed until all of it has arrived."""
        self._fill(2)
        first, second = self.buffer[0], self.buffer[1]
        fin, opcode = bool(first & 0x80), first & 0x0F
        if first & 0x70:
            raise WebSocketError("protocol error: reserved bits set")
        if second & 0x80:
            raise WebSocketError("protocol error: a server frame was masked")
        length, start = second & 0x7F, 2
        if length == 126:
            self._fill(4)
            length, start = struct.unpack(">H", self.buffer[2:4])[0], 4
        elif length == 127:
            self._fill(10)
            length, start = struct.unpack(">Q", self.buffer[2:10])[0], 10
        if length > MAX_FRAME:
            raise WebSocketError(f"frame of {length} bytes is over the {MAX_FRAME} limit")
        self._fill(start + length)
        payload, self.buffer = self.buffer[start:start + length], self.buffer[start + length:]
        self.frames += 1
        return fin, opcode, payload

    def send(self, opcode: int, payload: bytes = b"") -> None:
        mask = os.urandom(4)
        head = bytes([0x80 | opcode])
        length = len(payload)
        if length < 126:
            head += bytes([0x80 | length])
        elif length < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", length)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", length)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(head + mask + masked)

    def send_text(self, text: str) -> None:
        self.send(OP_TEXT, text.encode("utf-8"))

    def ping(self, payload: bytes = b"keepalive") -> None:
        self.send(OP_PING, payload)

    def recv_text(self, timeout: float | None = None) -> str | None:
        """The next text message; None when ``timeout`` passes first. Answers pings on the way."""
        self.sock.settimeout(timeout)
        parts: list[bytes] = []
        while True:
            try:
                fin, opcode, payload = self._frame()
            except (socket.timeout, TimeoutError):
                if parts:
                    raise WebSocketError("timed out in the middle of a message") from None
                return None
            except OSError as exc:
                self.closed = True
                raise Closed(f"connection error: {exc}") from None
            if opcode == OP_PING:
                try:
                    self.send(OP_PONG, payload)
                except OSError as exc:
                    self.closed = True
                    raise Closed(f"connection error: {exc}") from None
                continue
            if opcode == OP_PONG:
                self.last_pong = payload
                continue
            if opcode == OP_CLOSE:
                self.closed = True
                try:
                    self.send(OP_CLOSE, payload[:2])
                except OSError:
                    pass
                raise Closed("closed by the server")
            if opcode == OP_BINARY:
                raise WebSocketError("unexpected binary frame")
            if opcode == OP_TEXT and parts:
                raise WebSocketError("protocol error: a new message inside a fragmented one")
            if opcode == OP_CONT and not parts:
                raise WebSocketError("protocol error: a continuation with nothing to continue")
            parts.append(payload)
            if sum(len(p) for p in parts) > MAX_FRAME:
                raise WebSocketError("message over the size limit")
            if fin:
                try:
                    return b"".join(parts).decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise WebSocketError("text frame is not UTF-8") from exc

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                self.send(OP_CLOSE, struct.pack(">H", 1000))
            except OSError:
                pass
        try:
            self.sock.close()
        except OSError:
            pass
