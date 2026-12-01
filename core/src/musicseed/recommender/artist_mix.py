"""Smart artist-mix selection using popularity, sonic cohesion, and play affinity."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from itertools import zip_longest

import numpy as np
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from musicseed.db.models import Artist, Track
from musicseed.recommender.scoring import (
    SignalStatus,
    SonicCoverage,
    prepared_sonic_evidence,
    track_popularity_value,
)
from musicseed.sonic import PreparedVector, SonicVectors, get_sonic_vectors, prepare_vector

DEFAULT_TRACKS_PER_ARTIST = 25
MIN_TRACK_DURATION_MS = 60_000
ALBUM_OVERFLOW_DECAY = 0.90

_WEIGHT_POPULARITY = 0.65
_WEIGHT_SONIC = 0.20
_WEIGHT_AFFINITY = 0.15


class ArtistMixScore(BaseModel):
    """Explainable component scores for one track selected in an artist mix."""

    model_config = {"frozen": True}

    total: float
    popularity: float
    sonic: float
    affinity: float
    play_count: int
    availability: dict[str, SignalStatus] = Field(default_factory=dict)


class ArtistMixEntry(BaseModel):
    """Internal recommender output pairing an ORM track with its mix score."""

    model_config = {"frozen": True, "arbitrary_types_allowed": True}

    track: Track
    artist_id: int
    artist_rank: int
    score: ArtistMixScore


class ArtistMixStats(BaseModel):
    """Per-artist catalog and selection counts for an artist mix."""

    model_config = {"frozen": True}

    artist_id: int
    artist_name: str
    total_tracks: int
    selected_tracks: int
    with_popularity: int
    with_sonic: int


def _resolve_artist_name(session: Session, artist_name: str) -> Artist:
    text = artist_name.strip()
    if not text:
        raise ValueError("Artist name cannot be empty.")

    exact = (
        session.query(Artist)
        .filter(func.lower(Artist.name) == text.lower())
        .first()
    )
    if exact is not None:
        return exact

    matches = (
        session.query(Artist)
        .filter(Artist.name.ilike(f"%{text}%"))
        .order_by(Artist.name)
        .limit(6)
        .all()
    )
    if not matches:
        raise ValueError(f"No artist matched: {artist_name}")
    if len(matches) > 1:
        options = "; ".join(f"{artist.name} (id={artist.id})" for artist in matches[:5])
        raise ValueError(f"Artist is ambiguous: {artist_name}. Matches: {options}")
    return matches[0]


def resolve_artists(
    session: Session,
    *,
    artist_ids: Sequence[int] | None = None,
    artist_names: Sequence[str] | None = None,
) -> list[Artist]:
    """Resolve artist ids and names into a deduplicated ordered list of ORM artists.

    Args:
        session: active SQLAlchemy session.
        artist_ids: local artist database ids.
        artist_names: exact or unambiguous substring artist names.

    Returns:
        Resolved artists in input order with duplicates removed.

    Raises:
        ValueError: if no artists are supplied or any artist cannot be resolved.
    """
    resolved: list[Artist] = []
    seen: set[int] = set()

    if artist_ids:
        unique_ids = list(dict.fromkeys(artist_ids))
        rows = session.query(Artist).filter(Artist.id.in_(unique_ids)).all()
        by_id = {artist.id: artist for artist in rows}
        missing = [aid for aid in unique_ids if aid not in by_id]
        if missing:
            raise ValueError(f"Artist ID(s) not found: {missing}")
        for aid in unique_ids:
            if aid not in seen:
                seen.add(aid)
                resolved.append(by_id[aid])

    if artist_names:
        for name in artist_names:
            artist = _resolve_artist_name(session, name)
            if artist.id not in seen:
                seen.add(artist.id)
                resolved.append(artist)

    if not resolved:
        raise ValueError("At least one artist is required.")
    return resolved


def _play_count(track: Track) -> int:
    return track.stats.play_count if track.stats and track.stats.play_count else 0


def _normalized_affinity(plays: int, max_plays: int) -> float:
    if max_plays <= 0 or plays <= 0:
        return 0.0
    return math.log1p(plays) / math.log1p(max_plays)


def _preliminary_key(track: Track, max_plays: int) -> tuple[float, int, int]:
    raw_pop = track_popularity_value(track)
    plays = _play_count(track)
    affinity = _normalized_affinity(plays, max_plays)
    pop_val = raw_pop / 100.0 if raw_pop is not None else 0.5 * affinity
    return (pop_val, plays, -track.id)


def _artist_sonic_centroid(
    tracks: Sequence[Track],
    max_plays: int,
    tracks_per_artist: int,
    vectors: SonicVectors,
) -> PreparedVector | None:
    """Build a unit-normalized sonic centroid from an artist's top tracks."""
    regular = [
        t for t in tracks if t.duration_ms is None or t.duration_ms >= MIN_TRACK_DURATION_MS
    ]
    pool = regular if regular else list(tracks)
    top_tracks = sorted(pool, key=lambda t: _preliminary_key(t, max_plays), reverse=True)[
        :tracks_per_artist
    ]
    unit_vectors = []
    for track in top_tracks:
        prepared = vectors.get_prepared(track.plex_id)
        if prepared is not None:
            unit_vectors.append(prepared.values / prepared.norm)
    if not unit_vectors:
        return None
    return prepare_vector(np.mean(unit_vectors, axis=0))


