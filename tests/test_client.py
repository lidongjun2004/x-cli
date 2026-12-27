"""Read-only transport guards, GraphQL calls and the public source."""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import FakeTransport

from x_cli.client import (
    ALLOWED_HOSTS,
    ALLOWED_METHODS,
    USER_AGENT,
    HttpTransport,
    XClient,
    _http_error,
)
from x_cli.config import Config, ConfigStore
from x_cli.errors import (
    ApiError,
    AuthError,
    AuthRequiredError,
    NotFoundError,
    PublicSourceError,
    UsageError,
)


def _authed_config(fake_bearer: str, **query_ids: str) -> Config:
    config = Config(
        auth_token="test-auth-token-val",
        ct0="test-ct0-val",
        bearer_token=fake_bearer,
        query_ids=dict(query_ids),
    )
    config.sources["bearer_token"] = "config"
    config.sources["query_ids"] = "config"
    return config


def test_read_only_surface() -> None:
    assert ALLOWED_METHODS == frozenset({"GET"})
    assert ALLOWED_HOSTS == frozenset({"x.com", "api.fxtwitter.com"})


def test_transport_rejects_writes_and_foreign_hosts() -> None:
    transport = HttpTransport()
    with pytest.raises(UsageError):
        transport.request("POST", "https://x.com/i/api/graphql/a/b")
    with pytest.raises(UsageError):
        transport.request("DELETE", "https://x.com/i/api/graphql/a/b")
    with pytest.raises(UsageError):
        transport.request("GET", "http://x.com/")
    with pytest.raises(UsageError):
        transport.request("GET", "https://example.invalid/")


def test_http_error_mapping() -> None:
    assert isinstance(_http_error(401, "https://x.com/i/api/x", b'{"message":"nope"}'), AuthError)
    assert isinstance(_http_error(403, "https://x.com/i/api/x", b""), AuthError)
    assert isinstance(_http_error(404, "https://x.com/i/api/x", b""), NotFoundError)
    assert isinstance(_http_error(429, "https://x.com/i/api/x", b""), ApiError)
    assert isinstance(_http_error(500, "https://x.com/i/api/x", b"boom"), ApiError)
    public_404 = _http_error(
        404, "https://api.fxtwitter.com/status/1", b'{"code":404,"message":"Tweet not found"}'
    )
    assert isinstance(public_404, NotFoundError)
    assert str(public_404) == "Tweet not found"
    assert isinstance(_http_error(500, "https://api.fxtwitter.com/status/1", b""), PublicSourceError)


def test_graphql_call_url_params_and_headers(
    store: ConfigStore, fake_bearer: str, graphql: Any
) -> None:
    config = _authed_config(fake_bearer, UserTweets="qid-user-tweets-01")
    payload = graphql.payload([])
    transport = FakeTransport(
        {"https://x.com/i/api/graphql/qid-user-tweets-01/UserTweets": (200, payload)}
    )
    client = XClient(config, store, transport=transport)
    result = client.user_tweets("1000000000000000001", count=5, cursor="CUR")

    assert result["tweets"] == []
    call = transport.calls[-1]
    assert call["method"] == "GET"
    assert call["headers"]["Authorization"] == "Bearer " + fake_bearer
    assert call["headers"]["x-csrf-token"] == "test-ct0-val"
    assert "auth_token=test-auth-token-val" in call["headers"]["Cookie"]
    assert call["headers"]["User-Agent"] == USER_AGENT
    variables = json.loads(call["params"]["variables"])
    assert variables["userId"] == "1000000000000000001"
    assert variables["count"] == 5
    assert variables["cursor"] == "CUR"
    assert json.loads(call["params"]["features"])["withV2Timeline"] is True


def test_home_timeline_picks_operation_per_tab(
    store: ConfigStore, fake_bearer: str, graphql: Any
) -> None:
    config = _authed_config(
        fake_bearer, HomeTimeline="qid-home-01", HomeLatestTimeline="qid-latest-01"
    )
    transport = FakeTransport(
        {
            "https://x.com/i/api/graphql/qid-home-01/HomeTimeline": (200, graphql.payload([])),
            "https://x.com/i/api/graphql/qid-latest-01/HomeLatestTimeline": (
                200,
                graphql.payload([]),
            ),
        }
    )
    client = XClient(config, store, transport=transport)
    assert client.home_timeline(tab="for-you")["operation"] == "HomeTimeline"
    assert client.home_timeline(tab="following")["operation"] == "HomeLatestTimeline"


