"""Candidate query generation and local matching orchestration."""

from __future__ import annotations

import re
from typing import Literal, Protocol

from loguru import logger

from playlist_porter.diagnostics import (
    candidate_summary,
    decision_summary,
    diagnostic_logger,
    track_summary,
)
from playlist_porter.matching.scoring import ScoringConfig, decide_match
from playlist_porter.models import MatchDecision, Playlist, TrackCandidate, UniversalTrack
from playlist_porter.normalization import (
    normalize_text,
    normalize_text_forms,
    normalize_title,
    normalize_title_forms,
)
from playlist_porter.platforms.base import BasePlatform
from playlist_porter.progress import ProgressReporter, report_progress
from playlist_porter.rate_limit import rate_limit_context

MATCH_DIAGNOSTICS = diagnostic_logger("match")
DEFAULT_MAX_QUERIES_PER_TRACK = 4
ADAPTIVE_MAX_QUERIES_PER_TRACK = 2
QueryStrategy = Literal["broad", "adaptive"]
_FEATURE_MARKER_RE = re.compile(r"\b(?:feat|featuring|ft|with|w)\.?\b", re.IGNORECASE)


class FreshSearchBudgetExceeded(RuntimeError):
    """Raised when live matching should pause before another uncached search."""

    def __init__(
        self,
        *,
        destination_platform: str,
        search_budget: int,
        used_search_count: int,
    ) -> None:
        self.destination_platform = destination_platform
        self.search_budget = search_budget
        self.used_search_count = used_search_count
        super().__init__(
            f"{destination_platform} fresh destination search budget exhausted: "
            f"{used_search_count}/{search_budget}"
        )


class FreshSearchBudget:
    """Per-invocation budget for uncached destination search calls."""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("fresh search budget limit must be at least 1")
        self.limit = limit
        self.used = 0

    def reserve(self, *, destination_platform: str) -> None:
        """Reserve one fresh provider search or raise before exceeding the limit."""

        if self.used >= self.limit:
            raise FreshSearchBudgetExceeded(
                destination_platform=destination_platform,
                search_budget=self.limit,
                used_search_count=self.used,
            )
        self.used += 1


class DestinationSearchCache(Protocol):
    """Repository protocol used to reuse destination search results."""

    def load_cached_search_results(
        self,
        destination_platform: str,
        query: str,
        limit: int,
        *,
        options: dict[str, object] | None = None,
    ) -> list[TrackCandidate] | None: ...

    def save_cached_search_results(
        self,
        destination_platform: str,
        query: str,
        limit: int,
        candidates: list[TrackCandidate],
        *,
        options: dict[str, object] | None = None,
    ) -> None: ...


def build_search_queries(track: UniversalTrack) -> tuple[str, ...]:
    """Build broadened metadata search queries for one source track."""

    queries: list[str] = []
    artist_forms = normalize_text_forms(track.primary_artist)
    all_artist_forms = normalize_text_forms(" ".join(track.artists))

    for title_form in normalize_title_forms(track.title):
        title_values = [title_form.core, title_form.full]
        if title_form.version_tags:
            title_values.append(f"{title_form.core} {' '.join(title_form.version_tags)}")

        for title_value in title_values:
            for artist_value in (*artist_forms, *all_artist_forms):
                queries.append(normalize_text(f"{title_value} {artist_value}"))

    return tuple(dict.fromkeys(query for query in queries if query))


def build_adaptive_search_queries(track: UniversalTrack) -> tuple[str, ...]:
    """Build low-query live-search queries ordered by targeted matching value."""

    title_form = normalize_title(track.title)
    primary_artist = normalize_text(track.primary_artist)
    queries: list[str] = []

    if not title_form.core or not primary_artist:
        return tuple()

    first_title = _adaptive_version_title(title_form.core, title_form.version_tags)
    queries.append(normalize_text(f"{first_title} {primary_artist}"))

    if title_form.version_tags:
        queries.append(normalize_text(f"{title_form.core} {primary_artist}"))
        return _dedupe_queries(queries)

    secondary_artist = _select_adaptive_secondary_artist(track)
    if secondary_artist is not None:
        queries.append(normalize_text(f"{title_form.core} {primary_artist} {secondary_artist}"))
    elif title_form.full != title_form.core:
        queries.append(normalize_text(f"{title_form.full} {primary_artist}"))

    return _dedupe_queries(queries)


