import json

import pytest

from playlist_porter.matching.candidates import (
    FreshSearchBudget,
    FreshSearchBudgetExceeded,
    build_adaptive_search_queries,
    build_search_queries,
    match_playlist,
    match_track,
)
from playlist_porter.matching.scoring import decide_match
from playlist_porter.matching.status import MatchStatus, UnavailableReason
from playlist_porter.models import Playlist, TrackCandidate, UniversalTrack
from playlist_porter.platforms.mock import MOCK_LIKED_SONGS_TARGET_ID, MockAdapter


def _track(
    title: str,
    artist: str = "Artist",
    *,
    artists: list[str] | None = None,
    track_id: str | None = None,
    isrc: str | None = None,
    duration: int = 180,
    album: str | None = None,
) -> UniversalTrack:
    return UniversalTrack(
        title=title,
        artists=artists or [artist],
        platform="mock",
        platform_track_id=track_id,
        isrc=isrc,
        duration_seconds=duration,
        album=album,
    )


def test_exact_isrc_match_is_auto_accepted() -> None:
    source = _track("Song", isrc="USRC17607839", duration=201)
    adapter = MockAdapter(
        catalog=[
            _track("Song - Remastered", track_id="dest-1", isrc="USRC17607839", duration=200),
            _track("Song", track_id="dest-2", duration=260),
        ]
    )

    decision = match_track(source, adapter)

    assert decision.status is MatchStatus.ISRC_EXACT
    assert decision.selected_candidate is not None
    assert decision.selected_candidate.track.platform_track_id == "dest-1"
    assert decision.score == 1.0


def test_same_title_artist_wrong_duration_requires_review() -> None:
    source = _track("Song", duration=180)
    adapter = MockAdapter(catalog=[_track("Song", track_id="dest-1", duration=240)])

    decision = match_track(source, adapter)

    assert decision.status is MatchStatus.NEEDS_REVIEW
    assert decision.selected_candidate is None
    assert UnavailableReason.DURATION_MISMATCH in decision.reason_codes


def test_version_mismatch_is_penalized_and_requires_review() -> None:
    source = _track("Song", duration=180)
    adapter = MockAdapter(catalog=[_track("Song (Remix)", track_id="dest-1", duration=180)])

    decision = match_track(source, adapter)

    assert decision.status is MatchStatus.NEEDS_REVIEW
    assert UnavailableReason.VERSION_MISMATCH in decision.reason_codes
    assert decision.score is not None
    assert decision.score < 0.88


def test_extra_version_tags_require_review_even_with_overlap() -> None:
    source = _track("Song (Remix)", duration=180)
    adapter = MockAdapter(catalog=[_track("Song (Live Remix)", track_id="dest-1", duration=180)])

    decision = match_track(source, adapter)

    assert decision.status is MatchStatus.NEEDS_REVIEW
    assert decision.selected_candidate is None
    assert UnavailableReason.VERSION_MISMATCH in decision.reason_codes


def test_multiple_close_candidates_become_needs_review() -> None:
    source = _track("Song", duration=180)
    adapter = MockAdapter(
        catalog=[
            _track("Song", track_id="dest-1", duration=180),
            _track("Song", track_id="dest-2", duration=181),
        ]
    )

    decision = match_track(source, adapter)

    assert decision.status is MatchStatus.NEEDS_REVIEW
    assert len(decision.candidates) == 2
    assert decision.candidates[0].score - decision.candidates[1].score <= 0.03
    assert UnavailableReason.AMBIGUOUS_CANDIDATES in decision.reason_codes


def test_ambiguous_candidates_preserve_top_candidate_reasons() -> None:
    source = _track("Song", duration=180)
    adapter = MockAdapter(
        catalog=[
            _track("Song", track_id="dest-1", duration=187),
            _track("Song", track_id="dest-2", duration=188),
        ]
    )

    decision = match_track(source, adapter)

    assert decision.status is MatchStatus.NEEDS_REVIEW
    assert UnavailableReason.AMBIGUOUS_CANDIDATES in decision.reason_codes
    assert UnavailableReason.DURATION_MISMATCH in decision.reason_codes


def test_missing_destination_track_becomes_not_found_with_reason_code() -> None:
    source = _track("Missing Song", duration=180)
    adapter = MockAdapter(catalog=[])

    decision = match_track(source, adapter)

    assert decision.status is MatchStatus.NOT_FOUND
    assert decision.reason_codes == [UnavailableReason.NO_CANDIDATES]
    assert decision.candidates == []


