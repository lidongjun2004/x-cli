"""Config storage: modes, atomic writes, cookie parsing, env overrides."""

from __future__ import annotations

import json
import os

import pytest

from x_cli.config import (
    DIR_MODE,
    FILE_MODE,
    Config,
    ConfigStore,
    extract_credentials_from_cookies,
    is_mode_exact,
    parse_cookie_string,
    validate_credential,
)
from x_cli.errors import ConfigError


def test_save_writes_private_dir_and_file(store: ConfigStore) -> None:
    path = store.save(Config(auth_token="test-auth-token-val", ct0="test-ct0-val"))
    assert path == store.config_file
    assert is_mode_exact(store.config_dir, DIR_MODE)
    assert is_mode_exact(store.config_file, FILE_MODE)
    payload = json.loads(store.config_file.read_text(encoding="utf-8"))
    assert payload == {"version": 1, "auth_token": "test-auth-token-val", "ct0": "test-ct0-val"}


def test_save_replaces_atomically_without_temp_files(store: ConfigStore) -> None:
    store.save(Config(auth_token="test-auth-token-val", ct0="test-ct0-val"))
    store.save(Config(auth_token="test-auth-token-val-2", ct0="test-ct0-val-2"))
    leftovers = [item.name for item in store.config_dir.iterdir() if item.name.endswith(".tmp")]
    assert leftovers == []
    payload = json.loads(store.config_file.read_text(encoding="utf-8"))
    assert payload["auth_token"] == "test-auth-token-val-2"
    assert is_mode_exact(store.config_file, FILE_MODE)


def test_permission_checks_and_warnings_flag_wide_modes(store: ConfigStore) -> None:
    store.save(Config(auth_token="test-auth-token-val", ct0="test-ct0-val"))
    os.chmod(store.config_dir, 0o755)
    os.chmod(store.config_file, 0o644)
    by_kind = {check["kind"]: check for check in store.permission_checks()}
    assert by_kind["directory"]["ok"] is False
    assert by_kind["directory"]["actual"] == "0o755"
    assert by_kind["config"]["ok"] is False
    _config, warnings = store.load()
    assert any("directory" in warning for warning in warnings)
    assert any("config" in warning for warning in warnings)


def test_missing_dir_is_reported_as_not_created(store: ConfigStore) -> None:
    checks = store.permission_checks()
    assert checks[0]["kind"] == "directory"
    assert checks[0]["actual"] is None
    assert checks[0]["ok"] is True


def test_parse_cookie_string_variants() -> None:
    raw = "Cookie: auth_token=test-auth-token-val; ct0=test-ct0-val; guest_id=v1%3A1"
    cookies = parse_cookie_string(raw)
    assert cookies == {
        "auth_token": "test-auth-token-val",
        "ct0": "test-ct0-val",
        "guest_id": "v1%3A1",
    }
    assert parse_cookie_string('a="1"; b=2') == {"a": "1", "b": "2"}
    assert parse_cookie_string("") == {}
    assert parse_cookie_string("novalue") == {}


def test_extract_credentials_requires_both_cookies() -> None:
    auth_token, ct0 = extract_credentials_from_cookies(
        "auth_token=test-auth-token-val; ct0=test-ct0-val"
    )
    assert (auth_token, ct0) == ("test-auth-token-val", "test-ct0-val")
    with pytest.raises(ConfigError):
        extract_credentials_from_cookies("auth_token=test-auth-token-val")


def test_validate_credential_rejects_unusable_values() -> None:
    assert validate_credential("auth_token", "  test-auth-token-val ") == "test-auth-token-val"
    with pytest.raises(ConfigError):
        validate_credential("auth_token", "short")
    with pytest.raises(ConfigError):
        validate_credential("auth_token", "has space value")
    with pytest.raises(ConfigError):
        validate_credential("ct0", "")


def test_env_overrides_file_and_reports_sources(
    store: ConfigStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.save(Config(auth_token="file-auth-token-val", ct0="file-ct0-val"))
    monkeypatch.setenv("X_CLI_AUTH_TOKEN", "env-auth-token-val")
    config, _warnings = store.load()
    assert config.auth_token == "env-auth-token-val"
    assert config.sources["auth_token"] == "env"
    assert config.ct0 == "file-ct0-val"
    assert config.sources["ct0"] == "config"
    assert config.has_credentials is True


def test_clear_credentials_keeps_other_settings(store: ConfigStore) -> None:
    store.save(
        Config(
            auth_token="test-auth-token-val",
            ct0="test-ct0-val",
            proxy="http://127.0.0.1:8080",
            query_ids={"UserTweets": "qid-user-tweets-01"},
        )
    )
    assert store.clear_credentials() is True
    raw = store.read_config()
    assert "auth_token" not in raw
    assert "ct0" not in raw
    assert raw["proxy"] == "http://127.0.0.1:8080"
    assert raw["query_ids"] == {"UserTweets": "qid-user-tweets-01"}
    assert store.clear_credentials() is False


def test_cache_roundtrip_is_private(store: ConfigStore) -> None:
    assert store.read_cache() == {}
    store.write_cache({"query_ids": {"UserTweets": "qid-user-tweets-01"}, "query_ids_ts": 1})
    assert store.read_cache()["query_ids"]["UserTweets"] == "qid-user-tweets-01"
    assert is_mode_exact(store.cache_file, FILE_MODE)


def test_broken_config_file_raises(store: ConfigStore) -> None:
    store.ensure_dir()
    store.config_file.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError):
        store.load()
