"""Response parsing: GraphQL timelines, tweets, users and the public source.

Both sources are normalised to the same shapes, so the CLI and the JSON output
do not care where a tweet came from.

tweet keys: id, url, text, created_at, created_timestamp, lang, author, stats,
media, is_retweet, retweeted_by, retweeted_tweet, is_quote, quoted_tweet,
quoted_tweet_id, quoted_tweet_unavailable, is_note_tweet, is_article, article,
is_reply, in_reply_to, conversation_id, possibly_sensitive, source, card, poll

user keys: id, screen_name, name, description, url, followers_count,
following_count, tweet_count, media_count, likes_count, listed_count,
is_blue_verified, verified_type, protected, location, created_at,
profile_image_url, banner_url, website

media item keys: type, id, url, thumbnail_url, width, height, alt_text,
duration_ms, variants
"""

from __future__ import annotations

import email.utils
import re
import urllib.parse
from datetime import UTC
from typing import Any

from x_cli.errors import UsageError

MAX_NESTING = 2

_TWEET_ID_RE = re.compile(r"\d{1,25}")
_STATUS_PATH_RE = re.compile(r"/(?:i/web/)?status(?:es)?/(\d{1,25})")
_HANDLE_RE = re.compile(r"[A-Za-z0-9_]{1,15}")
_RESERVED_PATHS = frozenset(
    {
        "account",
        "compose",
        "explore",
        "hashtag",
        "home",
        "i",
        "intent",
        "login",
        "messages",
        "notifications",
        "privacy",
        "search",
        "settings",
        "share",
        "signup",
        "tos",
    }
)


# -- input normalisation -------------------------------------------------
def normalize_tweet_id(value: str) -> str:
    """Accept a numeric id or any status URL and return the numeric id."""
    text = (value or "").strip()
    if _TWEET_ID_RE.fullmatch(text):
        return text
    match = _STATUS_PATH_RE.search(text)
    if match:
        return match.group(1)
    raise UsageError(
        f"Not a tweet id or status URL: {text!r}",
        hint="Pass a numeric id such as 20, or a URL such as https://x.com/handle/status/20.",
    )


def normalize_handle(value: str) -> str:
    """Accept a handle, an @handle or a profile URL and return the handle."""
    text = (value or "").strip()
    if text.startswith("@"):
        text = text[1:]
    lowered = text.lower()
    if "://" in text or lowered.startswith(("x.com/", "twitter.com/", "www.x.com/", "www.twitter.com/")):
        url = text if "://" in text else "https://" + text
        segments = [segment for segment in urllib.parse.urlsplit(url).path.split("/") if segment]
        if not segments or segments[0].lower() in _RESERVED_PATHS:
            raise UsageError(
                f"Not a profile URL: {value!r}",
                hint="Pass a handle or a URL such as https://x.com/handle.",
            )
        text = segments[0]
    if not _HANDLE_RE.fullmatch(text):
        raise UsageError(
            f"Not a valid handle: {value!r}",
            hint="Handles are 1-15 characters from A-Z a-z 0-9 _.",
        )
    return text


def normalize_count(value: Any, *, maximum: int = 200) -> int:
    try:
        count = int(value)
    except (TypeError, ValueError) as exc:
        raise UsageError(f"Not a number: {value!r}") from exc
    if not 1 <= count <= maximum:
        raise UsageError(f"count must be between 1 and {maximum}.")
    return count


# -- small helpers -------------------------------------------------------
def _nested(node: Any, *keys: str) -> Any:
    current = node
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str:
    return str(value) if value not in (None, "") else ""


def _epoch(value: str) -> int | None:
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return int(parsed.timestamp()) if parsed is not None else None


def to_iso8601(value: str) -> str:
    """Convert an X timestamp (RFC 2822) to UTC ISO 8601, or return ""."""
    text = (value or "").strip()
    if not text:
        return ""
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return ""
    if parsed is None:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _best_variant(variants: list[dict[str, Any]]) -> str:
    mp4 = [item for item in variants if item["content_type"] == "video/mp4"]
    pool = mp4 or variants
    if not pool:
        return ""
    return max(pool, key=lambda item: item["bitrate"] or 0)["url"]


