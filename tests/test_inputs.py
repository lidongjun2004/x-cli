"""Input normalisation: tweet ids, status URLs, handles, counts."""

from __future__ import annotations

import pytest

from x_cli import parsers
from x_cli.errors import UsageError


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("20", "20"),
        ("  20  ", "20"),
        ("https://x.com/example_user/status/20", "20"),
        ("https://twitter.com/example_user/statuses/20?s=20", "20"),
        ("https://x.com/i/web/status/1234567890123456789", "1234567890123456789"),
        ("http://mobile.x.com/example_user/status/42", "42"),
        ("x.com/example_user/status/42", "42"),
    ],
)
def test_normalize_tweet_id(value: str, expected: str) -> None:
    assert parsers.normalize_tweet_id(value) == expected


@pytest.mark.parametrize(
    "value",
    ["", "   ", "abc", "20abc", "https://x.com/example_user", "https://x.com/example_user/likes"],
)
def test_normalize_tweet_id_rejects(value: str) -> None:
    with pytest.raises(UsageError):
        parsers.normalize_tweet_id(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("example_user", "example_user"),
        ("@example_user", "example_user"),
        ("  @example_user  ", "example_user"),
        ("https://x.com/example_user", "example_user"),
        ("https://x.com/example_user/", "example_user"),
        ("https://x.com/example_user?lang=en", "example_user"),
        ("https://www.twitter.com/example_user", "example_user"),
        ("x.com/example_user", "example_user"),
    ],
)
def test_normalize_handle(value: str, expected: str) -> None:
    assert parsers.normalize_handle(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "@",
        "https://x.com/home",
        "https://x.com/i/status/20",
        "https://x.com/search?q=abc",
        "has-dash",
        "toolonghandlename123",
        "spaces here",
    ],
)
def test_normalize_handle_rejects(value: str) -> None:
    with pytest.raises(UsageError):
        parsers.normalize_handle(value)


def test_normalize_count() -> None:
    assert parsers.normalize_count("20") == 20
    assert parsers.normalize_count(1) == 1
    assert parsers.normalize_count(200) == 200
    for bad in (0, -1, 201, "abc", None):
        with pytest.raises(UsageError):
            parsers.normalize_count(bad)


def test_to_iso8601() -> None:
    assert parsers.to_iso8601("Wed Oct 10 20:19:24 +0000 2018") == "2018-10-10T20:19:24Z"
    assert parsers.to_iso8601("") == ""
    assert parsers.to_iso8601("not a date") == ""