def test_alias_shaped_candidate_moves_to_review_bucket() -> None:
    source = _track(
        "Red Bean",
        "Faye Wong",
        duration=240,
        album="Singing Tour",
    ).model_copy(update={"release_year": 1998})
    candidate = TrackCandidate(
        track=_track(
            "Red Bean",
            "\u738b\u83f2",
            track_id="dest-red-bean",
            duration=240,
            album="Singing Tour",
        ).model_copy(update={"release_year": 1998}),
        score=0.0,
        rank=1,
    )

    decision = decide_match(source, [candidate])

    assert decision.status is MatchStatus.NEEDS_REVIEW
    assert decision.selected_candidate is None
    assert decision.score == pytest.approx(0.658)
    assert decision.score < 0.72
    assert decision.reason_codes == [UnavailableReason.ARTIST_MISMATCH]
    assert decision.evidence["title_score"] == 1.0
    assert decision.evidence["primary_artist_score"] == 0.0


def test_alias_shaped_candidate_below_medium_threshold_stays_not_found() -> None:
    source = _track("Red Bean", "Faye Wong", duration=240)
    candidate = TrackCandidate(
        track=_track("Red Bean", "\u738b\u83f2", track_id="dest-red-bean", duration=240),
        score=0.0,
        rank=1,
    )

    decision = decide_match(source, [candidate])

    assert decision.status is MatchStatus.NOT_FOUND
    assert decision.score == pytest.approx(0.646)
    assert decision.reason_codes == [
        UnavailableReason.LOW_CONFIDENCE,
        UnavailableReason.ARTIST_MISMATCH,
    ]


def test_matching_stops_searching_after_high_confidence_result() -> None:
    source = _track("Song", duration=180)
    adapter = CountingMockAdapter(catalog=[_track("Song", track_id="dest-1", duration=180)])

    decision = match_track(source, adapter)

    assert decision.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert adapter.search_queries == ["song artist"]


def test_adaptive_matching_uses_one_query_for_normal_tracks() -> None:
    source = _track("Song", duration=180)
    adapter = CountingMockAdapter(catalog=[])

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.NOT_FOUND
    assert adapter.search_queries == ["song artist"]


def test_adaptive_matching_queries_version_tags_first_then_broad_fallback() -> None:
    source = _track("Oh Girl (Remastered 2022)", duration=180)
    adapter = CountingMockAdapter(catalog=[])

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.NOT_FOUND
    assert adapter.search_queries == ["oh girl remaster artist", "oh girl artist"]


def test_adaptive_matching_uses_versioned_broad_fallback_for_probe_regression() -> None:
    source = _track(
        "Save Your Tears (Remix) (with Ariana Grande) - Bonus Track",
        "The Weeknd",
        duration=180,
    )
    adapter = QueryMapAdapter(
        {
            "save your tears bonus track remix the weeknd": [],
            "save your tears bonus track the weeknd": [
                _track(
                    "Save Your Tears (Remix)",
                    artists=["The Weeknd", "Ariana Grande"],
                    track_id="dest-1",
                    duration=180,
                )
            ],
        }
    )

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert decision.selected_candidate is not None
    assert decision.selected_candidate.track.platform_track_id == "dest-1"
    assert adapter.search_queries == [
        "save your tears bonus track remix the weeknd",
        "save your tears bonus track the weeknd",
    ]


def test_adaptive_matching_stops_versioned_fallback_after_high_confidence() -> None:
    source = _track("Oh Girl (Remastered 2022)", duration=180)
    adapter = QueryMapAdapter(
        {
            "oh girl remaster artist": [
                _track("Oh Girl (Remastered 2022)", track_id="dest-1", duration=180)
            ],
        }
    )

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert adapter.search_queries == ["oh girl remaster artist"]


@pytest.mark.parametrize(
    ("title", "artist", "expected_query"),
    [
        ("Apple Seed - Instrumental", "Sawano Hiroyuki", "apple seed instrumental sawano hiroyuki"),
        ("Shots - Broiler Remix", "Imagine Dragons", "shots broiler remix imagine dragons"),
        (
            "Cold Little Heart - Radio Edit",
            "Michael Kiwanuka",
            "cold little heart radio edit michael kiwanuka",
        ),
        ("Long Live", "Taylor Swift", "long live taylor swift"),
    ],
)
def test_adaptive_matching_does_not_duplicate_or_append_false_version_terms(
    title: str,
    artist: str,
    expected_query: str,
) -> None:
    source = _track(title, artist, duration=180)
    adapter = CountingMockAdapter(catalog=[])

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.NOT_FOUND
    assert adapter.search_queries == [expected_query]


def test_adaptive_matching_uses_second_query_for_two_relevant_artists() -> None:
    source = _track("Deja Vu", artists=["Post Malone", "Justin Bieber"], duration=180)
    adapter = CountingMockAdapter(catalog=[])

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.NOT_FOUND
    assert adapter.search_queries == [
        "deja vu post malone",
        "deja vu post malone justin bieber",
    ]


