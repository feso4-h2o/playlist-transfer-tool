from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

from playlist_porter.config import PorterConfig, load_config
from playlist_porter.matching.status import MatchStatus
from playlist_porter.persistence.repositories import WRITE_TRACK_STEP, TransferRepository
from playlist_porter.workflow import execute_transfer_run, run_transfer


def _load_script_module():
    script_path = Path(__file__).resolve().parents[2] / "scripts" / (
        "clone_run_for_write_target.py"
    )
    spec = importlib.util.spec_from_file_location("clone_run_for_write_target", script_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _phase8_config(tmp_path: Path) -> PorterConfig:
    playlists_path = tmp_path / "fixtures" / "playlists.json"
    catalog_path = tmp_path / "fixtures" / "catalog.json"
    _write_json(
        playlists_path,
        {
            "playlists": [
                {
                    "id": "source-playlist",
                    "name": "Source",
                    "tracks": [
                        {
                            "id": "source-exact",
                            "title": "Alpha",
                            "artists": ["Exact Artist"],
                            "duration_seconds": 180,
                            "isrc": "ISRC1",
                        },
                        {
                            "id": "source-review",
                            "title": "Beta",
                            "artists": ["Review Artist"],
                            "duration_seconds": 180,
                        },
                        {
                            "id": "source-missing",
                            "title": "No Destination",
                            "artists": ["Missing Artist"],
                            "duration_seconds": 180,
                        },
                    ],
                }
            ]
        },
    )
    _write_json(
        catalog_path,
        {
            "catalog": [
                {
                    "id": "dest-exact",
                    "title": "Alpha",
                    "artists": ["Exact Artist"],
                    "duration_seconds": 180,
                    "isrc": "ISRC1",
                },
                {
                    "id": "dest-review",
                    "title": "Beta (Remix)",
                    "artists": ["Review Artist"],
                    "duration_seconds": 180,
                },
            ]
        },
    )
    return PorterConfig(
        database_path=tmp_path / "state" / "transfer.sqlite",
        report_output_dir=tmp_path / "reports",
        mock_source_playlists_path=playlists_path,
        mock_destination_catalog_path=catalog_path,
        mock_writes_path=tmp_path / "state" / "writes.json",
    )


def _seed_mock_destination(config: PorterConfig, playlist_id: str) -> None:
    assert config.mock_writes_path is not None
    _write_json(
        config.mock_writes_path,
        {playlist_id: {"name": "Existing", "description": None, "track_ids": []}},
    )


def _write_config(path: Path, config) -> str:
    payload = {
        "database_path": str(config.database_path),
        "destination_platform": "mock",
        "mock": {
            "source_playlists_path": str(config.mock_source_playlists_path),
            "destination_catalog_path": str(config.mock_destination_catalog_path),
            "writes_path": str(config.mock_writes_path),
        },
        "report_output_dir": str(config.report_output_dir),
        "report_format": "json",
        "run_id": "",
        "source_platform": "mock",
        "commands": {
            "match": {
                "source_playlist": "source-playlist",
                "restart": False,
            },
            "review": {
                "pending_only": False,
            },
            "write": {
                "destination_playlist_id": "",
                "create_playlist": "",
                "destination_target_type": "playlist",
            },
        },
    }
    content = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    path.write_text(content, encoding="utf-8")
    return path.read_text(encoding="utf-8")


def _seed_reviewed_run(tmp_path):
    config = _phase8_config(tmp_path)
    result = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=True,
    )
    repository = TransferRepository(config.database_path)
    review_decision = next(
        decision
        for decision in repository.load_match_decisions(result.transfer_run_id)
        if decision.source_track.title == "Beta"
    )
    selected_candidate = review_decision.candidates[0]
    repository.save_user_override(
        result.transfer_run_id,
        review_decision.source_track.internal_id,
        status=MatchStatus.USER_APPROVED,
        selected_candidate=selected_candidate,
    )
    repository.record_write_success(
        result.transfer_run_id,
        review_decision.source_track.internal_id,
        selected_candidate.track.platform_track_id or "dest-review",
    )
    return config, result.transfer_run_id


def _count_rows(database_path: Path, table: str, where: str = "1 = 1") -> int:
    with sqlite3.connect(database_path) as connection:
        return int(connection.execute(f"select count(*) from {table} where {where}").fetchone()[0])


