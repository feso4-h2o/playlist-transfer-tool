# 播放列表工作流

_[EN](../playlist-workflow.md) | 中文_

Playlist Porter 对真实平台和 mock fixture 运行使用相同生命周期：

1. `match`：读取源播放列表，搜索目标曲库，对候选项评分，持久化决策，导出报告，并将
   run ID 保存到配置。
2. `review`：接受或拒绝已持久化运行中的不确定匹配。
3. `write`：将该运行中已批准的匹配写入目标。
4. `export-report`：在需要时重新生成持久化报告。

下面的 JSON 示例展示了运行 `init-config` 后需要编辑的相关 `cli-config.json` 区块；它们不
是完整的替代配置文件。

## Spotify 到 QQ Music

配置共享工作流状态和命令默认值：

```json
{
  "database_path": "state/playlist-porter.sqlite",
  "report_output_dir": "reports/s-q",
  "report_format": "json",
  "run_id": "",
  "source_platform": "spotify",
  "destination_platform": "qqmusic",
  "commands": {
    "match": {
      "source_playlist": "<spotify-playlist-id-or-url>",
      "restart": true
    },
    "write": {
      "destination_target_type": "playlist",
      "destination_playlist_id": "",
      "create_playlist": "Spotify Copy"
    }
  }
}
```

然后使用该配置运行每个步骤：

```powershell
uv run --env-file .env playlist-porter match --config cli-config.json
uv run playlist-porter review --config cli-config.json
uv run --env-file .env playlist-porter write --config cli-config.json
uv run playlist-porter export-report --config cli-config.json
```

`match` 成功后，顶层 `run_id` 会在 `cli-config.json` 中更新。后续步骤会自动使用该值。将
`commands.write.create_playlist` 替换为 `commands.write.destination_playlist_id`，即可追加
到已有 QQ Music songlist，而不是创建新 songlist。

## QQ Music 到 Spotify

配置共享工作流状态和命令默认值：

```json
{
  "database_path": "state/playlist-porter.sqlite",
  "report_output_dir": "reports/q-s",
  "report_format": "json",
  "run_id": "",
  "source_platform": "qqmusic",
  "destination_platform": "spotify",
  "commands": {
    "match": {
      "source_playlist": "<qqmusic-songlist-id-or-url>",
      "restart": true
    },
    "write": {
      "destination_target_type": "playlist",
      "destination_playlist_id": "",
      "create_playlist": "QQ Music Copy"
    }
  }
}
```

然后使用该配置运行每个步骤：

```powershell
uv run --env-file .env playlist-porter match --config cli-config.json
uv run playlist-porter review --config cli-config.json
uv run --env-file .env playlist-porter write --config cli-config.json
uv run playlist-porter export-report --config cli-config.json
```

`match` 成功后，顶层 `run_id` 会在 `cli-config.json` 中更新。后续步骤会自动使用该值。将
`commands.write.create_playlist` 替换为 `commands.write.destination_playlist_id`，即可追加
到已有 Spotify playlist，而不是创建新 playlist。

## Mock Fixture 工作流

仓库包含无需凭据的 fixtures，因此一个 checkout 可以在没有外部服务的情况下运行工作流：

```powershell
uv run playlist-porter init-config --path cli-config.json
```

然后配置 mock source playlist 和可选 write target：

```json
{
  "database_path": "state/playlist-porter.sqlite",
  "report_output_dir": "reports/mock",
  "report_format": "json",
  "run_id": "",
  "source_platform": "mock",
  "destination_platform": "mock",
  "mock": {
    "source_playlists_path": "fixtures/mock-playlists.json",
    "destination_catalog_path": "fixtures/mock-catalog.json",
    "writes_path": "state/mock-writes.json"
  },
  "commands": {
    "match": {
      "source_playlist": "sample-mixed",
      "restart": true
    },
    "write": {
      "destination_target_type": "playlist",
      "destination_playlist_id": "",
      "create_playlist": "Sample Copy"
    }
  }
}
```

然后运行 mock 生命周期：

```powershell
uv run playlist-porter match --config cli-config.json
uv run playlist-porter review --config cli-config.json
uv run playlist-porter write --config cli-config.json
```

