import json
from pathlib import Path
from typing import Any

import pytest

from playlist_porter.matching.candidates import match_track
from playlist_porter.matching.status import MatchStatus, UnavailableReason
from playlist_porter.models import MatchDecision, TrackCandidate, UniversalTrack
from playlist_porter.platforms.mock import MockAdapter


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _replay_fixture_path(name: str) -> Path:
    return _repo_root() / "tests" / "fixtures" / "replay" / name


def _fixture_payload(name: str) -> dict[str, Any]:
    return json.loads(_replay_fixture_path(name).read_text(encoding="utf-8"))


def _result_by_source_title(payload: dict[str, Any], title: str) -> dict[str, Any]:
    return next(
        result for result in payload["results"] if result["source_track"]["title"] == title
    )


def _spotify_replay_adapter() -> MockAdapter:
    root = _repo_root()
    return MockAdapter.from_json(
        playlists_path=root / "fixtures" / "qqmusic-public-playlist.json",
        catalog_path=root / "fixtures" / "spotify-search-catalog.json",
        search_results_path=_replay_fixture_path("spotify-search-results.json"),
    )


def _qqmusic_replay_adapter() -> MockAdapter:
    root = _repo_root()
    return MockAdapter.from_json(
        playlists_path=root / "fixtures" / "spotify-public-playlist.json",
        catalog_path=root / "fixtures" / "qqmusic-search-catalog.json",
        search_results_path=_replay_fixture_path("qqmusic-search-results.json"),
    )


def _decision_from_replay_fixture(fixture_name: str, source_title: str) -> MatchDecision:
    payload = _fixture_payload(fixture_name)
    source_record = _result_by_source_title(payload, source_title)["source_track"]
    source_track = UniversalTrack.model_validate(source_record)
    adapter = (
        _spotify_replay_adapter()
        if fixture_name == "spotify-search-results.json"
        else _qqmusic_replay_adapter()
    )
    return match_track(source_track, adapter)


def test_spotify_replay_search_fixture_returns_historical_exact_query_candidates() -> None:
    adapter = _spotify_replay_adapter()

    candidates = adapter.search_tracks("i did something bad taylor swift", limit=2)

    assert [candidate.rank for candidate in candidates] == [1, 2]
    assert [candidate.score for candidate in candidates] == [0.998, 0.9964]
    assert candidates[0].query == "i did something bad taylor swift"
    assert candidates[0].track.platform == "spotify"
    assert candidates[0].track.platform_track_id == "4svZDCRz4cJoneBpjpx8DJ"
    assert candidates[0].evidence["spotify_search_rank"] == 1
    assert candidates[0].evidence["spotify_uri"] == "spotify:track:4svZDCRz4cJoneBpjpx8DJ"


def test_replay_search_fixture_uses_exact_historical_queries_only() -> None:
    adapter = _spotify_replay_adapter()

    assert adapter.search_tracks("I Did Something Bad Taylor Swift") == []


def test_qqmusic_replay_search_fixture_returns_historical_exact_query_candidates() -> None:
    adapter = _qqmusic_replay_adapter()

    candidates = adapter.search_tracks("prologue lena raine", limit=1)

    assert len(candidates) == 1
    assert candidates[0].rank == 1
    assert candidates[0].score == 0.998
    assert candidates[0].track.platform == "qqmusic"
    assert candidates[0].track.platform_track_id == "213221025:1"
    assert candidates[0].evidence["search_rank"] == 1
    assert candidates[0].evidence["qqmusic_capability"] == "search_by_type"
    assert candidates[0].evidence["qqmusic_songmid"] == "001PrologueMid"
    assert (
        candidates[0].evidence["qqmusic_url"]
        == "https://y.qq.com/n/ryqq/songDetail/001PrologueMid"
    )


def test_spotify_replay_fixture_covers_historical_ambiguous_match_regression() -> None:
    payload = _fixture_payload("spotify-search-results.json")
    source_record = _result_by_source_title(payload, "I Did Something Bad")["source_track"]
    source_track = UniversalTrack.model_validate(source_record)
    adapter = _spotify_replay_adapter()

    decision = match_track(source_track, adapter)

    assert decision.status is MatchStatus.NEEDS_REVIEW
    assert decision.score == 0.998
    assert decision.selected_candidate is None
    assert UnavailableReason.AMBIGUOUS_CANDIDATES in decision.reason_codes