def test_graphql_errors_become_auth_or_api_errors(
    store: ConfigStore, fake_bearer: str
) -> None:
    config = _authed_config(fake_bearer, Bookmarks="qid-bookmarks-01")
    url = "https://x.com/i/api/graphql/qid-bookmarks-01/Bookmarks"

    auth_transport = FakeTransport(
        {url: (200, {"errors": [{"message": "Could not authenticate you."}]})}
    )
    with pytest.raises(AuthError):
        XClient(config, store, transport=auth_transport).bookmarks(count=1)

    api_transport = FakeTransport({url: (200, {"errors": [{"message": "Something broke"}]})})
    with pytest.raises(ApiError):
        XClient(config, store, transport=api_transport).bookmarks(count=1)

    no_data_transport = FakeTransport({url: (200, {})})
    with pytest.raises(ApiError):
        XClient(config, store, transport=no_data_transport).bookmarks(count=1)

    empty_data = FakeTransport({url: (200, {"data": {}})})
    assert XClient(config, store, transport=empty_data).bookmarks(count=1)["tweets"] == []

    partial = FakeTransport(
        {url: (200, {"data": {"ok": True}, "errors": [{"message": "partial warning"}]})}
    )
    result = XClient(config, store, transport=partial).bookmarks(count=1)
    assert result["warnings"] == ["partial warning"]


def test_graphql_requires_credentials(store: ConfigStore) -> None:
    client = XClient(Config(), store, transport=FakeTransport())
    with pytest.raises(AuthRequiredError):
        client.home_timeline()
    with pytest.raises(AuthRequiredError):
        client.require_credentials("timeline")


def test_user_by_screen_name(store: ConfigStore, fake_bearer: str, graphql: Any) -> None:
    config = _authed_config(fake_bearer, UserByScreenName="qid-user-by-name-01")
    url = "https://x.com/i/api/graphql/qid-user-by-name-01/UserByScreenName"
    found = FakeTransport(
        {url: (200, {"data": {"user": {"result": graphql.user("example_user")}}})}
    )
    result = XClient(config, store, transport=found).user_by_screen_name("example_user")
    assert result["user"]["screen_name"] == "example_user"
    assert json.loads(found.calls[-1]["params"]["variables"])["screen_name"] == "example_user"

    missing = FakeTransport(
        {url: (200, {"data": {"user": {"result": {"__typename": "UserUnavailable"}}}})}
    )
    with pytest.raises(NotFoundError):
        XClient(config, store, transport=missing).user_by_screen_name("example_user")


def test_verify_auth_reads_settings(store: ConfigStore, fake_bearer: str) -> None:
    config = _authed_config(fake_bearer)
    transport = FakeTransport(
        {
            "https://x.com/i/api/1.1/account/settings.json": (
                200,
                {"screen_name": "example_user", "language": "en", "time_zone": "UTC"},
            )
        }
    )
    info = XClient(config, store, transport=transport).verify_auth()
    assert info["screen_name"] == "example_user"
    assert info["keys"] == ["language", "screen_name", "time_zone"]
    assert transport.calls[-1]["method"] == "GET"


def test_public_tweet_and_user(store: ConfigStore, fx: Any) -> None:
    transport = FakeTransport(
        {
            "https://api.fxtwitter.com/status/1000000000000000010": (200, fx.tweet()),
            "https://api.fxtwitter.com/example_user": (200, fx.user()),
        }
    )
    client = XClient(Config(), store, transport=transport)
    tweet = client.public_tweet("1000000000000000010")
    assert tweet["id"] == "1000000000000000010"
    assert tweet["media"][0]["type"] == "photo"
    user = client.public_user("example_user")
    assert user["screen_name"] == "example_user"
    assert all(call["headers"]["User-Agent"] == USER_AGENT for call in transport.calls)


def test_public_source_error_codes(store: ConfigStore) -> None:
    transport = FakeTransport(
        {
            "https://api.fxtwitter.com/status/1": (200, {"code": 404, "message": "Tweet not found"}),
            "https://api.fxtwitter.com/example_user": (200, {"code": 500, "message": "boom"}),
        }
    )
    client = XClient(Config(), store, transport=transport)
    with pytest.raises(NotFoundError):
        client.public_tweet("1")
    with pytest.raises(PublicSourceError):
        client.public_user("example_user")
