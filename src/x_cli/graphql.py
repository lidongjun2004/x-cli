"""Dynamic discovery of the public web bearer token and GraphQL operation ids.

Nothing in this module is hard-coded:

* the bearer token is read from the HTML that x.com serves to logged-out
  browsers (an inline script sets an Authorization header);
* GraphQL queryId values are read from the JavaScript bundles that x.com
  serves to logged-in browsers.

Both are cached in cache.json (mode 0600) for 24 hours and can be overridden
from config.json (bearer_token / query_ids).
"""

from __future__ import annotations

import re
import time
import urllib.parse
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Any

from x_cli.config import Config, ConfigStore
from x_cli.errors import AuthRequiredError, OpsUnavailableError, XCliError

X_ROOT_URL = "https://x.com/"
X_HOME_URL = "https://x.com/home"

TOKEN_TTL_SECONDS = 24 * 60 * 60
MAX_BUNDLES = 12

OPERATIONS: tuple[str, ...] = (
    "HomeTimeline",
    "HomeLatestTimeline",
    "UserByScreenName",
    "UserTweets",
    "SearchTimeline",
    "Bookmarks",
    "TweetDetail",
)

# Feature switches the web client sends with every GraphQL read. They are
# booleans only; config.json may override or extend them via "features".
DEFAULT_FEATURES: dict[str, bool] = {
    "articles_preview_enabled": True,
    "c9s_tweet_anatomy_moderator_badge_enabled": True,
    "communities_web_enable_tweet_community_results_fetch": True,
    "creator_subscriptions_quote_preview_enabled": False,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "longform_notetweets_inline_media_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "paid_moderation_enabled": False,
    "post_ctas_fetch_enabled": True,
    "premium_content_api_read_enabled": False,
    "profile_label_improvements_pcf_label_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "responsive_web_enhance_cards_enabled": False,
    "responsive_web_graphql_exclude_directive_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "responsive_web_media_download_video_enabled": False,
    "responsive_web_profile_redirect_enabled": True,
    "responsive_web_twitter_article_notes_enabled": False,
    "rweb_tipjar_consumption_enabled": True,
    "rweb_video_timestamps_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_awards_web_tipping_enabled": False,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "tweetypie_unmention_optimization_enabled": True,
    "unified_cards_ad_metadata_container_dynamic_card_content_query_enabled": True,
    "verified_phone_label_enabled": False,
    "view_counts_everywhere_api_enabled": True,
    "withArticleRichContentState": False,
    "withAuxiliaryUserLabels": False,
    "withBirdwatchPivots": False,
    "withCommunity": True,
    "withDisallowedReplyControls": False,
    "withDownvotePerspective": False,
    "withQuickPromoteEligibilityTweetFields": True,
    "withReactionsMetadata": False,
    "withReactionsPerspective": False,
    "withSuperFollowsTweetFields": False,
    "withSuperFollowsUserFields": True,
    "withVoice": True,
    "withV2Timeline": True,
}

# fetch(url, *, authenticated: bool) -> str; injected by the client so this
# module never imports a transport of its own.
FetchText = Callable[..., str]

_BEARER_RE = re.compile(r"Bearer(?:%20|[ \t]+)([A-Za-z0-9%._~+/=-]{20,})")
_TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/=-]{40,}")
_FIELD_RE = re.compile(r"""(queryId|operationName)\s*:\s*["']([^"']{1,128})["']""")
_OPERATION_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,63}")
_QUERY_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
_PAIR_WINDOW = 400
_ASSET_ATTR_RE = re.compile(r"""(?:src|href)\s*=\s*["']([^"']+?\.js(?:\?[^"']*)?)["']""", re.I)
_ASSET_ABS_RE = re.compile(r"https://abs\.twimg\.com/responsive-web/client-web/[A-Za-z0-9._-]+\.js")


