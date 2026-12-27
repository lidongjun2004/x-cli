"""Human-readable rendering and the JSON envelope helpers."""

from __future__ import annotations

import json
from typing import Any

STAT_KEYS = ("replies", "retweets", "likes", "quotes", "bookmarks", "views")


def dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def envelope(
    command: str,
    data: dict[str, Any],
    *,
    authenticated: bool,
    source: str,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": True,
        "command": command,
        "authenticated": authenticated,
        "source": source,
        "data": data,
    }
    if warnings:
        payload["warnings"] = warnings
    return payload


def error_envelope(error: dict[str, Any]) -> dict[str, Any]:
    return {"ok": False, "error": error}


def _number(value: Any) -> str:
    return "-" if value is None else str(value)


def format_stats(stats: dict[str, Any] | None) -> str:
    if not stats:
        return ""
    return " · ".join(f"{key} {_number(stats.get(key))}" for key in STAT_KEYS)


def format_media(media: list[dict[str, Any]] | None) -> list[str]:
    lines: list[str] = []
    for item in media or []:
        label = f"[{item.get('type') or 'media'}]"
        duration = item.get("duration_ms")
        if isinstance(duration, int) and duration > 0:
            label += f" {duration / 1000:.1f}s"
        lines.append(f"{label} {item.get('url', '')}")
    return lines


def _tweet_body(tweet: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    text = tweet.get("text") or ""
    if text:
        lines.extend(text.splitlines())
    if tweet.get("is_note_tweet"):
        lines.append("[long-form note tweet]")
    article = tweet.get("article")
    if isinstance(article, dict):
        lines.append(f"[article] {article.get('title', '')}")
    lines.extend(format_media(tweet.get("media")))
    return lines


def format_tweet(tweet: dict[str, Any]) -> list[str]:
    author = tweet.get("author") or {}
    header = f"@{author.get('screen_name') or 'unknown'}"
    if author.get("name"):
        header += f" ({author['name']})"
    if tweet.get("created_at"):
        header += f" · {tweet['created_at']}"
    header += f" · id {tweet.get('id', '')}"
    lines = [header]

    retweeted = tweet.get("retweeted_tweet")
    retweeted_by = tweet.get("retweeted_by")
    if isinstance(retweeted, dict):
        original = retweeted.get("author") or {}
        lines.append(f"RT @{original.get('screen_name', '')}")
        lines.extend(_tweet_body(retweeted))
        stats_source = retweeted
    else:
        if isinstance(retweeted_by, dict):
            lines.append(f"RT @{retweeted_by.get('screen_name', '')}")
        lines.extend(_tweet_body(tweet))
        stats_source = tweet

    quoted = tweet.get("quoted_tweet")
    if isinstance(quoted, dict):
        quoted_author = quoted.get("author") or {}
        first_line = (quoted.get("text") or "").splitlines()
        preview = first_line[0][:120] if first_line else ""
        lines.append(f"QT @{quoted_author.get('screen_name', '')}: {preview}")
    elif tweet.get("quoted_tweet_unavailable"):
        lines.append(f"QT unavailable: {tweet['quoted_tweet_unavailable']}")

    reply = tweet.get("in_reply_to")
    if isinstance(reply, dict) and reply.get("screen_name"):
        lines.append(f"reply to @{reply['screen_name']}")

    stats = format_stats(stats_source.get("stats"))
    if stats:
        lines.append(stats)
    lines.append(f"url {tweet.get('url', '')}")
    return lines


def render_tweets(tweets: list[dict[str, Any]] | None) -> str:
    return "\n\n".join("\n".join(format_tweet(tweet)) for tweet in tweets or [])


def format_user(user: dict[str, Any]) -> list[str]:
    header = f"@{user.get('screen_name', '')}"
    if user.get("name"):
        header += f" ({user['name']})"
    lines = [header]
    if user.get("description"):
        lines.append(str(user["description"]))
    lines.append(
        " · ".join(
            [
                f"followers {_number(user.get('followers_count'))}",
                f"following {_number(user.get('following_count'))}",
                f"tweets {_number(user.get('tweet_count'))}",
                f"media {_number(user.get('media_count'))}",
            ]
        )
    )
    extras = []
    if user.get("location"):
        extras.append(f"location {user['location']}")
    if user.get("website"):
        extras.append(f"website {user['website']}")
    if user.get("verified_type"):
        extras.append(f"verified {user['verified_type']}")
    if user.get("protected"):
        extras.append("protected")
    if extras:
        lines.append(" · ".join(extras))
    lines.append(f"url {user.get('url', '')}")
    return lines


def render_user(user: dict[str, Any], tweets: list[dict[str, Any]] | None = None) -> str:
    blocks = ["\n".join(format_user(user))]
    if tweets:
        blocks.append(render_tweets(tweets))
    return "\n\n".join(blocks)


def render_report(report: dict[str, Any]) -> str:
    """Render a doctor or auth status report as plain text."""
    lines: list[str] = []
    for key in ("version", "config_dir", "authenticated", "ok"):
        if key in report:
            lines.append(f"{key} {report[key]}")
    for check in report.get("checks", []):
        status = "ok" if check.get("ok") else str(check.get("level") or "warning")
        lines.append(f"[{status}] {check.get('name')}: {check.get('detail', '')}")
    for warning in report.get("warnings", []):
        lines.append(f"[warning] {warning}")
    return "\n".join(lines)


def render_steps(steps: list[str]) -> str:
    return "\n".join(f"{index}. {step}" for index, step in enumerate(steps, start=1))
