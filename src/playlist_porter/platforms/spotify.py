"""Spotify Web API adapter."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import date
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import requests
from rapidfuzz import fuzz
from spotipy import Spotify
from spotipy.exceptions import SpotifyException, SpotifyOauthError
from spotipy.oauth2 import SpotifyOAuth

from playlist_porter.config import SpotifyConfig
from playlist_porter.matching.status import UnavailableReason
from playlist_porter.models import Playlist, TrackCandidate, UniversalTrack
from playlist_porter.normalization import normalize_text, normalize_text_forms
from playlist_porter.persistence.repositories import TransferRepository
from playlist_porter.platforms.base import BasePlatform, PlatformCapabilities
from playlist_porter.progress import ProgressReporter, report_progress
from playlist_porter.rate_limit import (
    AuthenticationFailure,
    RateLimitExceeded,
    RollingWindowLimiter,
    SpotifyRateLimitPolicy,
    SpotifyRequestKind,
    TemporaryServerError,
    TransientNetworkError,
    ValidationFailure,
)

SPOTIFY_BATCH_LIMIT = 100
SPOTIFY_LIBRARY_BATCH_LIMIT = 40
SPOTIFY_LIKED_SONGS_TARGET_ID = "liked_songs"
SPOTIFY_RETRY_AFTER_TEXT_RE = re.compile(
    r"Retry\s+will\s+occur\s+after:\s*(?P<seconds>\d+(?:\.\d+)?)\s*s",
    re.IGNORECASE,
)


class SpotifyAdapter(BasePlatform):
    """Official Spotify adapter backed by Spotipy."""

    platform_name = "spotify"
    normalizes_destination_playlist_ids = True
    capabilities = PlatformCapabilities(
        supports_read=True,
        supports_search=True,
        supports_write=True,
        supports_isrc=True,
        is_official=True,
    )

    def __init__(
        self,
        config: SpotifyConfig | None = None,
        *,
        client: Any | None = None,
        rate_limit_policy: SpotifyRateLimitPolicy | None = None,
    ) -> None:
        self.config = config or SpotifyConfig.from_env()
        self._client = client
        self._authenticated = client is not None
        self._auth_kind = "injected" if client is not None else "none"
        self.rate_limit_policy = rate_limit_policy or SpotifyRateLimitPolicy(
            limiter=RollingWindowLimiter(max_requests=90),
        )

    def authenticate(self) -> None:
        """Create a Spotipy client using OAuth."""

        if self._client is not None:
            self._authenticated = True
            return

        missing_oauth = self.config.missing_credentials()
        if missing_oauth:
            missing_text = ", ".join(missing_oauth)
            raise AuthenticationFailure(
                f"missing Spotify OAuth configuration: {missing_text}"
            )

        cache_path = self.config.resolved_cache_path
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        auth_manager = SpotifyOAuth(
            client_id=self.config.client_id,
            client_secret=self.config.client_secret,
            redirect_uri=self.config.redirect_uri,
            scope=self.config.scope_string,
            cache_path=str(cache_path),
            open_browser=False,
        )
        self._client = _spotify_client(auth_manager)
        self._auth_kind = "oauth"
        self._authenticated = True

    def get_playlist(self, playlist_id_or_url: str) -> Playlist:
        """Fetch a Spotify playlist and convert all track pages to internal models."""

        client = self._client_or_raise()
        playlist_id = _playlist_id_from_input(playlist_id_or_url)
        playlist_payload = self._call(
            "spotify playlist metadata",
            lambda: client.playlist(
                playlist_id,
                fields="id,name,description,owner(id),external_urls",
            ),
        )
        tracks = []
        for position, item in enumerate(self._iter_playlist_items(playlist_id)):
            track_payload = _playlist_item_track_payload(item)
            if track_payload is not None:
                tracks.append(_track_from_spotify_payload(track_payload, position=position))

        return Playlist(
            name=playlist_payload["name"],
            platform="spotify",
            platform_playlist_id=playlist_payload["id"],
            description=playlist_payload.get("description"),
            owner_id=(playlist_payload.get("owner") or {}).get("id"),
            source_url=(playlist_payload.get("external_urls") or {}).get("spotify"),
            tracks=tracks,
        )

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackCandidate]:
        """Search Spotify tracks and return ranked candidates."""

        client = self._client_or_raise()
        search_limit = max(1, min(limit, 50))
        payload = self._call(
            "spotify track search",
            lambda: client.search(q=query, type="track", limit=search_limit),
            request_kind="search",
        )
        items = ((payload.get("tracks") or {}).get("items") or [])[:search_limit]
        candidates: list[TrackCandidate] = []
        for rank, item in enumerate(items, start=1):
            track = _track_from_spotify_payload(item)
            restriction_reason = _spotify_restriction_reason(item)
            candidates.append(
                TrackCandidate(
                    track=track,
                    score=_search_score(query, track),
                    rank=rank,
                    query=query,
                    evidence={
                        "spotify_popularity": item.get("popularity"),
                        "spotify_search_rank": rank,
                        "spotify_uri": item.get("uri"),
                        "spotify_is_playable": item.get("is_playable"),
                        "spotify_restriction_reason": restriction_reason,
                    },
                    unavailable_reason=(
                        UnavailableReason.REGION_UNAVAILABLE
                        if restriction_reason is not None
                        else None
                    ),
                )
            )
        return candidates

    def create_playlist(self, name: str, description: str | None = None) -> str:
        """Create a Spotify playlist for the authenticated user."""

        client = self._write_client_or_raise()
        playlist_payload = self._call(
            "spotify create playlist",
            lambda: client.current_user_playlist_create(
                name,
                public=self.config.create_public_playlists,
                description=description or "",
            ),
        )
        return playlist_payload["id"]

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        """Append Spotify tracks in API-sized batches."""

        client = self._write_client_or_raise()
        for batch in _batched(track_ids, SPOTIFY_BATCH_LIMIT):
            uris = [_spotify_track_uri(track_id) for track_id in batch]
            self._call(
                "spotify add playlist items",
                lambda uris=uris: client.playlist_add_items(playlist_id, uris),
            )

    def add_tracks_to_target(
        self,
        target_type: str,
        target_id: str,
        track_ids: list[str],
    ) -> None:
        """Append Spotify tracks to a playlist or saved-track library target."""

        if target_type == "playlist":
            self.add_tracks(target_id, track_ids)
            return
        if target_type != "liked_songs":
            raise ValidationFailure(
                f"Spotify does not support destination target type: {target_type}"
            )
        if target_id != SPOTIFY_LIKED_SONGS_TARGET_ID:
            raise ValidationFailure(f"invalid Spotify Liked Songs target: {target_id}")
        client = self._write_client_or_raise()
        for batch in _batched(track_ids, SPOTIFY_LIBRARY_BATCH_LIMIT):
            self._call(
                "spotify save library tracks",
                lambda batch=batch: client.current_user_saved_tracks_add(tracks=batch),
            )

    def get_destination_track_ids(self, playlist_id: str) -> set[str]:
        """Read existing Spotify playlist track IDs before appending."""

        spotify_playlist_id = _playlist_id_from_input(playlist_id)
        track_ids = set()
        for item in self._iter_playlist_items(spotify_playlist_id):
            track = _playlist_item_track_payload(item)
            if track is not None:
                track_id = _optional_text(track.get("id"))
                if track_id is not None:
                    track_ids.add(track_id)
        return track_ids

    def get_existing_destination_target_track_ids(
        self,
        target_type: str,
        target_id: str,
        track_ids: list[str],
    ) -> set[str]:
        """Return Spotify destination track IDs already present for a target."""

        if target_type == "playlist":
            return self.get_destination_track_ids(target_id)
        if target_type != "liked_songs":
            raise ValidationFailure(
                f"Spotify does not support destination target type: {target_type}"
            )
        if target_id != SPOTIFY_LIKED_SONGS_TARGET_ID:
            raise ValidationFailure(f"invalid Spotify Liked Songs target: {target_id}")
        client = self._write_client_or_raise()
        existing_track_ids: set[str] = set()
        for batch in _batched(track_ids, SPOTIFY_LIBRARY_BATCH_LIMIT):
            contains = self._call(
                "spotify check saved library tracks",
                lambda batch=batch: client.current_user_saved_tracks_contains(tracks=batch),
            )
            for track_id, is_saved in zip(batch, contains, strict=True):
                if is_saved:
                    existing_track_ids.add(track_id)
        return existing_track_ids

    def validate_destination_playlist(self, playlist_id: str) -> str:
        """Ensure an existing Spotify playlist is writable before adding items."""

        client = self._write_client_or_raise()
        spotify_playlist_id = _playlist_id_from_input(playlist_id)
        playlist_payload = self._call(
            "spotify playlist write preflight",
            lambda: client.playlist(
                spotify_playlist_id,
                fields="id,name,owner(id),collaborative",
            ),
        )
        current_user_payload = self._call("spotify current user", client.current_user)
        current_user_id = current_user_payload.get("id")
        if current_user_id is None:
            raise ValidationFailure("Spotify current user response did not include an id")

        owner_id = (playlist_payload.get("owner") or {}).get("id")
        if owner_id != current_user_id and not bool(playlist_payload.get("collaborative")):
            raise ValidationFailure(
                "Spotify playlist is not writable by the current user: "
                f"{spotify_playlist_id}"
            )
        return spotify_playlist_id

    def validate_destination_target(
        self,
        target_type: str,
        target_id: str | None,
    ) -> str:
        """Validate and normalize a Spotify write target."""

        if target_type == "playlist":
            if target_id is None:
                raise ValidationFailure("Spotify playlist writes require a playlist id")
            return self.validate_destination_playlist(target_id)
        if target_type != "liked_songs":
            raise ValidationFailure(
                f"Spotify does not support destination target type: {target_type}"
            )
        if target_id not in (None, SPOTIFY_LIKED_SONGS_TARGET_ID):
            raise ValidationFailure(
                "Spotify Liked Songs does not accept a destination_playlist_id"
            )
        self._write_client_or_raise()
        return SPOTIFY_LIKED_SONGS_TARGET_ID

    def is_resolved_destination_target(self, target_type: str, target_id: str) -> bool:
        """Return whether a Spotify target is already in its persisted write form."""

        if target_type == "playlist":
            return _playlist_id_from_input(target_id) == target_id.strip()
        if target_type == "liked_songs":
            return target_id == SPOTIFY_LIKED_SONGS_TARGET_ID
        return False

    def destination_target_ids_match(
        self,
        target_type: str,
        left: str,
        right: str,
    ) -> bool:
        """Compare Spotify playlist IDs/URLs/URIs or the stable library target."""

        if target_type == "playlist":
            return _playlist_id_from_input(left) == _playlist_id_from_input(right)
        if target_type == "liked_songs":
            return left == right == SPOTIFY_LIKED_SONGS_TARGET_ID
        return left == right

    def destination_target_batch_size(self, target_type: str) -> int:
        """Return Spotify write batch size for the target type."""

        if target_type == "liked_songs":
            return SPOTIFY_LIBRARY_BATCH_LIMIT
        return SPOTIFY_BATCH_LIMIT

    def add_tracks_with_progress(
        self,
        playlist_id: str,
        source_track_ids: list[str],
        track_ids: list[str],
        source_titles: list[str] | None = None,
        *,
        repository: TransferRepository,
        transfer_run_id: str,
        progress_reporter: ProgressReporter | None = None,
    ) -> int:
        """Append pending tracks and record write progress after each successful batch."""

        if len(source_track_ids) != len(track_ids):
            raise ValueError("source_track_ids must match track_ids length")
        if source_titles is not None and len(source_titles) != len(track_ids):
            raise ValueError("source_titles must match track_ids length")

        pending_pairs = [
            (source_track_id, track_id, source_title)
            for source_track_id, track_id, source_title in zip(
                source_track_ids,
                track_ids,
                source_titles or track_ids,
                strict=True,
            )
            if repository.should_write_track(transfer_run_id, source_track_id, track_id)
        ]
        written_count = 0
        total = len(pending_pairs)
        for batch in _batched(pending_pairs, SPOTIFY_BATCH_LIMIT):
            self.add_tracks(playlist_id, [track_id for _, track_id, _ in batch])
            for source_track_id, track_id, _ in batch:
                repository.record_write_success(transfer_run_id, source_track_id, track_id)
            written_count += len(batch)
            report_progress(
                progress_reporter,
                phase="write",
                current=written_count,
                total=total,
                label=batch[-1][2],
            )
        return len(pending_pairs)

    def _iter_playlist_items(self, playlist_id: str) -> Iterable[dict[str, Any]]:
        client = self._client_or_raise()
        offset = 0
        while True:
            page = self._call(
                "spotify playlist items",
                lambda offset=offset: client.playlist_items(
                    playlist_id,
                    limit=SPOTIFY_BATCH_LIMIT,
                    offset=offset,
                    additional_types=("track",),
                ),
            )
            items = page.get("items") or []
            yield from items
            offset += len(items)
            if not page.get("next") or not items:
                break

    def _client_or_raise(self) -> Any:
        if not self._authenticated or self._client is None:
            self.authenticate()
        if self._client is None:
            raise AuthenticationFailure("Spotify client is not authenticated")
        return self._client

    def _write_client_or_raise(self) -> Any:
        client = self._client_or_raise()
        return client

    def _call(
        self,
        operation_name: str,
        operation: Callable[[], Any],
        *,
        request_kind: SpotifyRequestKind = "default",
    ) -> Any:
        return self.rate_limit_policy.execute(
            operation_name,
            lambda: _invoke_spotify_operation(operation),
            request_kind=request_kind,
        )


def _invoke_spotify_operation(operation: Callable[[], Any]) -> Any:
    try:
        return operation()
    except SpotifyOauthError as exc:
        raise AuthenticationFailure(
            "Spotify OAuth authorization failed. When prompted for the redirected URL, "
            "paste the full callback URL from the browser, including the '?code=...' "
            f"query string. Original error: {exc}"
        ) from exc
    except SpotifyException as exc:
        raise _spotify_policy_error(exc) from exc
    except requests.RequestException as exc:
        raise TransientNetworkError(str(exc)) from exc


def _spotify_client(auth_manager: Any) -> Spotify:
    return Spotify(
        auth_manager=auth_manager,
        requests_session=False,
        retries=0,
        status_retries=0,
    )


def _spotify_policy_error(exc: SpotifyException) -> Exception:
    status = getattr(exc, "http_status", None)
    if status in {401, 403}:
        return AuthenticationFailure(str(exc))
    if status == 429:
        return RateLimitExceeded(
            str(exc),
            retry_after_seconds=_retry_after_seconds(exc),
        )
    if isinstance(status, int) and status >= 500:
        return TemporaryServerError(str(exc))
    return ValidationFailure(str(exc))


def _spotify_restriction_reason(payload: dict[str, Any]) -> str | None:
    restrictions = payload.get("restrictions") or {}
    reason = _optional_text(restrictions.get("reason"))
    if reason is not None:
        return reason
    if payload.get("is_playable") is False:
        return "not_playable"
    return None


def _search_score(query: str, track: UniversalTrack) -> float:
    searchable = normalize_text(f"{track.title} {' '.join(track.artists)}")
    query_forms = normalize_text_forms(query)
    searchable_forms = normalize_text_forms(searchable)
    if not query_forms or not searchable_forms:
        return 0.0
    return round(
        max(
            fuzz.token_set_ratio(query_form, searchable_form) / 100
            for query_form in query_forms
            for searchable_form in searchable_forms
        ),
        4,
    )


def _retry_after_seconds(exc: SpotifyException) -> float | None:
    headers = getattr(exc, "headers", None) or {}
    value = headers.get("Retry-After") or headers.get("retry-after")
    parsed = _parse_retry_after_seconds(value)
    if parsed is not None:
        return parsed
    text_match = SPOTIFY_RETRY_AFTER_TEXT_RE.search(str(exc))
    if text_match is None:
        return None
    return _parse_retry_after_seconds(text_match.group("seconds"))


def _parse_retry_after_seconds(value: object) -> float | None:
    if value is None:
        return None
    try:
        return max(float(value), 0.0)
    except (TypeError, ValueError):
        return None


def _playlist_id_from_input(value: str) -> str:
    stripped = value.strip()
    if "open.spotify.com/playlist/" in stripped:
        return stripped.split("open.spotify.com/playlist/", 1)[1].split("?", 1)[0].split("/", 1)[0]
    if stripped.startswith("spotify:playlist:"):
        return stripped.rsplit(":", 1)[-1]
    return stripped


def _is_playable_track_item(item: dict[str, Any]) -> bool:
    track = _playlist_item_track_payload(item)
    return (
        isinstance(track, dict)
        and track.get("type", "track") == "track"
        and bool(track.get("id"))
    )


def _playlist_item_track_payload(item: dict[str, Any]) -> dict[str, Any] | None:
    """Return track payload from Spotify's legacy or current playlist item shape."""

    for key in ("track", "item"):
        payload = item.get(key)
        if (
            isinstance(payload, dict)
            and payload.get("type", "track") == "track"
            and payload.get("id")
        ):
            return payload
    return None


