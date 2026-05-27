# 故障排查

_[EN](../../TROUBLESHOOTING.md) | 中文_

## Spotify OAuth 无效

常见症状包括凭据 preflight 报错、浏览器 callback 失败，或 Spotify 返回 `401`/`403`。

- 确认 `SPOTIFY_CLIENT_ID`、`SPOTIFY_CLIENT_SECRET` 和 `SPOTIFY_REDIRECT_URI` 已设置在运行
  CLI 的环境中。
- 确认 redirect URI 与 Spotify developer app 中注册的值完全一致。
- 如果你更改了 app credentials 或 scopes，请删除本地 Spotipy token cache。默认情况下，
  Windows 上位于 `%LOCALAPPDATA%\playlist-porter\spotify-token-cache`，其他系统上位于
  `~/.cache/playlist-porter/spotify-token-cache`。

## QQ音乐 Cookie 过期

QQ音乐 session failure 会被视为 non-retryable。

- 在你的常规本地流程中刷新 QQ音乐 session。
- 更新 `QQMUSIC_CREDENTIAL_PATH` 指向的 JSON 文件。
- 重新运行同一个命令；SQLite state 会让迁移从已保存的进度继续。

## 速率限制或冷却暂停

大型 live `match` 运行会增量保存已完成的决策。Spotify `429` response 会保留平台冷却时间
信息；QQ音乐使用保守 pacing 和 circuit breaker 处理重复失败；Spotify temporary server
failure clusters 会以较短的建议等待时间暂停。

- 保留打印出的 `run id`；CLI 也会把它写回配置文件中的 `run_id`。
- 保持 `commands.match.restart` 为 `false`。
- 暂停后，重新运行打印出的 `playlist-porter match --config ...` 命令，继续匹配播放列表的
  剩余部分。
- 对于 Spotify rate-limit 或 cooldown pauses，实际可行时请等待 24 小时再恢复，以降低再次
  遇到平台限制的概率。
- QQ音乐 rate limits 通常更宽松，但大型目标匹配仍会使用内部 fresh-search budget。如果
  budget 暂停运行，请稍后恢复匹配，不要强行在同一次调用中处理大型播放列表的剩余部分。
- 如果 QQ音乐反复打开 circuit breaker，请刷新凭据，并先尝试更小的播放列表。

## 未找到候选项

No-candidate 结果会以 `no_candidates` 或 `low_confidence` reason codes 导出。

- 检查拼写、artist order，以及该曲目是否存在于目标平台。
- 查看 `report_output_dir/<short-run-id>/` 下生成的
  `unavailable-<HHMMSS>-<command>.<ext>` 报告，了解尝试过的查询和建议替代项。
- 如果源元数据比较杂乱，请用更小或更干净的源播放列表重试。

## 选中了错误版本

Live、remix、acoustic、remaster、instrumental 和类似 version tags 会影响 metadata score。

- 写入前使用 `playlist-porter review`。
- 拒绝错误候选项，或接受首选 candidate rank。
- 复核后重新导出报告，保留未解决曲目用于手动跟进。

## Python 依赖问题

- 确认当前 checkout 使用 Python 3.12。
- 运行 `uv sync`，根据 `uv.lock` 重新创建 virtual environment。
- 依赖变更后运行 `uv run pytest` 和 `uv run ruff check .`。
- 如果依赖更新后出现故障，请在 `pyproject.toml` 中固定一个已知可用版本，重新生成
  `uv.lock`，并在 PR 中记录原因。
