"""Parsing of GraphQL timelines and public-source payloads."""

from __future__ import annotations

from typing import Any

from x_cli import parsers


def _photo() -> dict[str, Any]:
    return {
        "type": "photo",
        "id_str": "1",
        "media_url_https": "https://pbs.twimg.com/media/a.jpg",
        "ext_alt_text": "alt",
        "original_info": {"width": 1200, "height": 800},
    }


def _video() -> dict[str, Any]:
    return {
        "type": "video",
        "id_str": "2",
        "media_url_https": "https://pbs.twimg.com/media/b.jpg",
        "video_info": {
            "duration_millis": 42000,
            "variants": [
                {"bitrate": 632000, "content_type": "video/mp4", "url": "https://video.twimg.com/low.mp4"},
                {"bitrate": 2176000, "content_type": "video/mp4", "url": "https://video.twimg.com/high.mp4"},
                {"content_type": "application/x-mpegURL", "url": "https://video.twimg.com/pl.m3u8"},
            ],
        },
    }


def test_parse_timeline_flattens_nested_entries(graphql: Any) -> None:
    note = graphql.tweet("1000000000000000002", text="short", note_text="long form body")
    visibility = {"__typename": "TweetWithVisibilityResults", "tweet": note}
    original = graphql.tweet("1000000000000000003", text="original text")
    retweet = graphql.tweet(
        "1000000000000000004", text="RT @example_user: original text", retweet=original
    )
    quoted = graphql.tweet("1000000000000000005", text="quoted text")
    quoting = graphql.tweet("1000000000000000006", text="look at this", quote=quoted)
    tombstone = {"__typename": "TweetTombstone", "tombstone": {"text": {"text": "gone"}}}
    reply = graphql.tweet(
        "1000000000000000009",
        text="a reply",
        reply_to={
            "in_reply_to_status_id_str": "1000000000000000002",
            "in_reply_to_user_id_str": "1000000000000000001",
            "in_reply_to_screen_name": "example_user",
        },
    )
    entries = [
        graphql.entry("tweet-1", visibility),
        graphql.entry("tweet-2", retweet),
        graphql.entry("tweet-3", quoting),
        graphql.entry("tweet-4", tombstone),
        graphql.module(
            "conversationthread-1",
            [
                graphql.tweet("1000000000000000007", text="thread part one"),
                graphql.tweet("1000000000000000008", text="thread part two"),
            ],
        ),
        graphql.entry("tweet-5", reply),
        graphql.cursor("top", "TOPCUR"),
        graphql.cursor("bottom", "BOTCUR"),
        graphql.user_entry("user-1", graphql.user("other_user", "1000000000000000010")),
    ]
    payload = graphql.payload(
        entries,
        instructions=[
            {"type": "TimelineClearCache"},
            {"type": "TimelineAddEntries", "entries": entries},
            {"type": "TimelineTerminateTimeline", "direction": "Bottom"},
        ],
    )

    result = parsers.parse_timeline(payload)
    assert [tweet["id"] for tweet in result["tweets"]] == [
        "1000000000000000002",
        "1000000000000000004",
        "1000000000000000006",
        "1000000000000000007",
        "1000000000000000008",
        "1000000000000000009",
    ]
    assert result["cursors"] == {"top": "TOPCUR", "bottom": "BOTCUR"}
    assert result["next_cursor"] == "BOTCUR"
    assert result["terminated"] is True
    assert result["count"] == 6
    assert [user["screen_name"] for user in result["users"]] == ["other_user"]

    note_tweet = result["tweets"][0]
    assert note_tweet["is_note_tweet"] is True
    assert note_tweet["text"] == "long form body"
    assert note_tweet["author"]["screen_name"] == "example_user"
    assert note_tweet["created_at"] == "2018-10-10T20:19:24Z"
    assert note_tweet["stats"]["views"] == 678
    assert note_tweet["url"] == "https://x.com/example_user/status/1000000000000000002"

    retweeted = result["tweets"][1]
    assert retweeted["is_retweet"] is True
    assert retweeted["retweeted_tweet"]["id"] == "1000000000000000003"
    assert retweeted["retweeted_tweet"]["text"] == "original text"
    assert retweeted["retweeted_by"]["screen_name"] == "example_user"

    quoting_tweet = result["tweets"][2]
    assert quoting_tweet["is_quote"] is True
    assert quoting_tweet["quoted_tweet"]["text"] == "quoted text"
    assert quoting_tweet["quoted_tweet_id"] == "1000000000000000005"

    reply_tweet = result["tweets"][5]
    assert reply_tweet["is_reply"] is True
    assert reply_tweet["in_reply_to"] == {
        "tweet_id": "1000000000000000002",
        "user_id": "1000000000000000001",
        "screen_name": "example_user",
    }


