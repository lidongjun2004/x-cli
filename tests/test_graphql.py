"""Bearer and queryId extraction, plus registry resolution order."""

from __future__ import annotations

import json
import urllib.parse

import pytest

from x_cli.config import Config, ConfigStore
from x_cli.errors import AuthRequiredError, OpsUnavailableError
from x_cli.graphql import (
    DEFAULT_FEATURES,
    OPERATIONS,
    TOKEN_TTL_SECONDS,
    OpsRegistry,
    build_features,
    extract_bearer_candidates,
    extract_bearer_token,
    extract_query_ids,
    extract_script_urls,
)

NOW = 1_000_000.0


def test_extract_bearer_from_inline_script(fake_bearer: str) -> None:
    html = '<script>const auth={"Authorization":"Bearer ' + fake_bearer + '"};</script>'
    assert extract_bearer_token(html) == fake_bearer


def test_extract_bearer_handles_encoded_space_and_token(fake_bearer: str) -> None:
    encoded = urllib.parse.quote(fake_bearer, safe="")
    html = '<script>const auth={"Authorization":"Bearer%20' + encoded + '"};</script>'
    assert extract_bearer_token(html) == fake_bearer


def test_extract_bearer_ignores_short_or_missing_values() -> None:
    assert extract_bearer_token("Bearer short") is None
    assert extract_bearer_token("Authorization: Bearer undefined") is None
    assert extract_bearer_token("") is None
    assert extract_bearer_candidates("no token here") == []


def test_extract_bearer_dedupes_and_keeps_order(fake_bearer: str) -> None:
    other = "mock-bearer-token-" + "y" * 30
    text = f"Bearer {fake_bearer} ... Bearer {fake_bearer} ... Bearer {other}"
    assert extract_bearer_candidates(text) == [fake_bearer, other]


def test_extract_query_ids_in_both_field_orders() -> None:
    js = (
        'a={queryId:"qid-home-timeline-01",operationName:"HomeTimeline",operationType:"query"};'
        'b={operationName:"UserTweets",operationType:"query",queryId:"qid-user-tweets-01"};'
    )
    assert extract_query_ids(js) == {
        "HomeTimeline": "qid-home-timeline-01",
        "UserTweets": "qid-user-tweets-01",
    }


def test_extract_query_ids_respects_window_and_filter() -> None:
    far = "x" * 500
    js = 'queryId:"qid-far-away-01",' + far + ',operationName:"Bookmarks"'
    assert extract_query_ids(js) == {}
    js = (
        'queryId:"qid-bookmarks-01",operationName:"Bookmarks",'
        'queryId:"qid-other-0001",operationName:"SomethingElse"'
    )
    assert extract_query_ids(js, only=("Bookmarks",)) == {"Bookmarks": "qid-bookmarks-01"}


def test_extract_query_ids_keeps_first_definition() -> None:
    js = (
        'queryId:"qid-first-00001",operationName:"SearchTimeline",'
        'queryId:"qid-second-0002",operationName:"SearchTimeline"'
    )
    assert extract_query_ids(js) == {"SearchTimeline": "qid-first-00001"}


def test_extract_query_ids_rejects_bad_shapes() -> None:
    assert extract_query_ids('queryId:"short",operationName:"HomeTimeline"') == {}
    assert extract_query_ids('queryId:"qid-home-timeline-01"') == {}
    assert extract_query_ids("") == {}


def test_extract_script_urls_puts_main_first_and_keeps_https() -> None:
    html = (
        '<link rel="preload" href="https://abs.twimg.com/responsive-web/client-web/chunk.a1b2.js">'
        '<script src="https://abs.twimg.com/responsive-web/client-web/main.c3d4.js"></script>'
        '<script src="web/entry.js"></script>'
        '<script src="http://insecure.example.invalid/x.js"></script>'
    )
    urls = extract_script_urls(html)
    assert urls[0].endswith("main.c3d4.js")
    assert "https://x.com/web/entry.js" in urls
    assert all(url.startswith("https://") for url in urls)


def test_build_features_merges_overrides() -> None:
    assert build_features() == DEFAULT_FEATURES
    features = build_features({"withVoice": False, "custom_flag": True})
    assert features["withVoice"] is False
    assert features["custom_flag"] is True
    assert features["withV2Timeline"] is True


def test_configured_bearer_wins_over_cache(store: ConfigStore, fake_bearer: str) -> None:
    store.write_cache({"bearer_token": "cached-bearer-" + "z" * 30, "bearer_token_ts": NOW})
    config = Config(bearer_token=fake_bearer)
    config.sources["bearer_token"] = "config"
    registry = OpsRegistry(config, store, now=lambda: NOW)
    assert registry.bearer_token() == fake_bearer
    assert registry.status()["bearer_token"] == {"available": True, "source": "config"}


def test_bearer_discovery_is_cached_then_expires(store: ConfigStore, fake_bearer: str) -> None:
    calls: list[tuple[str, bool]] = []

    def fetch(url: str, *, authenticated: bool) -> str:
        calls.append((url, authenticated))
        return '<script>const auth={"Authorization":"Bearer ' + fake_bearer + '"};</script>'

    first = OpsRegistry(Config(), store, fetch=fetch, now=lambda: NOW)
    assert first.bearer_token() == fake_bearer
    assert calls == [("https://x.com/", False)]
    assert store.read_cache()["bearer_token"] == fake_bearer

    second = OpsRegistry(Config(), store, fetch=fetch, now=lambda: NOW + 10)
    assert second.bearer_token() == fake_bearer
    assert len(calls) == 1
    assert second.status()["bearer_token"]["source"] == "cache"

    third = OpsRegistry(
        Config(), store, fetch=fetch, now=lambda: NOW + TOKEN_TTL_SECONDS + 1
    )
    assert third.bearer_token() == fake_bearer
    assert len(calls) == 2