def _track_from_spotify_payload(
    payload: dict[str, Any],
    *,
    position: int | None = None,
) -> UniversalTrack:
    album = payload.get("album") or {}
    external_ids = payload.get("external_ids") or {}
    release_date_value = _optional_text(album.get("release_date"))
    platform_track_id = _optional_text(payload.get("id"))
    stable_id = f"spotify-track:{platform_track_id or payload.get('uri')}"
    return UniversalTrack(
        internal_id=uuid5(NAMESPACE_URL, stable_id),
        title=payload["name"],
        artists=[
            artist["name"]
            for artist in payload.get("artists", [])
            if isinstance(artist, dict) and artist.get("name")
        ],
        platform="spotify",
        platform_track_id=platform_track_id,
        album=_optional_text(album.get("name")),
        isrc=_optional_text(external_ids.get("isrc")),
        duration_seconds=_duration_seconds(payload.get("duration_ms")),
        release_date=_full_release_date(release_date_value),
        release_year=_release_year(release_date_value),
        explicit=payload.get("explicit"),
        source_playlist_position=position,
    )


def _duration_seconds(value: Any) -> int | None:
    if value is None:
        return None
    return round(int(value) / 1000)


def _full_release_date(value: str | None) -> date | None:
    if value is None or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _release_year(value: str | None) -> int | None:
    if value is None or len(value) < 4:
        return None
    try:
        return int(value[:4])
    except ValueError:
        return None


def _spotify_track_uri(track_id: str) -> str:
    if track_id.startswith("spotify:track:"):
        return track_id
    return f"spotify:track:{track_id}"


def _batched[T](items: list[T], size: int) -> Iterable[list[T]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


__all__ = [
    "SPOTIFY_BATCH_LIMIT",
    "SPOTIFY_LIBRARY_BATCH_LIMIT",
    "SPOTIFY_LIKED_SONGS_TARGET_ID",
    "SpotifyAdapter",
]
