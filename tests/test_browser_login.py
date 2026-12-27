"""auth login: browser discovery, the RFC 6455 codec and a real TCP mock CDP server.

Every value is synthetic: no real accounts, cookies or tokens, and no personal
paths. The mock browser in tests/mock_cdp_browser.py is launched as a real
subprocess and speaks the DevTools protocol over a real socket.
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import stat
import struct
import sys
from pathlib import Path

import pytest
from conftest import FakeTransport

import x_cli.browser_login as browser_login
import x_cli.client as client_module
from x_cli import cli
from x_cli.config import Config, ConfigStore
from x_cli.errors import (
    EXIT_BROWSER_NOT_FOUND,
    EXIT_OK,
    BrowserNotFoundError,
    LoginTimeoutError,
    UsageError,
)
from x_cli.graphql import OPERATIONS

MOCK_SCRIPT = Path(__file__).with_name("mock_cdp_browser.py")
MOCK_AUTH_TOKEN = "mock-auth-token-value"
MOCK_CT0 = "mock-ct0-value"


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cfg"
    monkeypatch.setenv("X_CLI_CONFIG_DIR", str(path))
    return path


@pytest.fixture
def fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_login, "DEFAULT_POLL_INTERVAL", 0.05)


def make_mock_browser(tmp_path: Path) -> Path:
    """An executable stand-in for Chrome that runs the mock CDP server."""
    launcher = tmp_path / "mock-browser"
    launcher.write_text(
        "#!/bin/sh\nexec "
        + shlex.quote(sys.executable)
        + " "
        + shlex.quote(str(MOCK_SCRIPT))
        + ' "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    return launcher


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def assert_no_secrets(text: str) -> None:
    for secret in (MOCK_AUTH_TOKEN, MOCK_CT0):
        assert secret not in text


# -- RFC 6455 codec ------------------------------------------------------
@pytest.mark.parametrize("size", [0, 5, 125, 126, 65535, 65536, 70000])
def test_frame_roundtrip_covers_every_length_form(size: int) -> None:
    payload = b"x" * size
    encoded = browser_login.encode_frame(payload, mask_key=b"\x01\x02\x03\x04")
    frame, consumed = browser_login.decode_frame(encoded)
    assert frame is not None
    assert frame.payload == payload
    assert frame.fin is True
    assert frame.opcode == browser_login.OP_TEXT
    assert frame.masked is True
    assert consumed == len(encoded)


def test_frame_length_headers() -> None:
    assert browser_login.encode_frame(b"a" * 125, mask=False)[1] == 125
    medium = browser_login.encode_frame(b"a" * 126, mask=False)
    assert medium[1] == 126
    assert struct.unpack("!H", medium[2:4])[0] == 126
    large = browser_login.encode_frame(b"a" * 65536, mask=False)
    assert large[1] == 127
    assert struct.unpack("!Q", large[2:10])[0] == 65536


def test_decode_frame_waits_for_more_bytes() -> None:
    encoded = browser_login.encode_frame(b"payload")
    for cut in range(1, len(encoded)):
        frame, consumed = browser_login.decode_frame(encoded[:cut])
        assert frame is None
        assert consumed == 0


def test_decode_frame_rejects_reserved_bits() -> None:
    with pytest.raises(browser_login.WebSocketError):
        browser_login.decode_frame(bytes([0x41, 0x00]))


def test_decode_frame_rejects_oversized_control_frame() -> None:
    raw = bytes([0x89, 126]) + struct.pack("!H", 200) + b"x" * 200
    with pytest.raises(browser_login.WebSocketError):
        browser_login.decode_frame(raw)


def test_ping_frame_roundtrip() -> None:
    frame, _consumed = browser_login.decode_frame(
        browser_login.encode_frame(b"ping", opcode=browser_login.OP_PING)
    )
    assert frame is not None
    assert frame.opcode == browser_login.OP_PING
    assert frame.payload == b"ping"


def test_encode_frame_rejects_short_mask_key() -> None:
    with pytest.raises(ValueError):
        browser_login.encode_frame(b"x", mask_key=b"12")


def test_websocket_refuses_non_loopback_hosts() -> None:
    with pytest.raises(browser_login.WebSocketError):
        browser_login.WebSocket("ws://example.invalid:9222/devtools/page/1")


def test_websocket_reports_a_refused_connection() -> None:
    port = browser_login.allocate_port()
    with pytest.raises(browser_login.WebSocketError):
        browser_login.WebSocket(f"ws://127.0.0.1:{port}/devtools/page/1")


# -- browser discovery ---------------------------------------------------
def test_macos_candidates_cover_chrome_edge_brave_chromium() -> None:
    names = [str(path) for path in browser_login.browser_candidates(platform_name="Darwin")]
    assert "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" in names
    assert "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge" in names
    assert "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser" in names
    assert "/Applications/Chromium.app/Contents/MacOS/Chromium" in names


def test_linux_and_windows_candidates() -> None:
    linux = [str(path) for path in browser_login.browser_candidates(platform_name="Linux")]
    assert "/usr/bin/google-chrome" in linux
    assert "/usr/bin/chromium" in linux

    windows = browser_login.browser_candidates(
        platform_name="Windows", environ={"PROGRAMFILES": "C:/Program Files"}
    )
    assert any(str(path).endswith("chrome.exe") for path in windows)


def test_find_browser_prefers_explicit_then_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "explicit-browser"
    explicit.write_text("#!/bin/sh\n", encoding="utf-8")
    explicit.chmod(0o755)
    from_env = tmp_path / "env-browser"
    from_env.write_text("#!/bin/sh\n", encoding="utf-8")
    from_env.chmod(0o755)
    monkeypatch.setenv("X_CLI_BROWSER", str(from_env))

    assert browser_login.find_browser(str(explicit)) == explicit
    assert browser_login.find_browser() == from_env


def test_find_browser_rejects_a_missing_override(tmp_path: Path) -> None:
    with pytest.raises(BrowserNotFoundError):
        browser_login.find_browser(str(tmp_path / "not-installed"))


def test_find_browser_without_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_login, "browser_candidates", lambda **_kwargs: [])
    with pytest.raises(BrowserNotFoundError) as excinfo:
        browser_login.find_browser()
    assert excinfo.value.code == "BROWSER_NOT_FOUND"
    assert "--browser" in (excinfo.value.hint or "")
    assert "auth set" in (excinfo.value.hint or "")


def test_find_browser_detects_a_local_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("X_CLI_BROWSER", raising=False)
    try:
        path = browser_login.find_browser()
    except BrowserNotFoundError:
        pytest.skip("no Chromium-based browser installed on this machine")
    assert path.is_file()
    assert os.access(path, os.X_OK)


# -- profile, port and launch arguments ----------------------------------
def test_allocate_port_returns_a_free_loopback_port() -> None:
    port = browser_login.allocate_port()
    assert 1024 < port < 65536
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", port))


def test_default_profile_dir_follows_the_config_dir(config_dir: Path) -> None:
    profile = browser_login.resolve_profile_dir()
    assert profile == config_dir / "browser-profile"
    assert stat.S_IMODE(profile.stat().st_mode) == 0o700


def test_profile_dir_override_is_reused_and_locked_down(tmp_path: Path) -> None:
    target = tmp_path / "custom-profile"
    target.mkdir()
    (target / "marker").write_text("keep", encoding="utf-8")

    profile = browser_login.resolve_profile_dir(str(target))

    assert profile == target
    assert (target / "marker").read_text(encoding="utf-8") == "keep"
    assert stat.S_IMODE(target.stat().st_mode) == 0o700


def test_build_browser_args() -> None:
    args = browser_login.build_browser_args(port=1234, profile_dir=Path("/tmp/profile"))
    assert args == [
        "--remote-debugging-port=1234",
        "--user-data-dir=/tmp/profile",
        "--no-first-run",
        "--no-default-browser-check",
        "https://x.com/i/flow/login",
    ]


# -- cookie selection ----------------------------------------------------
@pytest.mark.parametrize("domain", ["x.com", ".x.com", "twitter.com", ".twitter.com", "api.x.com"])
def test_domain_matches(domain: str) -> None:
    assert browser_login.domain_matches(domain)


@pytest.mark.parametrize(
    "domain", ["example.invalid", "", "notx.com", "x.com.evil.invalid", "twitter.com.evil"]
)
def test_domain_does_not_match(domain: str) -> None:
    assert not browser_login.domain_matches(domain)


def test_select_credentials_filters_by_name_domain_and_value() -> None:
    cookies = [
        {"name": "auth_token", "value": MOCK_AUTH_TOKEN, "domain": ".x.com"},
        {"name": "ct0", "value": MOCK_CT0, "domain": "x.com"},
        {"name": "auth_token", "value": "other-domain-value", "domain": "example.invalid"},
        {"name": "guest_id", "value": "mock-guest", "domain": ".x.com"},
        {"name": "ct0", "value": "", "domain": "twitter.com"},
    ]
    found, rejected = browser_login.select_credentials(cookies)
    assert found == {"auth_token": MOCK_AUTH_TOKEN, "ct0": MOCK_CT0}
    assert rejected == []


def test_select_credentials_reports_rejected_values() -> None:
    found, rejected = browser_login.select_credentials(
        [{"name": "ct0", "value": "has spaces", "domain": ".x.com"}]
    )
    assert found == {}
    assert rejected == ["ct0"]


def test_save_credentials_keeps_every_other_field(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path / "cfg")
    store.save(Config(proxy="http://proxy.invalid:8080", query_ids={"UserTweets": "preset-qid"}))

    browser_login.save_credentials(store, {"auth_token": MOCK_AUTH_TOKEN, "ct0": MOCK_CT0})

    raw = json.loads(store.config_file.read_text(encoding="utf-8"))
    assert raw["auth_token"] == MOCK_AUTH_TOKEN
    assert raw["ct0"] == MOCK_CT0
    assert raw["proxy"] == "http://proxy.invalid:8080"
    assert raw["query_ids"] == {"UserTweets": "preset-qid"}
    assert stat.S_IMODE(store.config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.config_dir.stat().st_mode) == 0o700


def test_browser_login_rejects_a_non_positive_timeout() -> None:
    with pytest.raises(UsageError):
        browser_login.browser_login(timeout=0)


# -- end to end against the mock CDP server ------------------------------
def test_browser_login_end_to_end(
    tmp_path: Path, config_dir: Path, fast_poll: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("MOCK_CDP_ARGV_FILE", str(argv_file))
    store = ConfigStore()
    store.save(Config(proxy="http://proxy.invalid:8080", query_ids={"UserTweets": "preset-qid"}))

    result = browser_login.browser_login(
        browser=str(make_mock_browser(tmp_path)),
        timeout=30.0,
        verify=False,
        store=store,
    )

    assert result["ok"] is True
    assert result["command"] == "auth login"
    assert result["cookies"] == {"auth_token": True, "ct0": True}
    assert result["browser"]["closed"] is True
    assert not pid_alive(result["browser"]["pid"])
    assert result["query_ids"]["refreshed"] is True
    assert result["query_ids"]["resolved"] == len(OPERATIONS)
    assert result["verify"] == {"checked": False, "ok": None, "screen_name": "", "error": None}

    raw = json.loads(store.config_file.read_text(encoding="utf-8"))
    assert raw["auth_token"] == MOCK_AUTH_TOKEN
    assert raw["ct0"] == MOCK_CT0
    assert raw["proxy"] == "http://proxy.invalid:8080"
    assert raw["query_ids"] == {"UserTweets": "preset-qid"}
    assert stat.S_IMODE(store.config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.config_dir.stat().st_mode) == 0o700

    cache = json.loads(store.cache_file.read_text(encoding="utf-8"))
    assert set(cache["query_ids"]) == set(OPERATIONS)
    assert stat.S_IMODE(store.cache_file.stat().st_mode) == 0o600

    argv = json.loads(argv_file.read_text(encoding="utf-8"))
    assert any(arg.startswith("--remote-debugging-port=") for arg in argv)
    assert f"--user-data-dir={result['profile_dir']}" in argv
    assert "--no-first-run" in argv
    assert "--no-default-browser-check" in argv
    assert argv[-1] == "https://x.com/i/flow/login"
    assert stat.S_IMODE(Path(result["profile_dir"]).stat().st_mode) == 0o700

    assert_no_secrets(json.dumps(result))


def test_browser_login_falls_back_to_network_get_cookies(
    tmp_path: Path, config_dir: Path, fast_poll: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOCK_CDP_STORAGE_ERROR", "1")
    store = ConfigStore()

    result = browser_login.browser_login(
        browser=str(make_mock_browser(tmp_path)), timeout=30.0, verify=False, store=store
    )

    assert result["cookies"] == {"auth_token": True, "ct0": True}
    assert json.loads(store.config_file.read_text(encoding="utf-8"))["ct0"] == MOCK_CT0


def test_browser_login_survives_pings_and_fragmented_frames(
    tmp_path: Path, config_dir: Path, fast_poll: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOCK_CDP_PING", "1")
    monkeypatch.setenv("MOCK_CDP_FRAGMENT", "1")
    store = ConfigStore()

    result = browser_login.browser_login(
        browser=str(make_mock_browser(tmp_path)), timeout=30.0, verify=False, store=store
    )

    assert result["cookies"] == {"auth_token": True, "ct0": True}
    assert result["query_ids"]["refreshed"] is True


def test_browser_login_keeps_going_when_query_id_discovery_fails(
    tmp_path: Path, config_dir: Path, fast_poll: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOCK_CDP_EVALUATE_ERROR", "1")
    store = ConfigStore()

    result = browser_login.browser_login(
        browser=str(make_mock_browser(tmp_path)), timeout=30.0, verify=False, store=store
    )

    assert result["ok"] is True
    assert result["cookies"] == {"auth_token": True, "ct0": True}
    assert result["query_ids"]["refreshed"] is False
    assert result["query_ids"]["error"] == "CDP_ERROR"
    assert json.loads(store.config_file.read_text(encoding="utf-8"))["auth_token"] == MOCK_AUTH_TOKEN


def test_browser_login_times_out_and_closes_the_browser(
    tmp_path: Path, config_dir: Path, fast_poll: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOCK_CDP_NO_COOKIES", "1")
    pid_file = tmp_path / "pid"
    monkeypatch.setenv("MOCK_CDP_PID_FILE", str(pid_file))
    store = ConfigStore()

    with pytest.raises(LoginTimeoutError) as excinfo:
        browser_login.browser_login(
            browser=str(make_mock_browser(tmp_path)), timeout=1.0, verify=False, store=store
        )

    assert excinfo.value.code == "LOGIN_TIMEOUT"
    assert not store.config_file.exists()
    pid = int(pid_file.read_text(encoding="utf-8"))
    assert not pid_alive(pid)


def test_browser_login_without_a_browser(monkeypatch: pytest.MonkeyPatch, config_dir: Path) -> None:
    monkeypatch.setattr(browser_login, "browser_candidates", lambda **_kwargs: [])
    with pytest.raises(BrowserNotFoundError) as excinfo:
        browser_login.browser_login(verify=False)
    assert excinfo.value.code == "BROWSER_NOT_FOUND"


# -- CLI contract --------------------------------------------------------
def test_cli_auth_login_json_contract(
    tmp_path: Path,
    config_dir: Path,
    fast_poll: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = cli.main(
        [
            "auth",
            "login",
            "--browser",
            str(make_mock_browser(tmp_path)),
            "--timeout",
            "30",
            "--no-verify",
            "--json",
        ]
    )
    captured = capsys.readouterr()

    assert code == EXIT_OK
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["command"] == "auth login"
    assert payload["cookies"] == {"auth_token": True, "ct0": True}
    assert payload["browser"]["closed"] is True
    assert_no_secrets(captured.out)
    assert_no_secrets(captured.err)


def test_cli_auth_login_text_output(
    tmp_path: Path,
    config_dir: Path,
    fast_poll: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = cli.main(
        ["auth", "login", "--browser", str(make_mock_browser(tmp_path)), "--timeout", "30", "--no-verify"]
    )
    captured = capsys.readouterr()

    assert code == EXIT_OK
    assert "auth_token=True" in captured.out
    assert "verify skipped" in captured.out
    assert_no_secrets(captured.out)
    assert_no_secrets(captured.err)


def test_cli_auth_login_reports_a_missing_browser(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(browser_login, "browser_candidates", lambda **_kwargs: [])

    code = cli.main(["auth", "login", "--json"])
    captured = capsys.readouterr()

    assert code == EXIT_BROWSER_NOT_FOUND
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "BROWSER_NOT_FOUND"


def test_cli_auth_login_verifies_the_account(
    tmp_path: Path,
    config_dir: Path,
    fast_poll: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    transport: FakeTransport,
    fake_bearer: str,
) -> None:
    monkeypatch.setattr(client_module, "HttpTransport", lambda **_kwargs: transport)
    transport.responses["https://x.com/"] = (
        200,
        f'<script>"Authorization":"Bearer {fake_bearer}"</script>',
    )
    transport.responses["https://x.com/i/api/1.1/account/settings.json"] = (
        200,
        {"screen_name": "example_user", "language": "en", "time_zone": "UTC"},
    )

    code = cli.main(
        ["auth", "login", "--browser", str(make_mock_browser(tmp_path)), "--timeout", "30", "--json"]
    )
    captured = capsys.readouterr()

    assert code == EXIT_OK
    payload = json.loads(captured.out)
    assert payload["verify"]["checked"] is True
    assert payload["verify"]["ok"] is True
    assert payload["verify"]["screen_name"] == "example_user"
    assert payload["authenticated"] is True
    assert_no_secrets(captured.out)
