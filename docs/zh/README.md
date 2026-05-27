# Playlist Transfer Tool

_[EN](../../README.md) | 中文_

Playlist Transfer Tool 是一个 CLI 优先的 Python 包，用于在 Spotify 和 QQ Music
之间进行单向播放列表迁移。它会读取源播放列表，搜索目标曲库，对以元数据为主的候选项
评分，让你复核不确定的匹配，写入已批准的匹配，并导出报告以便后续审计。

本项目专注于个人播放列表迁移。它不是持续同步服务、曲库抓取工具、托管 SaaS 或商业
分发产品。

## 当前状态

CLI 当前支持：

- Spotify -> QQ Music、QQ Music -> Spotify，以及无需凭据的 mock 工作流。
- 在服务提供方支持时，写入播放列表和类似“喜欢的歌曲”的目标。
- 使用 SQLite 保存迁移状态，支持可恢复的匹配、复核、写入和报告。
- 大型播放列表的增量匹配；遇到服务提供方冷却或搜索预算暂停时，可以稍后恢复。
- 通过 Spotipy 使用 Spotify OAuth。
- 通过非官方 `qqmusic-api-python` 包访问 QQ Music。

QQ Music 集成依赖逆向工程 API，QQ Music 行为变化时可能失效。请只将本工具用于你有权
访问的账户和播放列表。

## 要求

- Python 3.12
- `uv`
- 当 Spotify 作为源、目标或写入目标时，需要 Spotify developer credentials
- QQ Music 写入需要 QQ Music credential JSON

当配置允许时，QQ Music 公共读取和目标搜索可以匿名运行，但写入需要本地 credential
JSON。

安装依赖：

```powershell
uv sync
```

验证 CLI：

```powershell
uv run playlist-porter --version
```

## 快速开始

创建本地配置：

```powershell
uv run playlist-porter init-config --path cli-config.json
```

编辑 `cli-config.json`，设置迁移方向、源播放列表、数据库路径、报告输出目录和写入目标。
凭据从进程环境读取，而不是从 `cli-config.json` 读取。

运行常规生命周期：

```powershell
uv run --env-file .env playlist-porter match --config cli-config.json
uv run playlist-porter review --config cli-config.json
uv run --env-file .env playlist-porter write --config cli-config.json
uv run playlist-porter export-report --config cli-config.json
```

如果命令不需要 Spotify 或 QQ Music 写入凭据，可以省略 `--env-file .env`。

## 工作流

Spotify、QQ Music 和 mock fixture 运行都使用相同的命令顺序：

1. `match`：读取源播放列表，搜索目标曲库，对候选项评分，持久化决策，并导出报告。
2. `review`：接受或拒绝持久化运行中的不确定匹配。
3. `write`：将已批准的匹配写入目标。
4. `export-report`：为已有运行重新生成报告。

`match` 启动后，CLI 会把解析出的 run ID 写回配置文件顶层的 `run_id`。后续命令会自动
使用该 run ID。

对于大型实时匹配，恢复暂停的运行时请让 `commands.match.restart` 保持为 `false`。下一次
调用会跳过已持久化的决策、复用已缓存的目标搜索，并继续处理剩余曲目。只有在明确想要
开始新的匹配运行时，才将 `restart` 设置为 `true`。

## 报告和本地状态

CLI 会将迁移状态保存在 `database_path` 指定的 SQLite 数据库中，并将报告写到
`report_output_dir/<short-run-id>/` 下。

常见生成报告包括：

- `summary-<HHMMSS>-<command>.<ext>`
- `unavailable-<HHMMSS>-<command>.<ext>`

不要提交 OAuth token、QQ Music cookie、credential JSON、SQLite 数据库、token cache、
生成的报告或本地日志。

## 重新指定目标和重试工具

当一个运行已经完成匹配和复核，但已批准的匹配需要写入不同目标时，使用
`scripts/clone_run_for_write_target.py`。该脚本只离线工作：它会把本地持久化的
match/review 状态克隆到新的运行中，写出克隆后的配置，并把服务提供方验证和写入留给
常规 `write` 命令处理。

只有在为同一运行和同一目标重试写入时，才使用 `scripts/reset_write_status.py`。它会清除
本地写入恢复标记，并默认先创建数据库备份。

查看 [docs/zh/playlist-workflow.md](playlist-workflow.md)，了解详细命令示例、播放列表标识符
支持、写入目标、暂停/恢复行为以及这两个工具脚本。

## 配置和凭据

查看 [docs/zh/configuration.md](configuration.md)，了解 Spotify Developer Dashboard 设置、
`.env` 值、Spotify token cache 行为、QQ Music credential 设置，以及可选的 QQ Music
credential helper。

初始配置负责工作流身份和路径：

- `database_path`
- `report_output_dir`
- `report_format`
- `run_id`
- `source_platform`
- `destination_platform`
- `commands.match`
- `commands.write`

CLI flags 只用于命令选择、配置文件选择、日志、`init-config` 文件管理和即时 review
操作。

## 开发

打开 PR 前运行 lint 和测试：

```powershell
uv run ruff check .
uv run pytest
```

快速的隔离测试位于 `tests/unit/`；确定性的本地多组件测试位于 `tests/integration/`。默认
测试不应需要 live Spotify 或 QQ Music 访问。

查看 [DEVELOPMENT.md](../../DEVELOPMENT.md) 了解开发命令和 fixture 指南。查看
[docs/zh/troubleshooting.md](troubleshooting.md) 了解常见 OAuth、credential、cooldown 和匹配
问题。

## 未来路线图

未来开发方向包括：

- **Web dashboard:** 在 CLI 工作流保持稳定后，探索一个本地 UI，用于更方便地处理大型
  播放列表复核、迁移进度、报告和工作流体验。
- **AI-assisted matching:** 探索可选的辅助能力，用于改进困难匹配场景，尤其是 artist-name
  aliases（艺人名称别名）、track-title aliases（曲名别名）、transliterations（转写）、
  remixes、live versions、covers 和 near-identical candidates（几乎相同的候选项）。
  Metadata-first matching 仍然是默认方式。

更小的修复和后续任务会在 GitHub issue panel 中跟踪。

## 许可证

本项目使用 GPL-3.0-or-later 许可证。QQ Music 支持依赖 GPL 兼容的依赖项，因此任何再分发
都需要关注源码可用性和 GPL 义务。
