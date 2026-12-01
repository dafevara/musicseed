"""Artist-mix service — surface-agnostic entry point for multi-artist mixes."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel

from musicseed.context import MusicSeedContext, get_context
from musicseed.exceptions import ConfigurationError, NotFoundError
from musicseed.recommender.artist_mix import (
    DEFAULT_TRACKS_PER_ARTIST,
    ArtistMixScore,
    build_artist_mix,
)
from musicseed.recommender.scoring import SonicCoverage
from musicseed.services.schemas import ServiceTrack, to_service_track


class ArtistMixArtistSummary(BaseModel):
    """Per-artist catalog and selection coverage returned by ``get_artist_mix``."""

    model_config = {"frozen": True}

    id: int
    name: str
    total_tracks: int
    selected_tracks: int
    with_popularity: int
    with_sonic: int


class ServiceArtistMixTrack(BaseModel):
    """One selected track in an artist mix with its rank and explainable score."""

    model_config = {"frozen": True}

    track: ServiceTrack
    artist_id: int
    artist_rank: int
    score: ArtistMixScore


class ArtistMixResult(BaseModel):
    """Detached, JSON-safe result of an artist-mix preview request."""

    model_config = {"frozen": True}

    artists: list[ArtistMixArtistSummary]
    tracks: list[ServiceArtistMixTrack]
    tracks_per_artist: int
    sonic_coverage: SonicCoverage


def get_artist_mix(
    *,
    artist_ids: Sequence[int] | None = None,
    artist_names: Sequence[str] | None = None,
    tracks_per_artist: int = DEFAULT_TRACKS_PER_ARTIST,
    context: MusicSeedContext | None = None,
) -> ArtistMixResult:
    """Build a curated mix of the top tracks for each selected artist.

    Selects up to ``tracks_per_artist`` tracks per artist using global
    popularity, cross-artist sonic cohesion, personal play-count affinity,
    interlude filtering, and soft album spread. Artists with fewer than
    ``tracks_per_artist`` tracks contribute all of their tracks without
    backfilling from other artists.

    Args:
        artist_ids: local artist database ids.
        artist_names: exact or unambiguous substring artist names.
        tracks_per_artist: maximum tracks selected per artist (default 25).
        context: runtime context to use; defaults to the default context.

    Returns:
        Detached artist summaries, interleaved selected tracks with score
        breakdowns, and aggregate sonic coverage.

    Raises:
        ConfigurationError: if ``tracks_per_artist`` is non-positive or no
            artists are provided.
        NotFoundError: if any artist id or name cannot be uniquely resolved.
    """
    if tracks_per_artist <= 0:
        raise ConfigurationError("tracks_per_artist must be positive.")
    if not artist_ids and not artist_names:
        raise ConfigurationError("At least one artist is required.")

    ctx = context or get_context()
    try:
        with ctx.session() as session:
            artist_stats, entries, sonic_coverage = build_artist_mix(
                session,
                artist_ids=artist_ids,
                artist_names=artist_names,
                tracks_per_artist=tracks_per_artist,
                vectors=ctx.sonic_vectors,
            )
            return ArtistMixResult(
                artists=[
                    ArtistMixArtistSummary(
                        id=stat.artist_id,
                        name=stat.artist_name,
                        total_tracks=stat.total_tracks,
                        selected_tracks=stat.selected_tracks,
                        with_popularity=stat.with_popularity,
                        with_sonic=stat.with_sonic,
                    )
                    for stat in artist_stats
                ],
                tracks=[
                    ServiceArtistMixTrack(
                        track=to_service_track(entry.track),
                        artist_id=entry.artist_id,
                        artist_rank=entry.artist_rank,
                        score=entry.score,
                    )
                    for entry in entries
                ],
                tracks_per_artist=tracks_per_artist,
                sonic_coverage=sonic_coverage,
            )
    except ValueError as exc:
        raise NotFoundError(str(exc)) from exc