def test_spotify_replay_fixture_keeps_alias_shaped_candidate_for_review() -> None:
    payload = _fixture_payload("spotify-search-results.json")
    source_record = _result_by_source_title(payload, "Papillon")["source_track"]
    source_track = UniversalTrack.model_validate(source_record)
    adapter = _spotify_replay_adapter()

    decision = match_track(source_track, adapter)

    assert decision.status is MatchStatus.NEEDS_REVIEW
    assert decision.score == 0.658
    assert decision.selected_candidate is None
    assert decision.reason_codes == [UnavailableReason.ARTIST_MISMATCH]


def test_spotify_replay_fixture_covers_historical_version_mismatch_candidate_reasons() -> None:
    decision = _decision_from_replay_fixture("spotify-search-results.json", "Deja Vu (Explicit)")

    assert decision.status is MatchStatus.NEEDS_REVIEW
    assert UnavailableReason.VERSION_MISMATCH in decision.reason_codes
    assert decision.candidates[0].evidence["reason_codes"] == "version_mismatch"
    assert decision.candidates[4].evidence["reason_codes"] == "artist_mismatch,version_mismatch"


@pytest.mark.parametrize(
    (
        "source_title",
        "expected_status",
        "expected_decision_reasons",
        "expected_top_candidate_reasons",
    ),
    [
        (
            "\u7f8e\u4eba",
            MatchStatus.NOT_FOUND,
            [
                UnavailableReason.LOW_CONFIDENCE,
                UnavailableReason.DURATION_MISMATCH,
                UnavailableReason.ARTIST_MISMATCH,
            ],
            "artist_mismatch,duration_mismatch",
        ),
        (
            "Barricades (\u67b7\u9501)",
            MatchStatus.NEEDS_REVIEW,
            [UnavailableReason.AMBIGUOUS_CANDIDATES, UnavailableReason.ARTIST_MISMATCH],
            "artist_mismatch",
        ),
    ],
)
def test_spotify_replay_fixture_covers_non_english_artist_reason_regressions(
    source_title: str,
    expected_status: MatchStatus,
    expected_decision_reasons: list[UnavailableReason],
    expected_top_candidate_reasons: str,
) -> None:
    decision = _decision_from_replay_fixture("spotify-search-results.json", source_title)

    assert decision.status is expected_status
    assert decision.reason_codes == expected_decision_reasons
    assert decision.candidates[0].evidence["reason_codes"] == expected_top_candidate_reasons


def test_qqmusic_replay_fixture_covers_cross_language_ambiguous_title_candidates() -> None:
    decision = _decision_from_replay_fixture(
        "qqmusic-search-results.json",
        "\ub208,\ucf54,\uc785 (Eyes, Nose, Lips)",
    )

    assert decision.status is MatchStatus.NEEDS_REVIEW
    assert decision.reason_codes == [UnavailableReason.AMBIGUOUS_CANDIDATES]
    assert decision.candidates[0].track.platform_track_id == "5665639:1"
    assert decision.candidates[1].track.platform_track_id == "233031271:1"
    assert decision.candidates[3].evidence["reason_codes"] == "duration_mismatch,version_mismatch"


def test_qqmusic_replay_fixture_covers_translated_artist_name_mismatch_candidate() -> None:
    decision = _decision_from_replay_fixture(
        "qqmusic-search-results.json",
        "Dance with STEEL BALL RUN",
    )

    assert decision.status is MatchStatus.NEEDS_REVIEW
    assert decision.reason_codes == [UnavailableReason.ARTIST_MISMATCH]
    assert decision.candidates[0].track.platform_track_id == "650091207:1"
    assert decision.candidates[0].evidence["reason_codes"] == "artist_mismatch"


