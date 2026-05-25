import json
from uuid import UUID

import pytest

from playlist_porter.config import PorterConfig, SpotifyConfig
from playlist_porter.matching.status import MatchStatus
from playlist_porter.models import Playlist, TrackCandidate, UniversalTrack
from playlist_porter.persistence.repositories import TransferRepository
from playlist_porter.platforms.base import BasePlatform, PlatformCapabilities
from playlist_porter.platforms.mock import MOCK_LIKED_SONGS_TARGET_ID, MockAdapter
from playlist_porter.platforms.qqmusic import QQMusicAdapter, QQMusicConfig
from playlist_porter.platforms.spotify import SpotifyAdapter
from playlist_porter.progress import ProgressEvent
from playlist_porter.rate_limit import (
    RetryBudgetExceeded,
    TemporaryServerCircuitOpen,
    ValidationFailure,
)
from playlist_porter.workflow import (
    MatchRunPaused,
    PreflightError,
    execute_transfer_run,
    execute_transfer_run_with_adapter,
    run_transfer,
    run_transfer_with_adapters,
    validate_transfer_preflight,
)


def _write_json(path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _config(tmp_path, *, playlist_tracks, catalog_tracks) -> PorterConfig:
    playlists_path = tmp_path / "fixtures" / "playlists.json"
    catalog_path = tmp_path / "fixtures" / "catalog.json"
    _write_json(
        playlists_path,
        {
            "playlists": [
                {
                    "id": "source-playlist",
                    "name": "Source",
                    "tracks": playlist_tracks,
                }
            ]
        },
    )
    _write_json(catalog_path, {"catalog": catalog_tracks})
    return PorterConfig(
        database_path=tmp_path / "state" / "transfer.sqlite",
        report_output_dir=tmp_path / "reports",
        mock_source_playlists_path=playlists_path,
        mock_destination_catalog_path=catalog_path,
        mock_writes_path=tmp_path / "state" / "writes.json",
    )


def _phase8_config(tmp_path) -> PorterConfig:
    return _config(
        tmp_path,
        playlist_tracks=[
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
        catalog_tracks=[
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
        ],
    )


def _seed_mock_destination(config: PorterConfig, playlist_id: str) -> None:
    assert config.mock_writes_path is not None
    _write_json(
        config.mock_writes_path,
        {playlist_id: {"name": "Existing", "description": None, "track_ids": []}},
    )


def _summary_report(result) -> dict:
    summary_path = next(
        path for path in result.report_paths if path.name.startswith("summary-")
    )
    return json.loads(summary_path.read_text(encoding="utf-8"))


def test_phase8_mock_dry_run_exports_summary_matching_metrics(tmp_path) -> None:
    config = _phase8_config(tmp_path)

    result = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=True,
    )

    summary_path = next(
        path for path in result.report_paths if path.name.startswith("summary-")
    )
    unavailable_path = next(
        path for path in result.report_paths if path.name.startswith("unavailable-")
    )
    summary = json.loads(summary_path.read_text())
    unavailable = json.loads(unavailable_path.read_text())

    assert result.dry_run is True
    assert result.written_count == 0
    assert summary_path.parent == config.report_output_dir / result.transfer_run_id[:8]
    assert unavailable_path.parent == config.report_output_dir / result.transfer_run_id[:8]
    assert summary_path.name.endswith("-match.json")
    assert unavailable_path.name.endswith("-match.json")
    assert result.metrics.source_track_count == 3
    assert summary["transfer_run_id"] == result.transfer_run_id
    assert summary["source_track_count"] == result.metrics.source_track_count
    assert summary["candidate_count"] == result.metrics.candidate_count
    assert {row["status"] for row in unavailable} == {"needs_review", "not_found"}


def test_phase8_write_mode_writes_only_auto_accepted_tracks(tmp_path) -> None:
    config = _phase8_config(tmp_path)

    result = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=False,
        create_playlist_name="Copied",
    )

    writes = json.loads(config.mock_writes_path.read_text(encoding="utf-8"))
    assert result.written_count == 1
    assert result.skipped_count == 0
    assert result.metrics.write_success_count == 1
    assert writes[result.destination_playlist_id]["track_ids"] == ["dest-exact"]


def test_phase8_write_mode_skips_existing_destination_tracks(tmp_path) -> None:
    config = _phase8_config(tmp_path)
    _write_json(
        config.mock_writes_path,
        {
            "existing-playlist": {
                "name": "Existing",
                "description": None,
                "track_ids": ["dest-exact"],
            }
        },
    )

    result = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=False,
        destination_playlist_id="existing-playlist",
    )

    writes = json.loads(config.mock_writes_path.read_text(encoding="utf-8"))
    summary = _summary_report(result)
    assert result.written_count == 0
    assert result.skipped_count == 1
    assert result.metrics.write_success_count == 0
    assert writes["existing-playlist"]["track_ids"] == ["dest-exact"]
    assert summary["write_skipped_existing_count"] == 1
    assert summary["write_skipped_resume_count"] == 0


def test_phase8_write_run_uses_reviewed_dry_run_approvals(tmp_path) -> None:
    config = _phase8_config(tmp_path)
    dry_run = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=True,
    )
    repo = TransferRepository(config.database_path)
    review_decision = next(
        decision
        for decision in repo.load_match_decisions(dry_run.transfer_run_id)
        if decision.source_track.platform_track_id == "source-review"
    )
    repo.save_user_override(
        dry_run.transfer_run_id,
        review_decision.source_track.internal_id,
        status=MatchStatus.USER_APPROVED,
        selected_candidate=review_decision.candidates[0],
    )
    _seed_mock_destination(config, "reviewed-playlist")

    execute = execute_transfer_run(
        config,
        destination_platform="mock",
        transfer_run_id=dry_run.transfer_run_id,
        destination_playlist_id="reviewed-playlist",
    )

    writes = json.loads(config.mock_writes_path.read_text(encoding="utf-8"))
    assert execute.written_count == 2
    assert execute.transfer_run_id == dry_run.transfer_run_id
    assert writes["reviewed-playlist"]["track_ids"] == ["dest-exact", "dest-review"]


