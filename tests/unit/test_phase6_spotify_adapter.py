from __future__ import annotations

import pytest
from spotipy.exceptions import SpotifyException, SpotifyOauthError

from playlist_porter.config import SpotifyConfig
from playlist_porter.matching.candidates import generate_candidates
from playlist_porter.matching.status import UnavailableReason
from playlist_porter.models import Playlist, TransferRun, UniversalTrack
from playlist_porter.persistence.repositories import TransferRepository
from playlist_porter.platforms.spotify import (
    SPOTIFY_BATCH_LIMIT,
    SPOTIFY_LIBRARY_BATCH_LIMIT,
    SPOTIFY_LIKED_SONGS_TARGET_ID,
    SpotifyAdapter,
)
from playlist_porter.progress import ProgressEvent
from playlist_porter.rate_limit import (
    AdaptiveRequestPacer,
    AuthenticationFailure,
    BackoffConfig,
    RetryBudgetExceeded,
    SpotifyRateLimitPolicy,
    ValidationFailure,
)


class FakeSpotifyClient:
    def __init__(self) -> None:
        self.added_batches: list[tuple[str, list[str]]] = []
        self.saved_track_batches: list[list[str]] = []
        self.saved_contains_batches: list[list[str]] = []
        self.saved_track_ids: set[str] = set()
        self.playlist_item_offsets: list[int] = []

    def playlist(self, playlist_id, fields=None):
        return {
            "id": playlist_id,
            "name": "Source Playlist",
            "description": "fixture playlist",
            "owner": {"id": "owner-1"},
            "external_urls": {"spotify": f"https://open.spotify.com/playlist/{playlist_id}"},
        }

    def playlist_items(self, playlist_id, limit=100, offset=0, additional_types=None):
        del playlist_id, additional_types
        self.playlist_item_offsets.append(offset)
        items = [
            {"track": _spotify_track("track-1", "Alpha", ["Artist"], isrc="USRC17607839")},
            {"track": _spotify_track("track-2", "Beta", ["Artist"], release_date="2020")},
        ]
        page_items = items[offset : offset + limit]
        next_url = "next" if offset + limit < len(items) else None
        return {"items": page_items, "next": next_url}

    def search(self, q, type, limit):
        del type
        if q == "restricted":
            return {
                "tracks": {
                    "items": [
                        _spotify_track(
                            "restricted-track",
                            "Restricted",
                            ["Artist"],
                            is_playable=False,
                            restriction_reason="market",
                        )
                    ]
                }
            }
        return {
            "tracks": {
                "items": [
                    _spotify_track(
                        f"result-{index}",
                        ("Alpha" if index == 0 else "Unrelated"),
                        (["Artist"] if index == 0 else ["Someone Else"]),
                        popularity=80 - index,
                    )
                    for index in range(limit)
                ]
            }
        }

    def current_user_playlist_create(self, name, public, description):
        assert public is False
        return {"id": f"created-{name}-{description}"}

    def current_user(self):
        return {"id": "owner-1"}

    def playlist_add_items(self, playlist_id, uris):
        self.added_batches.append((playlist_id, list(uris)))
        return {"snapshot_id": f"snapshot-{len(self.added_batches)}"}

    def current_user_saved_tracks_add(self, tracks=None):
        track_ids = list(tracks or [])
        self.saved_track_batches.append(track_ids)
        self.saved_track_ids.update(track_ids)
        return None

    def current_user_saved_tracks_contains(self, tracks=None):
        track_ids = list(tracks or [])
        self.saved_contains_batches.append(track_ids)
        return [track_id in self.saved_track_ids for track_id in track_ids]


def test_spotify_authentication_fails_clearly_without_credentials() -> None:
    adapter = SpotifyAdapter(SpotifyConfig())

    with pytest.raises(AuthenticationFailure, match="client_id, client_secret, redirect_uri"):
        adapter.authenticate()