# -- GraphQL: users ------------------------------------------------------
def parse_user(result: Any) -> dict[str, Any] | None:
    """Normalise a GraphQL user result (UserByScreenName, timeline items)."""
    if not isinstance(result, dict):
        return None
    if str(result.get("__typename") or "") in ("UserUnavailable", "UserTombstone"):
        return None
    legacy = result.get("legacy") if isinstance(result.get("legacy"), dict) else {}
    core = result.get("core") if isinstance(result.get("core"), dict) else {}
    screen_name = _text(legacy.get("screen_name") or core.get("screen_name"))
    if not screen_name:
        return None
    urls = _nested(legacy, "entities", "url", "urls")
    website = ""
    if isinstance(urls, list) and urls and isinstance(urls[0], dict):
        website = _text(urls[0].get("expanded_url"))
    created_raw = _text(legacy.get("created_at") or core.get("created_at"))
    return {
        "id": _text(result.get("rest_id")),
        "screen_name": screen_name,
        "name": _text(legacy.get("name") or core.get("name")),
        "description": _text(legacy.get("description")),
        "url": f"https://x.com/{screen_name}",
        "followers_count": _int(legacy.get("followers_count")),
        "following_count": _int(legacy.get("friends_count")),
        "tweet_count": _int(legacy.get("statuses_count")),
        "media_count": _int(legacy.get("media_count")),
        "likes_count": _int(legacy.get("favourites_count")),
        "listed_count": _int(legacy.get("listed_count")),
        "is_blue_verified": bool(result.get("is_blue_verified")),
        "verified_type": _text(result.get("verified_type")),
        "protected": bool(legacy.get("protected")),
        "location": _text(legacy.get("location")),
        "created_at": to_iso8601(created_raw),
        "profile_image_url": _text(legacy.get("profile_image_url_https")),
        "banner_url": _text(legacy.get("profile_banner_url")),
        "website": website,
    }


# -- GraphQL: media ------------------------------------------------------
def parse_media(legacy: dict[str, Any]) -> list[dict[str, Any]]:
    entities = legacy.get("extended_entities") or legacy.get("entities") or {}
    items = entities.get("media") if isinstance(entities, dict) else None
    if not isinstance(items, list):
        return []
    media: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = _text(item.get("type")) or "unknown"
        original = item.get("original_info") if isinstance(item.get("original_info"), dict) else {}
        sizes = item.get("sizes") if isinstance(item.get("sizes"), dict) else {}
        large = sizes.get("large") if isinstance(sizes.get("large"), dict) else {}
        url = _text(item.get("media_url_https") or item.get("media_url"))
        variants: list[dict[str, Any]] = []
        video_info = item.get("video_info") if isinstance(item.get("video_info"), dict) else None
        duration_ms = None
        if video_info:
            duration_ms = _int(video_info.get("duration_millis"))
            for variant in video_info.get("variants") or []:
                if not isinstance(variant, dict) or not variant.get("url"):
                    continue
                variants.append(
                    {
                        "url": _text(variant["url"]),
                        "bitrate": _int(variant.get("bitrate")),
                        "content_type": _text(variant.get("content_type")),
                    }
                )
        media.append(
            {
                "type": "gif" if kind == "animated_gif" else kind,
                "id": _text(item.get("id_str") or item.get("id")),
                "url": _best_variant(variants) or url,
                "thumbnail_url": url,
                "width": _int(original.get("width")) or _int(large.get("w")),
                "height": _int(original.get("height")) or _int(large.get("h")),
                "alt_text": _text(item.get("ext_alt_text")) or None,
                "duration_ms": duration_ms,
                "variants": variants,
            }
        )
    return media


