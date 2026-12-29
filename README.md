> ⚠️ **Archived / 已迁移**：本仓库已合并入统一 Monorepo [**lidongjun2004/ldj-cli**](https://github.com/lidongjun2004/ldj-cli)（子目录 [`x-cli/`](https://github.com/lidongjun2004/ldj-cli/tree/main/x-cli)），后续维护、Bug 修复与新版本均在 `ldj-cli` 中进行。

# x-cli

X（Twitter）只读命令行客户端：时间线、搜索、书签、用户资料、单条推文与线程。输出既适合人读，也适合 Agent 解析（`--json`）。

- 只发 GET 请求，不发推、不点赞、不关注、不删除。
- 已配置 Cookie 时走 X 的 Web GraphQL 接口。
- 未配置 Cookie 时，`tweet` 和 `user` 回退到公开源 `api.fxtwitter.com`（第三方服务），输出里标注 `"authenticated": false, "source": "fxtwitter_public"`。
- 零第三方依赖，只用 Python 标准库（`auth login` 的 WebSocket 与 DevTools 客户端也是纯标准库）。

## 安装

```bash
uv sync --group dev
uv run x-cli --version
```

需要 Python 3.11 及以上。

## 认证

时间线、搜索、书签必须带 Cookie；单条推文和用户资料可以免登。

### 推荐：浏览器弹窗登录

```bash
uv run x-cli auth login
```

一条命令完成登录，不用按 F12 抄 Cookie：

1. x-cli 在本机找一个 Chromium 系浏览器（Chrome / Edge / Brave / Chromium），用**独立隔离的 profile** 打开可见窗口访问 `https://x.com/i/flow/login`。它不会碰你日常用的浏览器会话。
2. 你在窗口里正常登录，密码、验证码、两步验证都由浏览器自己处理。
3. x-cli 通过本机 `127.0.0.1` 上的 DevTools 协议轮询 Cookie；一旦 `auth_token` 和 `ct0` 同时出现，就原子写入 `~/.config/x-cli/config.json`（目录 0700、文件 0600），顺手刷新一次 GraphQL `queryId` 缓存，然后关掉这个临时窗口。
4. 最后自动做一次只读账号校验。输出里只有布尔值和状态，不打印任何 Cookie 明文。

| 参数 | 作用 |
| --- | --- |
| `--browser PATH` | 指定浏览器可执行文件，也可用环境变量 `X_CLI_BROWSER` |
| `--timeout SEC` | 等待登录的秒数，默认 300 |
| `--profile-dir DIR` | 隔离 profile 目录，默认 `~/.config/x-cli/browser-profile` |
| `--no-verify` | 存完 Cookie 后不做账号连通校验 |
| `--json` | 输出一行 JSON 结果 |

找不到浏览器时返回 `BROWSER_NOT_FOUND`（退出码 11），等待超时时返回 `LOGIN_TIMEOUT`（退出码 12）；两种情况都可以改用下面的手动方式。

### 高级方式：手动导入 Cookie

1. 桌面浏览器登录 https://x.com 。
2. 打开开发者工具（F12，macOS 用 Cmd+Option+I），切到 Network 面板。
3. 刷新页面，点任意一条发往 x.com 的请求，复制整条 `Cookie` 请求头。
4. 写入本地配置：

```bash
uv run x-cli auth set --cookie-string '<粘贴整条 Cookie 头>'
uv run x-cli auth status --verify
```

也可以分开给：`uv run x-cli auth set --auth-token <值> --ct0 <值>`。

凭证保存在 `~/.config/x-cli/config.json`，目录权限 0700、文件权限 0600，写入是原子的。可以用环境变量覆盖：

| 变量 | 作用 |
| --- | --- |
| `X_CLI_CONFIG_DIR` | 配置目录 |
| `X_CLI_BROWSER` | `auth login` 使用的浏览器可执行文件 |
| `X_CLI_AUTH_TOKEN` | auth_token Cookie |
| `X_CLI_CT0` | ct0 Cookie |
| `X_CLI_BEARER_TOKEN` | 直接指定 Bearer，不再动态提取 |
| `X_CLI_PROXY` | HTTP(S) 代理 |

`uv run x-cli auth clear` 删除已存 Cookie，`uv run x-cli auth guide` 重新看步骤。

## 命令

| 命令 | 说明 | 需要 Cookie |
| --- | --- | --- |
| `doctor [--offline] [--refresh-ops]` | 检查配置、文件权限、认证状态、Bearer 与 queryId | 否 |
| `auth login [--browser PATH] [--timeout SEC] [--profile-dir DIR] [--no-verify]` | 浏览器弹窗登录并保存 Cookie | 否 |
| `auth status [--verify] \| set \| clear \| guide` | 凭证查看与手动管理 | 否 |
| `timeline [--tab following\|for-you]` | 首页时间线 | 是 |
| `user <handle> [--no-tweets]` | 用户资料；已登时附带最近推文 | 资料否，推文是 |
| `search <query> [--product Top\|Latest\|Media]` | 搜索 | 是 |
| `bookmarks` | 书签 | 是 |
| `tweet <id 或 URL>` | 单条推文或线程 | 否 |

通用选项：

- `--json`：输出一行 JSON 对象。放在子命令前后都可以，例如 `x-cli --json timeline` 和 `x-cli timeline --json` 等价。
- `--count N`（1-200，默认 20）与 `--cursor C`：分页，游标取自上一次输出的 `data.next_cursor`。
- `--require-auth`：禁用公开源回退，缺 Cookie 时直接报 `AUTH_REQUIRED`。

## 输出契约

成功（stdout，退出码 0）：

```json
{"ok": true, "command": "tweet", "authenticated": false, "source": "fxtwitter_public", "data": {"tweet": {}, "thread": []}}
```

失败（`--json` 时写到 stdout，退出码非 0）：

```json
{"ok": false, "error": {"code": "AUTH_REQUIRED", "message": "...", "hint": "..."}}
```

不带 `--json` 时，成功写 stdout，失败写 stderr。

| 退出码 | 含义 | `error.code` |
| --- | --- | --- |
| 0 | 成功 | - |
| 1 | 一般错误 | `X_CLI_ERROR` |
| 2 | 命令行用法错误 | `USAGE_ERROR` |
| 3 | 缺 Cookie | `AUTH_REQUIRED` |
| 4 | Cookie 被拒绝 | `AUTH_ERROR` |
| 5 | 配置错误 | `CONFIG_ERROR` |
| 6 | 网络错误 | `NETWORK_ERROR` |
| 7 | X 接口错误 | `API_ERROR` |
| 8 | queryId 不可用 | `OPS_UNAVAILABLE` |
| 9 | 推文或用户不存在 | `NOT_FOUND` |
| 10 | 公开源失败 | `PUBLIC_SOURCE_ERROR` |
| 11 | 找不到 Chromium 系浏览器 | `BROWSER_NOT_FOUND` |
| 12 | 等待登录超时 | `LOGIN_TIMEOUT` |
| 13 | 浏览器或 DevTools 连接失败 | `BROWSER_ERROR`、`WEBSOCKET_ERROR`、`CDP_ERROR`、`DEVTOOLS_ERROR` |

## 数据形状

两种来源归一化成同一套字段，`data.tweets[]`、`data.tweet`、`data.thread[]` 通用。

推文：`id`、`url`、`text`、`created_at`（UTC ISO 8601）、`created_timestamp`、`lang`、`author`、`stats{replies,retweets,likes,quotes,bookmarks,views}`、`media[]`、`is_retweet`、`retweeted_by`、`retweeted_tweet`、`is_quote`、`quoted_tweet`、`quoted_tweet_id`、`quoted_tweet_unavailable`、`is_note_tweet`、`is_article`、`article`、`is_reply`、`in_reply_to`、`conversation_id`、`possibly_sensitive`、`source`、`card`、`poll`。

用户：`id`、`screen_name`、`name`、`description`、`url`、`followers_count`、`following_count`、`tweet_count`、`media_count`、`likes_count`、`listed_count`、`is_blue_verified`、`verified_type`、`protected`、`location`、`created_at`、`profile_image_url`、`banner_url`、`website`。

媒体项：`type`、`id`、`url`、`thumbnail_url`、`width`、`height`、`alt_text`、`duration_ms`、`variants[]`。

## Bearer 与 queryId

- Bearer token 从 x.com 登出页 HTML 的内联脚本里动态提取，缓存在 `cache.json`（0600）24 小时。代码里没有硬编码 token。
- GraphQL 的 `queryId` 从登录后页面引用的 JS bundle 里提取，同样缓存 24 小时；登录页才带这些 bundle，所以未登录时无法发现。
- 覆盖方式：`config.json` 里写 `"query_ids": {"UserTweets": "..."}`，或跑 `uv run x-cli doctor --refresh-ops`。
- 缺 Cookie 时，需要 queryId 的命令返回 `AUTH_REQUIRED`；有 Cookie 但没找到 operation 时返回 `OPS_UNAVAILABLE`。

## 只读保证

传输层只接受 GET；非 https、主机不在白名单（`x.com`、`api.fxtwitter.com`）的请求直接拒绝。

## 限制

- 公开源是第三方服务，可能限流或改字段；`--require-auth` 可以完全不用它。
- 未登录时 `user` 只有资料，没有最近推文。
- GraphQL 返回的投票卡片未解析；公开源返回的 `poll` 会归一化。
- 公开源请求必须带浏览器 User-Agent，否则用户接口会返回 404。

## 开发

```bash
uv sync --group dev
uv run ruff check .
uv run pytest
```

## 许可

MIT，见 `LICENSE`。
