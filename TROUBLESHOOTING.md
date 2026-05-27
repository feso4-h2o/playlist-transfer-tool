# Troubleshooting

_EN | [中文](docs/zh/troubleshooting.md)_

## Invalid Spotify OAuth

Symptoms include missing credential preflight errors, browser callback failures,
or Spotify `401`/`403` responses.

- Confirm `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, and
  `SPOTIFY_REDIRECT_URI` are set in the environment used to run the CLI.
- Confirm the redirect URI exactly matches the value registered on the Spotify
  developer app.
- Delete the local Spotipy token cache if you changed app credentials or scopes.
  By default it is under `%LOCALAPPDATA%\playlist-porter\spotify-token-cache` on
  Windows and `~/.cache/playlist-porter/spotify-token-cache` elsewhere.

## Expired QQ Music Cookie

QQ Music session failures are treated as non-retryable.

- Refresh the QQ Music session in your normal local workflow.
- Update the JSON file referenced by `QQMUSIC_CREDENTIAL_PATH`.
- Rerun the same command; SQLite state lets the transfer continue from saved
  progress.

## Rate Limit Or Cooldown Pause

Large live `match` runs persist completed decisions incrementally. Spotify
`429` responses preserve provider cooldown details, QQ Music uses conservative
pacing and a circuit breaker for repeated failures, and Spotify temporary server
failure clusters pause with a shorter suggested wait.

- Keep the printed `run id`; the CLI also writes it back to `run_id` in the
  config file.
- Leave `commands.match.restart` as `false`.
- Rerun the printed `playlist-porter match --config ...` command after the
  pause to match the rest of the playlist.
- For Spotify rate-limit or cooldown pauses, wait 24 hours before resuming when
  practical to reduce the chance of another provider limit.
- QQ Music rate limits are usually more forgiving, but large destination
  matches still use an internal fresh-search budget. If the budget pauses the
  run, resume matching later instead of forcing the rest of a large playlist
  into the same invocation.
- If QQ Music opens the circuit breaker repeatedly, refresh credentials and try
  a smaller playlist first.

## No Candidates Found

No-candidate results are exported with `no_candidates` or `low_confidence`
reason codes.

- Check spelling, artist order, and whether the track exists on the destination
  platform.
- Inspect the generated `unavailable-<HHMMSS>-<command>.<ext>` report under
  `report_output_dir/<short-run-id>/` for attempted queries and suggested
  alternates.
- Retry with a smaller or cleaner source playlist if source metadata is noisy.

## Wrong Version Selected

Live, remix, acoustic, remaster, instrumental, and similar version tags affect
the metadata score.

- Use `playlist-porter review` before writing.
- Reject incorrect candidates or accept the preferred candidate rank.
- Re-export reports after review to preserve unresolved tracks for manual
  follow-up.

## Python Dependency Issue

- Confirm the active checkout uses Python 3.12.
- Run `uv sync` to recreate the virtual environment from `uv.lock`.
- Run `uv run pytest` and `uv run ruff check .` after dependency changes.
- If a dependency breaks after an update, pin a known-good version in
  `pyproject.toml`, regenerate `uv.lock`, and document the reason in the PR.
