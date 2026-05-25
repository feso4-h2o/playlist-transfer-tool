import json

from playlist_porter.matching.candidates import match_playlist
from playlist_porter.matching.status import MatchStatus, UnavailableReason
from playlist_porter.models import Playlist, UniversalTrack
from playlist_porter.platforms.mock import MOCK_LIKED_SONGS_TARGET_ID, MockAdapter


def _track(
    title: str,
    artist: str = "Artist",
    *,
    track_id: str | None = None,
    isrc: str | None = None,
    duration: int = 180,
) -> UniversalTrack:
    return UniversalTrack(
        title=title,
        artists=[artist],
        platform="mock",
        platform_track_id=track_id,
        isrc=isrc,
        duration_seconds=duration,
    )


def test_mock_adapter_loads_json_fixtures_and_records_writes(tmp_path) -> None:
    playlists_path = tmp_path / "playlists.json"
    catalog_path = tmp_path / "catalog.json"
    writes_path = tmp_path / "writes.json"
    playlists_path.write_text(
        json.dumps(
            {
                "playlists": [
                    {
                        "id": "source-1",
                        "name": "Source",
                        "tracks": [
                            {
                                "title": "Song",
                                "artists": ["Artist"],
                                "duration_seconds": 180,
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    catalog_path.write_text(
        json.dumps(
            {
                "catalog": [
                    {
                        "id": "dest-1",
                        "title": "Song",
                        "artists": ["Artist"],
                        "duration_seconds": 180,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    adapter = MockAdapter.from_json(
        playlists_path=playlists_path,
        catalog_path=catalog_path,
        writes_path=writes_path,
    )
    playlist = adapter.get_playlist("source-1")
    destination_playlist_id = adapter.create_playlist("Copied", "Fixture write")
    adapter.add_tracks(destination_playlist_id, ["dest-1"])

    assert playlist.name == "Source"
    assert json.loads(writes_path.read_text(encoding="utf-8")) == {
        destination_playlist_id: {
            "description": "Fixture write",
            "name": "Copied",
            "track_ids": ["dest-1"],
        }
    }


def test_mock_adapter_records_liked_songs_target_writes(tmp_path) -> None:
    writes_path = tmp_path / "writes.json"
    adapter = MockAdapter(writes_path=writes_path)

    target_id = adapter.validate_destination_target("liked_songs", None)
    adapter.add_tracks_to_target("liked_songs", target_id, ["dest-1", "dest-2"])

    assert target_id == MOCK_LIKED_SONGS_TARGET_ID
    assert adapter.get_existing_destination_target_track_ids(
        "liked_songs",
        MOCK_LIKED_SONGS_TARGET_ID,
        ["dest-1", "dest-3"],
    ) == {"dest-1", "dest-2"}
    assert json.loads(writes_path.read_text(encoding="utf-8")) == {
        MOCK_LIKED_SONGS_TARGET_ID: {
            "description": None,
            "name": "Liked Songs",
            "target_type": "liked_songs",
            "track_ids": ["dest-1", "dest-2"],
        }
    }


def test_mock_adapter_loads_numeric_json_track_ids_as_strings(tmp_path) -> None:
    playlists_path = tmp_path / "numeric-playlists.json"
    catalog_path = tmp_path / "numeric-catalog.json"
    playlists_path.write_text(
        json.dumps(
            {
                "playlists": [
                    {
                        "id": 123,
                        "name": "Source",
                        "tracks": [
                            {
                                "id": 456,
                                "title": "Song",
                                "artists": ["Artist"],
                                "duration_seconds": 180,
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    catalog_path.write_text(
        json.dumps(
            {
                "catalog": [
                    {
                        "id": 789,
                        "title": "Song",
                        "artists": ["Artist"],
                        "duration_seconds": 180,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    adapter = MockAdapter.from_json(
        playlists_path=playlists_path,
        catalog_path=catalog_path,
    )
    playlist = adapter.get_playlist("123")
    candidates = adapter.search_tracks("song artist")

    assert playlist.tracks[0].platform_track_id == "456"
    assert candidates[0].track.platform_track_id == "789"


def test_mock_adapter_search_preserves_catalog_track_link_evidence(tmp_path) -> None:
    playlists_path = tmp_path / "playlists.json"
    catalog_path = tmp_path / "catalog.json"
    playlists_path.write_text(
        json.dumps(
            {
                "playlists": [
                    {
                        "id": "source-1",
                        "name": "Source",
                        "tracks": [
                            {
                                "title": "Song",
                                "artists": ["Artist"],
                                "duration_seconds": 180,
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    catalog_path.write_text(
        json.dumps(
            {
                "catalog": [
                    {
                        "id": "200030089:1",
                        "platform": "qqmusic",
                        "title": "Song",
                        "artists": ["Artist"],
                        "duration_seconds": 180,
                        "qqmusic_songmid": "001abcDEFghi",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    adapter = MockAdapter.from_json(
        playlists_path=playlists_path,
        catalog_path=catalog_path,
    )
    candidates = adapter.search_tracks("song artist")

    assert candidates[0].track.platform_track_id == "200030089:1"
    assert candidates[0].evidence["qqmusic_songmid"] == "001abcDEFghi"
    assert (
        candidates[0].evidence["qqmusic_url"]
        == "https://y.qq.com/n/ryqq/songDetail/001abcDEFghi"
    )


def test_playlist_matching_runs_end_to_end_with_mock_adapter() -> None:
    playlist = Playlist(
        name="Source",
        tracks=[
            _track("Exact", track_id="source-1", isrc="ISRC1"),
            _track("Missing", track_id="source-2"),
        ],
    )
    adapter = MockAdapter(catalog=[_track("Exact", track_id="dest-1", isrc="ISRC1")])

    decisions = match_playlist(playlist, adapter)

    assert [decision.status for decision in decisions] == [
        MatchStatus.ISRC_EXACT,
        MatchStatus.NOT_FOUND,
    ]
    assert decisions[1].reason_codes == [UnavailableReason.NO_CANDIDATES]