def test_parse_timeline_finds_focal_tweet(graphql: Any) -> None:
    entries = [
        graphql.entry("tweet-1", graphql.tweet("1000000000000000001", text="first")),
        graphql.entry("tweet-2", graphql.tweet("1000000000000000002", text="second")),
    ]
    result = parsers.parse_timeline(graphql.payload(entries), focal_tweet_id="1000000000000000002")
    assert result["focal_tweet"]["text"] == "second"
    assert parsers.find_tweet(result["tweets"], "1000000000000000001")["text"] == "first"
    assert parsers.find_tweet(result["tweets"], "404") is None


def test_parse_timeline_without_instructions() -> None:
    assert parsers.parse_timeline({"data": {}})["tweets"] == []
    assert parsers.parse_timeline(None)["count"] == 0


def test_find_instructions_walks_nested_payloads() -> None:
    payload = {
        "data": {
            "user": {
                "result": {
                    "timeline_v2": {
                        "timeline": {"instructions": [{"type": "TimelineAddEntries", "entries": []}]}
                    }
                }
            }
        }
    }
    assert len(parsers.find_instructions(payload)) == 1
    assert parsers.find_instructions({"data": {}}) == []


def test_parse_media_photo_video_and_gif() -> None:
    legacy = {
        "extended_entities": {
            "media": [
                _photo(),
                _video(),
                {
                    "type": "animated_gif",
                    "id_str": "3",
                    "media_url_https": "https://pbs.twimg.com/media/c.jpg",
                    "video_info": {
                        "variants": [
                            {"content_type": "video/mp4", "url": "https://video.twimg.com/gif.mp4"}
                        ]
                    },
                },
            ]
        }
    }
    media = parsers.parse_media(legacy)
    assert [item["type"] for item in media] == ["photo", "video", "gif"]
    assert media[0]["alt_text"] == "alt"
    assert media[0]["width"] == 1200
    assert media[1]["url"] == "https://video.twimg.com/high.mp4"
    assert media[1]["thumbnail_url"] == "https://pbs.twimg.com/media/b.jpg"
    assert media[1]["duration_ms"] == 42000
    assert len(media[1]["variants"]) == 3
    assert media[2]["url"] == "https://video.twimg.com/gif.mp4"
    assert parsers.parse_media({}) == []


def test_parse_user_from_graphql(graphql: Any) -> None:
    user = parsers.parse_user(graphql.user())
    assert user["screen_name"] == "example_user"
    assert user["id"] == "1000000000000000001"
    assert user["followers_count"] == 12
    assert user["following_count"] == 3
    assert user["tweet_count"] == 45
    assert user["website"] == "https://example.invalid"
    assert user["created_at"] == "2018-10-10T20:19:24Z"
    assert user["is_blue_verified"] is True
    assert parsers.parse_user({"__typename": "UserUnavailable"}) is None
    assert parsers.parse_user(None) is None
    assert parsers.parse_user({"legacy": {}}) is None


def test_unwrap_tweet_result(graphql: Any) -> None:
    inner = graphql.tweet("1000000000000000001")
    wrapped = {"__typename": "TweetWithVisibilityResults", "tweet": inner}
    assert parsers.unwrap_tweet_result(wrapped) is inner
    assert parsers.unwrap_tweet_result({"__typename": "TweetTombstone"}) is None
    assert parsers.unwrap_tweet_result("nope") is None


