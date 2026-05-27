# 配置

_[EN](../configuration.md) | 中文_

Playlist Porter 将本地工作流配置和凭据分开。

`cli-config.json` 负责本地路径、工作流身份、平台方向、mock fixture 路径、平台行为标志和
命令默认值。Spotify 和 QQ Music 凭据只从环境读取，因此 secrets 不会进入项目配置。

## 凭据范围

Mock fixture 工作流不需要 Spotify 或 QQ Music 凭据。

Spotify 播放列表读取、Spotify 搜索、播放列表写入和 Liked Songs 写入都需要 OAuth 环境
变量，因为 Spotify 适配器使用经过认证的 Spotipy client。这意味着只要 Spotify 是 source
或 destination platform，`match` 就需要 Spotify 凭据。

当 `cli-config.json` 中启用 `qqmusic.allow_anonymous_read` 时，QQ Music 公共播放列表读取和
目标搜索可以在没有 `QQMUSIC_CREDENTIAL_PATH` 的情况下运行。QQ Music 写入始终需要本地
credential JSON。

## 初始配置

创建本地配置：

```powershell
uv run playlist-porter init-config --path cli-config.json
```

生成的文件包含顶层工作流状态：

- `database_path`：所有命令共享的 SQLite 迁移状态路径。
- `report_output_dir`：生成报告的基础目录。
- `report_format`：`json`、`csv` 或 `both`；缺失或空值默认使用 `json`。
- `run_id`：`review`、`write` 和 `export-report` 使用的迁移运行。成功或暂停的 `match`
  会自动更新该值，以便稍后恢复或复核同一个运行。
- `source_platform` 和 `destination_platform`：整个运行使用的迁移方向。

它还包含平台和命令区块：

- `mock`：fixture 和 mock-write 路径。
- `spotify`：本地 Spotify 行为，例如 token cache 路径和创建播放列表的可见性。
- `qqmusic`：QQ Music adapter 行为标志和 page size。
- `commands.match`：`source_playlist` 和 `restart`。保持 `restart` 为 `false` 可继续已保存
  或暂停的运行；只有在明确想开始新的匹配运行时，才设置为 `true`。
- `commands.write`：`destination_target_type`、`destination_playlist_id` 和
  `create_playlist`。

Config 负责工作流身份和共享状态路径。CLI options 只用于命令选择、日志、配置文件选择、
`init-config` 文件管理和即时 review 操作。

## 环境加载

复制 `.env.example` 到 `.env`，或使用其他本地环境管理工具。CLI 不会自动加载 `.env`；
对于需要环境凭据的本地运行，请使用 `uv run --env-file`：

```powershell
uv run --env-file .env playlist-porter match --config cli-config.json
```

不要将 `.env`、OAuth token caches、QQ Music credential JSON、SQLite 数据库和生成报告提交
到 Git。

## Spotify 设置

创建 Spotify app：

1. 前往 <https://developer.spotify.com/dashboard> 并登录。
2. 创建一个 app，例如命名为 `playlist-transfer-tool`。
3. 添加一个本地 redirect URI，例如 `http://127.0.0.1:8888/callback`。
4. 选择 Web API。
5. 打开已创建的 app，进入 Settings，复制 Client ID，并显示/复制 Client Secret。

设置本地环境值：

```powershell
SPOTIFY_CLIENT_ID=<client-id>
SPOTIFY_CLIENT_SECRET=<client-secret>
SPOTIFY_REDIRECT_URI=http://127.0.0.1:8888/callback
SPOTIFY_SCOPES="playlist-read-private playlist-read-collaborative playlist-modify-private playlist-modify-public"
```

`SPOTIFY_SCOPES` 是可选的。由于 scope values 包含空格，在 `.env` 中请加引号。如果省略，
CLI 会使用默认的 playlist read/write scopes。对于 Spotify Liked Songs 写入，请包含
`user-library-read user-library-modify`。如果你的 token cache 是在添加这些 user-library
scopes 之前创建的，请删除或刷新 cache，并重新授权 Spotify。

第一个需要 OAuth 的 Spotify 命令可能会要求你打开浏览器 URL，并粘贴重定向后的 callback
URL。请粘贴完整 URL，包括 `?code=...` query string。

示例提示和输入形态：

```text
Go to the following URL: https://accounts.spotify.com/authorize?client_id=<client-id>&response_type=code&redirect_uri=http%3A%2F%2F127.0.0.1%3A8888%2Fcallback&scope=<scopes>
Enter the URL you were redirected to: http://127.0.0.1:8888/callback?code=<authorization-code>&state=<state>
```

输入应是批准 Spotify 请求后浏览器地址栏中的本地 callback URL，而不是
`accounts.spotify.com/authorize` URL。

## QQ Music 设置

QQ Music 凭据也只从环境读取：

```powershell
QQMUSIC_CREDENTIAL_PATH=<path-to-local-credential-json>
QQMUSIC_USER_ID=<optional-user-id>
```

`QQMUSIC_CREDENTIAL_PATH` 应指向 `qqmusic_api.Credential` 接受的本地 JSON credential。
`QQMUSIC_USER_ID` 是可选的，只在需要显式账户标识符的本地工作流中使用。

`qqmusic.page_size` 配置控制读取大型 QQ Music songlists 进行 duplicate checks 时每页请求
多少首歌。生成的默认值偏保守；当 QQ Music 接受请求时，像 `1000` 这样的更大值可以减少
大型目标 songlists 的 duplicate-check 延迟。

### 可选 Credential Helper

QQ Music 写入需要本地 session credential。主 CLI 不会自动创建或刷新该 credential。如果
你选择使用 `qqmusic-api-python` 的非官方 QR login flow，本仓库包含一个 helper。请先阅读
helper 的选项：

```powershell
uv run python scripts/create_qqmusic_credential.py --help
```

该 helper：

- 登录前打印风险提示。
- 默认将 QR code image 保存到 `state/` 下。
- 等待 QR confirmation。
- 将 credential JSON 写入 `--output`。
- 除非提供 `--acknowledge-risk`，否则拒绝运行。
- 除非传入 `--force`，否则拒绝覆盖已有 credential file。

命令形态：

```powershell
uv run python scripts/create_qqmusic_credential.py --output <path-to-qqmusic-credential.json> --qr-dir <qr-output-dir> --login-type <qq|wechat|mobile> --timeout-seconds <seconds>
```

`--login-type` 接受 `qq`、`wechat` 或 `mobile`。阅读风险提示并决定继续后，请在命令中加入
必须的 acknowledgement flag。没有该 flag 时，helper 会拒绝运行。

请将生成的 JSON 视为可复用的 QQ Music session credential。任何能读取它的人都可能在
credential 过期或被撤销前以你的 QQ Music session 行事。测试时优先使用专用的低价值
QQ Music 账户，将输出存放在 Git 和同步文件夹之外，并且不要将其粘贴到 issues、logs 或
pull requests 中。

创建文件后，将 `QQMUSIC_CREDENTIAL_PATH` 指向它：

```powershell
QQMUSIC_CREDENTIAL_PATH=<path-to-qqmusic-credential.json>
```
