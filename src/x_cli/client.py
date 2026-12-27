"""Strictly read-only HTTP client for X (Twitter).

Every request is a GET. The transport refuses any other method, any scheme
other than https and any host outside the allowlist, so a bug in a caller
cannot turn this client into a write client.

Authenticated reads go through the web GraphQL endpoint; unauthenticated reads
of a single tweet or a user profile fall back to the public source
(api.fxtwitter.com), which is a third-party service.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any

from x_cli import parsers
from x_cli.config import Config, ConfigStore
from x_cli.errors import (
    ApiError,
    AuthError,
    AuthRequiredError,
    NetworkError,
    NotFoundError,
    PublicSourceError,
    UsageError,
    XCliError,
)
from x_cli.graphql import OpsRegistry, build_features

X_API_BASE = "https://x.com/i/api"
X_GRAPHQL_BASE = f"{X_API_BASE}/graphql"
X_SETTINGS_URL = f"{X_API_BASE}/1.1/account/settings.json"
PUBLIC_BASE = "https://api.fxtwitter.com"

ALLOWED_METHODS = frozenset({"GET"})
ALLOWED_HOSTS = frozenset({"x.com", "api.fxtwitter.com"})
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 20.0

SOURCE_GRAPHQL = "x_graphql"
SOURCE_PUBLIC = "fxtwitter_public"

_AUTH_HINT = (
    "Run x-cli auth login, or x-cli auth set --cookie-string '...' as a fallback."
)
_AUTH_MARKERS = ("could not authenticate", "not authorized", "authorization", "logged in")


def _error_message(body: bytes) -> str:
    text = body[:400].decode("utf-8", "replace").strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(payload, dict):
        return str(payload.get("message") or payload.get("error") or text)
    return text


def _http_error(status: int, url: str, body: bytes) -> XCliError:
    host = urllib.parse.urlsplit(url).hostname or ""
    message = _error_message(body)
    details = {"http_status": status}
    if host == "api.fxtwitter.com":
        if status == 404:
            return NotFoundError(message or "Not found on the public source.", details=details)
        return PublicSourceError(
            message or f"Public source returned HTTP {status}.", details=details
        )
    if status in (401, 403):
        return AuthError(
            message or "X rejected the configured cookies.",
            hint="Refresh auth_token and ct0, then run x-cli auth set again.",
            details=details,
        )
    if status == 404:
        return NotFoundError(message or "Not found.", details=details)
    if status == 429:
        return ApiError(message or "Rate limited by X.", details=details)
    return ApiError(message or f"X returned HTTP {status}.", details=details)


def _decode_json(body: bytes, context: str) -> dict[str, Any]:
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        raise ApiError(f"{context} was not valid JSON.", details={"error": str(exc)}) from exc
    if not isinstance(payload, dict):
        raise ApiError(f"{context} was not a JSON object.")
    return payload


def _looks_like_auth_error(messages: list[str]) -> bool:
    joined = " ".join(messages).lower()
    return any(marker in joined for marker in _AUTH_MARKERS)


class HttpTransport:
    """GET-only transport on top of urllib."""

    def __init__(self, *, proxy: str = "", timeout: float = DEFAULT_TIMEOUT) -> None:
        self.timeout = timeout
        handlers: list[urllib.request.BaseHandler] = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        self._opener = urllib.request.build_opener(*handlers)

    def get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, bytes]:
        return self.request("GET", url, params=params, headers=headers)

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, bytes]:
        if method.upper() not in ALLOWED_METHODS:
            raise UsageError(f"x-cli is read-only: {method} is not allowed.")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or (parsed.hostname or "") not in ALLOWED_HOSTS:
            raise UsageError(
                f"Refusing to request {url!r}: only https on {sorted(ALLOWED_HOSTS)} is allowed."
            )
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            url = f"{url}{'&' if '?' in url else '?'}{query}"
        request = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read() if exc.fp is not None else b""
            raise _http_error(exc.code, url, body) from exc
        except urllib.error.URLError as exc:
            raise NetworkError(f"Request to {parsed.hostname} failed: {exc.reason}") from exc
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            raise NetworkError(f"Request to {parsed.hostname} failed: {exc}") from exc


# -- GraphQL variables ---------------------------------------------------
def home_variables(*, count: int, cursor: str = "") -> dict[str, Any]:
    variables: dict[str, Any] = {
        "count": count,
        "includePromotedContent": True,
        "latestControlAvailable": True,
        "requestContext": "launch",
        "seenTweetIds": [],
        "withCommunity": True,
    }
    if cursor:
        variables["cursor"] = cursor
    return variables


def user_tweets_variables(user_id: str, *, count: int, cursor: str = "") -> dict[str, Any]:
    variables: dict[str, Any] = {
        "userId": user_id,
        "count": count,
        "includePromotedContent": True,
        "withQuickPromoteEligibilityTweetFields": True,
        "withVoice": True,
        "withV2Timeline": True,
    }
    if cursor:
        variables["cursor"] = cursor
    return variables


def search_variables(query: str, *, product: str, count: int, cursor: str = "") -> dict[str, Any]:
    variables: dict[str, Any] = {
        "rawQuery": query,
        "count": count,
        "querySource": "typed_query",
        "product": product,
        "withArticleRichContent": True,
        "withCommunity": True,
        "withDownvotePerspective": False,
        "withReactionsMetadata": False,
        "withReactionsPerspective": False,
        "withSpamMuteLink": True,
        "withSuperFollowsUserFields": True,
    }
    if cursor:
        variables["cursor"] = cursor
    return variables


def bookmarks_variables(*, count: int, cursor: str = "") -> dict[str, Any]:
    variables: dict[str, Any] = {
        "count": count,
        "includePromotedContent": True,
        "withDownvotePerspective": False,
    }
    if cursor:
        variables["cursor"] = cursor
    return variables


def tweet_detail_variables(tweet_id: str, *, count: int, cursor: str = "") -> dict[str, Any]:
    variables: dict[str, Any] = {
        "focalTweetId": tweet_id,
        "count": count,
        "with_rux_injections": False,
        "includePromotedContent": True,
        "withCommunity": True,
        "withQuickPromoteEligibilityTweetFields": True,
        "withBirdwatchNotes": True,
        "withVoice": True,
        "withV2Timeline": True,
    }
    if cursor:
        variables["cursor"] = cursor
    return variables


class XClient:
    """Read-only access to X, authenticated through GraphQL or public."""

    def __init__(
        self,
        config: Config,
        store: ConfigStore,
        *,
        transport: HttpTransport | None = None,
        require_auth: bool = False,
        refresh_ops: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.config = config
        self.store = store
        self.require_auth = require_auth
        self.transport = transport or HttpTransport(proxy=config.proxy, timeout=timeout)
        self.registry = OpsRegistry(config, store, fetch=self._fetch_text, refresh=refresh_ops)

    @property
    def authenticated(self) -> bool:
        return self.config.has_credentials

    # -- headers and raw fetches -----------------------------------------
    def _public_headers(self) -> dict[str, str]:
        return {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
        }

    def _auth_headers(self) -> dict[str, str]:
        self.require_credentials("this command")
        headers = self._public_headers()
        headers.update(
            {
                "Authorization": f"Bearer {self.registry.bearer_token()}",
                "Cookie": f"auth_token={self.config.auth_token}; ct0={self.config.ct0}",
                "Referer": "https://x.com/home",
                "x-csrf-token": self.config.ct0,
                "x-twitter-active-user": "yes",
                "x-twitter-auth-type": "OAuth2Session",
                "x-twitter-client-language": "en",
            }
        )
        return headers

    def _fetch_text(self, url: str, *, authenticated: bool) -> str:
        headers = self._auth_headers() if authenticated else self._public_headers()
        _status, body = self.transport.get(url, headers=headers)
        return body.decode("utf-8", "replace")

    def require_credentials(self, action: str) -> None:
        if not self.config.has_credentials:
            raise AuthRequiredError(f"{action} requires X cookies.", hint=_AUTH_HINT)

    def _graphql(self, operation: str, variables: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        query_id = self.registry.query_id(operation)
        params = {
            "variables": json.dumps(variables, separators=(",", ":"), ensure_ascii=False),
            "features": json.dumps(
                build_features(self.config.features), separators=(",", ":"), ensure_ascii=False
            ),
        }
        url = f"{X_GRAPHQL_BASE}/{query_id}/{operation}"
        _status, body = self.transport.get(url, params=params, headers=self._auth_headers())
        payload = _decode_json(body, f"{operation} response")
        errors = payload.get("errors")
        warnings: list[str] = []
        if isinstance(errors, list):
            messages = [
                str(item.get("message") or item) for item in errors if isinstance(item, dict)
            ]
            if not isinstance(payload.get("data"), dict):
                text = "; ".join(messages) or "GraphQL request failed."
                if _looks_like_auth_error(messages):
                    raise AuthError(
                        text,
                        hint="Refresh auth_token and ct0, then run x-cli auth set again.",
                        details={"operation": operation},
                    )
                raise ApiError(text, details={"operation": operation})
            warnings.extend(messages)
        if not isinstance(payload.get("data"), dict):
            raise ApiError(
                "GraphQL response contained no data.", details={"operation": operation}
            )
        return payload, warnings

    # -- authenticated reads ---------------------------------------------
    def verify_auth(self) -> dict[str, Any]:
        """Confirm the cookies work via /1.1/account/settings.json."""
        _status, body = self.transport.get(X_SETTINGS_URL, headers=self._auth_headers())
        payload = _decode_json(body, "account settings response")
        return {
            "screen_name": str(payload.get("screen_name") or ""),
            "language": str(payload.get("language") or ""),
            "country_code": str(payload.get("country_code") or ""),
            "time_zone": str(payload.get("time_zone") or ""),
            "keys": sorted(payload.keys()),
        }

    def home_timeline(self, *, tab: str = "for-you", count: int = 20, cursor: str = "") -> dict[str, Any]:
        operation = "HomeLatestTimeline" if tab == "following" else "HomeTimeline"
        payload, warnings = self._graphql(operation, home_variables(count=count, cursor=cursor))
        result = parsers.parse_timeline(payload)
        result.update({"operation": operation, "tab": tab, "warnings": warnings})
        return result

    def user_by_screen_name(self, handle: str) -> dict[str, Any]:
        payload, warnings = self._graphql(
            "UserByScreenName", {"screen_name": handle, "withSafetyModeUserFields": True}
        )
        container = payload["data"].get("user")
        inner = container.get("result") if isinstance(container, dict) else None
        user = parsers.parse_user(inner)
        if user is None:
            raise NotFoundError(f"User not found: {handle}", details={"handle": handle})
        return {"user": user, "warnings": warnings}

    def user_tweets(self, user_id: str, *, count: int = 20, cursor: str = "") -> dict[str, Any]:
        payload, warnings = self._graphql(
            "UserTweets", user_tweets_variables(user_id, count=count, cursor=cursor)
        )
        result = parsers.parse_timeline(payload)
        result["warnings"] = warnings
        return result

    def search(
        self, query: str, *, product: str = "Top", count: int = 20, cursor: str = ""
    ) -> dict[str, Any]:
        payload, warnings = self._graphql(
            "SearchTimeline", search_variables(query, product=product, count=count, cursor=cursor)
        )
        result = parsers.parse_timeline(payload)
        result.update({"query": query, "product": product, "warnings": warnings})
        return result

    def bookmarks(self, *, count: int = 20, cursor: str = "") -> dict[str, Any]:
        payload, warnings = self._graphql("Bookmarks", bookmarks_variables(count=count, cursor=cursor))
        result = parsers.parse_timeline(payload)
        result["warnings"] = warnings
        return result

    def tweet_detail(self, tweet_id: str, *, count: int = 20, cursor: str = "") -> dict[str, Any]:
        payload, warnings = self._graphql(
            "TweetDetail", tweet_detail_variables(tweet_id, count=count, cursor=cursor)
        )
        result = parsers.parse_timeline(payload, focal_tweet_id=tweet_id)
        result["focal_tweet_id"] = tweet_id
        result["warnings"] = warnings
        return result

    # -- public source ---------------------------------------------------
    def _public_get(self, path: str) -> dict[str, Any]:
        _status, body = self.transport.get(f"{PUBLIC_BASE}/{path}", headers=self._public_headers())
        payload = _decode_json(body, "public source response")
        code = payload.get("code")
        if isinstance(code, int) and code != 200:
            message = str(payload.get("message") or "Public source returned an error.")
            if code == 404:
                raise NotFoundError(message, details={"code": code})
            raise PublicSourceError(message, details={"code": code})
        return payload

    def public_tweet(self, tweet_id: str) -> dict[str, Any]:
        payload = self._public_get(f"status/{urllib.parse.quote(tweet_id)}")
        tweet = parsers.parse_fxtwitter_status(payload)
        if tweet is None:
            raise PublicSourceError(
                "Public source returned no usable tweet.", details={"tweet_id": tweet_id}
            )
        return tweet

    def public_user(self, handle: str) -> dict[str, Any]:
        payload = self._public_get(urllib.parse.quote(handle))
        user = parsers.parse_fxtwitter_user(payload)
        if user is None:
            raise NotFoundError(f"User not found: {handle}", details={"handle": handle})
        return user
