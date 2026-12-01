"""Artist-mix orchestration — artist search, mix preview, and Plex playlist creation."""

from __future__ import annotations

from musicseed.exceptions import ConfigurationError
from musicseed.recommender.artist_mix import DEFAULT_TRACKS_PER_ARTIST
from musicseed.services.artist_mix import ArtistMixResult, get_artist_mix
from musicseed.services.playlist_tracks import create_playlist_from_tracks
from musicseed.services.typeahead import TypeaheadArtist, search_artists


def search_mix_artists(
    query: str,
    exclude_ids: list[int] | None = None,
    limit: int = 10,
) -> list[TypeaheadArtist]:
    """Search artists with imported tracks for autocomplete.

    Args:
        query: substring matched case-insensitively against artist names.
        exclude_ids: local artist ids already selected.
        limit: maximum number of matches to return.

    Returns:
        Matching artists as minimal JSON-safe views with track counts.
    """
    return search_artists(query, exclude_ids=exclude_ids, limit=limit)


def run_artist_mix(
    artist_ids: list[int],
    tracks_per_artist: int = DEFAULT_TRACKS_PER_ARTIST,
) -> ArtistMixResult:
    """Preview an artist mix for the selected local artist ids.

    Args:
        artist_ids: local artist database ids to include in the mix.
        tracks_per_artist: maximum tracks selected per artist (default 25).

    Returns:
        The detached core ``ArtistMixResult`` with artist summaries, interleaved
        tracks, score breakdowns, and sonic coverage.

    Raises:
        ConfigurationError: if ``artist_ids`` is empty or ``tracks_per_artist``
            is non-positive.
        NotFoundError: if any artist id does not exist in the local library.
    """
    if not artist_ids:
        raise ConfigurationError("At least one artist is required.")
    return get_artist_mix(artist_ids=artist_ids, tracks_per_artist=tracks_per_artist)


def create_playlist_from_mix(name: str, track_ids: list[int]) -> dict:
    """Create a Plex playlist verbatim from approved artist-mix track ids.

    Args:
        name: Plex playlist title.
        track_ids: approved local track ids from an artist-mix preview.

    Returns:
        A wire-ready dict with the created playlist name and track count.
    """
    written = create_playlist_from_tracks(name, track_ids)
    return {
        "name": written.playlist.title,
        "track_count": len(written.tracks),
    }
