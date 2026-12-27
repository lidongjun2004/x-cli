"""Local configuration, credential storage and permission checks.

Credentials live in a single JSON file (``config.json``) inside a 0700 directory.
The file is written atomically with 0600 permissions and never printed in clear
text. Every field can be overridden by an environment variable.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from x_cli.errors import ConfigError

DIR_MODE = 0o700
FILE_MODE = 0o600
CONFIG_FILENAME = "config.json"
CACHE_FILENAME = "cache.json"

ENV_CONFIG_DIR = "X_CLI_CONFIG_DIR"
ENV_AUTH_TOKEN = "X_CLI_AUTH_TOKEN"
ENV_CT0 = "X_CLI_CT0"
ENV_PROXY = "X_CLI_PROXY"
ENV_BEARER = "X_CLI_BEARER_TOKEN"

CREDENTIAL_KEYS = ("auth_token", "ct0")

# Cookie values are opaque; reject anything that could break a Cookie header.
_CREDENTIAL_RE = re.compile(r"^[A-Za-z0-9._~%+/=-]{8,512}$")


def default_config_dir() -> Path:
    """Resolve the config directory (``X_CLI_CONFIG_DIR`` overrides the default)."""
    override = os.environ.get(ENV_CONFIG_DIR, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "x-cli"


def mode_octal(path: Path) -> str:
    return oct(stat.S_IMODE(path.stat().st_mode))


def is_mode_exact(path: Path, expected: int) -> bool:
    return stat.S_IMODE(path.stat().st_mode) == expected


def atomic_write_json(path: Path, payload: Any, *, mode: int = FILE_MODE) -> None:
    """Write JSON atomically: mkstemp + fchmod + os.replace, never exposing a wider mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, DIR_MODE)

    data = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1  # owned by the file object from here on
            fh.write(data)
        os.replace(tmp_path, path)
        os.chmod(path, mode)
    except Exception:
        if fd != -1:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise


def parse_cookie_string(raw: str) -> dict[str, str]:
    """Parse a browser Cookie header / document.cookie string into a mapping."""
    cookies: dict[str, str] = {}
    text = raw.strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1]
    for chunk in re.split(r"[;\n\r]+", text):
        piece = chunk.strip()
        if not piece or "=" not in piece:
            continue
        name, _, value = piece.partition("=")
        name = name.strip()
        value = value.strip().strip('"')
        if name and name not in cookies:
            cookies[name] = value
    return cookies


def validate_credential(name: str, value: str) -> str:
    """Validate one cookie value without ever echoing it back."""
    cleaned = value.strip()
    if not cleaned:
        raise ConfigError(f"{name} must not be empty.")
    if not _CREDENTIAL_RE.match(cleaned):
        raise ConfigError(
            f"{name} has an unexpected format "
            "(expected 8-512 characters from A-Z a-z 0-9 . _ ~ % + / = -)."
        )
    return cleaned


def extract_credentials_from_cookies(raw: str) -> tuple[str, str]:
    """Pull ``auth_token`` and ``ct0`` out of a browser cookie string."""
    cookies = parse_cookie_string(raw)
    auth_token = cookies.get("auth_token", "").strip()
    ct0 = cookies.get("ct0", "").strip()
    missing = [name for name, value in (("auth_token", auth_token), ("ct0", ct0)) if not value]
    if missing:
        raise ConfigError(
            f"Cookie string is missing: {', '.join(missing)}.",
            hint="Copy the whole Cookie header for https://x.com, or run `x-cli auth guide`.",
        )
    return (
        validate_credential("auth_token", auth_token),
        validate_credential("ct0", ct0),
    )


@dataclass
class Config:
    """Effective configuration after environment overrides."""

    auth_token: str = ""
    ct0: str = ""
    proxy: str = ""
    bearer_token: str = ""
    query_ids: dict[str, str] = field(default_factory=dict)
    features: dict[str, Any] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)

    @property
    def has_credentials(self) -> bool:
        return bool(self.auth_token and self.ct0)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"version": 1}
        if self.auth_token:
            payload["auth_token"] = self.auth_token
        if self.ct0:
            payload["ct0"] = self.ct0
        if self.proxy:
            payload["proxy"] = self.proxy
        if self.bearer_token:
            payload["bearer_token"] = self.bearer_token
        if self.query_ids:
            payload["query_ids"] = dict(self.query_ids)
        if self.features:
            payload["features"] = dict(self.features)
        return payload


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