def test_refresh_flag_bypasses_cache(store: ConfigStore) -> None:
    store.write_cache({"bearer_token": "cached-bearer-" + "z" * 30, "bearer_token_ts": NOW})
    fresh = "fresh-bearer-" + "y" * 30
    calls: list[str] = []

    def fetch(url: str, *, authenticated: bool) -> str:
        calls.append(url)
        return '{"Authorization":"Bearer ' + fresh + '"}'

    registry = OpsRegistry(Config(), store, fetch=fetch, refresh=True, now=lambda: NOW)
    assert registry.bearer_token() == fresh
    assert calls == ["https://x.com/"]


def test_bearer_unavailable_without_token(store: ConfigStore) -> None:
    registry = OpsRegistry(Config(), store, fetch=lambda url, *, authenticated: "<html></html>")
    with pytest.raises(OpsUnavailableError) as excinfo:
        registry.bearer_token()
    assert excinfo.value.code == "BEARER_UNAVAILABLE"


def test_bearer_unavailable_without_transport(store: ConfigStore) -> None:
    with pytest.raises(OpsUnavailableError):
        OpsRegistry(Config(), store).bearer_token()


def test_query_ids_from_config_and_cache(store: ConfigStore) -> None:
    store.write_cache(
        {
            "query_ids": {"UserTweets": "qid-cache-user-01", "Bookmarks": "qid-cache-bm-01"},
            "query_ids_ts": NOW,
        }
    )
    config = Config(query_ids={"UserTweets": "qid-config-user-01"})
    config.sources["query_ids"] = "config"
    registry = OpsRegistry(config, store, now=lambda: NOW)
    known = registry.load_known_query_ids()
    assert known["UserTweets"] == "qid-config-user-01"
    assert known["Bookmarks"] == "qid-cache-bm-01"
    status = registry.status()["query_ids"]
    assert status["UserTweets"]["source"] == "config"
    assert status["Bookmarks"]["source"] == "cache"
    assert status["SearchTimeline"] == {"id": "", "source": "unavailable"}


def test_stale_query_id_cache_is_ignored(store: ConfigStore) -> None:
    store.write_cache({"query_ids": {"UserTweets": "qid-stale-01"}, "query_ids_ts": 1})
    registry = OpsRegistry(Config(), store, now=lambda: 1 + TOKEN_TTL_SECONDS)
    assert registry.load_known_query_ids() == {}


def test_query_id_requires_credentials_when_unknown(store: ConfigStore) -> None:
    with pytest.raises(AuthRequiredError):
        OpsRegistry(Config(), store).query_id("Bookmarks")


def test_query_id_reports_ops_unavailable_when_authenticated(store: ConfigStore) -> None:
    config = Config(auth_token="test-auth-token-val", ct0="test-ct0-val")
    registry = OpsRegistry(config, store, fetch=lambda url, *, authenticated: "<html></html>")
    with pytest.raises(OpsUnavailableError):
        registry.query_id("Bookmarks")


def test_discover_query_ids_from_bundles(store: ConfigStore) -> None:
    config = Config(auth_token="test-auth-token-val", ct0="test-ct0-val")
    html = '<script src="https://abs.twimg.com/responsive-web/client-web/main.abc.js"></script>'
    bundle = (
        'x={queryId:"qid-home-timeline-01",operationName:"HomeTimeline"};'
        'y={operationName:"Bookmarks",queryId:"qid-bookmarks-01"};'
    )
    fetched: list[tuple[str, bool]] = []

    def fetch(url: str, *, authenticated: bool) -> str:
        fetched.append((url, authenticated))
        return bundle if url.endswith("main.abc.js") else html

    registry = OpsRegistry(config, store, fetch=fetch)
    found = registry.discover_query_ids()
    assert found["HomeTimeline"] == "qid-home-timeline-01"
    assert found["Bookmarks"] == "qid-bookmarks-01"
    assert all(authenticated for _url, authenticated in fetched)
    assert store.read_cache()["query_ids"]["Bookmarks"] == "qid-bookmarks-01"
    assert registry.status()["query_ids"]["HomeTimeline"]["source"] == "discovered"
    assert registry.query_id("HomeTimeline") == "qid-home-timeline-01"


def test_query_id_discovers_lazily(store: ConfigStore) -> None:
    config = Config(auth_token="test-auth-token-val", ct0="test-ct0-val")
    html = '<script src="https://abs.twimg.com/responsive-web/client-web/main.abc.js"></script>'
    bundle = 'queryId:"qid-bookmarks-01",operationName:"Bookmarks"'

    def fetch(url: str, *, authenticated: bool) -> str:
        return bundle if url.endswith("main.abc.js") else html

    registry = OpsRegistry(config, store, fetch=fetch)
    assert registry.query_id("Bookmarks") == "qid-bookmarks-01"


def test_discover_requires_credentials(store: ConfigStore) -> None:
    registry = OpsRegistry(Config(), store, fetch=lambda url, *, authenticated: "")
    with pytest.raises(AuthRequiredError):
        registry.discover_query_ids()


def test_discover_without_transport(store: ConfigStore) -> None:
    config = Config(auth_token="test-auth-token-val", ct0="test-ct0-val")
    with pytest.raises(OpsUnavailableError):
        OpsRegistry(config, store).discover_query_ids()


def test_status_never_leaks_the_token(store: ConfigStore, fake_bearer: str) -> None:
    registry = OpsRegistry(Config(bearer_token=fake_bearer), store)
    registry.bearer_token()
    assert fake_bearer not in json.dumps(registry.status())
    assert set(registry.status()["query_ids"]) == set(OPERATIONS)