# -- GraphQL: tweets -----------------------------------------------------
def unwrap_tweet_result(result: Any) -> dict[str, Any] | None:
    """Unwrap TweetWithVisibilityResults and drop tombstones."""
    if not isinstance(result, dict):
        return None
    typename = _text(result.get("__typename"))
    if typename in ("TweetWithVisibilityResults", "TweetPreviewDisplay"):
        inner = result.get("tweet")
        return unwrap_tweet_result(inner) if isinstance(inner, dict) else None
    if typename in ("TweetTombstone", "TweetUnavailable"):
        return None
    return result


def parse_tweet(result: Any, *, depth: int = 0) -> dict[str, Any] | None:
    """Normalise one GraphQL tweet result, including retweets and quotes."""
    unwrapped = unwrap_tweet_result(result)
    if unwrapped is None:
        return None
    legacy = unwrapped.get("legacy") if isinstance(unwrapped.get("legacy"), dict) else {}
    tweet_id = _text(unwrapped.get("rest_id") or legacy.get("id_str"))
    if not tweet_id:
        return None

    author = parse_user(_nested(unwrapped, "core", "user_results", "result")) or {}
    note = _nested(unwrapped, "note_tweet", "note_tweet_results", "result")
    text = _text(legacy.get("full_text"))
    is_note = isinstance(note, dict) and bool(note.get("text"))
    if is_note:
        text = _text(note["text"])

    retweeted_raw = _nested(legacy, "retweeted_status_result", "result") or _nested(
        unwrapped, "retweeted_status_result", "result"
    )
    retweeted = parse_tweet(retweeted_raw, depth=depth + 1) if depth < MAX_NESTING else None
    quoted = (
        parse_tweet(_nested(unwrapped, "quoted_status_result", "result"), depth=depth + 1)
        if depth < MAX_NESTING
        else None
    )
    quoted_id = _text(legacy.get("quoted_status_id_str")) or _text((quoted or {}).get("id"))

    screen_name = _text(author.get("screen_name"))
    reply_tweet_id = _text(legacy.get("in_reply_to_status_id_str"))
    reply_user_id = _text(legacy.get("in_reply_to_user_id_str"))
    reply_screen_name = _text(legacy.get("in_reply_to_screen_name"))
    is_reply = bool(reply_tweet_id or reply_screen_name)
    created_raw = _text(legacy.get("created_at"))

    return {
        "id": tweet_id,
        "url": (
            f"https://x.com/{screen_name}/status/{tweet_id}"
            if screen_name
            else f"https://x.com/i/status/{tweet_id}"
        ),
        "text": text,
        "created_at": to_iso8601(created_raw),
        "created_timestamp": _epoch(created_raw),
        "lang": _text(legacy.get("lang")),
        "author": author,
        "stats": {
            "replies": _int(legacy.get("reply_count")),
            "retweets": _int(legacy.get("retweet_count")),
            "likes": _int(legacy.get("favorite_count")),
            "quotes": _int(legacy.get("quote_count")),
            "bookmarks": _int(legacy.get("bookmark_count")),
            "views": _int(_nested(unwrapped, "views", "count")),
        },
        "media": parse_media(legacy),
        "is_retweet": retweeted is not None or bool(legacy.get("retweeted_status_id_str")),
        "retweeted_by": author if retweeted is not None else None,
        "retweeted_tweet": retweeted,
        "is_quote": quoted is not None or bool(quoted_id),
        "quoted_tweet": quoted,
        "quoted_tweet_id": quoted_id,
        "quoted_tweet_unavailable": None,
        "is_note_tweet": is_note,
        "is_article": False,
        "article": None,
        "is_reply": is_reply,
        "in_reply_to": (
            {
                "tweet_id": reply_tweet_id,
                "user_id": reply_user_id,
                "screen_name": reply_screen_name,
            }
            if is_reply
            else None
        ),
        "conversation_id": _text(legacy.get("conversation_id_str")),
        "possibly_sensitive": bool(legacy.get("possibly_sensitive")),
        "source": _text(unwrapped.get("source")) or None,
        "card": None,
        "poll": None,
    }


