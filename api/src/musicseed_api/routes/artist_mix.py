"""JSON endpoints for smart multi-artist mixes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Query
from musicseed.config import get_config
from musicseed.recommender.artist_mix import DEFAULT_TRACKS_PER_ARTIST

from musicseed_api.handlers.artist_mix import (
    create_playlist_from_mix,
    run_artist_mix,
    search_mix_artists,
)
from musicseed_api.handlers.recommend import parse_seed_ids
from musicseed_api.routes.playlists import _approved_ids

router = APIRouter(tags=["artist-mix"])


def _parse_positive_ids(value: str, label: str) -> list[int]:
    parts = [part.strip() for part in value.split(",")]
    if not parts or any(
        len(part) > 19 or not part.isascii() or not part.isdecimal() for part in parts
    ):
        raise HTTPException(status_code=400, detail=f"Provide valid {label}.")
    ids = [int(part) for part in parts]
    if any(not 0 < item_id <= 2**63 - 1 for item_id in ids):
        raise HTTPException(status_code=400, detail=f"{label} must be positive SQLite integers.")
    return list(dict.fromkeys(ids))


@router.get("/artist-mix/artists")
def artist_typeahead(
    q: str = Query(default="", min_length=1, max_length=200),
    exclude: str = Query(default=""),
    limit: int = Query(default=10, ge=1),
) -> list[dict]:
    max_results = get_config().limits.max_search_results
    capped = min(limit, max_results)
    exclude_ids = parse_seed_ids(exclude)
    artists = search_mix_artists(q, exclude_ids=exclude_ids, limit=capped)
    return [artist.model_dump() for artist in artists]


@router.post("/artist-mix")
def preview_artist_mix(
    artist_ids: Annotated[str, Form()],
    tracks_per_artist: Annotated[int, Form()] = DEFAULT_TRACKS_PER_ARTIST,
) -> dict:
    """Preview a smart mix of top tracks for the selected artists."""
    ids = _parse_positive_ids(artist_ids, "artist_ids")
    limits = get_config().limits
    if len(ids) > limits.max_seeds:
        raise HTTPException(
            status_code=400,
            detail=f"Too many artists selected (max {limits.max_seeds}).",
        )
    if tracks_per_artist <= 0 or tracks_per_artist > limits.max_recommendations:
        raise HTTPException(
            status_code=400,
            detail=f"tracks_per_artist must be between 1 and {limits.max_recommendations}.",
        )
    if len(ids) * tracks_per_artist > limits.max_selection_tracks:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Requested mix size ({len(ids) * tracks_per_artist}) exceeds the "
                f"maximum of {limits.max_selection_tracks} tracks."
            ),
        )

    result = run_artist_mix(artist_ids=ids, tracks_per_artist=tracks_per_artist)
    return {
        "artists": [artist.model_dump() for artist in result.artists],
        "tracks_per_artist": result.tracks_per_artist,
        "sonic_coverage": result.sonic_coverage.model_dump(),
        "tracks": [
            {
                "track_id": item.track.id,
                "artist_id": item.artist_id,
                "artist_rank": item.artist_rank,
                "title": item.track.title,
                "artist": item.track.artist,
                "album": item.track.album,
                "year": item.track.year,
                "popularity": item.track.popularity,
                "plex_id": item.track.plex_id,
                "score": item.score.model_dump(),
            }
            for item in result.tracks
        ],
    }


@router.post("/artist-mix/create")
def create_artist_mix_playlist(
    name: Annotated[str, Form()],
    track_ids: Annotated[str, Form()],
) -> dict:
    """Create a Plex playlist from approved artist-mix track IDs."""
    if not name.strip():
        raise HTTPException(status_code=400, detail="Playlist name is required.")
    selected_ids = _approved_ids(track_ids)
    return create_playlist_from_mix(name=name.strip(), track_ids=selected_ids)
