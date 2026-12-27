"""Command-line interface for x-cli.

Contract: with --json every result, success or failure, is one JSON object on
stdout. Without --json, humans get text on stdout and errors on stderr. Exit
codes come from x_cli.errors.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from x_cli import __version__, browser_login, formatting, parsers
from x_cli.client import (
    ALLOWED_HOSTS,
    ALLOWED_METHODS,
    SOURCE_GRAPHQL,
    SOURCE_PUBLIC,
    HttpTransport,
    XClient,
)
from x_cli.config import (
    FILE_MODE,
    Config,
    ConfigStore,
    atomic_write_json,
    extract_credentials_from_cookies,
    validate_credential,
)
from x_cli.errors import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    AuthRequiredError,
    NotFoundError,
    UsageError,
    XCliError,
)
from x_cli.graphql import OPERATIONS

AUTH_HINT = (
    "Run x-cli auth login, or x-cli auth set --cookie-string '...' as a fallback."
)

GUIDE_STEPS = [
    "Run x-cli auth login: a browser window opens on https://x.com/i/flow/login.",
    "Log in there; x-cli stores auth_token and ct0 automatically.",
    "No browser available? Copy cookies by hand and run x-cli auth set --cookie-string '...'.",
    "Open https://x.com in a desktop browser and log in.",
    "Open developer tools (F12, or Cmd+Option+I on macOS) and select the Network tab.",
    "Reload the page, click any request to x.com, and copy the whole Cookie request header.",
    "Run: x-cli auth set --cookie-string '<paste the Cookie header>'",
    "Check it with: x-cli auth status --verify",
    "Cookies expire; repeat these steps when a command reports AUTH_ERROR.",
]


def _common_options() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Print one JSON object on stdout.",
    )
    common.add_argument(
        "--require-auth",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Never fall back to the public source.",
    )
    return common


def _add_paging(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--count", type=int, default=20, help="How many items to request (1-200).")
    parser.add_argument("--cursor", default="", help="Cursor from a previous run.")


def build_parser() -> argparse.ArgumentParser:
    common = _common_options()
    parser = argparse.ArgumentParser(
        prog="x-cli",
        parents=[common],
        description="Strictly read-only command-line client for X (Twitter).",
    )
    parser.add_argument("--version", action="version", version=f"x-cli {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    doctor = sub.add_parser(
        "doctor", parents=[common], help="Check config, permissions, auth and operation ids."
    )
    doctor.add_argument("--offline", action="store_true", help="Do not touch the network.")
    doctor.add_argument(
        "--refresh-ops", action="store_true", help="Re-discover GraphQL operation ids."
    )

    auth = sub.add_parser(
        "auth", parents=[common], help="Log in with a browser window, or inspect and store cookies."
    )
    auth_sub = auth.add_subparsers(dest="auth_command", metavar="<action>")
    login = auth_sub.add_parser(
        "login",
        parents=[common],
        help="Open a login window and store the cookies it produces.",
    )
    login.add_argument("--browser", default="", help="Path to a Chromium-based browser.")
    login.add_argument(
        "--timeout", type=float, default=browser_login.DEFAULT_TIMEOUT,
        help="Seconds to wait for the login (default 300).",
    )
    login.add_argument(
        "--profile-dir", default="", help="Isolated browser profile directory."
    )
    login.add_argument(
        "--no-verify", action="store_true", help="Skip the account check after storing."
    )
    status = auth_sub.add_parser(
        "status", parents=[common], help="Show credential state without printing secrets."
    )
    status.add_argument("--verify", action="store_true", help="Call X to confirm the cookies work.")
    setter = auth_sub.add_parser(
        "set", parents=[common], help="Store cookies in config.json (mode 0600)."
    )
    setter.add_argument("cookie", nargs="?", default="", help="Whole Cookie header for x.com.")
    setter.add_argument("--cookie-string", default="", help="Same as the positional argument.")
    setter.add_argument("--auth-token", default="", help="auth_token cookie value.")
    setter.add_argument("--ct0", default="", help="ct0 cookie value.")
    auth_sub.add_parser("clear", parents=[common], help="Remove stored cookies.")
    auth_sub.add_parser("guide", parents=[common], help="Explain how to copy cookies.")

    timeline = sub.add_parser("timeline", parents=[common], help="Home timeline (needs cookies).")
    timeline.add_argument("--tab", choices=("for-you", "following"), default="for-you")
    _add_paging(timeline)

    user = sub.add_parser("user", parents=[common], help="Profile, plus tweets when authenticated.")
    user.add_argument("handle")
    user.add_argument("--no-tweets", action="store_true", help="Skip the recent tweets.")
    _add_paging(user)

    search = sub.add_parser("search", parents=[common], help="Search (needs cookies).")
    search.add_argument("query")
    search.add_argument("--product", choices=("Top", "Latest", "Media"), default="Top")
    _add_paging(search)

    bookmarks = sub.add_parser("bookmarks", parents=[common], help="Bookmarks (needs cookies).")
    _add_paging(bookmarks)

    tweet = sub.add_parser("tweet", parents=[common], help="One tweet or thread by id or URL.")
    tweet.add_argument("target")
    _add_paging(tweet)

    return parser


# -- helpers -------------------------------------------------------------
def _load() -> tuple[ConfigStore, Config, list[str]]:
    store = ConfigStore()
    config, warnings = store.load()
    return store, config, warnings


def _client(args: argparse.Namespace, store: ConfigStore, config: Config, *, refresh_ops: bool = False) -> XClient:
    return XClient(
        config,
        store,
        require_auth=bool(getattr(args, "require_auth", False)),
        refresh_ops=refresh_ops,
    )


def _checks(store: ConfigStore) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for check in store.permission_checks():
        actual = check["actual"] or "absent"
        checks.append(
            {
                "name": f"{check['kind']} mode",
                "ok": bool(check["ok"]),
                "level": "info" if check["ok"] else "warning",
                "detail": f"{check['path']} is {actual}, expected {check['expected']}",
            }
        )
    return checks


def _add_check(
    checks: list[dict[str, Any]], name: str, ok: bool, detail: str, level: str = "warning"
) -> None:
    checks.append({"name": name, "ok": ok, "level": "info" if ok else level, "detail": detail})


def _require_auth_fallback(client: XClient, command: str) -> None:
    if client.require_auth:
        raise AuthRequiredError(
            f"{command} needs cookies because --require-auth was passed.", hint=AUTH_HINT
        )


# -- commands ------------------------------------------------------------
def _cmd_doctor(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    store, config, warnings = _load()
    offline = bool(args.offline)
    checks = _checks(store)
    _add_check(
        checks,
        "credentials",
        config.has_credentials,
        "cookies configured" if config.has_credentials else "no cookies; timeline, search and bookmarks are unavailable",
    )

    client = XClient(
        config,
        store,
        transport=HttpTransport(proxy=config.proxy),
        require_auth=bool(getattr(args, "require_auth", False)),
        refresh_ops=bool(args.refresh_ops),
    )
    auth: dict[str, Any] = {
        "checked": False,
        "authenticated": None,
        "screen_name": "",
        "error": None,
    }

    if offline:
        cached = store.read_cache()
        bearer = {
            "available": bool(config.bearer_token or cached.get("bearer_token")),
            "source": (
                config.sources.get("bearer_token", "config")
                if config.bearer_token
                else ("cache" if cached.get("bearer_token") else "unavailable")
            ),
        }
        _add_check(checks, "network", True, "skipped (--offline)")
    else:
        try:
            client.registry.bearer_token()
            bearer = client.registry.status()["bearer_token"]
            _add_check(checks, "bearer token", True, f"available ({bearer['source']})")
        except XCliError as exc:
            bearer = {"available": False, "source": "unavailable"}
            _add_check(checks, "bearer token", False, str(exc))
        if args.refresh_ops and config.has_credentials:
            try:
                client.registry.discover_query_ids()
            except XCliError as exc:
                _add_check(checks, "operation ids", False, str(exc))

    known = client.registry.load_known_query_ids()
    missing = [operation for operation in OPERATIONS if operation not in known]
    _add_check(
        checks,
        "operation ids",
        not missing,
        f"{len(known)}/{len(OPERATIONS)} resolved"
        + (f"; missing {', '.join(missing)}" if missing else ""),
    )

    if not offline and config.has_credentials:
        try:
            info = client.verify_auth()
            auth = {
                "checked": True,
                "authenticated": True,
                "screen_name": info["screen_name"],
                "error": None,
            }
            _add_check(checks, "auth", True, f"verified as @{info['screen_name'] or 'unknown'}")
        except XCliError as exc:
            auth = {"checked": True, "authenticated": False, "screen_name": "", "error": exc.to_dict()}
            _add_check(checks, "auth", False, str(exc), level="error")
    elif not offline:
        _add_check(checks, "auth", False, "not checked: no cookies configured")

    status = client.registry.status()
    report: dict[str, Any] = {
        "ok": not any(check["level"] == "error" for check in checks),
        "command": "doctor",
        "version": __version__,
        "config_dir": str(store.config_dir),
        "config_file": str(store.config_file),
        "cache_file": str(store.cache_file),
        "permissions": store.permission_checks(),
        "credentials": {"configured": config.has_credentials, "sources": dict(config.sources)},
        "authenticated": bool(auth["authenticated"]),
        "auth": auth,
        "bearer_token": bearer,
        "query_ids": status["query_ids"],
        "operations": list(OPERATIONS),
        "bundle_urls": status["bundle_urls"],
        "read_only": {"methods": sorted(ALLOWED_METHODS), "hosts": sorted(ALLOWED_HOSTS)},
        "network": {"checked": not offline},
        "checks": checks,
        "warnings": warnings,
    }
    return report, formatting.render_report(report)


def _cmd_auth_status(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    store, config, warnings = _load()
    checks = _checks(store)
    _add_check(
        checks,
        "credentials",
        config.has_credentials,
        "cookies configured" if config.has_credentials else "no cookies configured",
    )
    payload: dict[str, Any] = {
        "ok": True,
        "command": "auth status",
        "config_dir": str(store.config_dir),
        "config_file": str(store.config_file),
        "permissions": store.permission_checks(),
        "credentials": {
            "auth_token": {
                "configured": bool(config.auth_token),
                "source": config.sources.get("auth_token", "none"),
            },
            "ct0": {"configured": bool(config.ct0), "source": config.sources.get("ct0", "none")},
        },
        "authenticated": config.has_credentials,
        "checks": checks,
        "warnings": warnings,
    }
    if args.verify:
        client = _client(args, store, config)
        try:
            info = client.verify_auth()
            payload["verify"] = {
                "ok": True,
                "screen_name": info["screen_name"],
                "language": info["language"],
                "time_zone": info["time_zone"],
            }
            payload["authenticated"] = True
            _add_check(checks, "verify", True, f"verified as @{info['screen_name'] or 'unknown'}")
        except XCliError as exc:
            payload["verify"] = {"ok": False, "error": exc.to_dict()}
            payload["ok"] = False
            _add_check(checks, "verify", False, str(exc), level="error")
    return payload, formatting.render_report(payload)


def _cmd_auth_set(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    store, _config, warnings = _load()
    raw = (args.cookie or "").strip() or (args.cookie_string or "").strip()
    if raw and (args.auth_token or args.ct0):
        raise UsageError("Pass either a cookie string or --auth-token with --ct0, not both.")
    if raw:
        auth_token, ct0 = extract_credentials_from_cookies(raw)
    else:
        if not (args.auth_token and args.ct0):
            raise UsageError("Provide a cookie string, or both --auth-token and --ct0.")
        auth_token = validate_credential("auth_token", args.auth_token)
        ct0 = validate_credential("ct0", args.ct0)

    payload = store.read_config()
    payload["version"] = 1
    payload["auth_token"] = auth_token
    payload["ct0"] = ct0
    store.ensure_dir()
    atomic_write_json(store.config_file, payload, mode=FILE_MODE)
    result: dict[str, Any] = {
        "ok": True,
        "command": "auth set",
        "saved": str(store.config_file),
        "authenticated": True,
        "permissions": store.permission_checks(),
        "warnings": warnings,
    }
    return result, f"saved cookies to {store.config_file}"


def _cmd_auth_clear(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    store = ConfigStore()
    removed = store.clear_credentials()
    result: dict[str, Any] = {
        "ok": True,
        "command": "auth clear",
        "removed": removed,
        "config_file": str(store.config_file),
        "permissions": store.permission_checks(),
    }
    return result, "removed stored cookies" if removed else "no stored cookies"


def _cmd_auth_guide(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    result: dict[str, Any] = {
        "ok": True,
        "command": "auth guide",
        "steps": GUIDE_STEPS,
        "note": "x-cli only reads; it never posts, likes, follows or deletes.",
    }
    return result, formatting.render_steps(GUIDE_STEPS)


def _render_login(result: dict[str, Any]) -> str:
    verify = result["verify"]
    lines = [
        f"browser {result['browser']['path']}",
        f"profile {result['profile_dir']}",
        "cookies " + " ".join(f"{name}={value}" for name, value in result["cookies"].items()),
        f"saved {result['saved']}",
        f"query ids refreshed={result['query_ids']['refreshed']} "
        f"resolved={result['query_ids']['resolved']}",
        f"browser closed={result['browser']['closed']}",
    ]
    if verify["checked"]:
        suffix = f" as @{verify['screen_name']}" if verify["screen_name"] else ""
        lines.append(f"verify ok={verify['ok']}{suffix}")
    else:
        lines.append("verify skipped")
    for check in result["permissions"]:
        if not check["ok"]:
            lines.append(
                f"[warning] {check['kind']} {check['path']} has mode "
                f"{check['actual']}, expected {check['expected']}"
            )
    for warning in result["warnings"]:
        lines.append(f"[warning] {warning}")
    return "\n".join(lines)


def _cmd_auth_login(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    def emit(message: str) -> None:
        print(f"[x-cli] {message}", file=sys.stderr)

    result = browser_login.browser_login(
        browser=args.browser,
        timeout=args.timeout,
        profile_dir=args.profile_dir,
        verify=not args.no_verify,
        on_event=emit,
    )
    return result, _render_login(result)


def _cmd_auth(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    action = getattr(args, "auth_command", None)
    if action == "login":
        return _cmd_auth_login(args)
    if action == "status":
        return _cmd_auth_status(args)
    if action == "set":
        return _cmd_auth_set(args)
    if action == "clear":
        return _cmd_auth_clear(args)
    if action == "guide":
        return _cmd_auth_guide(args)
    raise UsageError("auth needs an action: login, status, set, clear or guide.")


def _cmd_timeline(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    store, config, _warnings = _load()
    client = _client(args, store, config)
    client.require_credentials("timeline")
    count = parsers.normalize_count(args.count)
    result = client.home_timeline(tab=args.tab, count=count, cursor=args.cursor)
    payload = formatting.envelope(
        "timeline",
        result,
        authenticated=True,
        source=SOURCE_GRAPHQL,
        warnings=result.get("warnings"),
    )
    return payload, formatting.render_tweets(result["tweets"]) or "no tweets"


def _cmd_user(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    store, config, _warnings = _load()
    handle = parsers.normalize_handle(args.handle)
    count = parsers.normalize_count(args.count)
    client = _client(args, store, config)

    if client.authenticated:
        profile = client.user_by_screen_name(handle)
        tweets: dict[str, Any] = {"tweets": [], "cursors": {}, "next_cursor": ""}
        if not args.no_tweets:
            tweets = client.user_tweets(profile["user"]["id"], count=count, cursor=args.cursor)
        data = {
            "user": profile["user"],
            "tweets": tweets["tweets"],
            "cursors": tweets.get("cursors", {}),
            "next_cursor": tweets.get("next_cursor", ""),
        }
        payload = formatting.envelope(
            "user", data, authenticated=True, source=SOURCE_GRAPHQL, warnings=profile.get("warnings")
        )
        return payload, formatting.render_user(data["user"], data["tweets"])

    _require_auth_fallback(client, "user")
    user = client.public_user(handle)
    data = {
        "user": user,
        "tweets": [],
        "cursors": {},
        "next_cursor": "",
        "note": "Unauthenticated: recent tweets need cookies.",
    }
    payload = formatting.envelope("user", data, authenticated=False, source=SOURCE_PUBLIC)
    return payload, formatting.render_user(user)


def _cmd_search(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    store, config, _warnings = _load()
    query = (args.query or "").strip()
    if not query:
        raise UsageError("Search query must not be empty.")
    client = _client(args, store, config)
    client.require_credentials("search")
    count = parsers.normalize_count(args.count)
    result = client.search(query, product=args.product, count=count, cursor=args.cursor)
    data = {
        "query": query,
        "product": args.product,
        "tweets": result["tweets"],
        "users": result["users"],
        "cursors": result["cursors"],
        "next_cursor": result["next_cursor"],
    }
    payload = formatting.envelope(
        "search", data, authenticated=True, source=SOURCE_GRAPHQL, warnings=result.get("warnings")
    )
    blocks = [formatting.render_tweets(data["tweets"])]
    if data["users"]:
        blocks.append("\n\n".join("\n".join(formatting.format_user(user)) for user in data["users"]))
    return payload, "\n\n".join(block for block in blocks if block) or "no results"


def _cmd_bookmarks(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    store, config, _warnings = _load()
    client = _client(args, store, config)
    client.require_credentials("bookmarks")
    count = parsers.normalize_count(args.count)
    result = client.bookmarks(count=count, cursor=args.cursor)
    payload = formatting.envelope(
        "bookmarks",
        result,
        authenticated=True,
        source=SOURCE_GRAPHQL,
        warnings=result.get("warnings"),
    )
    return payload, formatting.render_tweets(result["tweets"]) or "no bookmarks"


def _cmd_tweet(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    store, config, _warnings = _load()
    tweet_id = parsers.normalize_tweet_id(args.target)
    count = parsers.normalize_count(args.count)
    client = _client(args, store, config)

    if client.authenticated:
        result = client.tweet_detail(tweet_id, count=count, cursor=args.cursor)
        tweets = result["tweets"]
        focal = (
            result.get("focal_tweet")
            or parsers.find_tweet(tweets, tweet_id)
            or (tweets[0] if tweets else None)
        )
        if focal is None:
            raise NotFoundError(f"Tweet not found: {tweet_id}", details={"tweet_id": tweet_id})
        data = {
            "tweet": focal,
            "thread": tweets,
            "focal_tweet_id": tweet_id,
            "cursors": result["cursors"],
            "next_cursor": result["next_cursor"],
        }
        payload = formatting.envelope(
            "tweet", data, authenticated=True, source=SOURCE_GRAPHQL, warnings=result.get("warnings")
        )
        return payload, formatting.render_tweets(tweets)

    _require_auth_fallback(client, "tweet")
    tweet = client.public_tweet(tweet_id)
    data = {
        "tweet": tweet,
        "thread": [tweet],
        "focal_tweet_id": tweet_id,
        "cursors": {},
        "next_cursor": "",
    }
    payload = formatting.envelope("tweet", data, authenticated=False, source=SOURCE_PUBLIC)
    return payload, formatting.render_tweets([tweet])


_HANDLERS = {
    "auth": _cmd_auth,
    "bookmarks": _cmd_bookmarks,
    "doctor": _cmd_doctor,
    "search": _cmd_search,
    "timeline": _cmd_timeline,
    "tweet": _cmd_tweet,
    "user": _cmd_user,
}


def _fail(error: XCliError, json_mode: bool) -> int:
    if json_mode:
        print(formatting.dumps(formatting.error_envelope(error.to_dict())))
    else:
        print(f"error [{error.code}]: {error}", file=sys.stderr)
        if error.hint:
            print(f"hint: {error.hint}", file=sys.stderr)
    return error.exit_code


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in raw_args
    parser = build_parser()
    try:
        args = parser.parse_args(raw_args)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_USAGE
        if code != EXIT_OK and json_mode:
            print(
                formatting.dumps(
                    formatting.error_envelope(
                        {"code": "USAGE_ERROR", "message": "Invalid command line."}
                    )
                )
            )
        return code

    command = getattr(args, "command", None)
    handler = _HANDLERS.get(command or "")
    if handler is None:
        if json_mode:
            print(
                formatting.dumps(
                    formatting.error_envelope(
                        {"code": "USAGE_ERROR", "message": "No command given."}
                    )
                )
            )
        else:
            parser.print_help(sys.stderr)
        return EXIT_USAGE

    try:
        payload, text = handler(args)
    except XCliError as exc:
        return _fail(exc, json_mode)
    except KeyboardInterrupt:
        return _fail(XCliError("Interrupted."), json_mode)
    except Exception as exc:  # defensive: never leak a traceback to stdout
        return _fail(XCliError(f"Unexpected failure: {exc}", code="INTERNAL_ERROR"), json_mode)

    if json_mode:
        print(formatting.dumps(payload))
    else:
        print(text)
    return EXIT_OK if payload.get("ok", True) else EXIT_ERROR