# -- GraphQL: timelines --------------------------------------------------
def find_instructions(payload: Any, *, max_nodes: int = 20000) -> list[dict[str, Any]]:
    """Locate the first timeline instructions list anywhere in a payload."""
    stack: list[Any] = [payload]
    visited = 0
    while stack:
        node = stack.pop()
        visited += 1
        if visited > max_nodes:
            break
        if isinstance(node, dict):
            instructions = node.get("instructions")
            if isinstance(instructions, list):
                return [item for item in instructions if isinstance(item, dict)]
            stack.extend(reversed(list(node.values())))
        elif isinstance(node, list):
            stack.extend(reversed(node))
    return []


def _cursor_direction(entry_id: str, content: dict[str, Any]) -> str:
    if "top" in entry_id or _text(content.get("cursorType")).lower() == "top":
        return "top"
    return "bottom"


def _parse_item_content(
    content: Any,
    tweets: list[dict[str, Any]],
    users: list[dict[str, Any]],
) -> None:
    if not isinstance(content, dict):
        return
    typename = _text(content.get("__typename"))
    if typename == "TimelineTimelineItem":
        inner = content.get("itemContent")
        if isinstance(inner, dict):
            _parse_item_content(inner, tweets, users)
        return
    if typename == "TimelineTweet" or "tweet_results" in content:
        tweet = parse_tweet(_nested(content, "tweet_results", "result"))
        if tweet is not None:
            tweets.append(tweet)
        return
    if typename == "TimelineUser" or "user_results" in content:
        user = parse_user(_nested(content, "user_results", "result"))
        if user is not None:
            users.append(user)


def _parse_entry(
    entry: Any,
    tweets: list[dict[str, Any]],
    users: list[dict[str, Any]],
    cursors: dict[str, str],
) -> None:
    if not isinstance(entry, dict):
        return
    content = entry.get("content")
    if not isinstance(content, dict):
        return
    entry_id = _text(entry.get("entryId"))
    typename = _text(content.get("__typename"))
    if typename == "TimelineTimelineCursor" or entry_id.startswith("cursor-"):
        value = _text(content.get("value"))
        if value:
            cursors[_cursor_direction(entry_id, content)] = value
        return
    if typename == "TimelineTimelineModule":
        for item in content.get("items") or []:
            if not isinstance(item, dict):
                continue
            _parse_item_content(_nested(item, "item", "content") or item.get("content"), tweets, users)
        return
    _parse_item_content(content, tweets, users)


def parse_timeline(payload: Any, *, focal_tweet_id: str = "") -> dict[str, Any]:
    """Flatten timeline instructions into tweets, users and cursors."""
    tweets: list[dict[str, Any]] = []
    users: list[dict[str, Any]] = []
    cursors: dict[str, str] = {}
    terminated = False
    for instruction in find_instructions(payload):
        kind = _text(instruction.get("type"))
        if kind == "TimelineTerminateTimeline":
            terminated = True
            continue
        if kind not in ("TimelineAddEntries", "TimelinePinEntry"):
            continue
        entries = instruction.get("entries")
        if not isinstance(entries, list):
            single = instruction.get("entry")
            entries = [single] if isinstance(single, dict) else []
        for entry in entries:
            _parse_entry(entry, tweets, users, cursors)
    focal = next((tweet for tweet in tweets if tweet["id"] == focal_tweet_id), None) if focal_tweet_id else None
    return {
        "tweets": tweets,
        "users": users,
        "cursors": cursors,
        "next_cursor": cursors.get("bottom", ""),
        "focal_tweet": focal,
        "terminated": terminated,
        "count": len(tweets),
    }


def find_tweet(tweets: list[dict[str, Any]], tweet_id: str) -> dict[str, Any] | None:
    return next((tweet for tweet in tweets if tweet.get("id") == tweet_id), None)


