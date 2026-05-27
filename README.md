# Playlist Transfer Tool

_EN | [中文](docs/zh/README.md)_

Playlist Transfer Tool is a CLI-first Python package for one-way playlist
transfers between Spotify and QQ Music. It reads a source playlist, searches the
destination catalog, scores metadata-first candidates, lets you review uncertain
matches, writes approved matches, and exports reports for later audit.

The project is focused on personal playlist portability. It is not a continuous
sync service, catalog scraper, hosted SaaS, or commercial distribution.

## Current Status

The CLI currently supports:

- Spotify -> QQ Music, QQ Music -> Spotify, and credential-free mock workflows.
- Playlist and liked-songs style write targets where the provider supports them.
- SQLite transfer state for resumable matching, review, writes, and reports.
- Incremental large-playlist matching with provider cooldown and search-budget
  pauses that can be resumed later.
- Spotify OAuth through Spotipy.
- QQ Music access through the unofficial `qqmusic-api-python` package.

QQ Music integration depends on reverse-engineered APIs and may break when QQ
Music changes its behavior. Use this tool only with accounts and playlists you
are allowed to access.

## Requirements

- Python 3.12
- `uv`
- Spotify developer credentials when Spotify is used as source, destination, or
  write target
- QQ Music credential JSON for QQ Music writes

QQ Music public reads and destination searches may run anonymously when allowed
by config, but writes require a local credential JSON.

Install dependencies:

```powershell
uv sync
```

Verify the CLI:

```powershell
uv run playlist-porter --version
```

## Quick Start

Create a local config:

```powershell
uv run playlist-porter init-config --path cli-config.json
```

Edit `cli-config.json` for the transfer direction, source playlist, database
path, report output directory, and write target. Credentials are read from the
process environment, not from `cli-config.json`.

Run the normal lifecycle:

```powershell
uv run --env-file .env playlist-porter match --config cli-config.json
uv run playlist-porter review --config cli-config.json
uv run --env-file .env playlist-porter write --config cli-config.json
uv run playlist-porter export-report --config cli-config.json
```

If the command does not need Spotify or QQ Music write credentials, the
`--env-file .env` part can be omitted.

## Workflow

Use the same command sequence for Spotify, QQ Music, and mock fixture runs:

1. `match`: reads the source playlist, searches the destination, scores
   candidates, persists decisions, and exports reports.
2. `review`: accepts or rejects uncertain persisted matches.
3. `write`: writes approved matches to the destination target.
4. `export-report`: regenerates reports for an existing run.

After `match` starts, the CLI writes the resolved run ID back to top-level
`run_id` in the config file. Later commands use that run ID automatically.

For large live matches, leave `commands.match.restart` as `false` when resuming
a paused run. The next invocation skips persisted decisions, reuses cached
destination searches, and continues the remaining tracks. Set `restart` to
`true` only when intentionally starting a new match run.

## Reports And Local State

The CLI stores transfer state in SQLite at `database_path` and writes reports
under `report_output_dir/<short-run-id>/`.

Common generated reports include:

- `summary-<HHMMSS>-<command>.<ext>`
- `unavailable-<HHMMSS>-<command>.<ext>`

Do not commit OAuth tokens, QQ Music cookies, credential JSON, SQLite databases,
token caches, generated reports, or local logs.

## Retargeting And Retry Utilities

Use `scripts/clone_run_for_write_target.py` when a matched and reviewed run
should be written to a different destination target. The script is offline-only:
it clones local persisted match/review state into a new run, writes a cloned
config, and leaves provider validation plus writes to the normal `write`
command.

Use `scripts/reset_write_status.py` only when retrying writes for the same run
and destination target. It clears local write resume markers after creating a
database backup by default.

See [docs/playlist-workflow.md](docs/playlist-workflow.md) for detailed command
examples, playlist identifier support, write targets, pause/resume behavior, and
both utility scripts.

## Configuration And Credentials

See [docs/configuration.md](docs/configuration.md) for Spotify Developer
Dashboard setup, `.env` values, Spotify token cache behavior, QQ Music
credential setup, and the optional QQ Music credential helper.

The starter config owns workflow identity and paths:

- `database_path`
- `report_output_dir`
- `report_format`
- `run_id`
- `source_platform`
- `destination_platform`
- `commands.match`
- `commands.write`

CLI flags are reserved for command selection, config file selection, logging,
`init-config` file management, and immediate review actions.

## Development

Run linting and tests before opening a PR:

```powershell
uv run ruff check .
uv run pytest
```

Fast isolated tests live under `tests/unit/`; deterministic local
multi-component tests live under `tests/integration/`. No default test should
require live Spotify or QQ Music access.

See [DEVELOPMENT.md](DEVELOPMENT.md) for development commands and fixture
guidance. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for common OAuth,
credential, cooldown, and matching issues.

## Future Roadmap

Future development directions include:

- **Web dashboard:** explore a local UI for easier large-playlist review,
  transfer progress, reports, and workflow ergonomics after the CLI workflow
  remains stable.
- **AI-assisted matching:** explore opt-in assistance for difficult matching
  cases, especially artist-name aliases, track-title aliases, transliterations,
  remixes, live versions, covers, and near-identical candidates. Metadata-first
  matching remains the default.

Smaller fixes and follow-up tasks are tracked in the GitHub issue panel.

## License

This project is licensed under GPL-3.0-or-later. QQ Music support relies on a
GPL-compatible dependency, so source availability and GPL obligations matter for
any redistribution.