def test_spotify_oauth_authentication_requires_redirect_uri() -> None:
    adapter = SpotifyAdapter(
        SpotifyConfig(
            client_id="client-id",
            client_secret="client-secret",
        )
    )

    with pytest.raises(AuthenticationFailure, match="redirect_uri"):
        adapter.authenticate()


def test_spotify_oauth_errors_explain_full_callback_url_requirement() -> None:
    class OAuthFailureClient(FakeSpotifyClient):
        def playlist(self, playlist_id, fields=None):
            del playlist_id, fields
            raise SpotifyOauthError("400 Client Error: Bad Request for token URL")

    adapter = SpotifyAdapter(client=OAuthFailureClient())

    with pytest.raises(AuthenticationFailure) as exc_info:
        adapter.get_playlist("playlist-1")

    message = str(exc_info.value)
    assert "Spotify OAuth authorization failed" in message
    assert "full callback URL" in message
    assert "?code=..." in message
    assert "400 Client Error" in message


def test_spotify_oauth_auth_supports_search(monkeypatch) -> None:
    created_auth_managers = []
    created_client_options = []

    class RecordingOAuth:
        def __init__(
            self,
            client_id=None,
            client_secret=None,
            redirect_uri=None,
            scope=None,
            cache_path=None,
            open_browser=None,
        ):
            self.client_id = client_id
            self.client_secret = client_secret
            self.redirect_uri = redirect_uri
            self.scope = scope
            self.cache_path = cache_path
            self.open_browser = open_browser

    class RecordingSpotify(FakeSpotifyClient):
        def __init__(self, auth_manager, **client_options):
            super().__init__()
            created_auth_managers.append(auth_manager)
            created_client_options.append(client_options)

    monkeypatch.setattr("playlist_porter.platforms.spotify.SpotifyOAuth", RecordingOAuth)
    monkeypatch.setattr("playlist_porter.platforms.spotify.Spotify", RecordingSpotify)
    adapter = SpotifyAdapter(
        SpotifyConfig(
            client_id="client-id",
            client_secret="client-secret",
            redirect_uri="http://127.0.0.1:8888/callback",
        )
    )

    candidates = adapter.search_tracks("alpha artist")

    assert candidates
    assert adapter._auth_kind == "oauth"
    assert created_auth_managers[0].client_id == "client-id"
    assert created_auth_managers[0].client_secret == "client-secret"
    assert created_auth_managers[0].redirect_uri == "http://127.0.0.1:8888/callback"
    assert created_client_options[0] == {
        "requests_session": False,
        "retries": 0,
        "status_retries": 0,
    }


def test_spotify_oauth_auth_uses_oauth_for_reads(monkeypatch) -> None:
    created_auth_managers = []

    class RecordingOAuth:
        def __init__(
            self,
            client_id=None,
            client_secret=None,
            redirect_uri=None,
            scope=None,
            cache_path=None,
            open_browser=None,
        ):
            self.client_id = client_id
            self.client_secret = client_secret
            self.redirect_uri = redirect_uri
            self.scope = scope
            self.cache_path = cache_path
            self.open_browser = open_browser

    class RecordingSpotify(FakeSpotifyClient):
        def __init__(self, auth_manager, **client_options):
            del client_options
            super().__init__()
            created_auth_managers.append(auth_manager)

    monkeypatch.setattr("playlist_porter.platforms.spotify.SpotifyOAuth", RecordingOAuth)
    monkeypatch.setattr("playlist_porter.platforms.spotify.Spotify", RecordingSpotify)
    adapter = SpotifyAdapter(
        SpotifyConfig(
            client_id="client-id",
            client_secret="client-secret",
            redirect_uri="http://127.0.0.1:8888/callback",
        )
    )

    playlist = adapter.get_playlist("playlist-1")

    assert playlist.platform_playlist_id == "playlist-1"
    assert adapter._auth_kind == "oauth"
    assert created_auth_managers[0].redirect_uri == "http://127.0.0.1:8888/callback"