class ConfigStore:
    """Reads and writes ``config.json`` and ``cache.json`` in the config directory."""

    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = (config_dir or default_config_dir()).expanduser()
        self.config_file = self.config_dir / CONFIG_FILENAME
        self.cache_file = self.config_dir / CACHE_FILENAME

    def ensure_dir(self) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.config_dir, DIR_MODE)

    def read_config(self) -> dict[str, Any]:
        if not self.config_file.exists():
            return {}
        try:
            raw = json.loads(self.config_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"Failed to read {self.config_file}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"Malformed config file: {self.config_file}")
        return raw

    def load(self) -> tuple[Config, list[str]]:
        """Return the effective config plus permission warnings (never raises on mode)."""
        raw = self.read_config()
        config = Config()

        def pick(key: str, env_name: str | None) -> None:
            env_value = _env(env_name) if env_name else ""
            if env_value:
                setattr(config, key, env_value)
                config.sources[key] = "env"
            elif str(raw.get(key, "")).strip():
                setattr(config, key, str(raw[key]).strip())
                config.sources[key] = "config"
            else:
                config.sources[key] = "none"

        pick("auth_token", ENV_AUTH_TOKEN)
        pick("ct0", ENV_CT0)
        pick("proxy", ENV_PROXY)
        pick("bearer_token", ENV_BEARER)

        query_ids = raw.get("query_ids")
        if isinstance(query_ids, dict):
            config.query_ids = {
                str(k): str(v).strip()
                for k, v in query_ids.items()
                if str(v).strip()
            }
            if config.query_ids:
                config.sources["query_ids"] = "config"
        features = raw.get("features")
        if isinstance(features, dict):
            config.features = dict(features)
            if config.features:
                config.sources["features"] = "config"

        warnings = [
            f"{check['kind']} {check['path']} has mode {check['actual']}, expected {check['expected']}"
            for check in self.permission_checks()
            if not check["ok"] and check["actual"] is not None
        ]
        return config, warnings

    def save(self, config: Config) -> Path:
        self.ensure_dir()
        atomic_write_json(self.config_file, config.to_payload(), mode=FILE_MODE)
        return self.config_file

    def clear_credentials(self) -> bool:
        """Remove stored cookies; keeps proxy, bearer and query id overrides."""
        raw = self.read_config()
        removed = False
        for key in CREDENTIAL_KEYS:
            if key in raw:
                raw.pop(key)
                removed = True
        if not removed:
            return False
        if len(raw) <= 1 and raw.get("version") == 1:
            self.config_file.unlink(missing_ok=True)
            return True
        self.ensure_dir()
        atomic_write_json(self.config_file, raw, mode=FILE_MODE)
        return True

    def permission_checks(self) -> list[dict[str, Any]]:
        """Directory / file mode diagnostics for ``doctor`` and ``auth status``."""
        checks: list[dict[str, Any]] = []
        if not self.config_dir.exists():
            checks.append(
                {
                    "kind": "directory",
                    "path": str(self.config_dir),
                    "expected": oct(DIR_MODE),
                    "actual": None,
                    "ok": True,
                    "note": "Not created yet; it is created with 0700 on first write.",
                }
            )
            return checks

        checks.append(
            {
                "kind": "directory",
                "path": str(self.config_dir),
                "expected": oct(DIR_MODE),
                "actual": mode_octal(self.config_dir),
                "ok": is_mode_exact(self.config_dir, DIR_MODE),
            }
        )
        for path, kind in ((self.config_file, "config"), (self.cache_file, "cache")):
            if not path.exists():
                continue
            checks.append(
                {
                    "kind": kind,
                    "path": str(path),
                    "expected": oct(FILE_MODE),
                    "actual": mode_octal(path),
                    "ok": is_mode_exact(path, FILE_MODE),
                }
            )
        return checks

    def read_cache(self) -> dict[str, Any]:
        if not self.cache_file.exists():
            return {}
        try:
            raw = json.loads(self.cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def write_cache(self, payload: dict[str, Any]) -> Path:
        self.ensure_dir()
        atomic_write_json(self.cache_file, payload, mode=FILE_MODE)
        return self.cache_file
