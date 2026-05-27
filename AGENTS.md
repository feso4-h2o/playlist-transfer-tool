# Repository Guidelines

## Maintenance Snapshot

Last checked against commit `c9e61c2` on 2026-05-27.

## Project Structure & Module Organization

This is a Python 3.12 CLI package for one-way Spotify/QQ Music playlist
transfer. Source lives in `src/playlist_porter/`; `cli.py` exposes
`playlist-porter`, and `workflow.py` coordinates matching, review, writes, and
reports.

Key packages:

- `platforms/`: Spotify, QQ Music, and mock adapters.
- `matching/`: query generation, candidate scoring, and search caching.
- `persistence/`: SQLite repositories and transfer state.
- `rate_limit/`: retry, cooldown, circuit-breaker, and pause behavior.
- `review/`: review command behavior.

Tests are split between isolated `tests/unit/` coverage and deterministic local
`tests/integration/` coverage. Sample metadata and replay inputs live in
`fixtures/`.

## Build, Test, and Development Commands

Use `uv` locally.

- `uv sync`: install dependencies from `uv.lock`.
- `uv run playlist-porter --version`: verify the CLI entry point.
- `uv run playlist-porter init-config --path cli-config.json`: create a local
  config.
- `uv run playlist-porter match --config cli-config.json`: run matching after
  editing config-owned workflow values.
- `uv run playlist-porter review --config cli-config.json`,
  `uv run playlist-porter write --config cli-config.json`, and
  `uv run playlist-porter export-report --config cli-config.json`: continue the
  same configured run.
- `uv run ruff check .` and `uv run pytest`: required PR checks.

## Agent Operation Notes

If Git reports a dubious-ownership or safe-directory error in an agent
environment, prefer the repository-scoped safe-directory flag for local Git
commands:

```powershell
git -c safe.directory=<repo-path> ...
```

Apply that form as needed for status, branch, log, diff, push, tag, and
worktree commands. Do not fix this by changing global Git config unless the
user explicitly asks for a machine-level change.

Create or reuse a task branch before editing tracked files. Keep unrelated
live-test, generated, or local config changes out of docs commits.

For PR publishing, use local `git`/`gh`; prefer:

```powershell
gh pr create --base main --head <branch> --title "<title>" --body "<body>"
```

Large live `match` runs are designed to pause and resume instead of pushing
through provider cooldowns. When resuming a paused run, keep
`commands.match.restart` as `false` so persisted decisions and cached
destination searches are reused. For Spotify cooldown pauses, recommend waiting
24 hours when practical. QQ Music limits are usually more forgiving, but the
internal fresh-search budget still applies for large playlists.

Do not expose query budgets, pacing, retry thresholds, or cooldown constants as
config or CLI fields unless an explicit issue changes that contract.

For reviewed runs that need a different write target, prefer
`scripts/clone_run_for_write_target.py`. It is offline-only, clones persisted
match/review state into a new run, writes a cloned config, and leaves provider
validation and writes to the normal `playlist-porter write` command. For
retrying writes to the same run and target, use `scripts/reset_write_status.py`;
it clears local write markers but does not clone or retarget the run.

## Coding Style & Naming Conventions

Follow Ruff settings in `pyproject.toml`: Python 3.12, 100-character lines,
rules `E`, `F`, `I`, `UP`, and `B`. Use 4-space indentation, public type
annotations, `snake_case`, and `PascalCase` for classes.

Prefer existing module patterns and helpers over new abstractions. Keep changes
scoped to the requested behavior and avoid unrelated refactors.

## Testing Guidelines

Tests use pytest with strict markers and strict config.

- Add isolated logic/component tests under `tests/unit/test_<area>.py`.
- Add local multi-component tests under `tests/integration/test_<area>.py`.
- Integration tests may use temp files, SQLite, mock adapters, replay fixtures,
  CLI workflow, reports, and scripts.
- No default test may require live network access or credentials.

Live fixture refreshes require explicit opt-in, such as
`RUN_LIVE_SPOTIFY_TESTS=1` or `RUN_LIVE_QQMUSIC_TESTS=1`, and must scrub
credentials, cookies, private IDs, and sensitive headers.

## Commit & Pull Request Guidelines

Recent history uses Conventional Commits-style subjects, for example
`fix: retry late empty qqmusic searches`. Use `<type>: <lowercase summary>` with
`feat`, `fix`, `docs`, `test`, `refactor`, `chore`, `build`, or `ci`.

PRs should summarize changes, validation, and related issues. For docs-only
changes, say when tests were not run and why.

## Security & Configuration Tips

Do not commit credentials, tokens, QQ Music cookies, databases, reports, caches,
logs, local configs, or local agent notes.

Spotify values belong in `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`,
`SPOTIFY_REDIRECT_URI`, and `SPOTIFY_SCOPES`. QQ Music credentials belong in a
local JSON file referenced by `QQMUSIC_CREDENTIAL_PATH`.

Keep direct dependencies in `pyproject.toml` aligned with real imports. Runtime
imports belong in `[project].dependencies`; test/script-only imports belong in
the dev dependency group, with `uv.lock` updated.