def test_spotify_oauth_auth_uses_oauth_for_write_operations(monkeypatch) -> None:
    created_auth_managers = []

    class RecordingOAuth:
        def __init__(
            self,
            client_id=None,
            client_secret=None,
            redirect_uri=None,
            scope=None,
            cache_path=None,
            open_browser=None,
        ):
            self.client_id = client_id
            self.client_secret = client_secret
            self.redirect_uri = redirect_uri
            self.scope = scope
            self.cache_path = cache_path
            self.open_browser = open_browser

    class RecordingSpotify(FakeSpotifyClient):
        def __init__(self, auth_manager, **client_options):
            del client_options
            super().__init__()
            created_auth_managers.append(auth_manager)

    monkeypatch.setattr("playlist_porter.platforms.spotify.SpotifyOAuth", RecordingOAuth)
    monkeypatch.setattr("playlist_porter.platforms.spotify.Spotify", RecordingSpotify)
    adapter = SpotifyAdapter(
        SpotifyConfig(
            client_id="client-id",
            client_secret="client-secret",
            redirect_uri="http://127.0.0.1:8888/callback",
        )
    )

    playlist_id = adapter.create_playlist("copy")

    assert playlist_id == "created-copy-"
    assert adapter._auth_kind == "oauth"
    assert created_auth_managers[0].redirect_uri == "http://127.0.0.1:8888/callback"


def test_spotify_oauth_auth_reads_then_writes_with_same_client(monkeypatch) -> None:
    created_auth_managers = []

    class RecordingOAuth:
        def __init__(
            self,
            client_id=None,
            client_secret=None,
            redirect_uri=None,
            scope=None,
            cache_path=None,
            open_browser=None,
        ):
            self.client_id = client_id
            self.client_secret = client_secret
            self.redirect_uri = redirect_uri
            self.scope = scope
            self.cache_path = cache_path
            self.open_browser = open_browser

    class RecordingSpotify(FakeSpotifyClient):
        def __init__(self, auth_manager, **client_options):
            del client_options
            super().__init__()
            created_auth_managers.append(auth_manager)

    monkeypatch.setattr("playlist_porter.platforms.spotify.SpotifyOAuth", RecordingOAuth)
    monkeypatch.setattr("playlist_porter.platforms.spotify.Spotify", RecordingSpotify)
    adapter = SpotifyAdapter(
        SpotifyConfig(
            client_id="client-id",
            client_secret="client-secret",
            redirect_uri="http://127.0.0.1:8888/callback",
        )
    )

    playlist = adapter.get_playlist("playlist-1")
    playlist_id = adapter.create_playlist("copy")

    assert playlist.platform_playlist_id == "playlist-1"
    assert playlist_id == "created-copy-"
    assert adapter._auth_kind == "oauth"
    assert len(created_auth_managers) == 1
    assert isinstance(created_auth_managers[0], RecordingOAuth)


def test_spotify_playlist_read_maps_paginated_tracks_to_universal_models() -> None:
    client = FakeSpotifyClient()
    adapter = SpotifyAdapter(client=client)

    playlist = adapter.get_playlist("https://open.spotify.com/playlist/playlist-1?si=abc")

    assert playlist.platform == "spotify"
    assert playlist.platform_playlist_id == "playlist-1"
    assert playlist.owner_id == "owner-1"
    assert [track.platform_track_id for track in playlist.tracks] == ["track-1", "track-2"]
    assert playlist.tracks[0].duration_seconds == 181
    assert playlist.tracks[0].isrc == "USRC17607839"
    assert playlist.tracks[0].release_year == 1976
    assert playlist.tracks[0].release_date.isoformat() == "1976-12-08"
    assert playlist.tracks[0].source_playlist_position == 0
    assert playlist.tracks[1].release_year == 2020
    assert playlist.tracks[1].release_date is None


def test_spotify_playlist_read_accepts_current_item_payload_shape() -> None:
    client = CurrentPlaylistItemClient()
    adapter = SpotifyAdapter(client=client)

    playlist = adapter.get_playlist("playlist-1")

    assert [track.platform_track_id for track in playlist.tracks] == ["track-1", "track-2"]