def test_adaptive_replay_second_artist_query_can_improve_candidate_selection() -> None:
    source = UniversalTrack(
        title="Say So (feat. Nicki Minaj) - Original Version",
        artists=["Doja Cat", "Nicki Minaj"],
        platform="spotify",
        platform_track_id="source-say-so",
        duration_seconds=206,
    )
    first_query = "say so original version doja cat"
    second_query = "say so original version doja cat nicki minaj"
    adapter = RecordingReplayAdapter(
        [
            _replay_result(
                first_query,
                [
                    _candidate_record(
                        first_query,
                        "Say Goodbye",
                        ["Unrelated Artist"],
                        "qq-low",
                        duration_seconds=260,
                    )
                ],
            ),
            _replay_result(
                second_query,
                [
                    _candidate_record(
                        second_query,
                        "Say So (Original Version)",
                        ["Doja Cat", "Nicki Minaj"],
                        "qq-target",
                        duration_seconds=206,
                    )
                ],
            ),
        ]
    )

    first_query_decision = match_track(
        source,
        adapter,
        query_strategy="adaptive",
        max_queries_per_track=1,
    )
    adapter.search_queries.clear()

    adaptive_decision = match_track(source, adapter, query_strategy="adaptive")

    assert first_query_decision.selected_candidate is None
    assert adaptive_decision.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert adaptive_decision.selected_candidate is not None
    assert adaptive_decision.selected_candidate.track.platform_track_id == "qq-target"
    assert adaptive_decision.score is not None
    assert first_query_decision.score is not None
    assert adaptive_decision.score > first_query_decision.score
    assert adapter.search_queries == [first_query, second_query]


def test_adaptive_replay_high_confidence_first_query_skips_second_artist_query() -> None:
    source = UniversalTrack(
        title="Deja Vu",
        artists=["Post Malone", "Justin Bieber"],
        platform="qqmusic",
        platform_track_id="source-deja-vu",
        duration_seconds=234,
    )
    first_query = "deja vu post malone"
    second_query = "deja vu post malone justin bieber"
    adapter = RecordingReplayAdapter(
        [
            _replay_result(
                first_query,
                [
                    _candidate_record(
                        first_query,
                        "Deja Vu",
                        ["Post Malone"],
                        "spotify-good-enough",
                        platform="spotify",
                        duration_seconds=234,
                    )
                ],
            ),
            _replay_result(
                second_query,
                [
                    _candidate_record(
                        second_query,
                        "Deja Vu",
                        ["Post Malone", "Justin Bieber"],
                        "spotify-more-complete",
                        platform="spotify",
                        duration_seconds=234,
                    )
                ],
            ),
        ]
    )

    decision = match_track(source, adapter, query_strategy="adaptive")

    assert decision.status is MatchStatus.METADATA_HIGH_CONFIDENCE
    assert decision.selected_candidate is not None
    assert decision.selected_candidate.track.platform_track_id == "spotify-good-enough"
    assert adapter.search_queries == [first_query]


class RecordingReplayAdapter(MockAdapter):
    def __init__(self, search_result_entries: list[dict[str, object]]) -> None:
        super().__init__(search_result_entries=search_result_entries)
        self.search_queries: list[str] = []

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        self.search_queries.append(query)
        return super().search_tracks(query, limit=limit)


def _replay_result(
    query: str,
    candidates: list[dict[str, object]],
) -> dict[str, object]:
    return {
        "source_track": {},
        "decision": {},
        "candidates": candidates,
        "query": query,
    }


def _candidate_record(
    query: str,
    title: str,
    artists: list[str],
    track_id: str,
    *,
    platform: str = "qqmusic",
    duration_seconds: int,
) -> dict[str, object]:
    return {
        "query": query,
        "rank": 1,
        "score": 0.998,
        "evidence": {
            "search_rank": 1,
            f"{platform}_capability": "replay",
        },
        "track": {
            "id": track_id,
            "platform_track_id": track_id,
            "platform": platform,
            "title": title,
            "artists": artists,
            "duration_seconds": duration_seconds,
            "album": None,
            "isrc": None,
            "release_date": None,
            "release_year": None,
            "explicit": None,
        },
    }