def _other_artists_centroid(
    artist_id: int,
    centroids: dict[int, PreparedVector | None],
) -> PreparedVector | None:
    """Average the unit centroids of all selected artists except ``artist_id``."""
    others = [
        vec.values / vec.norm
        for other_id, vec in centroids.items()
        if other_id != artist_id and vec is not None
    ]
    if not others:
        return None
    return prepare_vector(np.mean(others, axis=0))


def _score_artist_track(
    track: Track,
    *,
    max_plays: int,
    has_any_popularity: bool,
    multi_artist: bool,
    track_vector: PreparedVector | None,
    other_centroid: PreparedVector | None,
) -> ArtistMixScore:
    raw_pop = track_popularity_value(track)
    plays = _play_count(track)
    affinity = _normalized_affinity(plays, max_plays)
    affinity_status: SignalStatus = "observed" if max_plays > 0 else "not_applicable"

    if raw_pop is not None:
        pop_value = max(0.0, min(1.0, raw_pop / 100.0))
        pop_status: SignalStatus = "observed"
    else:
        # When an artist has enriched tracks, unenriched favorites can earn a
        # spot via personal plays without outranking top hits; when the artist
        # has no enrichment at all, personal plays become the primary ranking.
        pop_value = 0.5 * affinity if has_any_popularity else affinity
        pop_status = "missing"

    if not multi_artist:
        sonic_value = 0.5
        sonic_status: SignalStatus = "not_applicable"
    else:
        sonic_value, sonic_ok = prepared_sonic_evidence(track_vector, other_centroid)
        sonic_status = "observed" if sonic_ok else "neutral_missing"

    weighted_sum = _WEIGHT_POPULARITY * pop_value
    active_weight = _WEIGHT_POPULARITY

    if sonic_status == "observed":
        weighted_sum += _WEIGHT_SONIC * sonic_value
        active_weight += _WEIGHT_SONIC

    if affinity_status == "observed" and (pop_status == "observed" or has_any_popularity):
        weighted_sum += _WEIGHT_AFFINITY * affinity
        active_weight += _WEIGHT_AFFINITY

    total = max(0.0, min(1.0, weighted_sum / active_weight))
    return ArtistMixScore(
        total=total,
        popularity=pop_value,
        sonic=sonic_value,
        affinity=affinity,
        play_count=plays,
        availability={
            "popularity": pop_status,
            "sonic": sonic_status,
            "affinity": affinity_status,
        },
    )


def _select_with_album_spread(
    scored: list[tuple[Track, ArtistMixScore]],
    limit: int,
) -> list[tuple[Track, ArtistMixScore]]:
    """Select up to ``limit`` tracks while gently preventing single-album domination."""
    if limit <= 0 or not scored:
        return []

    distinct_albums = {track.album_id for track, _ in scored if track.album_id is not None}
    if len(distinct_albums) <= 1 or len(scored) <= limit:
        ordered = sorted(
            scored,
            key=lambda item: (-item[1].total, -item[1].play_count, item[0].id),
        )
        return ordered[:limit]

    soft_cap = max(2, math.ceil(limit / len(distinct_albums)))
    remaining = list(scored)
    album_counts: dict[int, int] = defaultdict(int)
    selected: list[tuple[Track, ArtistMixScore]] = []

    for _ in range(min(limit, len(remaining))):
        best_idx = 0
        best_key: tuple[float, float, int, int] | None = None
        for idx, (track, score) in enumerate(remaining):
            album_id = track.album_id
            if album_id is not None and album_counts[album_id] >= soft_cap:
                overflow = album_counts[album_id] - soft_cap + 1
                effective = score.total * (ALBUM_OVERFLOW_DECAY**overflow)
            else:
                effective = score.total
            key = (effective, score.total, score.play_count, -track.id)
            if best_key is None or key > best_key:
                best_key = key
                best_idx = idx

        chosen_track, chosen_score = remaining.pop(best_idx)
        if chosen_track.album_id is not None:
            album_counts[chosen_track.album_id] += 1
        selected.append((chosen_track, chosen_score))

    return selected