def test_spotify_search_returns_ranked_candidates() -> None:
    adapter = SpotifyAdapter(client=FakeSpotifyClient())

    candidates = adapter.search_tracks("alpha artist", limit=3)

    assert [candidate.rank for candidate in candidates] == [1, 2, 3]
    assert [candidate.track.platform for candidate in candidates] == ["spotify"] * 3
    assert candidates[0].query == "alpha artist"
    assert candidates[0].score > candidates[1].score
    assert candidates[0].evidence["spotify_popularity"] == 80


def test_spotify_adapter_default_search_pacing_uses_rolling_window_limiter() -> None:
    adapter = SpotifyAdapter(client=FakeSpotifyClient())

    assert adapter.rate_limit_policy.search_pacer is None
    assert adapter.rate_limit_policy.limiter is not None
    assert adapter.rate_limit_policy.limiter.max_requests == 90
    assert adapter.rate_limit_policy.limiter.window_seconds == 30


def test_spotify_search_marks_restricted_tracks_unavailable() -> None:
    adapter = SpotifyAdapter(client=FakeSpotifyClient())

    candidates = adapter.search_tracks("restricted")

    assert candidates[0].unavailable_reason is UnavailableReason.REGION_UNAVAILABLE
    assert candidates[0].evidence["spotify_is_playable"] is False
    assert candidates[0].evidence["spotify_restriction_reason"] == "market"


def test_spotify_search_preserves_raw_429_retry_after() -> None:
    class RateLimitedSearchClient(FakeSpotifyClient):
        def search(self, q, type, limit):
            del q, type, limit
            raise SpotifyException(
                429,
                -1,
                "https://api.spotify.com/v1/search:\n rate/request limit",
                headers={"Retry-After": "12"},
            )

    sleeps: list[float] = []
    policy = SpotifyRateLimitPolicy(
        search_pacer=AdaptiveRequestPacer(
            baseline_interval_seconds=0,
            throttled_interval_seconds=0,
            sleep=sleeps.append,
        ),
        backoff=BackoffConfig(max_attempts=4, max_seconds=5),
        sleep=sleeps.append,
        random=lambda: 0.0,
    )
    adapter = SpotifyAdapter(client=RateLimitedSearchClient(), rate_limit_policy=policy)

    with pytest.raises(RetryBudgetExceeded) as exc_info:
        adapter.search_tracks("alpha artist")

    assert exc_info.value.retry_after_seconds == 12
    assert sleeps == []


def test_spotify_search_parses_wrapped_retry_after_text_without_extra_retries() -> None:
    class WrappedRateLimitedSearchClient(FakeSpotifyClient):
        def __init__(self) -> None:
            super().__init__()
            self.search_calls = 0

        def search(self, q, type, limit):
            del q, type, limit
            self.search_calls += 1
            raise SpotifyException(
                429,
                -1,
                "Retry will occur after: 85699 s\nMax Retries reached",
            )

    client = WrappedRateLimitedSearchClient()
    sleeps: list[float] = []
    policy = SpotifyRateLimitPolicy(
        search_pacer=AdaptiveRequestPacer(
            baseline_interval_seconds=0,
            throttled_interval_seconds=0,
            sleep=sleeps.append,
        ),
        backoff=BackoffConfig(max_attempts=4, max_seconds=30),
        sleep=sleeps.append,
        random=lambda: 0.0,
    )
    adapter = SpotifyAdapter(client=client, rate_limit_policy=policy)

    with pytest.raises(RetryBudgetExceeded) as exc_info:
        adapter.search_tracks("alpha artist")

    assert exc_info.value.retry_after_seconds == 85699
    assert client.search_calls == 1
    assert sleeps == []