def _adaptive_version_title(core_title: str, version_tags: tuple[str, ...]) -> str:
    core_tokens = set(core_title.split())
    missing_tags = []
    for tag in version_tags:
        tag_text = tag.replace("_", " ")
        if " " in tag_text:
            if tag_text not in core_title:
                missing_tags.append(tag)
        elif tag_text not in core_tokens:
            missing_tags.append(tag)
    if not missing_tags:
        return core_title
    return normalize_text(f"{core_title} {' '.join(missing_tags)}")


def _select_adaptive_secondary_artist(track: UniversalTrack) -> str | None:
    primary_artist = normalize_text(track.primary_artist)
    secondary_artists = [normalize_text(artist) for artist in track.artists[1:]]
    secondary_artists = [
        artist for artist in secondary_artists if artist and artist != primary_artist
    ]
    if not secondary_artists:
        return None

    normalized_title = normalize_text(track.title)
    if _FEATURE_MARKER_RE.search(track.title):
        for artist in secondary_artists:
            if artist in normalized_title:
                return artist
    return secondary_artists[0]


def _dedupe_queries(queries: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(query for query in queries if query))


def generate_candidates(
    source_track: UniversalTrack,
    destination: BasePlatform,
    *,
    limit: int = 5,
    per_query_limit: int = 10,
    config: ScoringConfig | None = None,
    search_cache: DestinationSearchCache | None = None,
    max_queries_per_track: int = DEFAULT_MAX_QUERIES_PER_TRACK,
    fresh_search_budget: FreshSearchBudget | None = None,
    query_strategy: QueryStrategy = "broad",
) -> list[TrackCandidate]:
    """Search a destination adapter in stages and de-duplicate results."""

    by_identity: dict[str, TrackCandidate] = {}
    queries = (
        build_adaptive_search_queries(source_track)
        if query_strategy == "adaptive"
        else build_search_queries(source_track)
    )
    scoring_config = config or ScoringConfig()
    query_budget = min(max(1, max_queries_per_track), len(queries))
    logger.debug(
        "generated search queries",
        query_count=len(queries),
        destination_platform=destination.platform_name,
        query_strategy=query_strategy,
    )
    MATCH_DIAGNOSTICS.debug(
        "source track search queries generated",
        source_track=track_summary(source_track),
        query_count=len(queries),
        destination_platform=destination.platform_name,
        per_query_limit=per_query_limit,
        candidate_limit=limit,
        query_strategy=query_strategy,
    )

    search_count = 0
    budgeted_queries = queries[:query_budget]
    for query_index, query in enumerate(budgeted_queries, start=1):
        search_count += 1
        query_candidates = _search_destination(
            destination,
            query,
            per_query_limit,
            search_cache=search_cache,
            query_index=query_index,
            query_budget=query_budget,
            budgeted_query_count=len(budgeted_queries),
            generated_query_count=len(queries),
            fresh_search_budget=fresh_search_budget,
        )
        MATCH_DIAGNOSTICS.debug(
            "destination search query completed",
            source_track=track_summary(source_track),
            query=query,
            destination_platform=destination.platform_name,
            candidate_count=len(query_candidates),
        )
        for candidate in query_candidates:
            MATCH_DIAGNOSTICS.debug(
                "destination search candidate returned",
                source_track=track_summary(source_track),
                query=query,
                destination_platform=destination.platform_name,
                candidate=candidate_summary(candidate),
            )
        for candidate in query_candidates:
            identity = candidate.track.platform_track_id or str(candidate.track.internal_id)
            existing = by_identity.get(identity)
            if existing is None or candidate.score > existing.score:
                by_identity[identity] = candidate
        ranked_so_far = _rank_candidates(by_identity, limit=limit)
        interim_decision = decide_match(source_track, ranked_so_far, config=scoring_config)
        if _should_stop_staged_search(
            source_track,
            interim_decision.status.value,
            stop_on_high_confidence=query_strategy == "adaptive",
        ):
            MATCH_DIAGNOSTICS.debug(
                "destination search stopped after confident staged result",
                source_track=track_summary(source_track),
                query=query,
                destination_platform=destination.platform_name,
                search_count=search_count,
                decision_status=interim_decision.status.value,
            )
            break

    result = _rank_candidates(by_identity, limit=limit)
    logger.debug(
        "destination search candidates generated",
        search_count=search_count,
        unique_candidate_count=len(by_identity),
        returned_candidate_count=len(result),
        destination_platform=destination.platform_name,
    )
    MATCH_DIAGNOSTICS.debug(
        "destination search candidates deduplicated",
        source_track=track_summary(source_track),
        destination_platform=destination.platform_name,
        search_count=search_count,
        unique_candidate_count=len(by_identity),
        returned_candidate_count=len(result),
    )
    for candidate in result:
        MATCH_DIAGNOSTICS.debug(
            "destination candidate retained",
            source_track=track_summary(source_track),
            destination_platform=destination.platform_name,
            candidate=candidate_summary(candidate),
        )
    return result