# -- public source (api.fxtwitter.com) -----------------------------------
def parse_fxtwitter_user(payload: Any) -> dict[str, Any] | None:
    """Normalise a public-source user object (or its envelope)."""
    if not isinstance(payload, dict):
        return None
    user = payload.get("user") if isinstance(payload.get("user"), dict) else payload
    screen_name = _text(user.get("screen_name"))
    if not screen_name:
        return None
    verification = user.get("verification") if isinstance(user.get("verification"), dict) else {}
    website = user.get("website")
    if isinstance(website, dict):
        website = website.get("url")
    return {
        "id": _text(user.get("id")),
        "screen_name": screen_name,
        "name": _text(user.get("name")),
        "description": _text(user.get("description")),
        "url": _text(user.get("url")) or f"https://x.com/{screen_name}",
        "followers_count": _int(user.get("followers")),
        "following_count": _int(user.get("following")),
        "tweet_count": _int(user.get("tweets") if user.get("tweets") is not None else user.get("statuses")),
        "media_count": _int(user.get("media_count")),
        "likes_count": _int(user.get("likes")),
        "listed_count": None,
        "is_blue_verified": bool(verification.get("verified")),
        "verified_type": _text(verification.get("type")),
        "protected": bool(user.get("protected")),
        "location": _text(user.get("location")),
        "created_at": to_iso8601(_text(user.get("joined"))),
        "profile_image_url": _text(user.get("avatar_url")),
        "banner_url": _text(user.get("banner_url")),
        "website": _text(website),
    }


def parse_fxtwitter_media(container: Any) -> list[dict[str, Any]]:
    if not isinstance(container, dict):
        return []
    items = container.get("all")
    if not isinstance(items, list):
        items = list(container.get("photos") or []) + list(container.get("videos") or [])
    media: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        variants: list[dict[str, Any]] = []
        for variant in item.get("formats") or item.get("variants") or []:
            if not isinstance(variant, dict) or not variant.get("url"):
                continue
            variants.append(
                {
                    "url": _text(variant["url"]),
                    "bitrate": _int(variant.get("bitrate")),
                    "content_type": _text(variant.get("content_type") or variant.get("container")),
                }
            )
        duration = item.get("duration")
        media.append(
            {
                "type": _text(item.get("type")) or "unknown",
                "id": _text(item.get("id")),
                "url": _text(item["url"]),
                "thumbnail_url": _text(item.get("thumbnail_url")),
                "width": _int(item.get("width")),
                "height": _int(item.get("height")),
                "alt_text": _text(item.get("altText")) or None,
                "duration_ms": int(duration * 1000) if isinstance(duration, int | float) else None,
                "variants": variants,
            }
        )
    return media