def test_spotify_search_scores_protect_candidate_truncation() -> None:
    adapter = SpotifyAdapter(client=OutOfOrderSearchClient())
    source_track = UniversalTrack(
        title="Alpha",
        artists=["Artist"],
        platform="mock",
    )

    candidates = generate_candidates(source_track, adapter, limit=1, per_query_limit=2)

    assert candidates[0].track.platform_track_id == "exact"


def test_spotify_add_tracks_batches_by_api_limit() -> None:
    client = FakeSpotifyClient()
    adapter = SpotifyAdapter(client=client)
    track_ids = [f"track-{index}" for index in range(SPOTIFY_BATCH_LIMIT + 1)]

    adapter.add_tracks("playlist-1", track_ids)

    assert [len(batch) for _, batch in client.added_batches] == [
        SPOTIFY_BATCH_LIMIT,
        1,
    ]
    assert client.added_batches[0][1][0] == "spotify:track:track-0"


def test_spotify_liked_songs_writes_batch_by_library_limit() -> None:
    client = FakeSpotifyClient()
    adapter = SpotifyAdapter(client=client)
    track_ids = [f"track-{index}" for index in range(SPOTIFY_LIBRARY_BATCH_LIMIT + 1)]

    adapter.add_tracks_to_target(SPOTIFY_LIKED_SONGS_TARGET_ID, "liked_songs", track_ids)

    assert [len(batch) for batch in client.saved_track_batches] == [
        SPOTIFY_LIBRARY_BATCH_LIMIT,
        1,
    ]
    assert client.saved_track_batches[0][0] == "track-0"


def test_spotify_liked_songs_duplicate_check_uses_library_contains() -> None:
    client = FakeSpotifyClient()
    client.saved_track_ids = {"track-0", "track-40"}
    adapter = SpotifyAdapter(client=client)
    track_ids = [f"track-{index}" for index in range(SPOTIFY_LIBRARY_BATCH_LIMIT + 1)]

    existing = adapter.get_existing_destination_target_track_ids(
        SPOTIFY_LIKED_SONGS_TARGET_ID,
        "liked_songs",
        track_ids,
    )

    assert existing == {"track-0", "track-40"}
    assert [len(batch) for batch in client.saved_contains_batches] == [
        SPOTIFY_LIBRARY_BATCH_LIMIT,
        1,
    ]


def test_spotify_liked_songs_rejects_destination_playlist_id() -> None:
    adapter = SpotifyAdapter(client=FakeSpotifyClient())

    with pytest.raises(ValidationFailure, match="does not accept"):
        adapter.validate_destination_target("liked_songs", "playlist-1")

    assert (
        adapter.validate_destination_target("liked_songs", None)
        == SPOTIFY_LIKED_SONGS_TARGET_ID
    )


def test_spotify_destination_track_ids_read_playlist_items() -> None:
    client = FakeSpotifyClient()
    adapter = SpotifyAdapter(client=client)

    track_ids = adapter.get_destination_track_ids("playlist-1")

    assert track_ids == {"track-1", "track-2"}
    assert client.playlist_item_offsets == [0]


def test_spotify_validate_destination_playlist_allows_owned_playlist() -> None:
    adapter = SpotifyAdapter(client=FakeSpotifyClient())

    assert adapter.validate_destination_playlist("playlist-1") == "playlist-1"


def test_spotify_validate_destination_playlist_normalizes_url_and_uri() -> None:
    adapter = SpotifyAdapter(client=FakeSpotifyClient())

    assert (
        adapter.validate_destination_playlist(
            "https://open.spotify.com/playlist/playlist-1?si=abc"
        )
        == "playlist-1"
    )
    assert adapter.validate_destination_playlist("spotify:playlist:playlist-1") == "playlist-1"


def test_spotify_validate_destination_playlist_allows_collaborative_playlist() -> None:
    adapter = SpotifyAdapter(client=CollaborativePlaylistClient())

    adapter.validate_destination_playlist("playlist-1")