def build_artist_mix(
    session: Session,
    *,
    artist_ids: Sequence[int] | None = None,
    artist_names: Sequence[str] | None = None,
    tracks_per_artist: int = DEFAULT_TRACKS_PER_ARTIST,
    vectors: SonicVectors | None = None,
) -> tuple[list[ArtistMixStats], list[ArtistMixEntry], SonicCoverage]:
    """Build a curated multi-artist mix of up to ``tracks_per_artist`` per artist.

    Each artist's tracks are ranked by global popularity blended with
    cross-artist sonic cohesion (when multiple artists and Plex sonic vectors
    are available) and personal play-count affinity. Short interludes under 60
    seconds are deprioritized unless needed to reach ``tracks_per_artist``, and
    a soft per-album spread keeps a single blockbuster album from dominating
    the artist's slice. Final tracks are interleaved round-robin across artists.

    Args:
        session: active SQLAlchemy session.
        artist_ids: local artist database ids.
        artist_names: artist names matched exactly or by unambiguous substring.
        tracks_per_artist: maximum tracks selected per artist (default 25).
        vectors: query-time Plex sonic vector store; defaults to the active
            context's vectors.

    Returns:
        A 3-tuple of per-artist statistics, interleaved selected entries, and
        aggregate sonic vector coverage across the selected artists' catalogs.

    Raises:
        ValueError: if ``tracks_per_artist`` is non-positive or artists cannot
            be resolved.
    """
    if tracks_per_artist <= 0:
        raise ValueError("tracks_per_artist must be positive.")

    artists = resolve_artists(session, artist_ids=artist_ids, artist_names=artist_names)
    sonic_store = vectors if vectors is not None else get_sonic_vectors()

    ids = [artist.id for artist in artists]
    rows = (
        session.query(Track)
        .options(
            selectinload(Track.artist),
            selectinload(Track.album),
            selectinload(Track.stats),
        )
        .filter(Track.artist_id.in_(ids))
        .order_by(Track.id)
        .all()
    )

    tracks_by_artist: dict[int, list[Track]] = defaultdict(list)
    for track in rows:
        if track.artist_id is not None:
            tracks_by_artist[track.artist_id].append(track)

    max_plays_by_artist: dict[int, int] = {}
    has_pop_by_artist: dict[int, bool] = {}
    centroids: dict[int, PreparedVector | None] = {}

    for artist in artists:
        catalog = tracks_by_artist[artist.id]
        max_plays = max((_play_count(t) for t in catalog), default=0)
        max_plays_by_artist[artist.id] = max_plays
        has_pop_by_artist[artist.id] = any(
            track_popularity_value(t) is not None for t in catalog
        )
        centroids[artist.id] = _artist_sonic_centroid(
            catalog, max_plays, tracks_per_artist, sonic_store
        )

    multi_artist = len(artists) > 1
    artist_stats: list[ArtistMixStats] = []
    per_artist_entries: list[list[ArtistMixEntry]] = []
    total_candidates = 0
    total_with_vector = 0

    for artist in artists:
        catalog = tracks_by_artist[artist.id]
        other_centroid = _other_artists_centroid(artist.id, centroids) if multi_artist else None
        max_plays = max_plays_by_artist[artist.id]
        has_pop = has_pop_by_artist[artist.id]

        with_pop = 0
        with_sonic = 0
        regular_scored: list[tuple[Track, ArtistMixScore]] = []
        short_scored: list[tuple[Track, ArtistMixScore]] = []

        for track in catalog:
            if track_popularity_value(track) is not None:
                with_pop += 1
            track_vec = sonic_store.get_prepared(track.plex_id)
            if track_vec is not None:
                with_sonic += 1

            score = _score_artist_track(
                track,
                max_plays=max_plays,
                has_any_popularity=has_pop,
                multi_artist=multi_artist,
                track_vector=track_vec,
                other_centroid=other_centroid,
            )
            if track.duration_ms is not None and track.duration_ms < MIN_TRACK_DURATION_MS:
                short_scored.append((track, score))
            else:
                regular_scored.append((track, score))

        selected = _select_with_album_spread(regular_scored, tracks_per_artist)
        if len(selected) < tracks_per_artist and short_scored:
            selected.extend(
                _select_with_album_spread(short_scored, tracks_per_artist - len(selected))
            )

        entries = [
            ArtistMixEntry(
                track=track,
                artist_id=artist.id,
                artist_rank=rank,
                score=score,
            )
            for rank, (track, score) in enumerate(selected, start=1)
        ]
        per_artist_entries.append(entries)
        artist_stats.append(
            ArtistMixStats(
                artist_id=artist.id,
                artist_name=artist.name,
                total_tracks=len(catalog),
                selected_tracks=len(entries),
                with_popularity=with_pop,
                with_sonic=with_sonic,
            )
        )
        total_candidates += len(catalog)
        total_with_vector += with_sonic

    # Round-robin interleave so artists alternate cleanly through the mix.
    interleaved = [
        entry
        for slot in zip_longest(*per_artist_entries)
        for entry in slot
        if entry is not None
    ]
    coverage = SonicCoverage(candidates=total_candidates, with_vector=total_with_vector)
    return artist_stats, interleaved, coverage