Mock writes 会将已批准的 destination IDs 记录到配置的 mock writes file，通常位于 `state/`
下。

## 配置管理的工作流状态

迁移方向和状态路径有意由 config 管理：

- `database_path` 由每个命令共享。
- `report_output_dir` 是每个命令的基础报告目录。
- `report_format` 控制所有生成报告，并接受 `json`、`csv` 或 `both`；缺失或空值默认使用
  `json`。
- `run_id` 标识 `review`、`write` 和 `export-report` 当前使用的持久化运行。
- `source_platform` 和 `destination_platform` 定义工作流方向。

`match` 读取顶层平台方向和 `commands.match`，然后在成功后将解析出的 run ID 写回顶层
`run_id`。`review`、`write` 和 `export-report` 会加载该持久化运行，并验证它与配置的
source 和 destination platforms 匹配。

## 为已复核运行重新指定目标

当一个运行已经完成匹配和复核，但已批准的匹配需要写入不同 destination target 时，使用
`scripts/clone_run_for_write_target.py`。该脚本只离线工作：它不会认证、创建播放列表、验证
所有权、检查可写性或写入曲目。它会将本地持久化的 source tracks、candidates、match
decisions 和 review overrides 克隆到新运行中，写出带有新 `run_id` 的 cloned config，并保持
原运行和配置不变。

克隆到已有 destination playlist 或 songlist：

```powershell
uv run python scripts/clone_run_for_write_target.py --config cli-config.json --source-run-id <reviewed-run-id> --destination-playlist-id <new-destination-playlist-id>
```

克隆到稍后由常规 `write` 命令创建的 playlist：

```powershell
uv run python scripts/clone_run_for_write_target.py --config cli-config.json --source-run-id <reviewed-run-id> --create-playlist "Retargeted Copy"
```

脚本会打印 new run ID、copied row counts、cloned config path，以及要运行的精确下一条命令。
使用打印出的命令，让常规 write flow 执行 live provider validation、按需创建 playlist、
duplicate checks、resume checks 和 writes：

```powershell
uv run playlist-porter write --config <cloned-config-path>
```

Write-target conflict rules 与 `write` 相同：在 `--destination-playlist-id` 和
`--create-playlist` 中二选一，不要同时使用；`create_playlist` 只对 playlist targets 有效；
provider-specific liked-songs target rules 仍然适用。

## 重置本地写入状态

只有在你想为同一 run 和 destination target 重试 writes 时，才使用
`scripts/reset_write_status.py`。默认情况下，它会从 `transfer_steps` 移除本地 write resume
markers：`write_track`、`write_skip_existing` 和 `write_skip_resume`。它不会移除 source
tracks、candidates、match decisions、review overrides，或该 run 的 destination target。

查看将被移除的内容：

```powershell
uv run python scripts/reset_write_status.py --database state/playlist-porter.sqlite --run-id <run-id>
```

应用 reset：

```powershell
uv run python scripts/reset_write_status.py --database state/playlist-porter.sqlite --run-id <run-id> --yes
```

该脚本默认是 dry-run，只有提供 `--yes` 后才会修改数据库。除非传入 `--no-backup`，否则它会
在删除 rows 前，在数据库旁边写入一个带时间戳的 `.bak` 副本。Reset 后，为同一 config 和
run 重新运行常规 write 命令：

```powershell
uv run playlist-porter write --config cli-config.json
```

## 恢复暂停的实时匹配

Live Spotify 和 QQ Music matching 会在 `match` 命令期间持久化已完成的决策。如果大型运行
因为目标服务提供方要求长 cooldown、重复 temporary server errors 聚集，或内部 fresh search
budget 达到上限而暂停，CLI 会打印 run ID、completed count、reason，以及同一条用于稍后
恢复的 `playlist-porter match --config ...` 命令。

恢复时保持 `commands.match.restart` 为 `false`。下一次 `match` 调用会信任已保存运行中的
persisted decisions，跳过那些 source tracks，复用 cached destination searches，并用新的
invocation budget 继续匹配播放列表剩余部分。只有在明确想丢弃当前运行的 matched decisions
并重新开始时，才将 `restart` 设置为 `true`。