def test_parse_fxtwitter_status(fx: Any) -> None:
    tweet = parsers.parse_fxtwitter_status(fx.tweet())
    assert tweet is not None
    assert tweet["id"] == "1000000000000000010"
    assert tweet["created_at"] == "2018-10-10T20:19:24Z"
    assert tweet["created_timestamp"] == 1539202764
    assert tweet["stats"] == {
        "replies": 1,
        "retweets": 2,
        "likes": 3,
        "quotes": 4,
        "bookmarks": 5,
        "views": 6,
    }
    assert tweet["author"]["screen_name"] == "example_user"
    assert tweet["author"]["followers_count"] == 12
    assert tweet["author"]["verified_type"] == "organization"
    assert [item["type"] for item in tweet["media"]] == ["photo", "video"]
    assert tweet["media"][0]["alt_text"] == "alt text"
    assert tweet["media"][1]["duration_ms"] == 12500
    assert tweet["media"][1]["variants"][0]["content_type"] == "mp4"
    assert tweet["is_retweet"] is True
    assert tweet["retweeted_by"]["screen_name"] == "reposter"
    assert tweet["is_quote"] is True
    assert tweet["quoted_tweet"]["id"] == "1000000000000000013"
    assert tweet["is_reply"] is True
    assert tweet["in_reply_to"] == {
        "tweet_id": "1000000000000000012",
        "user_id": "1000000000000000001",
        "screen_name": "example_user",
    }
    assert tweet["card"]["title"] == "Title"
    assert tweet["poll"]["choices"][0]["label"] == "yes"
    assert tweet["source"] == "Twitter Web App"
    assert tweet["text"].startswith("public text")


def test_parse_fxtwitter_status_tombstone_quote_and_article(fx: Any) -> None:
    payload = fx.tweet(
        text="",
        raw_text={"text": "", "display_text_range": [0, 0], "facets": []},
        quote={"provider": "twitter", "reason": {"type": "Nsfw"}, "message": "quote unavailable"},
        article={
            "id": "a1",
            "title": "Article title",
            "preview_text": "preview body",
            "created_at": "Wed Oct 10 20:19:24 +0000 2018",
        },
        is_note_tweet=True,
        media=None,
        reposted_by=None,
        replying_to=None,
        card=None,
        poll=None,
    )
    tweet = parsers.parse_fxtwitter_status(payload)
    assert tweet is not None
    assert tweet["text"] == "preview body"
    assert tweet["is_article"] is True
    assert tweet["article"]["title"] == "Article title"
    assert tweet["is_quote"] is True
    assert tweet["quoted_tweet"] is None
    assert tweet["quoted_tweet_unavailable"] == "quote unavailable"
    assert tweet["is_note_tweet"] is True
    assert tweet["is_retweet"] is False
    assert tweet["media"] == []


def test_parse_fxtwitter_status_rejects_unusable_payloads() -> None:
    assert parsers.parse_fxtwitter_status({"code": 404, "message": "Tweet not found"}) is None
    assert parsers.parse_fxtwitter_status(None) is None


def test_parse_fxtwitter_user(fx: Any) -> None:
    user = parsers.parse_fxtwitter_user(fx.user())
    assert user is not None
    assert user["screen_name"] == "example_user"
    assert user["tweet_count"] == 45
    assert user["media_count"] == 6
    assert user["likes_count"] == 7
    assert user["website"] == "https://example.invalid"
    assert user["created_at"] == "2018-10-10T20:19:24Z"
    assert user["listed_count"] is None
    assert parsers.parse_fxtwitter_user({"code": 404}) is None
    assert parsers.parse_fxtwitter_user({"user": {"screen_name": ""}}) is None


def test_parse_fxtwitter_media_falls_back_to_photos_and_videos() -> None:
    container = {
        "photos": [
            {"type": "photo", "id": "1", "url": "https://pbs.twimg.com/media/a.jpg", "width": 1, "height": 2}
        ],
        "videos": [
            {
                "type": "video",
                "id": "2",
                "url": "https://video.twimg.com/v.mp4",
                "duration": 1.5,
                "width": 3,
                "height": 4,
                "variants": [{"url": "https://video.twimg.com/v.mp4", "bitrate": 10, "content_type": "video/mp4"}],
            }
        ],
    }
    media = parsers.parse_fxtwitter_media(container)
    assert [item["type"] for item in media] == ["photo", "video"]
    assert media[1]["duration_ms"] == 1500
    assert parsers.parse_fxtwitter_media(None) == []
