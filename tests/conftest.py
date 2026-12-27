"""Shared fixtures: temporary stores, a fake transport and payload factories.

Every value here is synthetic: no real accounts, cookies or tokens.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from x_cli.config import ConfigStore

ENV_NAMES = (
    "X_CLI_CONFIG_DIR",
    "X_CLI_AUTH_TOKEN",
    "X_CLI_CT0",
    "X_CLI_PROXY",
    "X_CLI_BEARER_TOKEN",
    "X_CLI_BROWSER",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's own credentials out of the tests."""
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def store(tmp_path: Any) -> ConfigStore:
    return ConfigStore(tmp_path / "cfg")


@pytest.fixture
def fake_bearer() -> str:
    """Long enough for the extractor, obviously not a real token."""
    return "mock-bearer-token-" + "x" * 30


class FakeTransport:
    """Records requests and replays canned responses keyed by URL."""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.responses = dict(responses or {})
        self.calls: list[dict[str, Any]] = []

    def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        return self.request("GET", url, params=params, headers=headers)

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "params": dict(params or {}),
                "headers": dict(headers or {}),
            }
        )
        key = url.split("?", 1)[0]
        if key not in self.responses:
            raise AssertionError(f"unexpected request: {key}")
        entry = self.responses[key]
        status, body = entry(url, params, headers) if callable(entry) else entry
        if isinstance(body, dict | list):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode("utf-8")
        return status, body


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