def _run_completed_at(database_path: Path, run_id: str) -> str | None:
    with sqlite3.connect(database_path) as connection:
        row = connection.execute(
            "select completed_at from transfer_runs where internal_id = ?",
            (run_id,),
        ).fetchone()
    assert row is not None
    return row[0]


def _replace_config_value(config_path: Path, key: str, value: str) -> None:
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload[key] = value
    config_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def test_clone_run_to_existing_playlist_copies_review_state_and_resets_writes(
    tmp_path,
    capsys,
) -> None:
    module = _load_script_module()
    config, source_run_id = _seed_reviewed_run(tmp_path)
    _seed_mock_destination(config, "new-playlist")
    config_path = tmp_path / "cli-config.json"
    original_config_bytes = _write_config(config_path, config)
    output_config_path = tmp_path / "cli-config-new-target.json"

    exit_code = module.main(
        [
            "--config",
            str(config_path),
            "--source-run-id",
            source_run_id,
            "--destination-playlist-id",
            "new-playlist",
            "--output-config",
            str(output_config_path),
        ]
    )

    assert exit_code == 0
    output = capsys.readouterr().out
    assert f"source run id: {source_run_id}" in output
    assert "source tracks copied: 3" in output
    assert "candidates copied: 2" in output
    assert "match decisions copied: 3" in output
    assert "user overrides copied: 1" in output
    assert f"next command: uv run playlist-porter write --config {output_config_path}" in output
    assert config_path.read_text(encoding="utf-8") == original_config_bytes

    cloned_config = load_config(output_config_path)
    assert cloned_config.run_id is not None
    assert cloned_config.commands.write.destination_playlist_id == "new-playlist"
    assert cloned_config.commands.write.create_playlist is None
    assert cloned_config.commands.write.destination_target_type == "playlist"

    repository = TransferRepository(config.database_path)
    cloned_run = repository.load_run(cloned_config.run_id)
    assert cloned_run.destination_playlist_id == "new-playlist"
    assert cloned_run.metadata["cloned_from_run_id"] == source_run_id
    assert cloned_run.metadata["destination_target_type"] == "playlist"
    assert "create_playlist" not in cloned_run.metadata
    assert cloned_run.metadata.get("phase") == 8
    assert cloned_run.metadata.get("dry_run") is True
    assert _run_completed_at(config.database_path, cloned_config.run_id) is None
    assert len(repository.load_source_tracks(cloned_config.run_id)) == 3
    assert len(repository.load_match_decisions(cloned_config.run_id)) == 3
    assert len(repository.load_user_overrides(cloned_config.run_id)) == 1
    assert repository.load_metrics(cloned_config.run_id).write_success_count == 0
    assert (
        _count_rows(
            config.database_path,
            "transfer_steps",
            f"transfer_run_id = '{cloned_config.run_id}'",
        )
        == 0
    )
    assert (
        repository.count_write_steps(
            cloned_config.run_id,
            step_type=WRITE_TRACK_STEP,
            status="completed",
        )
        == 0
    )

    write_result = execute_transfer_run(
        cloned_config,
        destination_platform="mock",
        transfer_run_id=cloned_config.run_id,
        destination_playlist_id="new-playlist",
    )
    assert write_result.written_count == 2


def test_clone_run_rejects_source_platform_mismatch_before_cloning(tmp_path, capsys) -> None:
    module = _load_script_module()
    config, source_run_id = _seed_reviewed_run(tmp_path)
    config_path = tmp_path / "cli-config.json"
    _write_config(config_path, config)
    _replace_config_value(config_path, "source_platform", "spotify")

    exit_code = module.main(
        [
            "--config",
            str(config_path),
            "--source-run-id",
            source_run_id,
            "--destination-playlist-id",
            "new-playlist",
        ]
    )

    assert exit_code == 1
    assert "config source_platform does not match" in capsys.readouterr().err
    assert _count_rows(config.database_path, "transfer_runs") == 1


