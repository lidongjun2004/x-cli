"""One-shot browser login: a real Chromium window plus a DevTools bridge.

Standard library only. A Chromium-based browser is started with its own
isolated profile directory and a DevTools endpoint bound to 127.0.0.1, so the
user's everyday browser session is never touched. A minimal RFC 6455 WebSocket
client then speaks the Chrome DevTools Protocol to that endpoint and polls the
cookie store until `auth_token` and `ct0` show up.

The cookie values go straight into `config.json` (mode 0600) and are never
printed, logged or returned in a result payload.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import signal
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from x_cli import client as client_module
from x_cli.config import (
    DIR_MODE,
    FILE_MODE,
    Config,
    ConfigStore,
    atomic_write_json,
    default_config_dir,
    validate_credential,
)
from x_cli.errors import (
    BrowserError,
    BrowserNotFoundError,
    ConfigError,
    LoginTimeoutError,
    UsageError,
    XCliError,
)
from x_cli.graphql import OpsRegistry

LOOPBACK_HOST = "127.0.0.1"
LOGIN_URL = "https://x.com/i/flow/login"

COOKIE_NAMES = ("auth_token", "ct0")
COOKIE_DOMAINS = ("x.com", "twitter.com")
COOKIE_URLS = ("https://x.com/", "https://twitter.com/")

ENV_BROWSER = "X_CLI_BROWSER"
PROFILE_DIRNAME = "browser-profile"

DEFAULT_TIMEOUT = 300.0
DEFAULT_POLL_INTERVAL = 1.5
DEVTOOLS_STARTUP_TIMEOUT = 30.0
SOCKET_TIMEOUT = 15.0
MAX_PAYLOAD = 64 * 1024 * 1024
MAX_HTTP_HEADER = 64 * 1024

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

MACOS_BROWSERS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
)
LINUX_BROWSERS = (
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/microsoft-edge",
    "/usr/bin/microsoft-edge-stable",
    "/usr/bin/brave-browser",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
)
WINDOWS_BROWSERS = (
    r"Google\Chrome\Application\chrome.exe",
    r"Microsoft\Edge\Application\msedge.exe",
    r"BraveSoftware\Brave-Browser\Application\brave.exe",
    r"Chromium\Application\chrome.exe",
)
WINDOWS_ROOTS = ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")

EventHook = Callable[[str], None]


# -- errors --------------------------------------------------------------
class WebSocketError(BrowserError):
    """The minimal WebSocket client failed."""

    code = "WEBSOCKET_ERROR"


class DevToolsError(BrowserError):
    """The DevTools HTTP endpoint is not answering yet."""

    code = "DEVTOOLS_ERROR"


class CDPError(BrowserError):
    """The DevTools Protocol returned an error for a command."""

    code = "CDP_ERROR"


# -- browser discovery ---------------------------------------------------
def browser_candidates(
    *,
    platform_name: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[Path]:
    """Known Chromium-based browser paths for a platform, most common first."""
    system = platform.system() if platform_name is None else platform_name
    env = os.environ if environ is None else environ
    if system == "Darwin":
        return [Path(candidate) for candidate in MACOS_BROWSERS]
    if system == "Windows":
        roots = [env.get(name, "").strip() for name in WINDOWS_ROOTS]
        return [Path(root) / relative for root in roots if root for relative in WINDOWS_BROWSERS]
    return [Path(candidate) for candidate in LINUX_BROWSERS]


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def find_browser(
    explicit: str = "",
    *,
    platform_name: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the browser executable: --browser, then X_CLI_BROWSER, then defaults."""
    env = os.environ if environ is None else environ
    override = explicit.strip() or env.get(ENV_BROWSER, "").strip()
    if override:
        path = Path(override).expanduser()
        if not _is_executable(path):
            raise BrowserNotFoundError(
                f"Browser executable is missing or not executable: {path}",
                hint="Pass --browser PATH with a Chromium-based browser, "
                "or fall back to x-cli auth set --cookie-string '...'.",
            )
        return path
    for candidate in browser_candidates(platform_name=platform_name, environ=env):
        if _is_executable(candidate):
            return candidate
    raise BrowserNotFoundError(
        "No Chromium-based browser found (looked for Chrome, Edge, Brave and Chromium).",
        hint="Pass --browser PATH, set X_CLI_BROWSER, "
        "or fall back to x-cli auth set --cookie-string '...'.",
    )


