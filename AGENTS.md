# Repository Guidelines

## Maintenance Snapshot

Last checked against commit `7982a3a` on 2026-05-26.

## Project Structure & Module Organization

This is a Python 3.12 CLI package for one-way Spotify/QQ Music playlist transfer. Source lives in `src/playlist_porter/`; `cli.py` exposes `playlist-porter`, and `workflow.py` coordinates matching, review, writes, and reports.

Key packages: `platforms/` adapters, `matching/`, `persistence/`, `rate_limit/`, and `review/`. Tests are split between isolated `tests/unit/` coverage and deterministic local `tests/integration/` coverage; sample metadata lives in `fixtures/`.

## Build, Test, and Development Commands

Use `uv` locally.

- `uv sync`: install.
- `uv run playlist-porter init-config --path cli-config.json`: create local config.
- Edit config-owned workflow values in `cli-config.json`, then run `uv run playlist-porter match --config cli-config.json`.
- Continue the same run with `uv run playlist-porter review --config cli-config.json`, `uv run playlist-porter write --config cli-config.json`, and `uv run playlist-porter export-report --config cli-config.json`.
- `uv run ruff check .` and `uv run pytest`: required PR checks.

## Agent Operation Notes

Local Git commands need the repository-scoped safe-directory flag. Use `git -c safe.directory=D:/GitHub/Projects/playlist-transfer-tool ...` for status, branch, log, diff, push, and worktree commands.

For PR publishing, use local `git`/`gh`; prefer `gh pr create --base main --head <branch> --title "<title>" --body "<body>"`.

Large live `match` runs are designed to pause and resume rather than push
through provider cooldowns. When resuming a paused run, keep
`commands.match.restart` as `false` so persisted decisions and cached
destination searches are reused. Spotify cooldown pauses should recommend
waiting 24 hours when practical; QQ Music limits are usually more forgiving,
but the internal fresh-search budget still applies for large playlists. Do not
expose query budgets, pacing, or retry thresholds as config or CLI fields
unless a later issue explicitly changes that contract.

For reviewed runs that need a different write target, prefer
`scripts/clone_run_for_write_target.py`. It is offline-only, clones persisted
match/review state into a new run, writes a cloned config, and leaves provider
validation and writes to the normal `playlist-porter write` command. For
retrying writes to the same run and target, use `scripts/reset_write_status.py`
instead; it clears local write markers but does not clone or retarget the run.

## Coding Style & Naming Conventions

Follow Ruff settings in `pyproject.toml`: Python 3.12, 100-character lines, rules `E`, `F`, `I`, `UP`, and `B`. Use 4-space indentation, public type annotations, `snake_case`, and `PascalCase` for classes.

## Testing Guidelines

Tests use pytest with strict markers and strict config. Add isolated logic/component tests under `tests/unit/test_<area>.py`, and local multi-component tests under `tests/integration/test_<area>.py`. Integration tests may use temp files, SQLite, mock adapters, replay fixtures, CLI workflow, reports, and scripts, but they must remain deterministic and credential-free.

No default test may require live network access. Live fixture refreshes require opt-in, such as `RUN_LIVE_SPOTIFY_TESTS=1` or `RUN_LIVE_QQMUSIC_TESTS=1`, and must scrub credentials, cookies, private IDs, and sensitive headers.

## Commit & Pull Request Guidelines

Recent history uses Conventional Commits-style subjects, for example `fix: retry late empty qqmusic searches`. Use `<type>: <lowercase summary>` with `feat`, `fix`, `docs`, `test`, `refactor`, `chore`, `build`, or `ci`.

PRs should summarize changes, validation, and related issues.

## Security & Configuration Tips

Do not commit credentials, tokens, QQ Music cookies, databases, reports, caches, or local agent notes. Spotify values belong in `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, `SPOTIFY_REDIRECT_URI`, and `SPOTIFY_SCOPES`; QQ Music credentials belong in local JSON referenced by `QQMUSIC_CREDENTIAL_PATH`. Local config, state, and report files should stay ignored.

Keep direct dependencies in `pyproject.toml` aligned with real imports. Runtime imports belong in `[project].dependencies`; test/script-only imports such as `anyio` belong in the dev dependency group, with `uv.lock` updated.