def _should_stop_staged_search(
    source_track: UniversalTrack,
    status: str,
    *,
    stop_on_high_confidence: bool = False,
) -> bool:
    if status == "isrc_exact":
        return True
    if status != "metadata_high_confidence":
        return False
    if stop_on_high_confidence:
        return True
    return all(
        title_form.full == title_form.core and not title_form.version_tags
        for title_form in normalize_title_forms(source_track.title)
    )


def _search_destination(
    destination: BasePlatform,
    query: str,
    limit: int,
    *,
    search_cache: DestinationSearchCache | None,
    query_index: int,
    query_budget: int,
    budgeted_query_count: int,
    generated_query_count: int,
    fresh_search_budget: FreshSearchBudget | None,
) -> list[TrackCandidate]:
    if search_cache is not None:
        cached = search_cache.load_cached_search_results(
            destination.platform_name,
            query,
            limit,
        )
        if cached is not None:
            MATCH_DIAGNOSTICS.debug(
                "destination search cache hit",
                query=query,
                destination_platform=destination.platform_name,
                candidate_count=len(cached),
            )
            return cached
    if fresh_search_budget is not None:
        fresh_search_budget.reserve(destination_platform=destination.platform_name)
    with rate_limit_context(
        destination_platform=destination.platform_name,
        query=query,
        query_index=query_index,
        query_budget=query_budget,
        budgeted_query_count=budgeted_query_count,
        generated_query_count=generated_query_count,
        per_query_limit=limit,
    ):
        candidates = destination.search_tracks(query, limit=limit)
    if search_cache is not None:
        search_cache.save_cached_search_results(
            destination.platform_name,
            query,
            limit,
            candidates,
        )
    return candidates


def _rank_candidates(
    by_identity: dict[str, TrackCandidate],
    *,
    limit: int,
) -> list[TrackCandidate]:
    candidates = sorted(
        by_identity.values(),
        key=lambda candidate: (candidate.score, -candidate.rank),
        reverse=True,
    )
    return [
        candidate.model_copy(update={"rank": rank})
        for rank, candidate in enumerate(candidates[:limit], start=1)
    ]


