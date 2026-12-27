"""CLI contract: --json placement, envelopes and exit codes."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeTransport

import x_cli.client as client_module
from x_cli import cli
from x_cli.config import Config, ConfigStore
from x_cli.errors import (
    EXIT_AUTH_REQUIRED,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    AuthError,
)


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cfg"
    monkeypatch.setenv("X_CLI_CONFIG_DIR", str(path))
    return path


@pytest.fixture
def patched_transport(monkeypatch: pytest.MonkeyPatch, transport: FakeTransport) -> FakeTransport:
    monkeypatch.setattr(client_module, "HttpTransport", lambda **_kwargs: transport)
    monkeypatch.setattr(cli, "HttpTransport", lambda **_kwargs: transport)
    return transport


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _save_authenticated(fake_bearer: str, **query_ids: str) -> None:
    ConfigStore().save(
        Config(
            auth_token="test-auth-token-val",
            ct0="test-ct0-val",
            bearer_token=fake_bearer,
            query_ids=dict(query_ids),
        )
    )


def test_tweet_public_fallback_with_json_after_subcommand(
    config_dir: Path, patched_transport: FakeTransport, fx: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    patched_transport.responses["https://api.fxtwitter.com/status/20"] = (200, fx.tweet())
    code, out, err = _run(["tweet", "20", "--json"], capsys)
    assert code == EXIT_OK
    assert err == ""
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["command"] == "tweet"
    assert payload["authenticated"] is False
    assert payload["source"] == "fxtwitter_public"
    assert payload["data"]["tweet"]["id"] == "1000000000000000010"
    assert payload["data"]["thread"][0]["id"] == "1000000000000000010"


def test_json_flag_before_subcommand(
    config_dir: Path, patched_transport: FakeTransport, fx: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    patched_transport.responses["https://api.fxtwitter.com/status/20"] = (200, fx.tweet())
    code, out, _ = _run(["--json", "tweet", "20"], capsys)
    assert code == EXIT_OK
    assert json.loads(out)["command"] == "tweet"


def test_require_auth_disables_public_fallback(
    config_dir: Path, patched_transport: FakeTransport, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(["tweet", "20", "--json", "--require-auth"], capsys)
    assert code == EXIT_AUTH_REQUIRED
    assert json.loads(out)["error"]["code"] == "AUTH_REQUIRED"
    assert patched_transport.calls == []


def test_authenticated_only_commands(
    config_dir: Path, patched_transport: FakeTransport, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv in (
        ["timeline", "--json"],
        ["timeline", "--tab", "following", "--json"],
        ["search", "open source", "--json"],
        ["bookmarks", "--json"],
    ):
        code, out, _ = _run(argv, capsys)
        assert code == EXIT_AUTH_REQUIRED
        assert json.loads(out)["error"]["code"] == "AUTH_REQUIRED"
    assert patched_transport.calls == []


def test_user_public_fallback(
    config_dir: Path, patched_transport: FakeTransport, fx: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    patched_transport.responses["https://api.fxtwitter.com/example_user"] = (200, fx.user())
    code, out, _ = _run(["user", "@example_user", "--json"], capsys)
    assert code == EXIT_OK
    payload = json.loads(out)
    assert payload["source"] == "fxtwitter_public"
    assert payload["data"]["user"]["screen_name"] == "example_user"
    assert payload["data"]["tweets"] == []


def test_usage_errors(
    config_dir: Path, patched_transport: FakeTransport, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv in (
        ["tweet", "not-a-tweet", "--json"],
        ["tweet", "20", "--count", "0", "--json"],
        ["user", "https://x.com/home", "--json"],
        ["search", "   ", "--json"],
        ["auth", "set", "--auth-token", "test-auth-token-val", "--json"],
    ):
        code, out, _ = _run(argv, capsys)
        assert code == EXIT_USAGE
        assert json.loads(out)["error"]["code"] == "USAGE_ERROR"


def test_errors_go_to_stderr_without_json(
    config_dir: Path, patched_transport: FakeTransport, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(["timeline"], capsys)
    assert code == EXIT_AUTH_REQUIRED
    assert out == ""
    assert "AUTH_REQUIRED" in err


def test_no_command_is_usage_error(
    config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _out, err = _run([], capsys)
    assert code == EXIT_USAGE
    assert "usage" in err.lower()

    code, out, _ = _run(["--json"], capsys)
    assert code == EXIT_USAGE
    assert json.loads(out)["error"]["code"] == "USAGE_ERROR"


def test_doctor_offline(
    config_dir: Path, patched_transport: FakeTransport, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(["doctor", "--offline", "--json"], capsys)
    assert code == EXIT_OK
    report = json.loads(out)
    assert report["ok"] is True
    assert report["command"] == "doctor"
    assert report["authenticated"] is False
    assert report["network"] == {"checked": False}
    assert report["read_only"] == {"methods": ["GET"], "hosts": ["api.fxtwitter.com", "x.com"]}
    assert report["query_ids"]["UserTweets"]["source"] == "unavailable"
    assert report["bearer_token"]["available"] is False
    assert patched_transport.calls == []


def test_doctor_verifies_configured_cookies(
    config_dir: Path,
    patched_transport: FakeTransport,
    fake_bearer: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _save_authenticated(fake_bearer)
    patched_transport.responses["https://x.com/i/api/1.1/account/settings.json"] = (
        200,
        {"screen_name": "example_user", "language": "en", "time_zone": "UTC"},
    )
    code, out, _ = _run(["doctor", "--json"], capsys)
    assert code == EXIT_OK
    report = json.loads(out)
    assert report["ok"] is True
    assert report["authenticated"] is True
    assert report["auth"]["screen_name"] == "example_user"
    assert report["bearer_token"] == {"available": True, "source": "config"}


def test_doctor_fails_when_cookies_are_rejected(
    config_dir: Path,
    patched_transport: FakeTransport,
    fake_bearer: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _save_authenticated(fake_bearer)

    def rejected(url: str, params: Any, headers: Any) -> tuple[int, bytes]:
        raise AuthError("X rejected the configured cookies.")

    patched_transport.responses["https://x.com/i/api/1.1/account/settings.json"] = rejected
    code, out, _ = _run(["doctor", "--json"], capsys)
    assert code == EXIT_ERROR
    report = json.loads(out)
    assert report["ok"] is False
    assert report["auth"]["authenticated"] is False
    assert report["auth"]["error"]["code"] == "AUTH_ERROR"


def test_auth_set_status_and_clear(
    config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(
        [
            "auth",
            "set",
            "--cookie-string",
            "auth_token=test-auth-token-val; ct0=test-ct0-val",
            "--json",
        ],
        capsys,
    )
    assert code == EXIT_OK
    saved = json.loads(out)
    assert saved["ok"] is True
    assert saved["authenticated"] is True
    config_file = Path(saved["saved"])
    assert config_file.exists()
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_file.parent.stat().st_mode) == 0o700

    code, out, _ = _run(["auth", "status", "--json"], capsys)
    status = json.loads(out)
    assert status["authenticated"] is True
    assert status["credentials"]["auth_token"] == {"configured": True, "source": "config"}

    code, out, _ = _run(["auth", "clear", "--json"], capsys)
    assert json.loads(out)["removed"] is True

    code, out, _ = _run(["auth", "status", "--json"], capsys)
    assert json.loads(out)["authenticated"] is False


def test_auth_guide(config_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = _run(["auth", "guide", "--json"], capsys)
    assert code == EXIT_OK
    assert len(json.loads(out)["steps"]) >= 3

    code, out, _ = _run(["auth", "guide"], capsys)
    assert code == EXIT_OK
    assert out.startswith("1. ")


def test_authenticated_timeline_uses_graphql(
    config_dir: Path,
    patched_transport: FakeTransport,
    graphql: Any,
    fake_bearer: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _save_authenticated(fake_bearer, HomeTimeline="qid-home-timeline-01")
    entries = [graphql.entry("tweet-1", graphql.tweet("1000000000000000001", text="hello"))]
    patched_transport.responses[
        "https://x.com/i/api/graphql/qid-home-timeline-01/HomeTimeline"
    ] = (200, graphql.payload(entries))

    code, out, _ = _run(["timeline", "--json"], capsys)
    assert code == EXIT_OK
    payload = json.loads(out)
    assert payload["authenticated"] is True
    assert payload["source"] == "x_graphql"
    assert payload["data"]["tweets"][0]["text"] == "hello"
    assert patched_transport.calls[-1]["method"] == "GET"
    assert patched_transport.calls[-1]["headers"]["Authorization"] == "Bearer " + fake_bearer


def test_authenticated_tweet_thread(
    config_dir: Path,
    patched_transport: FakeTransport,
    graphql: Any,
    fake_bearer: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _save_authenticated(fake_bearer, TweetDetail="qid-tweet-detail-01")
    entries = [
        graphql.entry("tweet-1", graphql.tweet("1000000000000000001", text="focal")),
        graphql.entry("tweet-2", graphql.tweet("1000000000000000002", text="reply")),
    ]
    patched_transport.responses[
        "https://x.com/i/api/graphql/qid-tweet-detail-01/TweetDetail"
    ] = (200, graphql.payload(entries))

    code, out, _ = _run(
        ["tweet", "https://x.com/example_user/status/1000000000000000001", "--json"], capsys
    )
    assert code == EXIT_OK
    payload = json.loads(out)
    assert payload["data"]["tweet"]["id"] == "1000000000000000001"
    assert len(payload["data"]["thread"]) == 2


def test_text_output_is_rendered(
    config_dir: Path,
    patched_transport: FakeTransport,
    fx: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    patched_transport.responses["https://api.fxtwitter.com/status/20"] = (200, fx.tweet())
    code, out, _ = _run(["tweet", "20"], capsys)
    assert code == EXIT_OK
    assert "@example_user" in out
    assert "url https://x.com/example_user/status/1000000000000000010" in out