def test_spotify_validate_destination_playlist_rejects_non_writable_playlist() -> None:
    adapter = SpotifyAdapter(client=ReadOnlyPlaylistClient())

    with pytest.raises(ValidationFailure, match="not writable by the current user"):
        adapter.validate_destination_playlist("playlist-1")


def test_spotify_write_progress_records_successful_batches_and_resumes(tmp_path) -> None:
    client = FakeSpotifyClient()
    adapter = SpotifyAdapter(client=client)
    repository = TransferRepository(tmp_path / "transfer.sqlite")
    events: list[ProgressEvent] = []
    source_tracks = [
        UniversalTrack(title=f"Source {index}", artists=["Artist"], platform="spotify")
        for index in range(3)
    ]
    run = TransferRun(
        source_platform="mock",
        destination_platform="spotify",
        source_playlist=Playlist(name="Source", tracks=source_tracks),
        dry_run=False,
    )
    run_id = repository.create_run(run)
    repository.save_source_playlist(run_id, run.source_playlist)
    source_track_ids = [str(track.internal_id) for track in source_tracks]
    track_ids = ["dest-1", "dest-2", "dest-3"]
    source_titles = [track.title for track in source_tracks]

    written_count = adapter.add_tracks_with_progress(
        "playlist-1",
        source_track_ids,
        track_ids,
        source_titles,
        repository=repository,
        transfer_run_id=run_id,
        progress_reporter=events.append,
    )
    resumed_count = adapter.add_tracks_with_progress(
        "playlist-1",
        source_track_ids,
        track_ids,
        repository=repository,
        transfer_run_id=run_id,
    )

    assert written_count == 3
    assert resumed_count == 0
    assert len(client.added_batches) == 1
    assert repository.load_metrics(run_id).write_success_count == 3
    assert [(event.phase, event.current, event.total, event.label) for event in events] == [
        ("write", 3, 3, "Source 2"),
    ]


def _spotify_track(
    track_id: str,
    name: str,
    artists: list[str],
    *,
    isrc: str | None = None,
    release_date: str = "1976-12-08",
    popularity: int | None = None,
    is_playable: bool | None = None,
    restriction_reason: str | None = None,
) -> dict:
    payload = {
        "id": track_id,
        "uri": f"spotify:track:{track_id}",
        "type": "track",
        "name": name,
        "duration_ms": 180501,
        "explicit": False,
        "popularity": popularity,
        "artists": [{"name": artist} for artist in artists],
        "album": {"name": "Album", "release_date": release_date},
        "external_ids": {"isrc": isrc} if isrc else {},
    }
    if is_playable is not None:
        payload["is_playable"] = is_playable
    if restriction_reason is not None:
        payload["restrictions"] = {"reason": restriction_reason}
    return payload


class OutOfOrderSearchClient(FakeSpotifyClient):
    def search(self, q, type, limit):
        del q, type, limit
        return {
            "tracks": {
                "items": [
                    _spotify_track("wrong", "Gamma", ["Someone Else"], popularity=99),
                    _spotify_track("exact", "Alpha", ["Artist"], popularity=1),
                ]
            }
        }


class CurrentPlaylistItemClient(FakeSpotifyClient):
    def playlist_items(self, playlist_id, limit=100, offset=0, additional_types=None):
        page = super().playlist_items(
            playlist_id,
            limit=limit,
            offset=offset,
            additional_types=additional_types,
        )
        return {
            **page,
            "items": [
                {"item": entry["track"], "is_local": False} for entry in page["items"]
            ],
        }


class CollaborativePlaylistClient(FakeSpotifyClient):
    def playlist(self, playlist_id, fields=None):
        payload = super().playlist(playlist_id, fields=fields)
        payload["owner"] = {"id": "other-user"}
        payload["collaborative"] = True
        return payload


class ReadOnlyPlaylistClient(FakeSpotifyClient):
    def playlist(self, playlist_id, fields=None):
        payload = super().playlist(playlist_id, fields=fields)
        payload["owner"] = {"id": "other-user"}
        payload["collaborative"] = False
        return payload