def test_clone_run_removes_database_clone_when_config_write_fails(tmp_path, capsys) -> None:
    module = _load_script_module()
    config, source_run_id = _seed_reviewed_run(tmp_path)
    config_path = tmp_path / "cli-config.json"
    _write_config(config_path, config)
    blocking_file = tmp_path / "not-a-directory"
    blocking_file.write_text("blocked", encoding="utf-8")

    exit_code = module.main(
        [
            "--config",
            str(config_path),
            "--source-run-id",
            source_run_id,
            "--destination-playlist-id",
            "new-playlist",
            "--output-config",
            str(blocking_file / "clone.json"),
        ]
    )

    assert exit_code == 1
    assert "failed to write cloned config" in capsys.readouterr().err
    assert _count_rows(config.database_path, "transfer_runs") == 1


def test_clone_run_with_deferred_create_playlist_updates_config_and_metadata(
    tmp_path,
) -> None:
    module = _load_script_module()
    config, source_run_id = _seed_reviewed_run(tmp_path)
    config_path = tmp_path / "cli-config.json"
    _write_config(config_path, config)
    output_config_path = tmp_path / "cli-config-created-target.json"

    exit_code = module.main(
        [
            "--config",
            str(config_path),
            "--source-run-id",
            source_run_id,
            "--create-playlist",
            "Retargeted Copy",
            "--output-config",
            str(output_config_path),
        ]
    )

    assert exit_code == 0
    cloned_config = load_config(output_config_path)
    assert cloned_config.run_id is not None
    assert cloned_config.commands.write.destination_playlist_id is None
    assert cloned_config.commands.write.create_playlist == "Retargeted Copy"
    repository = TransferRepository(config.database_path)
    cloned_run = repository.load_run(cloned_config.run_id)
    assert cloned_run.destination_playlist_id is None
    assert cloned_run.metadata["create_playlist"] == "Retargeted Copy"


def test_clone_run_rejects_invalid_write_target_config(tmp_path, capsys) -> None:
    module = _load_script_module()
    config, source_run_id = _seed_reviewed_run(tmp_path)
    config_path = tmp_path / "cli-config.json"
    _write_config(config_path, config)

    exit_code = module.main(
        [
            "--config",
            str(config_path),
            "--source-run-id",
            source_run_id,
            "--destination-target-type",
            "liked_songs",
            "--create-playlist",
            "Invalid",
        ]
    )

    assert exit_code == 1
    assert "create_playlist is only supported" in capsys.readouterr().err


def test_clone_run_refuses_to_overwrite_output_config(tmp_path, capsys) -> None:
    module = _load_script_module()
    config, source_run_id = _seed_reviewed_run(tmp_path)
    config_path = tmp_path / "cli-config.json"
    _write_config(config_path, config)
    output_config_path = tmp_path / "existing.json"
    output_config_path.write_text("existing", encoding="utf-8")

    exit_code = module.main(
        [
            "--config",
            str(config_path),
            "--source-run-id",
            source_run_id,
            "--destination-playlist-id",
            "new-playlist",
            "--output-config",
            str(output_config_path),
        ]
    )

    assert exit_code == 1
    assert "refusing to overwrite existing config" in capsys.readouterr().err
    assert _count_rows(config.database_path, "transfer_runs") == 1


def test_clone_run_rejects_duplicate_clone_for_same_target(tmp_path, capsys) -> None:
    module = _load_script_module()
    config, source_run_id = _seed_reviewed_run(tmp_path)
    config_path = tmp_path / "cli-config.json"
    _write_config(config_path, config)

    first_exit_code = module.main(
        [
            "--config",
            str(config_path),
            "--source-run-id",
            source_run_id,
            "--destination-playlist-id",
            "new-playlist",
            "--output-config",
            str(tmp_path / "first.json"),
        ]
    )
    second_exit_code = module.main(
        [
            "--config",
            str(config_path),
            "--source-run-id",
            source_run_id,
            "--destination-playlist-id",
            "new-playlist",
            "--output-config",
            str(tmp_path / "second.json"),
        ]
    )

    assert first_exit_code == 0
    assert second_exit_code == 1
    assert "clone already exists" in capsys.readouterr().err


def test_clone_run_returns_error_for_unknown_source_run(tmp_path, capsys) -> None:
    module = _load_script_module()
    config = _phase8_config(tmp_path)
    config_path = tmp_path / "cli-config.json"
    _write_config(config_path, config)

    exit_code = module.main(
        [
            "--config",
            str(config_path),
            "--source-run-id",
            "missing",
            "--destination-playlist-id",
            "new-playlist",
        ]
    )

    assert exit_code == 2
    assert "source transfer run not found: missing" in capsys.readouterr().err