class GraphQLFactory:
    """Builds synthetic GraphQL payloads."""

    @staticmethod
    def user(screen_name: str = "example_user", rest_id: str = "1000000000000000001") -> dict[str, Any]:
        return {
            "__typename": "User",
            "rest_id": rest_id,
            "is_blue_verified": True,
            "verified_type": "individual",
            "legacy": {
                "screen_name": screen_name,
                "name": "Example User",
                "description": "synthetic fixture",
                "followers_count": 12,
                "friends_count": 3,
                "statuses_count": 45,
                "media_count": 6,
                "favourites_count": 7,
                "listed_count": 1,
                "created_at": "Wed Oct 10 20:19:24 +0000 2018",
                "protected": False,
                "location": "nowhere",
                "profile_image_url_https": "https://pbs.twimg.com/profile_images/1/example.jpg",
                "profile_banner_url": "https://pbs.twimg.com/profile_banners/1/1",
                "entities": {
                    "url": {
                        "urls": [
                            {
                                "expanded_url": "https://example.invalid",
                                "display_url": "example.invalid",
                            }
                        ]
                    }
                },
            },
        }

    @staticmethod
    def tweet(
        tweet_id: str,
        *,
        text: str = "hello",
        media: list[dict[str, Any]] | None = None,
        note_text: str | None = None,
        retweet: dict[str, Any] | None = None,
        quote: dict[str, Any] | None = None,
        reply_to: dict[str, str] | None = None,
        views: str = "678",
        user: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        legacy: dict[str, Any] = {
            "id_str": tweet_id,
            "full_text": text,
            "created_at": "Wed Oct 10 20:19:24 +0000 2018",
            "lang": "en",
            "conversation_id_str": tweet_id,
            "reply_count": 1,
            "retweet_count": 2,
            "favorite_count": 3,
            "quote_count": 4,
            "bookmark_count": 5,
        }
        if media:
            legacy["extended_entities"] = {"media": media}
        if retweet is not None:
            legacy["retweeted_status_result"] = {"result": retweet}
        if reply_to:
            legacy.update(reply_to)
        result: dict[str, Any] = {
            "__typename": "Tweet",
            "rest_id": tweet_id,
            "legacy": legacy,
            "core": {"user_results": {"result": user or GraphQLFactory.user()}},
            "views": {"count": views},
        }
        if note_text:
            result["note_tweet"] = {"note_tweet_results": {"result": {"text": note_text}}}
        if quote is not None:
            result["quoted_status_result"] = {"result": quote}
        return result

    @staticmethod
    def entry(entry_id: str, result: dict[str, Any]) -> dict[str, Any]:
        return {
            "entryId": entry_id,
            "content": {
                "__typename": "TimelineTimelineItem",
                "itemContent": {
                    "__typename": "TimelineTweet",
                    "tweet_results": {"result": result},
                },
            },
        }

    @staticmethod
    def module(entry_id: str, results: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "entryId": entry_id,
            "content": {
                "__typename": "TimelineTimelineModule",
                "items": [
                    {
                        "entryId": f"{entry_id}-{index}",
                        "item": {
                            "content": {
                                "__typename": "TimelineTweet",
                                "tweet_results": {"result": result},
                            }
                        },
                    }
                    for index, result in enumerate(results)
                ],
            },
        }

    @staticmethod
    def cursor(direction: str, value: str) -> dict[str, Any]:
        return {
            "entryId": f"cursor-{direction}-1",
            "content": {
                "__typename": "TimelineTimelineCursor",
                "cursorType": direction.capitalize(),
                "value": value,
            },
        }

    @staticmethod
    def user_entry(entry_id: str, result: dict[str, Any]) -> dict[str, Any]:
        return {
            "entryId": entry_id,
            "content": {
                "__typename": "TimelineTimelineItem",
                "itemContent": {
                    "__typename": "TimelineUser",
                    "user_results": {"result": result},
                },
            },
        }

    @staticmethod
    def payload(
        entries: list[dict[str, Any]],
        *,
        instructions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return {
            "data": {
                "home": {
                    "home_timeline_urt": {
                        "timeline": {
                            "instructions": instructions
                            or [{"type": "TimelineAddEntries", "entries": entries}]
                        }
                    }
                }
            }
        }


@pytest.fixture
def graphql() -> GraphQLFactory:
    return GraphQLFactory()


class FxFactory:
    """Builds synthetic public-source (api.fxtwitter.com) payloads."""

    @staticmethod
    def author(screen_name: str = "example_user") -> dict[str, Any]:
        return {
            "id": "1000000000000000001",
            "screen_name": screen_name,
            "name": "Example User",
            "description": "synthetic fixture",
            "followers": 12,
            "following": 3,
            "tweets": 45,
            "media_count": 6,
            "likes": 7,
            "joined": "Wed Oct 10 20:19:24 +0000 2018",
            "location": "",
            "protected": False,
            "banner_url": "https://pbs.twimg.com/profile_banners/1/1",
            "avatar_url": "https://pbs.twimg.com/profile_images/1/example.jpg",
            "url": f"https://x.com/{screen_name}",
            "website": {"url": "https://example.invalid", "display": "example.invalid"},
            "verification": {"verified": True, "verified_at": None, "type": "organization"},
        }

    @staticmethod
    def tweet(**overrides: Any) -> dict[str, Any]:
        tweet: dict[str, Any] = {
            "id": "1000000000000000010",
            "url": "https://x.com/example_user/status/1000000000000000010",
            "text": "public text with link https://example.invalid",
            "created_at": "Wed Oct 10 20:19:24 +0000 2018",
            "created_timestamp": 1539202764,
            "lang": "en",
            "replies": 1,
            "retweets": 2,
            "likes": 3,
            "quotes": 4,
            "bookmarks": 5,
            "views": 6,
            "is_note_tweet": False,
            "possibly_sensitive": False,
            "source": "Twitter Web App",
            "author": FxFactory.author(),
            "raw_text": {
                "text": "public text with link https://t.co/short",
                "display_text_range": [0, 42],
                "facets": [
                    {
                        "type": "url",
                        "indices": [22, 42],
                        "original": "https://t.co/short",
                        "replacement": "https://example.invalid",
                        "display": "example.invalid",
                    }
                ],
            },
            "media": {
                "all": [
                    {
                        "type": "photo",
                        "id": "1",
                        "url": "https://pbs.twimg.com/media/a.jpg?name=orig",
                        "width": 100,
                        "height": 50,
                        "altText": "alt text",
                    },
                    {
                        "type": "video",
                        "id": "2",
                        "url": "https://video.twimg.com/high.mp4",
                        "thumbnail_url": "https://pbs.twimg.com/media/b.jpg",
                        "duration": 12.5,
                        "width": 405,
                        "height": 720,
                        "formats": [
                            {
                                "url": "https://video.twimg.com/high.mp4",
                                "bitrate": 1000,
                                "container": "mp4",
                            }
                        ],
                    },
                ]
            },
            "quote": {
                "id": "1000000000000000013",
                "text": "quoted text",
                "author": FxFactory.author("quoted_user"),
            },
            "reposted_by": {
                "id": "1000000000000000011",
                "name": "Reposter",
                "screen_name": "reposter",
                "url": "https://x.com/reposter",
            },
            "replying_to": {
                "screen_name": "example_user",
                "id": "1000000000000000001",
                "status_id": "1000000000000000012",
            },
            "card": {
                "type": "summary",
                "title": "Title",
                "description": "Desc",
                "url": "https://example.invalid",
                "domain": "example.invalid",
                "image": None,
            },
            "poll": {
                "choices": [
                    {"label": "yes", "count": 3, "percentage": 60},
                    {"label": "no", "count": 2, "percentage": 40},
                ],
                "ends_at": "2026-01-01T00:00:00Z",
            },
        }
        tweet.update(overrides)
        return {"code": 200, "message": "OK", "tweet": tweet}

    @staticmethod
    def user(screen_name: str = "example_user") -> dict[str, Any]:
        return {"code": 200, "message": "OK", "user": FxFactory.author(screen_name)}


@pytest.fixture
def fx() -> FxFactory:
    return FxFactory()