def match_track(
    source_track: UniversalTrack,
    destination: BasePlatform,
    *,
    candidate_limit: int = 5,
    config: ScoringConfig | None = None,
    search_cache: DestinationSearchCache | None = None,
    max_queries_per_track: int = DEFAULT_MAX_QUERIES_PER_TRACK,
    fresh_search_budget: FreshSearchBudget | None = None,
    query_strategy: QueryStrategy = "broad",
) -> MatchDecision:
    """Generate candidates and assign one match decision for a source track."""

    scoring_config = config or ScoringConfig()
    MATCH_DIAGNOSTICS.debug(
        "track matching started",
        source_track=track_summary(source_track),
        destination_platform=destination.platform_name,
        candidate_limit=candidate_limit,
        scoring_config={
            "duration_tolerance_seconds": scoring_config.duration_tolerance_seconds,
            "duration_mismatch_seconds": scoring_config.duration_mismatch_seconds,
            "duration_max_penalty_seconds": scoring_config.duration_max_penalty_seconds,
            "high_confidence_threshold": scoring_config.high_confidence_threshold,
            "medium_confidence_threshold": scoring_config.medium_confidence_threshold,
            "ambiguity_delta": scoring_config.ambiguity_delta,
        },
    )
    candidates = generate_candidates(
        source_track,
        destination,
        limit=candidate_limit,
        config=scoring_config,
        search_cache=search_cache,
        max_queries_per_track=max_queries_per_track,
        fresh_search_budget=fresh_search_budget,
        query_strategy=query_strategy,
    )
    decision = decide_match(source_track, candidates, config=scoring_config)
    source_evidence = _source_public_link_evidence(source_track)
    if source_evidence:
        decision = decision.model_copy(
            update={"evidence": {**source_evidence, **decision.evidence}}
        )
    MATCH_DIAGNOSTICS.debug(
        "track matching finished",
        decision=decision_summary(decision),
        destination_platform=destination.platform_name,
        candidate_limit=candidate_limit,
    )
    return decision


def _source_public_link_evidence(source_track: UniversalTrack) -> dict[str, object]:
    return {
        f"source_{key}": value
        for key, value in source_track._public_link_evidence.items()
    }


def match_playlist(
    source_playlist: Playlist,
    destination: BasePlatform,
    *,
    candidate_limit: int = 5,
    config: ScoringConfig | None = None,
    progress_reporter: ProgressReporter | None = None,
    search_cache: DestinationSearchCache | None = None,
    max_queries_per_track: int = DEFAULT_MAX_QUERIES_PER_TRACK,
    fresh_search_budget: FreshSearchBudget | None = None,
    query_strategy: QueryStrategy = "broad",
) -> list[MatchDecision]:
    """Match all source playlist tracks against a destination adapter."""

    logger.info(
        "playlist matching started",
        source_platform=source_playlist.platform,
        destination_platform=destination.platform_name,
        track_count=len(source_playlist.tracks),
    )
    total = len(source_playlist.tracks)
    report_progress(progress_reporter, phase="match", current=0, total=total)
    decisions = []
    for index, track in enumerate(source_playlist.tracks, start=1):
        decisions.append(
            match_track(
                track,
                destination,
                candidate_limit=candidate_limit,
                config=config,
                search_cache=search_cache,
                max_queries_per_track=max_queries_per_track,
                fresh_search_budget=fresh_search_budget,
                query_strategy=query_strategy,
            )
        )
        report_progress(
            progress_reporter,
            phase="match",
            current=index,
            total=total,
            label=track.title,
        )
    logger.info(
        "playlist matching finished",
        source_platform=source_playlist.platform,
        destination_platform=destination.platform_name,
        track_count=len(source_playlist.tracks),
        decision_count=len(decisions),
        candidate_count=sum(len(decision.candidates) for decision in decisions),
    )
    return decisions


__all__ = [
    "ADAPTIVE_MAX_QUERIES_PER_TRACK",
    "DEFAULT_MAX_QUERIES_PER_TRACK",
    "FreshSearchBudget",
    "FreshSearchBudgetExceeded",
    "build_adaptive_search_queries",
    "build_search_queries",
    "generate_candidates",
    "match_playlist",
    "match_track",
]
