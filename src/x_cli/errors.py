"""Exception hierarchy and process exit codes for x-cli."""

from __future__ import annotations

from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_AUTH_REQUIRED = 3
EXIT_AUTH_ERROR = 4
EXIT_CONFIG = 5
EXIT_NETWORK = 6
EXIT_API = 7
EXIT_OPS_UNAVAILABLE = 8
EXIT_NOT_FOUND = 9
EXIT_PUBLIC_SOURCE = 10
EXIT_BROWSER_NOT_FOUND = 11
EXIT_LOGIN_TIMEOUT = 12
EXIT_BROWSER = 13


class XCliError(Exception):
    """Base error for every x-cli failure."""

    code = "X_CLI_ERROR"
    exit_code = EXIT_ERROR

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.hint = hint
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": str(self)}
        if self.hint:
            payload["hint"] = self.hint
        if self.details:
            payload["details"] = self.details
        return payload


class UsageError(XCliError):
    """Invalid command-line input (bad tweet id, handle, limit, ...)."""

    code = "USAGE_ERROR"
    exit_code = EXIT_USAGE


class ConfigError(XCliError):
    """Configuration or credential storage error."""

    code = "CONFIG_ERROR"
    exit_code = EXIT_CONFIG


class AuthRequiredError(XCliError):
    """The command needs cookies but none are configured."""

    code = "AUTH_REQUIRED"
    exit_code = EXIT_AUTH_REQUIRED


class AuthError(XCliError):
    """Configured cookies exist but X rejected them."""

    code = "AUTH_ERROR"
    exit_code = EXIT_AUTH_ERROR


class NetworkError(XCliError):
    """Transport failure: DNS, TLS, timeout, proxy."""

    code = "NETWORK_ERROR"
    exit_code = EXIT_NETWORK


class ApiError(XCliError):
    """X returned an error payload or an unexpected status."""

    code = "API_ERROR"
    exit_code = EXIT_API


class OpsUnavailableError(XCliError):
    """A GraphQL operation id could not be resolved (rotated or undiscoverable)."""

    code = "OPS_UNAVAILABLE"
    exit_code = EXIT_OPS_UNAVAILABLE


class NotFoundError(XCliError):
    """The requested tweet or user does not exist."""

    code = "NOT_FOUND"
    exit_code = EXIT_NOT_FOUND


class PublicSourceError(XCliError):
    """The unauthenticated public fallback source failed."""

    code = "PUBLIC_SOURCE_ERROR"
    exit_code = EXIT_PUBLIC_SOURCE


class BrowserNotFoundError(XCliError):
    """No Chromium-based browser is available for `auth login`."""

    code = "BROWSER_NOT_FOUND"
    exit_code = EXIT_BROWSER_NOT_FOUND


class LoginTimeoutError(XCliError):
    """`auth login` did not see auth_token and ct0 before the timeout."""

    code = "LOGIN_TIMEOUT"
    exit_code = EXIT_LOGIN_TIMEOUT


class BrowserError(XCliError):
    """The login browser, or the DevTools connection to it, failed."""

    code = "BROWSER_ERROR"
    exit_code = EXIT_BROWSER