对于 Spotify rate-limit 或 cooldown pauses，实际可行时请等待 24 小时再恢复。Temporary
Spotify server-instability pauses 会在 CLI 输出中包含较短的建议等待时间。这些 pacing 和
search-budget controls 是内部默认值；没有对应的 config fields 或 CLI flags。

QQ Music rate limits 通常比 Spotify 的 hard cooldowns 更宽松，但大型 QQ Music destination
matches 仍然使用相同的内部 fresh-search budget。如果大型播放列表因 budget 暂停，请使用
打印出的命令稍后恢复，而不是强行在一次运行中完成所有剩余搜索。

CLI options 只用于命令选择、日志、配置文件选择、`init-config` 文件管理和即时 review
actions。Review actions 可以这样提供：

```powershell
uv run playlist-porter review --config cli-config.json --source-track-id <track-id> --action accept --candidate-rank 1
```

## 详细输出和调试日志

Logging 对每个命令由 flag 控制。这些 options 不从 `cli-config.json` 读取：

- `-v`：在 console 打印 INFO 及以上日志。
- `-vv`：在 console 打印 DEBUG 及以上日志。
- `-l` / `--log`：将 DEBUG diagnostics 写入 `logs/` 下带时间戳的文件。

这些 flags 可以放在 subcommand 前后：

```powershell
uv run playlist-porter -v match --config cli-config.json
uv run playlist-porter match --config cli-config.json -vv --log
```

## 播放列表标识符

`commands.match.source_playlist` 标识从 `source_platform` 读取的 playlist。

当前 source playlist 支持：

- Spotify 接受 raw playlist IDs、open.spotify.com playlist URLs 和
  `spotify:playlist:<id>` URIs。
- QQ Music 接受 raw numeric songlist IDs，以及可从中提取 numeric ID 的常见 playlist URL
  forms。

`commands.write.destination_target_type` 选择 destination target kind：

- `playlist`：普通 Spotify playlist、QQ Music songlist 或 mock playlist。
- `liked_songs`：Spotify Liked Songs 或 QQ Music “我喜欢”。

`commands.write.destination_playlist_id` 在 `destination_target_type` 为 `playlist` 时标识已有
普通 playlist 或 songlist。

当前 destination playlist 支持：

- Spotify 接受 raw playlist IDs、open.spotify.com playlist URLs 和
  `spotify:playlist:<id>` URIs。这些 forms 会在 write target 被记录或与 persisted run 比较前，
  标准化为 canonical playlist ID。
- QQ Music 接受 public numeric songlist IDs 和常见 playlist URL forms。Existing targets 会在
  validation 期间解析，并保存为 QQ Music 写入所需的 internal write target。

对于 `destination_target_type: "liked_songs"`：

- Spotify Liked Songs 是 account-level。保持 `destination_playlist_id` 和 `create_playlist`
  为空。
- QQ Music “我喜欢” 应在 `destination_playlist_id` 中配置它的 public playlist URL 或 numeric
  ID；validation 会将该 target 解析为写入所需的 internal `dirid:tid` pair。

## 创建目标与已有目标

`commands.write.destination_playlist_id` 和 `commands.write.create_playlist` 是互斥的 write target
paths：

- 使用 `destination_playlist_id`，将已批准的匹配追加到已有普通 playlist 或 songlist。
- 使用 `create_playlist`，在写入前按名称创建新的普通 playlist 或 songlist。

`create_playlist` 是创建请求，不是 existing-playlist lookup 或 deduplication request。如果
已经存在同名 playlist，平台可能会创建另一个同名 playlist。

## 报告

`match` 和 `write` 会自动导出报告。为已有运行重新生成报告：

```powershell
uv run playlist-porter export-report --config cli-config.json
```

报告按 `report_output_dir/<short-run-id>/` 分组，其中 `<short-run-id>` 是持久化 run ID 的前
八个字符。

报告文件名包含生成它们的命令：

- `summary-<HHMMSS>-<command>.<ext>`
- `unavailable-<HHMMSS>-<command>.<ext>`

如果相同时间戳的报告已经存在，会添加数字后缀，例如 `summary-143022-match-2.json`。