def build_features(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Default feature switches merged with the caller's overrides."""
    features: dict[str, Any] = dict(DEFAULT_FEATURES)
    if overrides:
        for key, value in overrides.items():
            features[str(key)] = value
    return features


def _decode_token(candidate: str) -> str | None:
    token = urllib.parse.unquote(candidate).strip()
    return token if _TOKEN_RE.fullmatch(token) else None


def extract_bearer_candidates(text: str) -> list[str]:
    """Every plausible bearer token in text, de-duplicated, in order."""
    found: list[str] = []
    for match in _BEARER_RE.finditer(text or ""):
        token = _decode_token(match.group(1))
        if token and token not in found:
            found.append(token)
    return found


def extract_bearer_token(text: str) -> str | None:
    """First plausible bearer token in an HTML or JavaScript document."""
    candidates = extract_bearer_candidates(text)
    return candidates[0] if candidates else None


def _nearest_operation_name(events: list[tuple[int, str, str]], index: int, pos: int) -> str | None:
    for j in range(index - 1, -1, -1):
        if pos - events[j][0] > _PAIR_WINDOW:
            break
        if events[j][1] == "operationName" and _OPERATION_RE.fullmatch(events[j][2]):
            return events[j][2]
    for j in range(index + 1, len(events)):
        if events[j][0] - pos > _PAIR_WINDOW:
            break
        if events[j][1] == "operationName" and _OPERATION_RE.fullmatch(events[j][2]):
            return events[j][2]
    return None


def extract_query_ids(text: str, *, only: Collection[str] | None = None) -> dict[str, str]:
    """Pair queryId values with their operationName in a JS bundle.

    Bundles minify the two fields into one object literal in either order, so
    the nearest operationName within _PAIR_WINDOW characters wins. The first
    definition of an operation is kept.
    """
    events = [(m.start(), m.group(1), m.group(2)) for m in _FIELD_RE.finditer(text or "")]
    wanted = set(only) if only is not None else None
    found: dict[str, str] = {}
    for index, (pos, kind, value) in enumerate(events):
        if kind != "queryId" or not _QUERY_ID_RE.fullmatch(value):
            continue
        name = _nearest_operation_name(events, index, pos)
        if name is None or (wanted is not None and name not in wanted):
            continue
        found.setdefault(name, value)
    return found


def extract_script_urls(html: str, *, base: str = X_ROOT_URL) -> list[str]:
    """Absolute https URLs of the JavaScript bundles referenced by html.

    main.*.js comes first because GraphQL operation definitions live there.
    """
    raw = list(_ASSET_ATTR_RE.findall(html or "")) + list(_ASSET_ABS_RE.findall(html or ""))
    urls: list[str] = []
    for candidate in raw:
        url = urllib.parse.urljoin(base, candidate.strip())
        if not url.startswith("https://") or url in urls:
            continue
        urls.append(url)
    return sorted(urls, key=lambda url: 0 if re.search(r"/main[.-]", url) else 1)


@dataclass
class OpsState:
    """What the registry currently knows, without any secret material."""

    bearer_source: str = "unavailable"
    query_ids: dict[str, str] = field(default_factory=dict)
    query_id_sources: dict[str, str] = field(default_factory=dict)
    bundle_urls: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class OpsRegistry:
    """Resolves the bearer token and per-operation queryId values."""

    def __init__(
        self,
        config: Config,
        store: ConfigStore,
        *,
        fetch: FetchText | None = None,
        refresh: bool = False,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._config = config
        self._store = store
        self._fetch = fetch
        self._refresh = refresh
        self._now = now
        self._cache: dict[str, Any] = store.read_cache()
        self._bearer = ""
        self._state = OpsState()
        self._query_ids_loaded = False

    # -- cache -----------------------------------------------------------
    def _cache_fresh(self, key: str) -> bool:
        stamp = self._cache.get(f"{key}_ts")
        if not isinstance(stamp, int | float):
            return False
        age = self._now() - float(stamp)
        return 0 <= age < TOKEN_TTL_SECONDS

    def _save_cache(self, **updates: Any) -> None:
        payload = dict(self._cache)
        payload["version"] = 1
        payload.update(updates)
        try:
            self._store.write_cache(payload)
        except OSError as exc:
            self._state.notes.append(f"cache not written: {exc}")
            return
        self._cache = payload

    # -- bearer token ----------------------------------------------------
    def bearer_token(self) -> str:
        if self._bearer:
            return self._bearer
        configured = (self._config.bearer_token or "").strip()
        if configured:
            self._bearer = configured
            self._state.bearer_source = self._config.sources.get("bearer_token", "config")
            return self._bearer
        if not self._refresh and self._cache_fresh("bearer_token"):
            cached = str(self._cache.get("bearer_token") or "").strip()
            if cached:
                self._bearer = cached
                self._state.bearer_source = "cache"
                return self._bearer
        if self._fetch is None:
            raise OpsUnavailableError(
                "No bearer token configured and no HTTP transport available.",
                code="BEARER_UNAVAILABLE",
                hint="Set X_CLI_BEARER_TOKEN or bearer_token in config.json.",
            )
        token = extract_bearer_token(self._fetch(X_ROOT_URL, authenticated=False))
        if not token:
            raise OpsUnavailableError(
                "Could not find a bearer token in the logged-out x.com page.",
                code="BEARER_UNAVAILABLE",
                hint="Set X_CLI_BEARER_TOKEN or bearer_token in config.json.",
            )
        self._bearer = token
        self._state.bearer_source = "discovered"
        self._save_cache(bearer_token=token, bearer_token_ts=int(self._now()))
        return self._bearer

    # -- query ids -------------------------------------------------------
    def load_known_query_ids(self) -> dict[str, str]:
        """Config overrides plus a fresh cache; never touches the network."""
        if self._query_ids_loaded:
            return dict(self._state.query_ids)
        for name, value in (self._config.query_ids or {}).items():
            query_id = str(value).strip()
            if name in OPERATIONS and _QUERY_ID_RE.fullmatch(query_id):
                self._state.query_ids[name] = query_id
                self._state.query_id_sources[name] = self._config.sources.get("query_ids", "config")
        if not self._refresh and self._cache_fresh("query_ids"):
            cached = self._cache.get("query_ids")
            if isinstance(cached, dict):
                for name, value in cached.items():
                    query_id = str(value).strip()
                    if (
                        name in OPERATIONS
                        and _QUERY_ID_RE.fullmatch(query_id)
                        and name not in self._state.query_ids
                    ):
                        self._state.query_ids[name] = query_id
                        self._state.query_id_sources[name] = "cache"
        self._query_ids_loaded = True
        return dict(self._state.query_ids)

    def discover_query_ids(self) -> dict[str, str]:
        """Fetch the logged-in bundles and extract operation ids from them."""
        if self._fetch is None:
            raise OpsUnavailableError(
                "No HTTP transport available for operation discovery.",
                hint="Set query_ids in config.json for the operations you need.",
            )
        if not self._config.has_credentials:
            raise AuthRequiredError(
                "GraphQL operation ids can only be discovered from a logged-in page.",
                hint="Run x-cli auth guide, then x-cli auth set --cookie-string '...'.",
            )
        html = self._fetch(X_HOME_URL, authenticated=True)
        urls = extract_script_urls(html)
        self._state.bundle_urls = urls[:MAX_BUNDLES]
        found: dict[str, str] = {}
        for url in self._state.bundle_urls:
            try:
                body = self._fetch(url, authenticated=True)
            except XCliError as exc:
                self._state.notes.append(f"bundle skipped: {url} ({exc.code})")
                continue
            for name, query_id in extract_query_ids(body, only=OPERATIONS).items():
                found.setdefault(name, query_id)
            if all(operation in found for operation in OPERATIONS):
                break
        if found:
            cached = self._cache.get("query_ids")
            merged = dict(cached) if isinstance(cached, dict) else {}
            merged.update(found)
            self._save_cache(query_ids=merged, query_ids_ts=int(self._now()))
            for name, query_id in found.items():
                if name not in self._state.query_ids:
                    self._state.query_ids[name] = query_id
                    self._state.query_id_sources[name] = "discovered"
        self._query_ids_loaded = True
        return dict(self._state.query_ids)

    def query_id(self, operation: str) -> str:
        known = self.load_known_query_ids()
        if operation not in known and self._fetch is not None and self._config.has_credentials:
            known = self.discover_query_ids()
        query_id = known.get(operation)
        if query_id:
            return query_id
        if not self._config.has_credentials:
            raise AuthRequiredError(
                f"{operation} needs a queryId, which requires a logged-in session to discover.",
                hint="Run x-cli auth guide, then x-cli auth set --cookie-string '...'.",
                details={"operation": operation},
            )
        raise OpsUnavailableError(
            f"No queryId found for {operation}.",
            hint="Run x-cli doctor --refresh-ops, or set query_ids in config.json.",
            details={"operation": operation},
        )

    def status(self) -> dict[str, Any]:
        """Diagnostic view for doctor; never contains the token itself."""
        known = self.load_known_query_ids()
        return {
            "bearer_token": {
                "available": bool(self._bearer),
                "source": self._state.bearer_source,
            },
            "query_ids": {
                operation: {
                    "id": known.get(operation, ""),
                    "source": self._state.query_id_sources.get(operation, "unavailable"),
                }
                for operation in OPERATIONS
            },
            "bundle_urls": list(self._state.bundle_urls),
            "notes": list(self._state.notes),
        }