def test_phase8_write_run_rejects_destination_playlist_changes(tmp_path) -> None:
    config = _phase8_config(tmp_path)
    dry_run = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=True,
    )
    _seed_mock_destination(config, "first-playlist")
    execute_transfer_run(
        config,
        destination_platform="mock",
        transfer_run_id=dry_run.transfer_run_id,
        destination_playlist_id="first-playlist",
    )

    with pytest.raises(ValueError, match="already targets destination playlist first-playlist"):
        execute_transfer_run(
            config,
            destination_platform="mock",
            transfer_run_id=dry_run.transfer_run_id,
            destination_playlist_id="second-playlist",
        )


def test_phase8_write_run_allows_normalized_destination_target_upgrade(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    source = StaticSourceAdapter()
    destination = NormalizingDestinationAdapter()

    dry_run = run_transfer_with_adapters(
        source,
        destination,
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="9712240561",
    )

    result = execute_transfer_run_with_adapter(
        destination,
        transfer_run_id=dry_run.transfer_run_id,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="9712240561",
    )

    run = TransferRepository(database_path).load_run(dry_run.transfer_run_id)
    assert result.destination_playlist_id == "35:9712240561"
    assert run.destination_playlist_id == "35:9712240561"
    assert destination.playlist_ids == ["35:9712240561"]


def test_phase8_write_run_allows_normalized_destination_target_reuse(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    source = StaticSourceAdapter()
    destination = UrlNormalizingDestinationAdapter()

    dry_run = run_transfer_with_adapters(
        source,
        destination,
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="https://open.spotify.com/playlist/playlist-1",
    )

    result = execute_transfer_run_with_adapter(
        destination,
        transfer_run_id=dry_run.transfer_run_id,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="playlist-1",
    )

    run = TransferRepository(database_path).load_run(dry_run.transfer_run_id)
    assert result.destination_playlist_id == "playlist-1"
    assert run.destination_playlist_id == "playlist-1"
    assert destination.playlist_ids == ["playlist-1"]


def test_phase8_run_keys_differ_by_destination_target_type(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    source = StaticSourceAdapter()

    playlist_run = run_transfer_with_adapters(
        source,
        FlakyDestinationAdapter(fail_after_successes=None),
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=database_path,
        output_dir=tmp_path / "reports",
    )
    liked_run = run_transfer_with_adapters(
        source,
        FlakyDestinationAdapter(fail_after_successes=None),
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_target_type="liked_songs",
    )

    assert liked_run.transfer_run_id != playlist_run.transfer_run_id
    assert TransferRepository(database_path).load_run(
        liked_run.transfer_run_id
    ).metadata["destination_target_type"] == "liked_songs"


def test_phase8_write_run_rejects_destination_target_type_changes(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    dry_run = run_transfer_with_adapters(
        StaticSourceAdapter(),
        LibraryDestinationAdapter(existing_track_ids=set()),
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_target_type="liked_songs",
    )

    with pytest.raises(ValueError, match="destination target type liked_songs"):
        execute_transfer_run_with_adapter(
            LibraryDestinationAdapter(existing_track_ids=set()),
            transfer_run_id=dry_run.transfer_run_id,
            database_path=database_path,
            output_dir=tmp_path / "reports",
            destination_playlist_id="playlist-1",
            destination_target_type="playlist",
        )


def test_phase8_liked_songs_write_skips_existing_and_writes_missing(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = LibraryDestinationAdapter(existing_track_ids={"dest-1"})
    dry_run = run_transfer_with_adapters(
        TwoTrackSourceAdapter(),
        destination,
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_target_type="liked_songs",
    )

    result = execute_transfer_run_with_adapter(
        destination,
        transfer_run_id=dry_run.transfer_run_id,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_target_type="liked_songs",
    )

    summary = _summary_report(result)
    assert result.destination_playlist_id == "liked_songs"
    assert result.written_count == 1
    assert destination.added_target_batches == [("liked_songs", "liked_songs", ["dest-2"])]
    assert summary["write_skipped_existing_count"] == 1


def test_phase8_liked_songs_write_normalizes_persisted_plain_target(
    tmp_path,
) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = NormalizingLibraryDestinationAdapter(existing_track_ids=set())
    dry_run = run_transfer_with_adapters(
        StaticSourceAdapter(),
        destination,
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="12345",
        destination_target_type="liked_songs",
    )

    result = execute_transfer_run_with_adapter(
        destination,
        transfer_run_id=dry_run.transfer_run_id,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="12345",
        destination_target_type="liked_songs",
    )

    run = TransferRepository(database_path).load_run(dry_run.transfer_run_id)
    assert result.destination_playlist_id == "201:12345"
    assert run.destination_playlist_id == "201:12345"
    assert destination.added_target_batches == [("liked_songs", "201:12345", ["dest-1"])]
    assert destination.target_validations == [("liked_songs", "12345")]


def test_phase8_liked_songs_write_reuses_resolved_target_for_configured_plain_id(
    tmp_path,
) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = NormalizingLibraryDestinationAdapter(existing_track_ids=set())
    dry_run = run_transfer_with_adapters(
        StaticSourceAdapter(),
        destination,
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="201:12345",
        destination_target_type="liked_songs",
    )
    destination.target_validations.clear()

    result = execute_transfer_run_with_adapter(
        destination,
        transfer_run_id=dry_run.transfer_run_id,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="12345",
        destination_target_type="liked_songs",
    )

    assert result.destination_playlist_id == "201:12345"
    assert destination.target_validations == []
    assert destination.added_target_batches == [("liked_songs", "201:12345", ["dest-1"])]


def test_phase8_mock_liked_songs_write_uses_mock_writes_store(tmp_path) -> None:
    config = _phase8_config(tmp_path)
    dry_run = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=True,
        destination_target_type="liked_songs",
    )

    result = execute_transfer_run(
        config,
        destination_platform="mock",
        transfer_run_id=dry_run.transfer_run_id,
        destination_target_type="liked_songs",
    )

    assert config.mock_writes_path is not None
    writes = json.loads(config.mock_writes_path.read_text(encoding="utf-8"))
    assert result.destination_playlist_id == MOCK_LIKED_SONGS_TARGET_ID
    assert writes[MOCK_LIKED_SONGS_TARGET_ID]["target_type"] == "liked_songs"
    assert writes[MOCK_LIKED_SONGS_TARGET_ID]["track_ids"] == ["dest-exact"]


def test_phase8_match_rejects_invalid_static_write_target_config(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"

    with pytest.raises(
        ValueError,
        match="create_playlist is only supported for playlist destination targets",
    ):
        run_transfer_with_adapters(
            StaticSourceAdapter(),
            LibraryDestinationAdapter(existing_track_ids=set()),
            source_playlist_id="source-playlist",
            dry_run=True,
            database_path=database_path,
            output_dir=tmp_path / "reports",
            create_playlist_name="Copied",
            destination_target_type="liked_songs",
        )

    assert database_path.exists() is False


def test_phase8_match_rejects_spotify_liked_songs_destination_playlist_id(
    tmp_path,
) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = LibraryDestinationAdapter(existing_track_ids=set())
    destination.platform_name = "spotify"

    with pytest.raises(
        ValueError,
        match="Spotify Liked Songs does not accept destination_playlist_id",
    ):
        run_transfer_with_adapters(
            StaticSourceAdapter(),
            destination,
            source_playlist_id="source-playlist",
            dry_run=True,
            database_path=database_path,
            output_dir=tmp_path / "reports",
            destination_playlist_id="playlist-1",
            destination_target_type="liked_songs",
        )

    assert database_path.exists() is False


def test_phase8_match_rejects_qqmusic_liked_songs_without_destination_playlist_id(
    tmp_path,
) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = LibraryDestinationAdapter(existing_track_ids=set())
    destination.platform_name = "qqmusic"

    with pytest.raises(
        ValueError,
        match="QQ Music liked_songs writes require destination_playlist_id",
    ):
        run_transfer_with_adapters(
            StaticSourceAdapter(),
            destination,
            source_playlist_id="source-playlist",
            dry_run=True,
            database_path=database_path,
            output_dir=tmp_path / "reports",
            destination_target_type="liked_songs",
        )

    assert database_path.exists() is False


def test_phase8_match_allows_qqmusic_liked_songs_with_destination_playlist_id(
    tmp_path,
) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = LibraryDestinationAdapter(existing_track_ids=set())
    destination.platform_name = "qqmusic"

    result = run_transfer_with_adapters(
        StaticSourceAdapter(),
        destination,
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="9712240561",
        destination_target_type="liked_songs",
    )

    run = TransferRepository(database_path).load_run(result.transfer_run_id)
    assert run.destination_playlist_id == "9712240561"
    assert run.metadata["destination_target_type"] == "liked_songs"


def test_phase8_write_rejects_invalid_static_write_target_config(tmp_path) -> None:
    with pytest.raises(
        ValueError,
        match="create_playlist is only supported for playlist destination targets",
    ):
        execute_transfer_run_with_adapter(
            LibraryDestinationAdapter(existing_track_ids=set()),
            transfer_run_id="missing-run",
            database_path=tmp_path / "transfer.sqlite",
            output_dir=tmp_path / "reports",
            create_playlist_name="Copied",
            destination_target_type="liked_songs",
        )


def test_phase8_write_run_rejects_destination_platform_mismatch(tmp_path) -> None:
    config = _phase8_config(tmp_path)
    dry_run = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=True,
    )

    with pytest.raises(PreflightError, match="persisted run destination is mock, not flaky"):
        execute_transfer_run_with_adapter(
            FlakyDestinationAdapter(fail_after_successes=None),
            transfer_run_id=dry_run.transfer_run_id,
            database_path=config.database_path,
            output_dir=config.report_output_dir,
            destination_playlist_id="wrong-platform",
        )


def test_phase8_write_run_rejects_missing_destination_target(tmp_path) -> None:
    config = _phase8_config(tmp_path)
    dry_run = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=True,
    )

    with pytest.raises(ValueError, match="write target is required"):
        execute_transfer_run(
            config,
            destination_platform="mock",
            transfer_run_id=dry_run.transfer_run_id,
        )


def test_phase8_write_run_rejects_conflicting_destination_targets(tmp_path) -> None:
    config = _phase8_config(tmp_path)
    dry_run = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=True,
    )

    with pytest.raises(ValueError, match="choose either destination_playlist_id"):
        execute_transfer_run(
            config,
            destination_platform="mock",
            transfer_run_id=dry_run.transfer_run_id,
            destination_playlist_id="existing-playlist",
            create_playlist_name="Copied",
        )


def test_phase8_write_run_validates_existing_destination_target(tmp_path) -> None:
    config = _phase8_config(tmp_path)
    dry_run = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=True,
    )

    with pytest.raises(ValidationFailure, match="mock destination playlist not found"):
        execute_transfer_run(
            config,
            destination_platform="mock",
            transfer_run_id=dry_run.transfer_run_id,
            destination_playlist_id="missing-playlist",
        )


def test_phase8_resume_skips_recorded_writes(tmp_path) -> None:
    config = _phase8_config(tmp_path)
    _seed_mock_destination(config, "existing-playlist")
    events: list[ProgressEvent] = []
    first = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=False,
        destination_playlist_id="existing-playlist",
        progress_reporter=events.append,
    )

    second = run_transfer(
        config,
        source_platform="mock",
        destination_platform="mock",
        source_playlist_id="source-playlist",
        dry_run=False,
        destination_playlist_id="existing-playlist",
        progress_reporter=events.append,
    )

    writes = json.loads(config.mock_writes_path.read_text(encoding="utf-8"))
    summary = _summary_report(second)
    assert first.transfer_run_id == second.transfer_run_id
    assert second.written_count == 0
    assert second.skipped_count == 1
    assert writes["existing-playlist"]["track_ids"] == ["dest-exact"]
    assert summary["write_skipped_resume_count"] == 1
    assert summary["write_skipped_existing_count"] == 0
    assert TransferRepository(config.database_path).load_metrics(
        first.transfer_run_id
    ).write_success_count == 1
    write_events = [
        (event.phase, event.current, event.total, event.label)
        for event in events
        if event.phase == "write"
    ]
    assert write_events.count(("write", 0, 1, "Checking destination for existing tracks...")) == 1
    assert write_events[-1] == ("write", 0, 0, "No pending tracks to write")


