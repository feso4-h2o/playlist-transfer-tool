"""Clone a reviewed transfer run for a different destination write target."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

from sqlalchemy.exc import NoResultFound

from playlist_porter.config import load_config
from playlist_porter.config_validation import validate_write_target_config
from playlist_porter.persistence.repositories import TransferRepository


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    config_path = Path(args.config)
    if not config_path.exists():
        parser.error(f"config does not exist: {config_path}")

    try:
        config = load_config(config_path)
        repository = TransferRepository(config.database_path)
        source_run = repository.load_run(args.source_run_id)
    except NoResultFound:
        print(f"source transfer run not found: {args.source_run_id}", file=sys.stderr)
        return 2
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"failed to load config or database: {exc}", file=sys.stderr)
        return 1

    if config.source_platform is not None and config.source_platform != source_run.source_platform:
        print(
            "config source_platform does not match source run source: "
            f"{config.source_platform} != {source_run.source_platform}",
            file=sys.stderr,
        )
        return 1

    if config.destination_platform is not None and (
        config.destination_platform != source_run.destination_platform
    ):
        print(
            "config destination_platform does not match source run destination: "
            f"{config.destination_platform} != {source_run.destination_platform}",
            file=sys.stderr,
        )
        return 1

    destination_target_type = _destination_target_type(args.destination_target_type)
    destination_playlist_id = _optional_text(args.destination_playlist_id)
    create_playlist = _optional_text(args.create_playlist)

    try:
        validate_write_target_config(
            destination_platform=source_run.destination_platform,
            destination_target_type=destination_target_type,
            destination_playlist_id=destination_playlist_id,
            create_playlist=create_playlist,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    new_run_id = str(uuid4())
    output_config_path = _output_config_path(
        config_path,
        args.output_config,
        new_run_id=new_run_id,
    )
    if output_config_path.exists():
        print(f"refusing to overwrite existing config: {output_config_path}", file=sys.stderr)
        return 1

    try:
        result = repository.clone_run_for_write_target(
            args.source_run_id,
            destination_target_type=destination_target_type,
            destination_playlist_id=destination_playlist_id,
            create_playlist=create_playlist,
            new_run_id=new_run_id,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        _write_cloned_config(
            config_path,
            output_config_path,
            run_id=result.new_run_id,
            destination_target_type=destination_target_type,
            destination_playlist_id=destination_playlist_id,
            create_playlist=create_playlist,
        )
    except OSError as exc:
        repository.delete_run(result.new_run_id)
        print(f"failed to write cloned config: {exc}", file=sys.stderr)
        return 1

    print(f"source run id: {result.source_run_id}")
    print(f"new run id: {result.new_run_id}")
    print(f"source tracks copied: {result.source_track_count}")
    print(f"candidates copied: {result.candidate_count}")
    print(f"match decisions copied: {result.match_decision_count}")
    print(f"user overrides copied: {result.user_override_count}")
    print(f"cloned config: {output_config_path}")
    print(f"next command: uv run playlist-porter write --config {output_config_path}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Clone a matched/reviewed run for a new destination write target.",
    )
    parser.add_argument("--config", required=True, help="Original playlist-porter config path.")
    parser.add_argument("--source-run-id", required=True, help="Run id to clone.")
    parser.add_argument(
        "--destination-target-type",
        default="playlist",
        help="Destination target type. Defaults to playlist.",
    )
    parser.add_argument(
        "--destination-playlist-id",
        help="Existing destination playlist or target id for the cloned run.",
    )
    parser.add_argument(
        "--create-playlist",
        help="Playlist name to create later during the normal write command.",
    )
    parser.add_argument(
        "--output-config",
        help="Path for the cloned config. Defaults beside the original config.",
    )
    return parser


def _output_config_path(
    config_path: Path,
    value: str | None,
    *,
    new_run_id: str,
) -> Path:
    if value is not None:
        return Path(value)
    return config_path.with_name(f"{config_path.stem}.clone-{new_run_id[:8]}{config_path.suffix}")


def _destination_target_type(value: str | None) -> str:
    return _optional_text(value) or "playlist"


def _optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _write_cloned_config(
    source_config_path: Path,
    output_config_path: Path,
    *,
    run_id: str,
    destination_target_type: str,
    destination_playlist_id: str | None,
    create_playlist: str | None,
) -> None:
    payload = json.loads(source_config_path.read_text(encoding="utf-8"))
    commands = payload.setdefault("commands", {})
    write = commands.setdefault("write", {})

    payload["run_id"] = run_id
    write["destination_target_type"] = destination_target_type
    write["destination_playlist_id"] = destination_playlist_id or ""
    write["create_playlist"] = create_playlist or ""

    output_config_path.parent.mkdir(parents=True, exist_ok=True)
    output_config_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    raise SystemExit(main())