def allocate_port() -> int:
    """Ask the kernel for a free port on 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, 0))
        return int(sock.getsockname()[1])


def resolve_profile_dir(explicit: str = "", *, store: ConfigStore | None = None) -> Path:
    """Isolated browser profile: ~/.config/x-cli/browser-profile, mode 0700."""
    if explicit.strip():
        path = Path(explicit.strip()).expanduser()
    else:
        base = store.config_dir if store is not None else default_config_dir()
        path = base / PROFILE_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, DIR_MODE)
    return path


def build_browser_args(*, port: int, profile_dir: Path, url: str = LOGIN_URL) -> list[str]:
    """Visible window, own profile, DevTools on loopback only."""
    return [
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        url,
    ]


def launch_browser(browser: Path, args: Sequence[str]) -> subprocess.Popen[bytes]:
    """Start the browser in its own session so no orphan processes survive."""
    return subprocess.Popen(
        [str(browser), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _process_group(proc: subprocess.Popen[bytes]) -> int | None:
    try:
        return os.getpgid(proc.pid)
    except OSError:
        return None


def _signal_group(proc: subprocess.Popen[bytes], group: int | None, sig: int) -> None:
    try:
        if group is not None:
            os.killpg(group, sig)
        else:
            proc.send_signal(sig)
    except OSError:
        pass


def shutdown_browser(proc: subprocess.Popen[bytes], *, grace: float = 10.0) -> bool:
    """Terminate, wait, and kill as a last resort. True when the process is gone."""
    if proc.poll() is not None:
        return True
    group = _process_group(proc)
    _signal_group(proc, group, signal.SIGTERM)
    try:
        proc.wait(timeout=grace)
        return True
    except subprocess.TimeoutExpired:
        pass
    _signal_group(proc, group, signal.SIGKILL)
    try:
        proc.wait(timeout=5.0)
        return True
    except subprocess.TimeoutExpired:
        return False


# -- RFC 6455 frame codec ------------------------------------------------
@dataclass(frozen=True)
class Frame:
    fin: bool
    opcode: int
    payload: bytes
    masked: bool = False


def _apply_mask(payload: bytes, key: bytes) -> bytes:
    return bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))


def encode_frame(
    payload: bytes,
    *,
    opcode: int = OP_TEXT,
    fin: bool = True,
    mask: bool = True,
    mask_key: bytes | None = None,
) -> bytes:
    """Encode one WebSocket frame; clients must mask, so mask defaults to True."""
    if mask_key is not None and len(mask_key) != 4:
        raise ValueError("mask_key must be exactly 4 bytes")
    header = bytearray()
    header.append((0x80 if fin else 0x00) | (opcode & 0x0F))
    length = len(payload)
    mask_bit = 0x80 if mask else 0x00
    if length < 126:
        header.append(mask_bit | length)
    elif length <= 0xFFFF:
        header.append(mask_bit | 126)
        header += struct.pack("!H", length)
    else:
        header.append(mask_bit | 127)
        header += struct.pack("!Q", length)
    if not mask:
        return bytes(header) + payload
    key = os.urandom(4) if mask_key is None else mask_key
    header += key
    return bytes(header) + _apply_mask(payload, key)


def decode_frame(buffer: bytes | bytearray) -> tuple[Frame | None, int]:
    """Decode one frame; returns (None, 0) when more bytes are needed."""
    if len(buffer) < 2:
        return None, 0
    first, second = buffer[0], buffer[1]
    if first & 0x70:
        raise WebSocketError("Reserved WebSocket bits must be zero.")
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    offset = 2
    if length == 126:
        if len(buffer) < offset + 2:
            return None, 0
        length = struct.unpack("!H", buffer[offset : offset + 2])[0]
        offset += 2
    elif length == 127:
        if len(buffer) < offset + 8:
            return None, 0
        length = struct.unpack("!Q", buffer[offset : offset + 8])[0]
        offset += 8
    if length > MAX_PAYLOAD:
        raise WebSocketError(f"Refusing a {length} byte WebSocket payload.")
    if opcode >= OP_CLOSE and (length > 125 or not fin):
        raise WebSocketError("Control frames must be short and unfragmented.")
    key = b""
    if masked:
        if len(buffer) < offset + 4:
            return None, 0
        key = bytes(buffer[offset : offset + 4])
        offset += 4
    if len(buffer) < offset + length:
        return None, 0
    payload = bytes(buffer[offset : offset + length])
    if masked:
        payload = _apply_mask(payload, key)
    return Frame(fin=fin, opcode=opcode, payload=payload, masked=masked), offset + length


class WebSocket:
    """Minimal client-side WebSocket over a raw socket; loopback only."""

    def __init__(self, url: str, *, timeout: float = SOCKET_TIMEOUT) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "ws":
            raise WebSocketError(f"Only ws:// URLs are supported, got {parsed.scheme or 'none'}.")
        host = parsed.hostname or ""
        if host != LOOPBACK_HOST:
            raise WebSocketError(
                f"Refusing to open a WebSocket to {host!r}: only {LOOPBACK_HOST} is allowed."
            )
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        try:
            self._sock: socket.socket | None = socket.create_connection((host, port), timeout=timeout)
        except OSError as exc:
            raise WebSocketError(f"Could not connect to {host}:{port}: {exc}") from exc
        self._sock.settimeout(timeout)
        self._buffer = bytearray()
        self._closed = False
        try:
            self._handshake(host, port, path)
        except Exception:
            self.close(send_close=False)
            raise

    # -- handshake -------------------------------------------------------
    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._send_raw(request.encode("ascii"))
        head = self._read_until(b"\r\n\r\n", limit=MAX_HTTP_HEADER).decode("latin-1")
        status_line = head.split("\r\n", 1)[0]
        if " 101" not in status_line:
            raise WebSocketError(f"WebSocket upgrade refused: {status_line}")
        headers: dict[str, str] = {}
        for line in head.split("\r\n")[1:]:
            name, _, value = line.partition(":")
            if name.strip():
                headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise WebSocketError("WebSocket upgrade returned an invalid Sec-WebSocket-Accept.")

    # -- byte plumbing ---------------------------------------------------
    def _send_raw(self, data: bytes) -> None:
        if self._sock is None:
            raise WebSocketError("The WebSocket is closed.")
        try:
            self._sock.sendall(data)
        except OSError as exc:
            raise WebSocketError(f"Sending on the WebSocket failed: {exc}") from exc

    def _fill(self) -> bool:
        if self._sock is None:
            raise WebSocketError("The WebSocket is closed.")
        try:
            chunk = self._sock.recv(65536)
        except OSError as exc:
            raise WebSocketError(f"Reading from the WebSocket failed: {exc}") from exc
        if not chunk:
            return False
        self._buffer += chunk
        return True

    def _read_until(self, marker: bytes, *, limit: int) -> bytes:
        while True:
            index = self._buffer.find(marker)
            if index != -1:
                end = index + len(marker)
                data = bytes(self._buffer[:end])
                del self._buffer[:end]
                return data
            if len(self._buffer) > limit:
                raise WebSocketError("HTTP header from the WebSocket peer is too large.")
            if not self._fill():
                raise WebSocketError("Connection closed during the WebSocket handshake.")

    def _read_frame(self) -> Frame:
        while True:
            frame, consumed = decode_frame(self._buffer)
            if frame is not None:
                del self._buffer[:consumed]
                return frame
            if not self._fill():
                raise WebSocketError("Connection closed while reading a WebSocket frame.")

    # -- messages --------------------------------------------------------
    def send_frame(self, payload: bytes, *, opcode: int = OP_TEXT, fin: bool = True) -> None:
        self._send_raw(encode_frame(payload, opcode=opcode, fin=fin, mask=True))

    def send_text(self, text: str) -> None:
        self.send_frame(text.encode("utf-8"), opcode=OP_TEXT)

    def recv_text(self) -> str:
        """Next complete data message; answers pings, ignores pongs."""
        chunks: list[bytes] = []
        while True:
            frame = self._read_frame()
            if frame.opcode == OP_PING:
                self.send_frame(frame.payload, opcode=OP_PONG)
                continue
            if frame.opcode == OP_PONG:
                continue
            if frame.opcode == OP_CLOSE:
                self.close(send_close=False)
                raise WebSocketError("The DevTools endpoint closed the WebSocket.")
            if frame.opcode in (OP_TEXT, OP_BINARY, OP_CONTINUATION):
                chunks.append(frame.payload)
                if frame.fin:
                    return b"".join(chunks).decode("utf-8", "replace")
                continue
            raise WebSocketError(f"Unsupported WebSocket opcode: {frame.opcode}")

    def close(self, *, send_close: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        sock, self._sock = self._sock, None
        if sock is None:
            return
        try:
            if send_close:
                sock.sendall(encode_frame(b"", opcode=OP_CLOSE, mask=True))
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


class CDPClient:
    """Chrome DevTools Protocol over the minimal WebSocket client."""

    def __init__(self, ws_url: str, *, timeout: float = SOCKET_TIMEOUT) -> None:
        self._ws = WebSocket(ws_url, timeout=timeout)
        self._next_id = 0

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        message_id = self._next_id
        self._ws.send_text(
            json.dumps({"id": message_id, "method": method, "params": params or {}})
        )
        while True:
            try:
                message = json.loads(self._ws.recv_text())
            except json.JSONDecodeError as exc:
                raise CDPError(f"{method}: DevTools returned invalid JSON.") from exc
            if not isinstance(message, dict) or message.get("id") != message_id:
                continue  # event or a stale reply
            error = message.get("error")
            if isinstance(error, dict):
                raise CDPError(
                    f"{method} failed: {error.get('message') or 'unknown DevTools error'}",
                    details={"method": method, "code": error.get("code")},
                )
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def close(self) -> None:
        self._ws.close()

    def __enter__(self) -> CDPClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


# -- DevTools HTTP -------------------------------------------------------
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def devtools_get_json(port: int, path: str, *, timeout: float = 5.0) -> Any:
    """GET a DevTools JSON endpoint on loopback, never through a proxy."""
    url = f"http://{LOOPBACK_HOST}:{port}{path}"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with _NO_PROXY_OPENER.open(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        raise DevToolsError(f"DevTools endpoint {path} is not answering: {exc}") from exc


def pick_page_target(targets: Any) -> str:
    """WebSocket URL of the x.com page target, else any page target."""
    if not isinstance(targets, list):
        return ""
    fallback = ""
    for target in targets:
        if not isinstance(target, dict) or target.get("type") != "page":
            continue
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            continue
        url = str(target.get("url") or "")
        if "x.com" in url or "twitter.com" in url:
            return ws_url
        fallback = fallback or ws_url
    return fallback


def wait_for_page_target(
    proc: subprocess.Popen[bytes],
    port: int,
    *,
    timeout: float,
    on_event: EventHook | None = None,
) -> str:
    """Poll /json/list until a page target exposes a WebSocket URL."""
    _emit(on_event, "waiting for the browser DevTools endpoint")
    deadline = time.monotonic() + max(1.0, timeout)
    while True:
        if proc.poll() is not None:
            raise BrowserError(
                f"The browser exited before its DevTools endpoint came up "
                f"(exit code {proc.returncode}).",
                hint="Try another browser with --browser PATH, "
                "or fall back to x-cli auth set --cookie-string '...'.",
            )
        try:
            ws_url = pick_page_target(devtools_get_json(port, "/json/list"))
        except DevToolsError:
            ws_url = ""
        if ws_url:
            return ws_url
        if time.monotonic() >= deadline:
            raise BrowserError(
                "The browser DevTools endpoint did not come up in time.",
                details={"port": port, "timeout": round(timeout, 3)},
                hint="Try another browser with --browser PATH.",
            )
        time.sleep(0.2)


# -- cookies -------------------------------------------------------------
def domain_matches(domain: str) -> bool:
    """True for x.com, .x.com, twitter.com, .twitter.com and their subdomains."""
    host = domain.strip().lower().lstrip(".")
    return any(host == allowed or host.endswith(f".{allowed}") for allowed in COOKIE_DOMAINS)


def read_cookies(cdp: CDPClient) -> list[dict[str, Any]]:
    """All cookies the browser knows about; Network.getCookies is the fallback."""
    try:
        result = cdp.call("Storage.getCookies")
    except CDPError:
        result = cdp.call("Network.getCookies", {"urls": list(COOKIE_URLS)})
    cookies = result.get("cookies")
    if not isinstance(cookies, list):
        return []
    return [cookie for cookie in cookies if isinstance(cookie, dict)]


def select_credentials(cookies: Sequence[Mapping[str, Any]]) -> tuple[dict[str, str], list[str]]:
    """Valid auth_token / ct0 values, plus the names whose format was rejected."""
    found: dict[str, str] = {}
    rejected: list[str] = []
    for cookie in cookies:
        name = str(cookie.get("name") or "")
        if name not in COOKIE_NAMES or not domain_matches(str(cookie.get("domain") or "")):
            continue
        value = str(cookie.get("value") or "").strip()
        if not value:
            continue
        try:
            found.setdefault(name, validate_credential(name, value))
        except ConfigError:
            if name not in rejected:
                rejected.append(name)
    return found, rejected


def poll_credentials(
    cdp: CDPClient,
    *,
    interval: float,
    deadline: float,
    timeout: float,
    on_event: EventHook | None = None,
) -> dict[str, str]:
    """Poll the cookie store until auth_token and ct0 are both present."""
    found: dict[str, str] = {}
    rejected: list[str] = []
    while True:
        try:
            found, rejected = select_credentials(read_cookies(cdp))
            if all(name in found for name in COOKIE_NAMES):
                _emit(on_event, "auth_token and ct0 detected")
                return found
        except WebSocketError as exc:
            raise BrowserError(
                f"Lost the DevTools connection while waiting for the login: {exc}",
                hint="Run x-cli auth login again, or use x-cli auth set --cookie-string '...'.",
            ) from exc
        except CDPError:
            pass  # the target may still be navigating; keep polling
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            missing = [name for name in COOKIE_NAMES if name not in found]
            raise LoginTimeoutError(
                f"Timed out after {timeout:.0f}s waiting for the login cookies "
                f"({', '.join(missing)} missing).",
                details={"missing": missing, "rejected": rejected},
                hint="Log in inside the browser window and run x-cli auth login again, "
                "or use x-cli auth set --cookie-string '...'.",
            )
        time.sleep(min(interval, remaining))


def save_credentials(store: ConfigStore, credentials: Mapping[str, str]) -> Path:
    """Atomic 0600 write that keeps proxy, bearer, query_ids and every other field."""
    payload = store.read_config()
    payload["version"] = 1
    for name in COOKIE_NAMES:
        payload[name] = credentials[name]
    store.ensure_dir()
    atomic_write_json(store.config_file, payload, mode=FILE_MODE)
    return store.config_file


# -- query id discovery and verification ---------------------------------
def _cdp_fetch(cdp: CDPClient, url: str, *, authenticated: bool) -> str:
    """Fetch text through the already loaded page, reusing its session."""
    credentials = "include" if authenticated else "omit"
    expression = (
        f"fetch({json.dumps(url)}, {{credentials: '{credentials}'}})"
        ".then(response => response.text())"
    )
    result = cdp.call(
        "Runtime.evaluate",
        {"expression": expression, "awaitPromise": True, "returnByValue": True},
    )
    if isinstance(result.get("exceptionDetails"), dict):
        raise CDPError("Runtime.evaluate failed while fetching a page.", details={"url": url})
    value = result.get("result")
    text = value.get("value") if isinstance(value, dict) else None
    if not isinstance(text, str):
        raise CDPError("Runtime.evaluate returned no text.", details={"url": url})
    return text


def discover_query_ids(cdp: CDPClient, store: ConfigStore, config: Config) -> dict[str, Any]:
    """Best effort: refresh GraphQL operation ids into cache.json. Never fatal."""
    registry = OpsRegistry(
        config,
        store,
        fetch=lambda url, *, authenticated: _cdp_fetch(cdp, url, authenticated=authenticated),
        refresh=True,
    )
    try:
        known = registry.discover_query_ids()
    except XCliError as exc:
        return {
            "refreshed": False,
            "resolved": len(registry.load_known_query_ids()),
            "error": exc.code,
        }
    except Exception:  # discovery must never break a successful login
        return {"refreshed": False, "resolved": 0, "error": "unexpected"}
    return {"refreshed": True, "resolved": len(known), "error": None}


def verify_credentials(store: ConfigStore, config: Config) -> dict[str, Any]:
    """Read-only account check through the normal client."""
    transport = client_module.HttpTransport(proxy=config.proxy)
    client = client_module.XClient(config, store, transport=transport)
    try:
        info = client.verify_auth()
    except XCliError as exc:
        return {"checked": True, "ok": False, "screen_name": "", "error": exc.to_dict()}
    return {"checked": True, "ok": True, "screen_name": info["screen_name"], "error": None}


# -- orchestration -------------------------------------------------------
def _emit(on_event: EventHook | None, message: str) -> None:
    if on_event is not None:
        on_event(message)


def browser_login(
    *,
    browser: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    profile_dir: str = "",
    poll_interval: float | None = None,
    verify: bool = True,
    store: ConfigStore | None = None,
    on_event: EventHook | None = None,
) -> dict[str, Any]:
    """Open a login window, wait for the cookies, store them and verify."""
    if timeout <= 0:
        raise UsageError("--timeout must be greater than 0 seconds.")
    interval = DEFAULT_POLL_INTERVAL if poll_interval is None else max(0.01, poll_interval)
    store = store or ConfigStore()

    browser_path = find_browser(browser)
    profile = resolve_profile_dir(profile_dir, store=store)
    port = allocate_port()
    args = build_browser_args(port=port, profile_dir=profile)
    _emit(on_event, f"opening {browser_path.name} on {LOGIN_URL}; log in there, x-cli waits")

    proc = launch_browser(browser_path, args)
    closed = False
    credentials: dict[str, str] = {}
    discovery: dict[str, Any] = {"refreshed": False, "resolved": 0, "error": None}
    try:
        deadline = time.monotonic() + timeout
        remaining = max(1.0, deadline - time.monotonic())
        ws_url = wait_for_page_target(
            proc,
            port,
            timeout=min(DEVTOOLS_STARTUP_TIMEOUT, remaining),
            on_event=on_event,
        )
        with CDPClient(ws_url) as cdp:
            credentials = poll_credentials(
                cdp, interval=interval, deadline=deadline, timeout=timeout, on_event=on_event
            )
            save_credentials(store, credentials)
            config, _warnings = store.load()
            discovery = discover_query_ids(cdp, store, config)
    finally:
        closed = shutdown_browser(proc)

    config, warnings = store.load()
    verification = (
        verify_credentials(store, config)
        if verify
        else {"checked": False, "ok": None, "screen_name": "", "error": None}
    )
    verified = verification["ok"] if verification["checked"] else None
    if verified is False:
        warnings.append(
            "cookies were stored but X did not accept them; see verify.error"
        )
    return {
        "ok": True if verified is None else bool(verified),
        "command": "auth login",
        "login_url": LOGIN_URL,
        "browser": {"path": str(browser_path), "pid": proc.pid, "closed": closed},
        "profile_dir": str(profile),
        "devtools_port": port,
        "cookies": {name: name in credentials for name in COOKIE_NAMES},
        "saved": str(store.config_file),
        "permissions": store.permission_checks(),
        "query_ids": discovery,
        "verify": verification,
        "authenticated": bool(config.has_credentials) if verified is None else bool(verified),
        "warnings": warnings,
    }