def test_phase8_resume_skips_recorded_destination_duplicate_proofs(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = ReadableDestinationAdapter(existing_track_ids={"dest-1"})
    events: list[ProgressEvent] = []

    first = run_transfer_with_adapters(
        StaticSourceAdapter(),
        destination,
        source_playlist_id="source-playlist",
        dry_run=False,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="existing-playlist",
        progress_reporter=events.append,
    )
    second = run_transfer_with_adapters(
        StaticSourceAdapter(),
        destination,
        source_playlist_id="source-playlist",
        dry_run=False,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="existing-playlist",
        progress_reporter=events.append,
    )

    summary = _summary_report(second)
    assert first.transfer_run_id == second.transfer_run_id
    assert second.written_count == 0
    assert second.skipped_count == 1
    assert destination.destination_read_count == 1
    assert summary["write_skipped_existing_count"] == 1
    assert summary["write_skipped_resume_count"] == 1
    assert [
        (event.phase, event.current, event.total, event.label)
        for event in events
        if event.phase == "write"
    ] == [
        ("write", 0, 1, "Checking destination for existing tracks..."),
        ("write", 0, 0, "No new tracks to write"),
        ("write", 0, 0, "No pending tracks to write"),
    ]


def test_phase8_partial_write_failure_records_success_before_resume(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = FlakyDestinationAdapter(fail_after_successes=1)

    with pytest.raises(RuntimeError, match="simulated write failure"):
        run_transfer_with_adapters(
            TwoTrackSourceAdapter(),
            destination,
            source_playlist_id="source-playlist",
            dry_run=False,
            database_path=database_path,
            output_dir=tmp_path / "reports",
            destination_playlist_id="existing-playlist",
        )

    repo = TransferRepository(database_path)
    run_id = repo.find_run_id("static-source|flaky|source-playlist|existing-playlist|write")
    assert run_id is not None
    assert destination.added_track_ids == ["dest-1"]
    assert repo.load_metrics(run_id).write_success_count == 1
    assert repo.load_metrics(run_id).write_failure_count == 1

    destination.fail_after_successes = None
    resumed = run_transfer_with_adapters(
        TwoTrackSourceAdapter(),
        destination,
        source_playlist_id="source-playlist",
        dry_run=False,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="existing-playlist",
    )

    assert resumed.transfer_run_id == run_id
    assert resumed.written_count == 1
    assert destination.added_track_ids == ["dest-1", "dest-2"]
    assert repo.load_metrics(run_id).write_success_count == 2


def test_match_pause_persists_completed_batch_and_resume_skips_it(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    first_destination = PausingSearchDestinationAdapter(pause_on_query="beta")
    events: list[ProgressEvent] = []

    with pytest.raises(MatchRunPaused) as exc_info:
        run_transfer_with_adapters(
            ThreeTrackSourceAdapter(),
            first_destination,
            source_playlist_id="source-playlist",
            dry_run=True,
            database_path=database_path,
            output_dir=tmp_path / "reports",
            progress_reporter=events.append,
        )

    pause = exc_info.value
    repo = TransferRepository(database_path)
    decisions_after_pause = repo.load_match_decisions(pause.transfer_run_id)
    assert pause.completed_count == 1
    assert [decision.source_track.platform_track_id for decision in decisions_after_pause] == [
        "source-1"
    ]
    assert events[-1].phase == "match"
    assert events[-1].label == "Beta"

    second_destination = PausingSearchDestinationAdapter(pause_on_query=None)
    resumed = run_transfer_with_adapters(
        ThreeTrackSourceAdapter(),
        second_destination,
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=database_path,
        output_dir=tmp_path / "reports",
    )

    decisions_after_resume = repo.load_match_decisions(resumed.transfer_run_id)
    assert resumed.transfer_run_id == pause.transfer_run_id
    assert [decision.source_track.platform_track_id for decision in decisions_after_resume] == [
        "source-1",
        "source-2",
        "source-3",
    ]
    assert not any("alpha" in query for query in second_destination.search_queries)


def test_spotify_temporary_server_pause_persists_completed_batch(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = ServerErrorPausingDestinationAdapter()

    with pytest.raises(MatchRunPaused) as exc_info:
        run_transfer_with_adapters(
            ThreeTrackSourceAdapter(),
            destination,
            source_playlist_id="source-playlist",
            dry_run=True,
            database_path=database_path,
            output_dir=tmp_path / "reports",
        )

    pause = exc_info.value
    repo = TransferRepository(database_path)
    decisions_after_pause = repo.load_match_decisions(pause.transfer_run_id)
    assert pause.completed_count == 1
    assert pause.retry_after_seconds == 900
    assert "temporary server failures" in pause.reason
    assert [decision.source_track.platform_track_id for decision in decisions_after_pause] == [
        "source-1"
    ]


def test_live_match_pauses_before_exceeding_fresh_search_budget_and_resumes(
    tmp_path,
) -> None:
    database_path = tmp_path / "transfer.sqlite"
    first_destination = LiveSearchDestinationAdapter()

    with pytest.raises(MatchRunPaused) as exc_info:
        run_transfer_with_adapters(
            ManyTrackSourceAdapter(track_count=501),
            first_destination,
            source_playlist_id="source-playlist",
            dry_run=True,
            database_path=database_path,
            output_dir=tmp_path / "reports",
        )

    pause = exc_info.value
    repo = TransferRepository(database_path)
    assert pause.completed_count == 500
    assert "fresh search budget" in pause.reason
    assert len(first_destination.search_queries) == 500
    assert len(repo.load_match_decisions(pause.transfer_run_id)) == 500

    second_destination = LiveSearchDestinationAdapter()
    resumed = run_transfer_with_adapters(
        ManyTrackSourceAdapter(track_count=501),
        second_destination,
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=database_path,
        output_dir=tmp_path / "reports",
    )

    assert resumed.transfer_run_id == pause.transfer_run_id
    assert len(second_destination.search_queries) == 1
    assert len(repo.load_match_decisions(resumed.transfer_run_id)) == 501


def test_live_match_budget_counts_each_adaptive_fresh_search(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = EmptyLiveSearchDestinationAdapter()

    with pytest.raises(MatchRunPaused) as exc_info:
        run_transfer_with_adapters(
            DescriptorManyTrackSourceAdapter(track_count=251),
            destination,
            source_playlist_id="source-playlist",
            dry_run=True,
            database_path=database_path,
            output_dir=tmp_path / "reports",
        )

    pause = exc_info.value
    repo = TransferRepository(database_path)
    assert pause.completed_count == 250
    assert "fresh search budget" in pause.reason
    assert len(destination.search_queries) == 500
    assert len(repo.load_match_decisions(pause.transfer_run_id)) == 250


def test_live_match_budget_pauses_before_versioned_fallback_when_exhausted(
    tmp_path,
) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = EmptyLiveSearchDestinationAdapter()

    with pytest.raises(MatchRunPaused) as exc_info:
        run_transfer_with_adapters(
            MixedBudgetSourceAdapter(),
            destination,
            source_playlist_id="source-playlist",
            dry_run=True,
            database_path=database_path,
            output_dir=tmp_path / "reports",
        )

    pause = exc_info.value
    repo = TransferRepository(database_path)
    assert pause.completed_count == 250
    assert "fresh search budget" in pause.reason
    assert len(destination.search_queries) == 500
    assert destination.search_queries[-1] == "versioned 250 live artist"
    assert "versioned 250 artist" not in destination.search_queries
    assert len(repo.load_match_decisions(pause.transfer_run_id)) == 250


def test_live_match_uses_version_specific_query_then_broad_fallback(tmp_path) -> None:
    destination = EmptyLiveSearchDestinationAdapter()

    run_transfer_with_adapters(
        VersionedTrackSourceAdapter(),
        destination,
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
    )

    assert destination.search_queries == ["missing live artist", "missing artist"]


def test_phase8_write_resume_keeps_persisted_candidate_after_search_drift(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = FlakyDestinationAdapter(fail_after_successes=1)

    with pytest.raises(RuntimeError, match="simulated write failure"):
        run_transfer_with_adapters(
            TwoTrackSourceAdapter(),
            destination,
            source_playlist_id="source-playlist",
            dry_run=False,
            database_path=database_path,
            output_dir=tmp_path / "reports",
            destination_playlist_id="existing-playlist",
        )

    destination.fail_after_successes = None
    destination.alpha_track_id = "dest-1-drifted"
    resumed = run_transfer_with_adapters(
        TwoTrackSourceAdapter(),
        destination,
        source_playlist_id="source-playlist",
        dry_run=False,
        database_path=database_path,
        output_dir=tmp_path / "reports",
        destination_playlist_id="existing-playlist",
    )

    assert resumed.written_count == 1
    assert destination.added_track_ids == ["dest-1", "dest-2"]


def test_phase8_emits_match_progress_events(tmp_path) -> None:
    events: list[ProgressEvent] = []

    run_transfer_with_adapters(
        TwoTrackSourceAdapter(),
        FlakyDestinationAdapter(fail_after_successes=None),
        source_playlist_id="source-playlist",
        dry_run=True,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
        progress_reporter=events.append,
    )

    assert [
        (event.phase, event.current, event.total, event.label)
        for event in events
        if event.phase == "match"
    ] == [
        ("match", 0, 2, None),
        ("match", 0, 2, "Alpha"),
        ("match", 1, 2, None),
        ("match", 1, 2, "Beta"),
        ("match", 2, 2, None),
    ]


def test_phase8_emits_write_progress_events(tmp_path) -> None:
    events: list[ProgressEvent] = []

    run_transfer_with_adapters(
        TwoTrackSourceAdapter(),
        FlakyDestinationAdapter(fail_after_successes=None),
        source_playlist_id="source-playlist",
        dry_run=False,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
        destination_playlist_id="existing-playlist",
        progress_reporter=events.append,
    )

    assert [
        (event.phase, event.current, event.total, event.label)
        for event in events
        if event.phase == "write"
    ] == [
        ("write", 0, 2, "Checking destination for existing tracks..."),
        ("write", 0, 2, None),
        ("write", 1, 2, "Alpha"),
        ("write", 2, 2, "Beta"),
    ]


def test_phase8_progress_writer_failure_records_first_incomplete_track(tmp_path) -> None:
    database_path = tmp_path / "transfer.sqlite"
    destination = ProgressFailureDestinationAdapter()

    with pytest.raises(RuntimeError, match="simulated progress failure"):
        run_transfer_with_adapters(
            TwoTrackSourceAdapter(),
            destination,
            source_playlist_id="source-playlist",
            dry_run=False,
            database_path=database_path,
            output_dir=tmp_path / "reports",
            destination_playlist_id="existing-playlist",
        )

    repo = TransferRepository(database_path)
    run_id = repo.find_run_id("static-source|flaky|source-playlist|existing-playlist|write")
    assert run_id is not None
    metrics = repo.load_metrics(run_id)
    assert metrics.write_success_count == 1
    assert metrics.write_failure_count == 1


def test_phase8_preflight_rejects_non_writable_destination_for_write(tmp_path) -> None:
    source = StaticSourceAdapter()
    destination = SearchOnlyDestinationAdapter()

    result = validate_transfer_preflight(
        source,
        destination,
        dry_run=False,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
    )

    assert result.ok is False
    assert result.issues == ("search-only cannot write destination playlists",)
    with pytest.raises(PreflightError):
        run_transfer_with_adapters(
            source,
            destination,
            source_playlist_id="source-playlist",
            dry_run=False,
            database_path=tmp_path / "transfer.sqlite",
            output_dir=tmp_path / "reports",
        )


def test_phase8_preflight_reports_missing_spotify_credentials(tmp_path) -> None:
    source = MockAdapter(
        playlists={"source-playlist": Playlist(name="Source", tracks=[])},
        catalog=[],
    )
    destination = SpotifyAdapter(SpotifyConfig())

    result = validate_transfer_preflight(
        source,
        destination,
        dry_run=True,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
    )

    assert result.ok is False
    assert result.issues == (
        (
            "Spotify OAuth credentials are missing: "
            "SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REDIRECT_URI"
        ),
    )


def test_phase8_preflight_requires_spotify_oauth_for_dry_run_search(tmp_path) -> None:
    source = MockAdapter(
        playlists={"source-playlist": Playlist(name="Source", tracks=[])},
        catalog=[],
    )
    destination = SpotifyAdapter(SpotifyConfig(client_id="client-id", client_secret="secret"))

    result = validate_transfer_preflight(
        source,
        destination,
        dry_run=True,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
    )

    assert result.ok is False
    assert result.issues == (
        "Spotify OAuth credentials are missing: SPOTIFY_REDIRECT_URI",
    )


def test_phase8_preflight_requires_spotify_oauth_for_source_playlist_read(tmp_path) -> None:
    source = SpotifyAdapter(SpotifyConfig(client_id="client-id", client_secret="secret"))
    destination = MockAdapter(
        playlists={"unused": Playlist(name="Unused", tracks=[])},
        catalog=[],
    )

    result = validate_transfer_preflight(
        source,
        destination,
        dry_run=True,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
    )

    assert result.ok is False
    assert result.issues == (
        "Spotify OAuth credentials are required for playlist reads: SPOTIFY_REDIRECT_URI",
    )


def test_phase8_preflight_allows_spotify_oauth_for_source_playlist_read(tmp_path) -> None:
    source = SpotifyAdapter(
        SpotifyConfig(
            client_id="client-id",
            client_secret="secret",
            redirect_uri="http://127.0.0.1:8888/callback",
        )
    )
    destination = MockAdapter(
        playlists={"unused": Playlist(name="Unused", tracks=[])},
        catalog=[],
    )

    result = validate_transfer_preflight(
        source,
        destination,
        dry_run=True,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
    )

    assert result.ok is True


def test_phase8_preflight_requires_spotify_oauth_for_write(tmp_path) -> None:
    source = MockAdapter(
        playlists={"source-playlist": Playlist(name="Source", tracks=[])},
        catalog=[],
    )
    destination = SpotifyAdapter(SpotifyConfig(client_id="client-id", client_secret="secret"))

    result = validate_transfer_preflight(
        source,
        destination,
        dry_run=False,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
    )

    assert result.ok is False
    assert result.issues == (
        "Spotify OAuth credentials are required for write operations: SPOTIFY_REDIRECT_URI",
    )


def test_phase8_preflight_allows_spotify_oauth_for_write(tmp_path) -> None:
    source = MockAdapter(
        playlists={"source-playlist": Playlist(name="Source", tracks=[])},
        catalog=[],
    )
    destination = SpotifyAdapter(
        SpotifyConfig(
            client_id="client-id",
            client_secret="secret",
            redirect_uri="http://127.0.0.1:8888/callback",
        )
    )

    result = validate_transfer_preflight(
        source,
        destination,
        dry_run=False,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
    )

    assert result.ok is True


def test_phase8_preflight_allows_qqmusic_anonymous_dry_run(tmp_path) -> None:
    source = StaticSourceAdapter()
    destination = QQMusicAdapter(config=QQMusicConfig())

    result = validate_transfer_preflight(
        source,
        destination,
        dry_run=True,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
    )

    assert result.ok is True


def test_phase8_preflight_requires_qqmusic_credentials_for_write(tmp_path) -> None:
    source = StaticSourceAdapter()
    destination = QQMusicAdapter(config=QQMusicConfig())

    result = validate_transfer_preflight(
        source,
        destination,
        dry_run=False,
        database_path=tmp_path / "transfer.sqlite",
        output_dir=tmp_path / "reports",
    )

    assert result.ok is False
    assert result.issues == ("QQ Music credentials are missing: QQMUSIC_CREDENTIAL_PATH",)


class StaticSourceAdapter(BasePlatform):
    platform_name = "static-source"
    capabilities = PlatformCapabilities(supports_read=True)

    def authenticate(self) -> None:
        return None

    def get_playlist(self, playlist_id_or_url: str) -> Playlist:
        assert playlist_id_or_url == "source-playlist"
        return Playlist(
            name="Source",
            platform="static-source",
            platform_playlist_id="source-playlist",
            tracks=[UniversalTrack(title="Alpha", artists=["Artist"], platform="static-source")],
        )

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        del query, limit
        return []

    def create_playlist(self, name: str, description: str | None = None) -> str:
        del name, description
        return "unused"

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        del playlist_id, track_ids


class TwoTrackSourceAdapter(BasePlatform):
    platform_name = "static-source"
    capabilities = PlatformCapabilities(supports_read=True)

    def authenticate(self) -> None:
        return None

    def get_playlist(self, playlist_id_or_url: str) -> Playlist:
        assert playlist_id_or_url == "source-playlist"
        return Playlist(
            name="Source",
            platform="static-source",
            platform_playlist_id="source-playlist",
            tracks=[
                UniversalTrack(
                    internal_id=UUID("00000000-0000-0000-0000-000000000001"),
                    title="Alpha",
                    artists=["Artist"],
                    platform="static-source",
                    platform_track_id="source-1",
                    duration_seconds=180,
                ),
                UniversalTrack(
                    internal_id=UUID("00000000-0000-0000-0000-000000000002"),
                    title="Beta",
                    artists=["Artist"],
                    platform="static-source",
                    platform_track_id="source-2",
                    duration_seconds=180,
                ),
            ],
        )

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        del query, limit
        return []

    def create_playlist(self, name: str, description: str | None = None) -> str:
        del name, description
        return "unused"

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        del playlist_id, track_ids


class ThreeTrackSourceAdapter(BasePlatform):
    platform_name = "static-source"
    capabilities = PlatformCapabilities(supports_read=True)

    def authenticate(self) -> None:
        return None

    def get_playlist(self, playlist_id_or_url: str) -> Playlist:
        assert playlist_id_or_url == "source-playlist"
        return Playlist(
            name="Source",
            platform="static-source",
            platform_playlist_id="source-playlist",
            tracks=[
                UniversalTrack(
                    internal_id=UUID("00000000-0000-0000-0000-000000000001"),
                    title="Alpha",
                    artists=["Artist"],
                    platform="static-source",
                    platform_track_id="source-1",
                    duration_seconds=180,
                ),
                UniversalTrack(
                    internal_id=UUID("00000000-0000-0000-0000-000000000002"),
                    title="Beta",
                    artists=["Artist"],
                    platform="static-source",
                    platform_track_id="source-2",
                    duration_seconds=180,
                ),
                UniversalTrack(
                    internal_id=UUID("00000000-0000-0000-0000-000000000003"),
                    title="Gamma",
                    artists=["Artist"],
                    platform="static-source",
                    platform_track_id="source-3",
                    duration_seconds=180,
                ),
            ],
        )

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        del query, limit
        return []

    def create_playlist(self, name: str, description: str | None = None) -> str:
        del name, description
        return "unused"

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        del playlist_id, track_ids


class ManyTrackSourceAdapter(BasePlatform):
    platform_name = "static-source"
    capabilities = PlatformCapabilities(supports_read=True)

    def __init__(self, *, track_count: int) -> None:
        self.track_count = track_count

    def authenticate(self) -> None:
        return None

    def get_playlist(self, playlist_id_or_url: str) -> Playlist:
        assert playlist_id_or_url == "source-playlist"
        return Playlist(
            name="Source",
            platform="static-source",
            platform_playlist_id="source-playlist",
            tracks=[
                UniversalTrack(
                    internal_id=UUID(f"00000000-0000-0000-0000-{index + 1:012d}"),
                    title=f"Track {index + 1}",
                    artists=["Artist"],
                    platform="static-source",
                    platform_track_id=f"source-{index + 1}",
                    duration_seconds=180,
                )
                for index in range(self.track_count)
            ],
        )

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        del query, limit
        return []

    def create_playlist(self, name: str, description: str | None = None) -> str:
        del name, description
        return "unused"

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        del playlist_id, track_ids


class DescriptorManyTrackSourceAdapter(BasePlatform):
    platform_name = "static-source"
    capabilities = PlatformCapabilities(supports_read=True)

    def __init__(self, *, track_count: int) -> None:
        self.track_count = track_count

    def authenticate(self) -> None:
        return None

    def get_playlist(self, playlist_id_or_url: str) -> Playlist:
        assert playlist_id_or_url == "source-playlist"
        return Playlist(
            name="Source",
            platform="static-source",
            platform_playlist_id="source-playlist",
            tracks=[
                UniversalTrack(
                    internal_id=UUID(f"00000000-0000-0000-0001-{index + 1:012d}"),
                    title=f"Track {index + 1} (From Game)",
                    artists=["Artist"],
                    platform="static-source",
                    platform_track_id=f"source-descriptor-{index + 1}",
                    duration_seconds=180,
                )
                for index in range(self.track_count)
            ],
        )

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        del query, limit
        return []

    def create_playlist(self, name: str, description: str | None = None) -> str:
        del name, description
        return "unused"

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        del playlist_id, track_ids


class MixedBudgetSourceAdapter(BasePlatform):
    platform_name = "static-source"
    capabilities = PlatformCapabilities(supports_read=True)

    def authenticate(self) -> None:
        return None

    def get_playlist(self, playlist_id_or_url: str) -> Playlist:
        assert playlist_id_or_url == "source-playlist"
        tracks = [
            UniversalTrack(
                internal_id=UUID("00000000-0000-0000-0002-000000000001"),
                title="Normal Track",
                artists=["Artist"],
                platform="static-source",
                platform_track_id="source-normal-1",
                duration_seconds=180,
            )
        ]
        tracks.extend(
            UniversalTrack(
                internal_id=UUID(f"00000000-0000-0000-0002-{index + 2:012d}"),
                title=f"Versioned {index + 1} (Live)",
                artists=["Artist"],
                platform="static-source",
                platform_track_id=f"source-versioned-{index + 1}",
                duration_seconds=180,
            )
            for index in range(250)
        )
        return Playlist(
            name="Source",
            platform="static-source",
            platform_playlist_id="source-playlist",
            tracks=tracks,
        )

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        del query, limit
        return []

    def create_playlist(self, name: str, description: str | None = None) -> str:
        del name, description
        return "unused"

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        del playlist_id, track_ids


class VersionedTrackSourceAdapter(BasePlatform):
    platform_name = "static-source"
    capabilities = PlatformCapabilities(supports_read=True)

    def authenticate(self) -> None:
        return None

    def get_playlist(self, playlist_id_or_url: str) -> Playlist:
        assert playlist_id_or_url == "source-playlist"
        return Playlist(
            name="Source",
            platform="static-source",
            platform_playlist_id="source-playlist",
            tracks=[
                UniversalTrack(
                    internal_id=UUID("00000000-0000-0000-0000-000000000901"),
                    title="Missing (Live)",
                    artists=["Artist"],
                    platform="static-source",
                    platform_track_id="source-live",
                    duration_seconds=180,
                )
            ],
        )

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        del query, limit
        return []

    def create_playlist(self, name: str, description: str | None = None) -> str:
        del name, description
        return "unused"

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        del playlist_id, track_ids


class FlakyDestinationAdapter(BasePlatform):
    platform_name = "flaky"
    capabilities = PlatformCapabilities(
        supports_read=False,
        supports_search=True,
        supports_write=True,
    )

    def __init__(self, *, fail_after_successes: int | None) -> None:
        self.fail_after_successes = fail_after_successes
        self.added_track_ids: list[str] = []
        self.alpha_track_id = "dest-1"

    def authenticate(self) -> None:
        return None

    def get_playlist(self, playlist_id_or_url: str) -> Playlist:
        del playlist_id_or_url
        raise NotImplementedError

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        del limit
        if "alpha" in query:
            track = UniversalTrack(
                title="Alpha",
                artists=["Artist"],
                platform="flaky",
                platform_track_id=self.alpha_track_id,
                duration_seconds=180,
            )
        elif "beta" in query:
            track = UniversalTrack(
                title="Beta",
                artists=["Artist"],
                platform="flaky",
                platform_track_id="dest-2",
                duration_seconds=180,
            )
        else:
            return []
        return [TrackCandidate(track=track, score=1.0, rank=1, query=query)]

    def create_playlist(self, name: str, description: str | None = None) -> str:
        del name, description
        return "created-playlist"

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        del playlist_id
        if (
            self.fail_after_successes is not None
            and len(self.added_track_ids) >= self.fail_after_successes
        ):
            raise RuntimeError("simulated write failure")
        self.added_track_ids.extend(track_ids)


class PausingSearchDestinationAdapter(FlakyDestinationAdapter):
    platform_name = "pausing-search"

    def __init__(self, *, pause_on_query: str | None) -> None:
        super().__init__(fail_after_successes=None)
        self.pause_on_query = pause_on_query
        self.search_queries: list[str] = []

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        self.search_queries.append(query)
        if self.pause_on_query is not None and self.pause_on_query in query:
            raise RetryBudgetExceeded(
                "pausing-search track search exhausted retry budget",
                operation_name="pausing-search track search",
                attempts=1,
                retry_after_seconds=86400,
            )
        title = query.split(" ", 1)[0].title()
        track = UniversalTrack(
            title=title,
            artists=["Artist"],
            platform=self.platform_name,
            platform_track_id=f"dest-{title.casefold()}",
            duration_seconds=180,
        )
        return [TrackCandidate(track=track, score=1.0, rank=1, query=query)]


class ServerErrorPausingDestinationAdapter(PausingSearchDestinationAdapter):
    platform_name = "spotify"

    def __init__(self) -> None:
        super().__init__(pause_on_query=None)

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        if "beta" in query:
            raise TemporaryServerCircuitOpen(
                "spotify search temporary server errors reached pause threshold",
                operation_name="spotify track search",
                failure_count=5,
                retry_after_seconds=900,
            )
        return super().search_tracks(query, limit=limit)


class LiveSearchDestinationAdapter(FlakyDestinationAdapter):
    platform_name = "spotify"

    def __init__(self) -> None:
        super().__init__(fail_after_successes=None)
        self.search_queries: list[str] = []

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        del limit
        self.search_queries.append(query)
        title = query.removesuffix(" artist").title()
        track = UniversalTrack(
            title=title,
            artists=["Artist"],
            platform=self.platform_name,
            platform_track_id=f"dest-{len(self.search_queries)}",
            duration_seconds=180,
        )
        return [TrackCandidate(track=track, score=1.0, rank=1, query=query)]


class EmptyLiveSearchDestinationAdapter(LiveSearchDestinationAdapter):
    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        del limit
        self.search_queries.append(query)
        return []


class ReadableDestinationAdapter(FlakyDestinationAdapter):
    capabilities = PlatformCapabilities(
        supports_read=True,
        supports_search=True,
        supports_write=True,
    )
    platform_name = "readable"

    def __init__(self, *, existing_track_ids: set[str]) -> None:
        super().__init__(fail_after_successes=None)
        self.existing_track_ids = existing_track_ids
        self.destination_read_count = 0

    def get_destination_track_ids(self, playlist_id: str) -> set[str]:
        assert playlist_id == "existing-playlist"
        self.destination_read_count += 1
        return self.existing_track_ids | set(self.added_track_ids)


class NormalizingDestinationAdapter(FlakyDestinationAdapter):
    platform_name = "normalizing"
    normalizes_destination_playlist_ids = True

    def __init__(self) -> None:
        super().__init__(fail_after_successes=None)
        self.playlist_ids: list[str] = []

    def validate_destination_playlist(self, playlist_id: str) -> str:
        assert playlist_id == "9712240561"
        return "35:9712240561"

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        self.playlist_ids.append(playlist_id)
        super().add_tracks(playlist_id, track_ids)


class UrlNormalizingDestinationAdapter(FlakyDestinationAdapter):
    platform_name = "url-normalizing"
    normalizes_destination_playlist_ids = True

    def __init__(self) -> None:
        super().__init__(fail_after_successes=None)
        self.playlist_ids: list[str] = []

    def validate_destination_playlist(self, playlist_id: str) -> str:
        if playlist_id == "https://open.spotify.com/playlist/playlist-1":
            return "playlist-1"
        assert playlist_id == "playlist-1"
        return playlist_id

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        self.playlist_ids.append(playlist_id)
        super().add_tracks(playlist_id, track_ids)


class LibraryDestinationAdapter(FlakyDestinationAdapter):
    platform_name = "library"

    def __init__(self, *, existing_track_ids: set[str]) -> None:
        super().__init__(fail_after_successes=None)
        self.existing_track_ids = existing_track_ids
        self.added_target_batches: list[tuple[str, str, list[str]]] = []

    def validate_destination_target(
        self,
        target_type: str,
        target_id: str | None,
    ) -> str:
        if target_type == "liked_songs":
            assert target_id in (None, "liked_songs")
            return "liked_songs"
        if target_type == "playlist":
            assert target_id is not None
            return target_id
        raise AssertionError(f"unexpected target type: {target_type}")

    def get_existing_destination_target_track_ids(
        self,
        target_type: str,
        target_id: str,
        track_ids: list[str],
    ) -> set[str]:
        assert target_type == "liked_songs"
        assert target_id == "liked_songs"
        return self.existing_track_ids.intersection(track_ids)

    def destination_target_batch_size(self, target_type: str) -> int:
        assert target_type == "liked_songs"
        return 40

    def add_tracks_to_target(
        self,
        target_type: str,
        target_id: str,
        track_ids: list[str],
    ) -> None:
        self.added_target_batches.append((target_type, target_id, list(track_ids)))
        self.added_track_ids.extend(track_ids)


class NormalizingLibraryDestinationAdapter(LibraryDestinationAdapter):
    def __init__(self, *, existing_track_ids: set[str]) -> None:
        super().__init__(existing_track_ids=existing_track_ids)
        self.target_validations: list[tuple[str, str | None]] = []

    def is_resolved_destination_target(self, target_type: str, target_id: str) -> bool:
        assert target_type == "liked_songs"
        return ":" in target_id

    def destination_target_ids_match(
        self,
        target_type: str,
        left: str,
        right: str,
    ) -> bool:
        assert target_type == "liked_songs"
        return left.split(":", 1)[-1] == right.split(":", 1)[-1]

    def validate_destination_target(
        self,
        target_type: str,
        target_id: str | None,
    ) -> str:
        self.target_validations.append((target_type, target_id))
        assert target_type == "liked_songs"
        if target_id == "12345":
            return "201:12345"
        if target_id == "201:12345":
            return "201:12345"
        raise AssertionError(f"unexpected target id: {target_id}")

    def get_existing_destination_target_track_ids(
        self,
        target_type: str,
        target_id: str,
        track_ids: list[str],
    ) -> set[str]:
        assert target_type == "liked_songs"
        assert target_id == "201:12345"
        return self.existing_track_ids.intersection(track_ids)


class ProgressFailureDestinationAdapter(FlakyDestinationAdapter):
    def __init__(self) -> None:
        super().__init__(fail_after_successes=None)

    def add_tracks_with_progress(
        self,
        playlist_id: str,
        source_track_ids: list[str],
        track_ids: list[str],
        *,
        repository: TransferRepository,
        transfer_run_id: str,
    ) -> int:
        del playlist_id
        repository.record_write_success(transfer_run_id, source_track_ids[0], track_ids[0])
        raise RuntimeError("simulated progress failure")


class SearchOnlyDestinationAdapter(BasePlatform):
    platform_name = "search-only"
    capabilities = PlatformCapabilities(
        supports_read=False,
        supports_search=True,
        supports_write=False,
    )

    def authenticate(self) -> None:
        return None

    def get_playlist(self, playlist_id_or_url: str) -> Playlist:
        del playlist_id_or_url
        raise NotImplementedError

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        del query, limit
        return []

    def create_playlist(self, name: str, description: str | None = None) -> str:
        del name, description
        raise NotImplementedError

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        del playlist_id, track_ids
        raise NotImplementedError