def parse_fxtwitter_status(payload: Any, *, depth: int = 0) -> dict[str, Any] | None:
    """Normalise a public-source status object (or its envelope)."""
    if not isinstance(payload, dict):
        return None
    tweet = payload.get("tweet") if isinstance(payload.get("tweet"), dict) else payload
    tweet_id = _text(tweet.get("id"))
    if not tweet_id:
        return None

    author = parse_fxtwitter_user(tweet.get("author")) or {}
    raw_text = tweet.get("raw_text") if isinstance(tweet.get("raw_text"), dict) else {}
    text = _text(tweet.get("text") or raw_text.get("text"))
    article_raw = tweet.get("article") if isinstance(tweet.get("article"), dict) else None
    article = None
    if article_raw:
        article = {
            "id": _text(article_raw.get("id")),
            "title": _text(article_raw.get("title")),
            "preview_text": _text(article_raw.get("preview_text")),
            "created_at": to_iso8601(_text(article_raw.get("created_at"))),
        }
        if not text:
            text = article["preview_text"]

    quote_raw = tweet.get("quote")
    quoted = None
    quoted_unavailable = None
    if isinstance(quote_raw, dict):
        if quote_raw.get("id") or quote_raw.get("text"):
            quoted = (
                parse_fxtwitter_status(quote_raw, depth=depth + 1) if depth < MAX_NESTING else None
            )
        else:
            quoted_unavailable = _text(quote_raw.get("message")) or "quoted tweet unavailable"

    reposted_by_raw = tweet.get("reposted_by")
    reposted_by = None
    if isinstance(reposted_by_raw, dict) and reposted_by_raw.get("screen_name"):
        reposted_by = {
            "id": _text(reposted_by_raw.get("id")),
            "screen_name": _text(reposted_by_raw.get("screen_name")),
            "name": _text(reposted_by_raw.get("name")),
            "url": _text(reposted_by_raw.get("url")),
        }

    replying_to = tweet.get("replying_to")
    reply_status_raw = tweet.get("replying_to_status")
    reply_tweet_id = ""
    reply_user_id = ""
    reply_screen_name = ""
    if isinstance(reply_status_raw, dict):
        reply_tweet_id = _text(reply_status_raw.get("id"))
    elif reply_status_raw:
        reply_tweet_id = _text(reply_status_raw)
    if isinstance(replying_to, dict):
        reply_screen_name = _text(replying_to.get("screen_name"))
        reply_user_id = _text(replying_to.get("id"))
        if not reply_tweet_id:
            reply_tweet_id = _text(replying_to.get("status_id"))
    elif isinstance(replying_to, str):
        reply_screen_name = replying_to
    is_reply = bool(reply_tweet_id or reply_screen_name)

    card_raw = tweet.get("card") if isinstance(tweet.get("card"), dict) else None
    card = None
    if card_raw:
        card = {
            "type": _text(card_raw.get("type") or tweet.get("twitter_card") or tweet.get("embed_card")),
            "title": _text(card_raw.get("title")) or None,
            "description": _text(card_raw.get("description")) or None,
            "url": _text(card_raw.get("url") or card_raw.get("link")) or None,
            "domain": _text(card_raw.get("domain")) or None,
            "image": _text(card_raw.get("image")) or None,
        }

    poll_raw = tweet.get("poll") if isinstance(tweet.get("poll"), dict) else None
    poll = None
    if poll_raw:
        choices = []
        for choice in poll_raw.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            choices.append(
                {
                    "label": _text(choice.get("label")),
                    "count": _int(choice.get("count")),
                    "percentage": _int(choice.get("percentage")),
                }
            )
        poll = {"choices": choices, "ends_at": _text(poll_raw.get("ends_at")) or None}

    created_raw = _text(tweet.get("created_at"))
    screen_name = _text(author.get("screen_name"))
    return {
        "id": tweet_id,
        "url": _text(tweet.get("url")) or f"https://x.com/{screen_name}/status/{tweet_id}",
        "text": text,
        "created_at": to_iso8601(created_raw),
        "created_timestamp": _int(tweet.get("created_timestamp")) or _epoch(created_raw),
        "lang": _text(tweet.get("lang")),
        "author": author,
        "stats": {
            "replies": _int(tweet.get("replies")),
            "retweets": _int(tweet.get("retweets") if tweet.get("retweets") is not None else tweet.get("reposts")),
            "likes": _int(tweet.get("likes")),
            "quotes": _int(tweet.get("quotes")),
            "bookmarks": _int(tweet.get("bookmarks")),
            "views": _int(tweet.get("views")),
        },
        "media": parse_fxtwitter_media(tweet.get("media")),
        "is_retweet": reposted_by is not None,
        "retweeted_by": reposted_by,
        "retweeted_tweet": None,
        "is_quote": quoted is not None or quoted_unavailable is not None,
        "quoted_tweet": quoted,
        "quoted_tweet_id": _text((quoted or {}).get("id")),
        "quoted_tweet_unavailable": quoted_unavailable,
        "is_note_tweet": bool(tweet.get("is_note_tweet")),
        "is_article": article is not None,
        "article": article,
        "is_reply": is_reply,
        "in_reply_to": (
            {
                "tweet_id": reply_tweet_id,
                "user_id": reply_user_id,
                "screen_name": reply_screen_name,
            }
            if is_reply
            else None
        ),
        "conversation_id": _text(tweet.get("conversation_id")),
        "possibly_sensitive": bool(tweet.get("possibly_sensitive")),
        "source": _text(tweet.get("source")) or None,
        "card": card,
        "poll": poll,
    }