def test_adaptive_matching_limits_second_query_to_two_artists() -> None:
    source = _track(
        "Collaborative Song",
        artists=["Primary", "Second", "Third"],
        duration=180,
    )
    adapter = CountingMockAdapter(catalog=[])

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.NOT_FOUND
    assert adapter.search_queries == [
        "collaborative song primary",
        "collaborative song primary second",
    ]


def test_adaptive_matching_prefers_detected_featured_artist() -> None:
    source = _track(
        "Deja Vu (feat. Justin Bieber)",
        artists=["Post Malone", "Other Artist", "Justin Bieber"],
        duration=180,
    )
    adapter = CountingMockAdapter(catalog=[])

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.NOT_FOUND
    assert adapter.search_queries == [
        "deja vu post malone",
        "deja vu post malone justin bieber",
    ]


def test_adaptive_matching_uses_full_title_for_descriptor_only_second_query() -> None:
    source = _track("Anarchy Rainbow (From Splatoon 3)", duration=180)
    adapter = CountingMockAdapter(catalog=[])

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.NOT_FOUND
    assert adapter.search_queries == [
        "anarchy rainbow artist",
        "anarchy rainbow from splatoon 3 artist",
    ]


def test_adaptive_matching_stops_after_high_confidence_first_query() -> None:
    source = _track("Deja Vu", artists=["Post Malone", "Justin Bieber"], duration=180)
    adapter = CountingMockAdapter(
        catalog=[
            _track(
                "Deja Vu",
                artists=["Post Malone", "Justin Bieber"],
                track_id="dest-1",
                duration=180,
            )
        ]
    )

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert adapter.search_queries == ["deja vu post malone"]


def test_adaptive_matching_merges_second_query_candidates_for_scoring() -> None:
    source = _track("Song", artists=["Artist", "Guest"], duration=180)
    adapter = QueryMapAdapter(
        {
            "song artist": [_track("Song", "Wrong Artist", track_id="dest-1", duration=240)],
            "song artist guest": [
                _track("Song", artists=["Artist", "Guest"], track_id="dest-2", duration=180)
            ],
        }
    )

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert decision.selected_candidate is not None
    assert decision.selected_candidate.track.platform_track_id == "dest-2"
    assert adapter.search_queries == ["song artist", "song artist guest"]


def test_adaptive_matching_deduplicates_queries_in_priority_order() -> None:
    source = _track("Song", artists=["Artist", "Artist"], duration=180)
    adapter = QueryMapAdapter(
        {
            "song artist": [
                _track("Song", artist="Artist", track_id="dest-1", duration=180)
            ],
        }
    )

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert adapter.search_queries == ["song artist"]
    assert build_adaptive_search_queries(source) == ("song artist",)


def test_matching_limits_broadened_queries_when_no_candidate_is_found() -> None:
    source = _track("Missing (Live)", "Artist", duration=180)
    adapter = CountingMockAdapter(catalog=[])

    decision = match_track(source, adapter, max_queries_per_track=2)

    assert decision.status is MatchStatus.NOT_FOUND
    assert len(adapter.search_queries) == 2


def test_destination_search_cache_avoids_repeated_adapter_calls() -> None:
    source = _track("Song", duration=180)
    adapter = CountingMockAdapter(catalog=[_track("Song", track_id="dest-1", duration=180)])
    cache = InMemorySearchCache()

    first = match_track(source, adapter, search_cache=cache)
    second = match_track(source, adapter, search_cache=cache)

    assert first.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert second.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert adapter.search_queries == ["song artist"]


def test_fresh_search_budget_pauses_before_next_uncached_query() -> None:
    source = _track("Missing (Live)", duration=180)
    adapter = CountingMockAdapter(catalog=[])
    budget = FreshSearchBudget(1)

    with pytest.raises(FreshSearchBudgetExceeded) as exc_info:
        match_track(
            source,
            adapter,
            fresh_search_budget=budget,
            max_queries_per_track=2,
        )

    assert exc_info.value.search_budget == 1
    assert exc_info.value.used_search_count == 1
    assert len(adapter.search_queries) == 1


def test_destination_search_cache_hits_do_not_consume_fresh_search_budget() -> None:
    source = _track("Missing (Live)", duration=180)
    queries = build_search_queries(source)
    adapter = CountingMockAdapter(catalog=[])
    cache = InMemorySearchCache()
    cache.results[(adapter.platform_name, queries[0], 10)] = []
    budget = FreshSearchBudget(1)

    decision = match_track(
        source,
        adapter,
        search_cache=cache,
        fresh_search_budget=budget,
        max_queries_per_track=2,
    )

    assert decision.status is MatchStatus.NOT_FOUND
    assert adapter.search_queries == [queries[1]]
    assert budget.used == 1


