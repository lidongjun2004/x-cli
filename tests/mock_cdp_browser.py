#!/usr/bin/env python3
"""Mock Chromium-based browser for the auth login tests.

Serves a minimal DevTools HTTP endpoint (/json/version, /json/list) and a CDP
WebSocket endpoint on 127.0.0.1, driven by MOCK_CDP_* environment variables.
It never touches the network and only ever hands out obviously fake cookies.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

MOCK_AUTH_TOKEN = "mock-auth-token-value"
MOCK_CT0 = "mock-ct0-value"

OPERATIONS = (
    "HomeTimeline",
    "HomeLatestTimeline",
    "UserByScreenName",
    "UserTweets",
    "SearchTimeline",
    "Bookmarks",
    "TweetDetail",
)

HOME_HTML = (
    "<html><head><script "
    'src="https://abs.twimg.com/responsive-web/client-web/main.mock.js">'
    "</script></head><body>mock</body></html>"
)
BUNDLE_JS = "".join(
    f'{{operationName:"{operation}",queryId:"mock-qid-{operation.lower()}"}},'
    for operation in OPERATIONS
)


def cookie_jar(with_credentials: bool) -> list[dict[str, str]]:
    cookies = [
        {"name": "guest_id", "value": "mock-guest", "domain": ".x.com"},
        {"name": "auth_token", "value": "other-domain-value", "domain": "example.invalid"},
    ]
    if with_credentials:
        cookies.append({"name": "auth_token", "value": MOCK_AUTH_TOKEN, "domain": ".x.com"})
        cookies.append({"name": "ct0", "value": MOCK_CT0, "domain": "x.com"})
    return cookies


def send_frame(wfile: Any, opcode: int, payload: bytes, *, fin: bool = True) -> None:
    header = bytearray([(0x80 if fin else 0x00) | opcode])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header += struct.pack("!H", length)
    else:
        header.append(127)
        header += struct.pack("!Q", length)
    wfile.write(bytes(header) + payload)
    wfile.flush()


def read_frame(rfile: Any) -> tuple[int, bytes] | None:
    head = rfile.read(2)
    if len(head) < 2:
        return None
    opcode = head[0] & 0x0F
    masked = bool(head[1] & 0x80)
    length = head[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", rfile.read(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", rfile.read(8))[0]
    key = rfile.read(4) if masked else b""
    payload = rfile.read(length) if length else b""
    if len(payload) < length:
        return None
    if masked:
        payload = bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))
    return opcode, payload


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MockDevTools/0.2"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if (self.headers.get("Upgrade") or "").lower() == "websocket":
            self._websocket()
            return
        port = self.server.server_port
        if path == "/json/version":
            self._json(
                {
                    "Browser": "MockChrome/0.2",
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/mock",
                }
            )
        elif path == "/json/list":
            self._json(
                [
                    {
                        "id": "mock-page",
                        "type": "page",
                        "title": "mock",
                        "url": "https://x.com/i/flow/login",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/page/mock",
                    }
                ]
            )
        else:
            self.send_error(404)

    def _json(self, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _websocket(self) -> None:
        key = self.headers.get("Sec-WebSocket-Key", "")
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        self.wfile.write(
            b"HTTP/1.1 101 Switching Protocols\r\n"
            b"Upgrade: websocket\r\n"
            b"Connection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: " + accept.encode() + b"\r\n\r\n"
        )
        self.wfile.flush()
        self.close_connection = True
        state = self.server.state
        try:
            while True:
                frame = read_frame(self.rfile)
                if frame is None:
                    return
                opcode, payload = frame
                if opcode == OP_CLOSE:
                    return
                if opcode == OP_PING:
                    send_frame(self.wfile, OP_PONG, payload)
                    continue
                if opcode == OP_PONG or opcode not in (OP_TEXT, OP_BINARY, OP_CONTINUATION):
                    continue
                try:
                    message = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(message, dict):
                    self._dispatch(message, state)
        except (OSError, ValueError):
            return

    def _dispatch(self, message: dict[str, Any], state: dict[str, Any]) -> None:
        message_id = message.get("id")
        method = message.get("method")
        if method == "Storage.getCookies":
            if os.environ.get("MOCK_CDP_STORAGE_ERROR") == "1":
                self._send(
                    {
                        "id": message_id,
                        "error": {
                            "code": -32601,
                            "message": "Storage.getCookies is not supported",
                        },
                    },
                    state,
                )
                return
            state["cookie_calls"] += 1
            ready = state["cookie_calls"] > state["empty_calls"] and not state["never"]
            self._send({"id": message_id, "result": {"cookies": cookie_jar(ready)}}, state)
            return
        if method == "Network.getCookies":
            state["network_calls"] += 1
            ready = not state["never"]
            self._send({"id": message_id, "result": {"cookies": cookie_jar(ready)}}, state)
            return
        if method == "Runtime.evaluate":
            if os.environ.get("MOCK_CDP_EVALUATE_ERROR") == "1":
                self._send(
                    {"id": message_id, "result": {"exceptionDetails": {"text": "mock failure"}}},
                    state,
                )
                return
            expression = str((message.get("params") or {}).get("expression") or "")
            if "x.com/home" in expression:
                value = HOME_HTML
            elif ".js" in expression:
                value = BUNDLE_JS
            else:
                value = ""
            self._send(
                {"id": message_id, "result": {"result": {"type": "string", "value": value}}},
                state,
            )
            return
        self._send(
            {"id": message_id, "error": {"code": -32601, "message": "unknown method"}}, state
        )

    def _send(self, payload: dict[str, Any], state: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        if state["ping"] and not state["ping_sent"]:
            state["ping_sent"] = True
            send_frame(self.wfile, OP_PING, b"mock-ping")
        if state["fragment"]:
            middle = len(data) // 2
            send_frame(self.wfile, OP_TEXT, data[:middle], fin=False)
            send_frame(self.wfile, OP_CONTINUATION, data[middle:], fin=True)
            return
        send_frame(self.wfile, OP_TEXT, data)


def main(argv: list[str]) -> int:
    port = 0
    for arg in argv:
        if arg.startswith("--remote-debugging-port="):
            port = int(arg.split("=", 1)[1])
    if not port:
        print("mock browser: --remote-debugging-port is required", file=sys.stderr)
        return 2

    argv_file = os.environ.get("MOCK_CDP_ARGV_FILE", "").strip()
    if argv_file:
        with open(argv_file, "w", encoding="utf-8") as handle:
            json.dump(argv, handle)
    pid_file = os.environ.get("MOCK_CDP_PID_FILE", "").strip()
    if pid_file:
        with open(pid_file, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.state = {
        "cookie_calls": 0,
        "network_calls": 0,
        "empty_calls": int(os.environ.get("MOCK_CDP_EMPTY_CALLS", "2")),
        "never": os.environ.get("MOCK_CDP_NO_COOKIES") == "1",
        "ping": os.environ.get("MOCK_CDP_PING") == "1",
        "ping_sent": False,
        "fragment": os.environ.get("MOCK_CDP_FRAGMENT") == "1",
    }
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
