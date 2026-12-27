"""Track and artist typeahead search service — reusable lookup behind autocomplete."""

from __future__ import annotations

from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import joinedload

from musicseed.context import MusicSeedContext, get_context
from musicseed.db.models import Artist, Track


def _fts_phrase(query: str) -> str:
    """Quote a query as a literal FTS5 phrase so punctuation never breaks MATCH."""
    return '"' + query.replace('"', '""') + '"'


class TypeaheadTrack(BaseModel):
    """A minimal, JSON-safe view of a track for autocomplete results."""

    model_config = {"frozen": True}

    id: int
    title: str
    artist: str | None
    album: str | None
    year: int | None


class TypeaheadArtist(BaseModel):
    """A minimal, JSON-safe view of an artist for autocomplete results."""

    model_config = {"frozen": True}

    id: int
    name: str
    track_count: int


def search_tracks(
    query: str,
    exclude_ids: list[int] | None = None,
    limit: int = 10,
    context: MusicSeedContext | None = None,
) -> list[TypeaheadTrack]:
    """Search tracks by title or artist name for autocomplete.

    Returns an empty list when the query is shorter than 2 characters. Results
    exclude ``exclude_ids``, are ordered by title, and capped at ``limit``.

    Args:
        query: substring matched (case-insensitively) against track titles
            and artist names.
        exclude_ids: local track ids to leave out of the results.
        limit: maximum number of matches to return.
        context: runtime context to use; defaults to the default context.

    Returns:
        Matching tracks as minimal JSON-safe views, ordered by title.
    """
    q = query.strip()
    if len(q) < 2:
        return []

    exclude = exclude_ids or []
    ctx = context or get_context()
    with ctx.session() as session:
        rows = None
        if len(q) >= 3:
            try:
                fts_ids = select(text("rowid")).select_from(text("tracks_fts")).where(
                    text("tracks_fts MATCH :fts_query")
                )
                query_obj = (
                    session.query(Track)
                    .options(joinedload(Track.artist), joinedload(Track.album))
                    .filter(Track.id.in_(fts_ids))
                    .params(fts_query=_fts_phrase(q))
                )
                if exclude:
                    query_obj = query_obj.filter(~Track.id.in_(exclude))
                rows = query_obj.order_by(Track.title).limit(limit).all()
            except OperationalError:
                session.rollback()
                rows = None
        if rows is None:
            rows = (
                session.query(Track)
                .options(joinedload(Track.artist), joinedload(Track.album))
                .outerjoin(Artist, Track.artist_id == Artist.id)
                .filter(Track.title.ilike(f"%{q}%") | Artist.name.ilike(f"%{q}%"))
                .filter(~Track.id.in_(exclude) if exclude else True)
                .order_by(Track.title)
                .limit(limit)
                .all()
            )

    return [
        TypeaheadTrack(
            id=track.id,
            title=track.title,
            artist=track.artist.name if track.artist else None,
            album=track.album.title if track.album else None,
            year=track.year,
        )
        for track in rows
    ]


def search_artists(
    query: str,
    exclude_ids: list[int] | None = None,
    limit: int = 10,
    context: MusicSeedContext | None = None,
) -> list[TypeaheadArtist]:
    """Search artists with imported tracks by name substring for autocomplete.

    Returns an empty list when the query is shorter than 2 characters. Only
    artists with at least one track in the local library are returned,
    excluding ``exclude_ids``, ordered by track count descending then name.

    Args:
        query: substring matched (case-insensitively) against artist names.
        exclude_ids: local artist ids to leave out of the results.
        limit: maximum number of matches to return.
        context: runtime context to use; defaults to the default context.

    Returns:
        Matching artists as minimal JSON-safe views with track counts.
    """
    q = query.strip()
    if len(q) < 2:
        return []

    exclude = exclude_ids or []
    ctx = context or get_context()
    track_count = func.count(Track.id)
    with ctx.session() as session:
        rows = None
        if len(q) >= 3:
            try:
                fts_ids = select(text("rowid")).select_from(text("artists_fts")).where(
                    text("artists_fts MATCH :fts_query")
                )
                query_obj = (
                    session.query(Artist.id, Artist.name, track_count.label("track_count"))
                    .join(Track, Track.artist_id == Artist.id)
                    .filter(Artist.id.in_(fts_ids))
                    .params(fts_query=_fts_phrase(q))
                )
                if exclude:
                    query_obj = query_obj.filter(~Artist.id.in_(exclude))
                rows = (
                    query_obj.group_by(Artist.id, Artist.name)
                    .order_by(track_count.desc(), Artist.name)
                    .limit(limit)
                    .all()
                )
            except OperationalError:
                session.rollback()
                rows = None
        if rows is None:
            rows = (
                session.query(Artist.id, Artist.name, track_count.label("track_count"))
                .join(Track, Track.artist_id == Artist.id)
                .filter(Artist.name.ilike(f"%{q}%"))
                .filter(~Artist.id.in_(exclude) if exclude else True)
                .group_by(Artist.id, Artist.name)
                .order_by(track_count.desc(), Artist.name)
                .limit(limit)
                .all()
            )

    return [
        TypeaheadArtist(id=row.id, name=row.name, track_count=row.track_count)
        for row in rows
    ]