def test_region_limited_candidate_becomes_not_found_with_region_reason() -> None:
    source = _track("Song", duration=180)
    adapter = MockAdapter(
        catalog_entries=[
            {
                "id": "dest-1",
                "title": "Song",
                "artists": ["Artist"],
                "duration_seconds": 180,
                "unavailable_reason": "region_unavailable",
            }
        ]
    )

    decision = match_track(source, adapter)

    assert decision.status is MatchStatus.NOT_FOUND
    assert decision.reason_codes == [UnavailableReason.REGION_UNAVAILABLE]
    assert decision.candidates[0].unavailable_reason is UnavailableReason.REGION_UNAVAILABLE


def test_simplified_traditional_metadata_scores_as_high_confidence_match() -> None:
    source = _track("\u611b\u6b4c", "\u85dd\u8853\u5bb6", duration=180)
    adapter = MockAdapter(catalog=[_track("\u7231\u6b4c", "\u827a\u672f\u5bb6", track_id="dest-1")])

    decision = match_track(source, adapter)

    assert decision.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert decision.selected_candidate is not None
    assert decision.evidence["title_score"] == 1.0
    assert decision.evidence["primary_artist_score"] == 1.0


def test_candidate_field_that_normalizes_empty_does_not_abort_scoring() -> None:
    source = _track("Song", "Artist", album="Album", duration=180)
    candidate = TrackCandidate(
        track=_track("Song", "Artist", track_id="dest-1", album=".", duration=180),
        score=1.0,
        rank=1,
    )

    decision = decide_match(source, [candidate])

    assert decision.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert decision.evidence["album_score"] == 0.0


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


def test_source_link_evidence_is_namespaced_from_candidate_evidence() -> None:
    source = _track("Song", track_id="650091207:1")
    source.platform = "qqmusic"
    source._public_link_evidence.update(
        {
            "qqmusic_songmid": "001SourceMid",
            "qqmusic_url": "https://y.qq.com/n/ryqq/songDetail/001SourceMid",
        }
    )
    candidate = _track("Song", track_id="200030089:1")
    candidate.platform = "qqmusic"
    candidate._public_link_evidence.update(
        {
            "qqmusic_songmid": "001CandidateMid",
            "qqmusic_url": "https://y.qq.com/n/ryqq/songDetail/001CandidateMid",
        }
    )

    decision = match_track(source, MockAdapter(catalog=[candidate]))

    assert decision.evidence["source_qqmusic_songmid"] == "001SourceMid"
    assert (
        decision.evidence["source_qqmusic_url"]
        == "https://y.qq.com/n/ryqq/songDetail/001SourceMid"
    )
    assert decision.evidence["qqmusic_songmid"] == "001CandidateMid"
    assert (
        decision.evidence["qqmusic_url"]
        == "https://y.qq.com/n/ryqq/songDetail/001CandidateMid"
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


def test_search_queries_include_chinese_script_forms_and_version_labels() -> None:
    source = _track("\u611b\u6b4c (Live)", "\u85dd\u8853\u5bb6")

    queries = build_search_queries(source)

    assert any("live" in query for query in queries)
    assert any("\u7231\u6b4c" in query for query in queries)


class CountingMockAdapter(MockAdapter):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.search_queries: list[str] = []

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        self.search_queries.append(query)
        return super().search_tracks(query, limit=limit)


class QueryMapAdapter(MockAdapter):
    def __init__(self, results: dict[str, list[UniversalTrack]]) -> None:
        super().__init__(catalog=[])
        self.results = results
        self.search_queries: list[str] = []

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        self.search_queries.append(query)
        return [
            TrackCandidate(track=track, score=1.0, rank=rank, query=query)
            for rank, track in enumerate(self.results.get(query, [])[:limit], start=1)
        ]


class InMemorySearchCache:
    def __init__(self) -> None:
        self.results: dict[tuple[str, str, int], list[TrackCandidate]] = {}

    def load_cached_search_results(
        self,
        destination_platform: str,
        query: str,
        limit: int,
        *,
        options: dict[str, object] | None = None,
    ) -> list[TrackCandidate] | None:
        del options
        return self.results.get((destination_platform, query, limit))

    def save_cached_search_results(
        self,
        destination_platform: str,
        query: str,
        limit: int,
        candidates: list[TrackCandidate],
        *,
        options: dict[str, object] | None = None,
    ) -> None:
        del options
        self.results[(destination_platform, query, limit)] = [
            candidate.model_copy(deep=True) for candidate in candidates
        ]
