"""Plex SQLite database importer.

This module is the read half of MusicSeed's import story line: it streams
metadata straight from a Plex ``com.plexapp.plugins.library.db`` file into
the local SQLite ORM (``musicseed.db.models``). It never talks to the Plex
HTTP API and never mutates the source database — the connection is opened
read-only (``mode=ro``).

The flow is ``services.library.import_library`` (entry point) →
``plex_db_source.resolve_plex_dbs`` → ``PlexImporter`` (this module's
read-only source adapter) → ``import_from_plex`` (the phase loop below). Data
moves in one direction:

    Plex ``metadata_items`` rows → ``PlexArtistRow``/``PlexAlbumRow``/``PlexTrackRow``
    → local ``Artist``/``Album``/``Track`` ORM rows, with Plex ids remapped
    to local ids as each phase commits.

Import order matters: artists first (albums link to them), then albums
(tracks link to them), then tracks (play history and tags link to them), then
play history and the derived track stats. ``import_from_plex`` is idempotent —
existing Plex ids are reused unless ``full_import`` is set.
"""

from __future__ import annotations

import sqlite3
import traceback
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Generator

from pydantic import BaseModel
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn
from sqlalchemy.orm import Session, selectinload

from musicseed.db.models import (
    Album,
    Artist,
    Genre,
    Mood,
    PlayHistory,
    Style,
    Track,
    TrackStats,
)
from musicseed.logging_config import get_logger

console = Console()
logger = get_logger("importers.plex")

# Plex metadata_type values
METADATA_TYPE_ARTIST = 8
METADATA_TYPE_ALBUM = 9
METADATA_TYPE_TRACK = 10

# Plex tag_type values
TAG_TYPE_GENRE = 1
TAG_TYPE_MOOD = 300
TAG_TYPE_STYLE = 301
TAG_TYPE_MBID = 314


class PlexTrackRow(BaseModel):
    """Raw track data from Plex database."""

    id: int
    guid: str
    title: str
    title_sort: str | None
    parent_id: int | None  # album id
    grandparent_id: int | None  # artist id (via album)
    duration: int | None
    index: int | None  # track number
    year: int | None
    album_year: int | None  # fallback: Plex rarely sets year on track rows
    added_at: int | None
    updated_at: int | None


class PlexAlbumRow(BaseModel):
    """Raw album data from Plex database."""

    id: int
    guid: str
    title: str
    title_sort: str | None
    parent_id: int | None  # artist id
    year: int | None
    studio: str | None  # label
    added_at: int | None


class PlexArtistRow(BaseModel):
    """Raw artist data from Plex database."""

    id: int
    guid: str
    title: str
    title_sort: str | None
    added_at: int | None


def extract_mbid(tag_value: str) -> str | None:
    """Extract MusicBrainz ID from Plex tag format.

    Format: mbid://xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
    """
    if tag_value and tag_value.startswith("mbid://"):
        return tag_value[7:]  # Remove 'mbid://' prefix
    return None


class PlexImporter:
    """Read-only adapter over a Plex library database.

    Owns a single read-only ``sqlite3`` connection and exposes the row
    iterators and counts that ``import_from_plex`` consumes. It maps Plex's
    raw ``metadata_items`` schema (plus the ``tags``/``taggings`` and
    ``media_parts`` tables) into the small ``PlexTrackRow``/``PlexAlbumRow``/
    ``PlexArtistRow`` models above; the importer, not this adapter, decides
    how those rows become local ORM rows.
    """

    def __init__(self, db_path: Path, library_name: str = "Music"):
        self.db_path = db_path
        self.library_name = library_name
        self._conn: sqlite3.Connection | None = None
        self._library_section_id: int | None = None

    def _get_connection(self) -> sqlite3.Connection:
        """Get SQLite connection (read-only)."""
        if self._conn is None:
            # Open in read-only mode using URI
            uri = f"file:{self.db_path}?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True)
            self._conn.row_factory = sqlite3.Row
            # Handle non-UTF-8 text by replacing invalid characters
            self._conn.text_factory = lambda b: b.decode("utf-8", errors="replace")
        return self._conn

    def _get_library_section_id(self) -> int:
        """Get the library section ID for the music library."""
        if self._library_section_id is not None:
            return self._library_section_id

        conn = self._get_connection()
        cursor = conn.execute(
            """
            SELECT id FROM library_sections
            WHERE name = ? AND section_type = 8
            """,
            (self.library_name,)
        )
        row = cursor.fetchone()
        if row is None:
            # Try to find any music library
            cursor = conn.execute(
                "SELECT id, name FROM library_sections WHERE section_type = 8"
            )
            rows = cursor.fetchall()
            if rows:
                available = ", ".join(f"'{r['name']}'" for r in rows)
                raise ValueError(
                    f"Library '{self.library_name}' not found. "
                    f"Available music libraries: {available}"
                )
            raise ValueError("No music libraries found in Plex database")

        self._library_section_id = row["id"]
        return self._library_section_id

    def get_counts(self) -> dict[str, int]:
        """Get counts of artists, albums, and tracks in the library."""
        conn = self._get_connection()
        section_id = self._get_library_section_id()

        counts = {}
        for name, metadata_type in [
            ("artists", METADATA_TYPE_ARTIST),
            ("albums", METADATA_TYPE_ALBUM),
            ("tracks", METADATA_TYPE_TRACK),
        ]:
            cursor = conn.execute(
                """
                SELECT COUNT(*) as count FROM metadata_items
                WHERE library_section_id = ? AND metadata_type = ?
                """,
                (section_id, metadata_type)
            )
            counts[name] = cursor.fetchone()["count"]

        # Play history count
        cursor = conn.execute(
            """
            SELECT COUNT(*) as count FROM metadata_item_views
            WHERE library_section_id = ? AND metadata_type = ?
            """,
            (section_id, METADATA_TYPE_TRACK)
        )
        counts["play_history"] = cursor.fetchone()["count"]

        return counts

    def iter_artists(self) -> Generator[PlexArtistRow, None, None]:
        """Iterate over all artists in the library."""
        conn = self._get_connection()
        section_id = self._get_library_section_id()

        cursor = conn.execute(
            """
            SELECT id, guid, title, title_sort, added_at
            FROM metadata_items
            WHERE library_section_id = ? AND metadata_type = ?
            ORDER BY id
            """,
            (section_id, METADATA_TYPE_ARTIST)
        )

        for row in cursor:
            yield PlexArtistRow(
                id=row["id"],
                guid=row["guid"],
                title=row["title"],
                title_sort=row["title_sort"],
                added_at=row["added_at"],
            )

    def iter_albums(self) -> Generator[PlexAlbumRow, None, None]:
        """Iterate over all albums in the library."""
        conn = self._get_connection()
        section_id = self._get_library_section_id()

        cursor = conn.execute(
            """
            SELECT id, guid, title, title_sort, parent_id, year, studio, added_at
            FROM metadata_items
            WHERE library_section_id = ? AND metadata_type = ?
            ORDER BY id
            """,
            (section_id, METADATA_TYPE_ALBUM)
        )

        for row in cursor:
            yield PlexAlbumRow(
                id=row["id"],
                guid=row["guid"],
                title=row["title"],
                title_sort=row["title_sort"],
                parent_id=row["parent_id"],
                year=row["year"],
                studio=row["studio"],
                added_at=row["added_at"],
            )

    def iter_tracks(self) -> Generator[PlexTrackRow, None, None]:
        """Iterate over all tracks in the library."""
        conn = self._get_connection()
        section_id = self._get_library_section_id()

        logger.debug(f"Querying tracks for library section {section_id}")

        cursor = conn.execute(
            """
            SELECT
                mi.id, mi.guid, mi.title, mi.title_sort,
                mi.parent_id, mi.duration, mi."index", mi.year,
                mi.added_at, mi.updated_at,
                album.parent_id as grandparent_id,
                album.year as album_year
            FROM metadata_items mi
            LEFT JOIN metadata_items album ON mi.parent_id = album.id
            WHERE mi.library_section_id = ? AND mi.metadata_type = ?
            ORDER BY mi.id
            """,
            (section_id, METADATA_TYPE_TRACK)
        )

        for row in cursor:
            yield PlexTrackRow(
                id=row["id"],
                guid=row["guid"],
                title=row["title"],
                title_sort=row["title_sort"],
                parent_id=row["parent_id"],
                grandparent_id=row["grandparent_id"],
                duration=row["duration"],
                index=row["index"],
                year=row["year"],
                album_year=row["album_year"],
                added_at=row["added_at"],
                updated_at=row["updated_at"],
            )

    def get_track_tags(
        self,
        track_id: int,
        album_id: int | None = None,
        artist_id: int | None = None,
    ) -> dict[str, list[str]]:
        """Get track tags, inheriting styles from album/artist rows.

        Plex stores genre, mood, and MBID taggings directly on tracks in this
        library, but style taggings are attached to album and artist rows.
        Recording MBIDs must not be inherited from album/artist rows because
        those identifiers refer to different MusicBrainz entity types.
        """
        conn = self._get_connection()

        cursor = conn.execute(
            """
            SELECT t.tag, t.tag_type
            FROM tags t
            JOIN taggings tg ON t.id = tg.tag_id
            WHERE tg.metadata_item_id = ?
            AND t.tag_type IN (?, ?, ?, ?)
            """,
            (track_id, TAG_TYPE_GENRE, TAG_TYPE_MOOD, TAG_TYPE_STYLE, TAG_TYPE_MBID),
        )

        tags: dict[str, list[str]] = {
            "genres": [],
            "moods": [],
            "styles": [],
            "mbid": [],
        }

        for row in cursor:
            tag_type = row["tag_type"]
            tag_value = row["tag"]

            if tag_type == TAG_TYPE_GENRE:
                tags["genres"].append(tag_value)
            elif tag_type == TAG_TYPE_MOOD:
                tags["moods"].append(tag_value)
            elif tag_type == TAG_TYPE_STYLE:
                tags["styles"].append(tag_value)
            elif tag_type == TAG_TYPE_MBID:
                mbid = extract_mbid(tag_value)
                if mbid:
                    tags["mbid"].append(mbid)

        inherited_ids = [item_id for item_id in (album_id, artist_id) if item_id is not None]
        if inherited_ids:
            placeholders = ",".join("?" for _ in inherited_ids)
            style_cursor = conn.execute(
                f"""
                SELECT DISTINCT t.tag
                FROM tags t
                JOIN taggings tg ON t.id = tg.tag_id
                WHERE tg.metadata_item_id IN ({placeholders})
                AND t.tag_type = ?
                """,
                (*inherited_ids, TAG_TYPE_STYLE),
            )
            for row in style_cursor:
                if row["tag"] not in tags["styles"]:
                    tags["styles"].append(row["tag"])

        return tags

    def get_track_file_path(self, track_id: int) -> str | None:
        """Get the file path for a track."""
        conn = self._get_connection()

        cursor = conn.execute(
            """
            SELECT mp.file
            FROM media_parts mp
            JOIN media_items mi ON mp.media_item_id = mi.id
            WHERE mi.metadata_item_id = ?
            LIMIT 1
            """,
            (track_id,)
        )

        row = cursor.fetchone()
        return row["file"] if row else None

    def get_all_track_file_paths(self) -> dict[int, str]:
        """Bulk-load the first file path for every track in this music library."""
        conn = self._get_connection()
        section_id = self._get_library_section_id()
        paths: dict[int, str] = {}
        cursor = conn.execute(
            """
            SELECT mi.metadata_item_id, mp.file
            FROM media_items mi
            JOIN media_parts mp ON mp.media_item_id = mi.id
            JOIN metadata_items t ON t.id = mi.metadata_item_id
            WHERE t.library_section_id = ? AND t.metadata_type = ?
            ORDER BY mi.metadata_item_id, mp.id
            """,
            (section_id, METADATA_TYPE_TRACK),
        )
        for row in cursor:
            paths.setdefault(row["metadata_item_id"], row["file"])
        return paths

    def get_all_tags_by_item(
        self,
    ) -> tuple[dict[int, dict[str, list[str]]], dict[int, list[str]]]:
        """Bulk-load track tags and album/artist style tags for this library.

        Returns ``(track_tags_by_plex_id, styles_by_parent_plex_id)`` so callers
        can resolve every track's tags (including inherited album/artist styles)
        in memory without per-track SQL queries.
        """
        conn = self._get_connection()
        section_id = self._get_library_section_id()

        track_tags: dict[int, dict[str, list[str]]] = {}
        cursor = conn.execute(
            """
            SELECT tg.metadata_item_id, t.tag, t.tag_type
            FROM taggings tg
            JOIN tags t ON t.id = tg.tag_id
            JOIN metadata_items mi ON mi.id = tg.metadata_item_id
            WHERE mi.library_section_id = ? AND mi.metadata_type = ?
              AND t.tag_type IN (?, ?, ?, ?)
            """,
            (
                section_id,
                METADATA_TYPE_TRACK,
                TAG_TYPE_GENRE,
                TAG_TYPE_MOOD,
                TAG_TYPE_STYLE,
                TAG_TYPE_MBID,
            ),
        )
        for row in cursor:
            item_id = row["metadata_item_id"]
            bucket = track_tags.get(item_id)
            if bucket is None:
                bucket = {"genres": [], "moods": [], "styles": [], "mbid": []}
                track_tags[item_id] = bucket
            tag_type = row["tag_type"]
            tag_value = row["tag"]
            if tag_type == TAG_TYPE_GENRE:
                bucket["genres"].append(tag_value)
            elif tag_type == TAG_TYPE_MOOD:
                bucket["moods"].append(tag_value)
            elif tag_type == TAG_TYPE_STYLE:
                bucket["styles"].append(tag_value)
            elif tag_type == TAG_TYPE_MBID:
                mbid = extract_mbid(tag_value)
                if mbid:
                    bucket["mbid"].append(mbid)

        inherited_styles: dict[int, list[str]] = {}
        style_cursor = conn.execute(
            """
            SELECT DISTINCT tg.metadata_item_id, t.tag
            FROM taggings tg
            JOIN tags t ON t.id = tg.tag_id
            JOIN metadata_items mi ON mi.id = tg.metadata_item_id
            WHERE mi.library_section_id = ? AND mi.metadata_type IN (?, ?)
              AND t.tag_type = ?
            """,
            (section_id, METADATA_TYPE_ARTIST, METADATA_TYPE_ALBUM, TAG_TYPE_STYLE),
        )
        for row in style_cursor:
            inherited_styles.setdefault(row["metadata_item_id"], []).append(row["tag"])

        return track_tags, inherited_styles

    def get_play_history(self) -> Generator[dict, None, None]:
        """Get play history for all tracks."""
        conn = self._get_connection()
        section_id = self._get_library_section_id()

        cursor = conn.execute(
            """
            SELECT id, guid, viewed_at, device_id
            FROM metadata_item_views
            WHERE library_section_id = ? AND metadata_type = ?
            ORDER BY viewed_at
            """,
            (section_id, METADATA_TYPE_TRACK)
        )

        for row in cursor:
            yield {
                "plex_view_id": row["id"],
                "plex_guid": row["guid"],
                "viewed_at": row["viewed_at"],
                "device_id": row["device_id"],
            }

    def close(self) -> None:
        """Close the database connection."""
        if self._conn:
            self._conn.close()
            self._conn = None


def import_from_plex(
    session: Session,
    plex_db_path: Path,
    library_name: str = "Music",
    full_import: bool = False,
    progress_callback: "Callable[[int, int, str], None] | None" = None,
    should_cancel: "Callable[[], bool] | None" = None,
) -> dict[str, int]:
    """Import a Plex music library into the local database.

    This is the write half of the import story line: it walks the read-only
    source adapter's iterators phase by phase, upserting local ORM rows and
    remapping Plex ids to local ids along the way.

    Phases run in dependency order, each preceded by a cancellation check and
    committed periodically so the SQLite write lock is released:

    1. **artists** — ``Artist`` rows (albums link to these ids).
    2. **albums** — ``Album`` rows linked to their parent artist.
    3. **tracks** — ``Track`` rows linked to album/artist, plus file paths,
       MBIDs, and genre/mood/style tag associations (styles are inherited
       from album/artist rows; see ``PlexImporter.get_track_tags``).
    4. **play history** — ``PlayHistory`` rows deduplicated by Plex view id.
    5. **stats** — ``TrackStats`` play counts derived from the new history.

    The import is idempotent: existing rows are matched by ``plex_id`` (or
    ``plex_view_id``) and reused rather than duplicated. With ``full_import``
    those existing rows are refreshed in place instead of skipped.

    Args:
        session: open SQLAlchemy session used for every write.
        plex_db_path: path to the Plex library SQLite database.
        library_name: name of the Plex music library section to import.
        full_import: if True, overwrite existing rows in place instead of
            skipping them.
        progress_callback: optional ``(current, total, phase)`` callback
            invoked after each commit batch.
        should_cancel: optional callable polled between phases and
            periodically within the track/history loops; returns True to
            stop the import early.

    Returns:
        A dict of per-phase row counts: ``{"artists", "albums", "tracks",
        "play_history"}``.
    """
    logger.info(f"Starting Plex import from {plex_db_path}")
    logger.debug(f"Library: {library_name}, full_import: {full_import}")

    def _cancelled() -> bool:
        return should_cancel is not None and should_cancel()

    importer = PlexImporter(plex_db_path, library_name)

    try:
        logger.debug("Getting library counts...")
        counts = importer.get_counts()
        console.print(
            f"  Found {counts['artists']:,} artists, "
            f"{counts['albums']:,} albums, {counts['tracks']:,} tracks"
        )
        console.print(f"  Found {counts['play_history']:,} play history entries\n")

        # Maps from Plex ID to our ID
        artist_map: dict[int, int] = {}
        album_map: dict[int, int] = {}
        track_map: dict[int, int] = {}  # plex_id -> our track id
        guid_to_track: dict[str, int] = {}  # plex_guid -> our track id

        # Tag caches (preloaded once to avoid per-tag SELECTs during track import).
        genre_cache: dict[str, Genre] = {g.name: g for g in session.query(Genre).all()}
        mood_cache: dict[str, Mood] = {m.name: m for m in session.query(Mood).all()}
        style_cache: dict[str, Style] = {s.name: s for s in session.query(Style).all()}

        def _flush_and_record(pending: list, target_map: dict[int, int]) -> None:
            if not pending:
                return
            session.flush()
            for obj in pending:
                target_map[obj.plex_id] = obj.id
            pending.clear()

        imported = {"artists": 0, "albums": 0, "tracks": 0, "play_history": 0}

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress:
            # Phases run in dependency order: artists → albums → tracks → history → stats.
            # Import artists
            artist_task = progress.add_task("Importing artists...", total=counts["artists"])
            if _cancelled():
                logger.info("Cancellation requested before artists import")
                session.commit()
                return imported
            existing_artists: dict[int, Artist] = {
                a.plex_id: a for a in session.query(Artist).filter(Artist.plex_id.isnot(None)).all()
            }
            pending_artists: list[Artist] = []
            artists_seen = 0
            for plex_artist in importer.iter_artists():
                existing = existing_artists.get(plex_artist.id)
                if existing and not full_import:
                    artist_map[plex_artist.id] = existing.id
                    progress.advance(artist_task)
                    continue

                artist = existing or Artist()
                artist.name = plex_artist.title
                artist.name_sort = plex_artist.title_sort
                artist.plex_id = plex_artist.id
                artist.plex_guid = plex_artist.guid

                if not existing:
                    session.add(artist)
                    pending_artists.append(artist)
                    existing_artists[plex_artist.id] = artist
                    imported["artists"] += 1
                else:
                    artist_map[plex_artist.id] = artist.id

                progress.advance(artist_task)
                artists_seen += 1
                if progress_callback and artists_seen % 50 == 0:
                    _flush_and_record(pending_artists, artist_map)
                    session.commit()
                    progress_callback(artists_seen, counts["artists"], "artists")

            # Release the write lock before reporting progress, otherwise the
            # progress write (jobs table) deadlocks against this transaction.
            _flush_and_record(pending_artists, artist_map)
            session.commit()

            if progress_callback:
                progress_callback(artists_seen, counts["artists"], "artists")

            # Import albums
            if _cancelled():
                logger.info("Cancellation requested after artists import")
                session.commit()
                return imported
            album_task = progress.add_task("Importing albums...", total=counts["albums"])
            existing_albums: dict[int, Album] = {
                a.plex_id: a for a in session.query(Album).filter(Album.plex_id.isnot(None)).all()
            }
            pending_albums: list[Album] = []
            albums_seen = 0
            for plex_album in importer.iter_albums():
                existing = existing_albums.get(plex_album.id)
                if existing and not full_import:
                    album_map[plex_album.id] = existing.id
                    progress.advance(album_task)
                    continue

                album = existing or Album()
                album.title = plex_album.title
                album.title_sort = plex_album.title_sort
                album.year = plex_album.year
                album.label = plex_album.studio
                album.plex_id = plex_album.id
                album.plex_guid = plex_album.guid

                # Link to artist
                if plex_album.parent_id and plex_album.parent_id in artist_map:
                    album.artist_id = artist_map[plex_album.parent_id]

                if not existing:
                    session.add(album)
                    pending_albums.append(album)
                    existing_albums[plex_album.id] = album
                    imported["albums"] += 1
                else:
                    album_map[plex_album.id] = album.id

                progress.advance(album_task)
                albums_seen += 1
                if progress_callback and albums_seen % 50 == 0:
                    _flush_and_record(pending_albums, album_map)
                    session.commit()
                    progress_callback(albums_seen, counts["albums"], "albums")

            # Release the write lock before reporting progress, otherwise the
            # progress write (jobs table) deadlocks against this transaction.
            _flush_and_record(pending_albums, album_map)
            session.commit()

            if progress_callback:
                progress_callback(albums_seen, counts["albums"], "albums")

            # Import tracks
            if _cancelled():
                logger.info("Cancellation requested after albums import")
                session.commit()
                return imported
            track_task = progress.add_task("Importing tracks...", total=counts["tracks"])
            existing_tracks: dict[int, Track] = {
                t.plex_id: t
                for t in session.query(Track)
                .options(
                    selectinload(Track.genres),
                    selectinload(Track.moods),
                    selectinload(Track.styles),
                )
                .filter(Track.plex_id.isnot(None))
                .all()
            }
            use_bulk_paths = hasattr(importer, "get_all_track_file_paths")
            track_paths = importer.get_all_track_file_paths() if use_bulk_paths else None
            use_bulk_tags = hasattr(importer, "get_all_tags_by_item")
            if use_bulk_tags:
                bulk_track_tags, bulk_inherited_styles = importer.get_all_tags_by_item()
            else:
                bulk_track_tags, bulk_inherited_styles = None, None

            pending_tracks: list[Track] = []

            def _flush_pending_tracks() -> None:
                if not pending_tracks:
                    return
                session.flush()
                for obj in pending_tracks:
                    track_map[obj.plex_id] = obj.id
                    guid_to_track[obj.plex_guid] = obj.id
                pending_tracks.clear()

            tracks_seen = 0
            for plex_track in importer.iter_tracks():
                if imported["tracks"] > 0 and imported["tracks"] % 500 == 0:
                    if _cancelled():
                        logger.info("Cancellation requested during tracks import")
                        _flush_pending_tracks()
                        session.commit()
                        return imported
                    _flush_pending_tracks()
                    session.commit()  # release the write lock periodically
                existing = existing_tracks.get(plex_track.id)
                track = existing or Track()
                track.title = plex_track.title
                track.title_sort = plex_track.title_sort
                track.duration_ms = plex_track.duration
                track.track_number = plex_track.index
                # Plex sets year on album rows far more reliably than on track rows.
                track.year = plex_track.year or plex_track.album_year
                track.plex_id = plex_track.id
                track.plex_guid = plex_track.guid

                # Link to album
                if plex_track.parent_id and plex_track.parent_id in album_map:
                    track.album_id = album_map[plex_track.parent_id]

                # Link to artist (via album's parent)
                if plex_track.grandparent_id and plex_track.grandparent_id in artist_map:
                    track.artist_id = artist_map[plex_track.grandparent_id]

                # Get file path (bulk lookup on real PlexImporter, fallback for stubs).
                if track_paths is not None:
                    file_path = track_paths.get(plex_track.id)
                else:
                    file_path = importer.get_track_file_path(plex_track.id)
                if file_path:
                    track.file_path = file_path

                # Get tags (bulk lookup on real PlexImporter, fallback for stubs).
                if bulk_track_tags is not None and bulk_inherited_styles is not None:
                    base_tags = bulk_track_tags.get(plex_track.id)
                    genres_list = base_tags["genres"] if base_tags else []
                    moods_list = base_tags["moods"] if base_tags else []
                    mbid_list = base_tags["mbid"] if base_tags else []
                    styles_list = list(base_tags["styles"]) if base_tags else []
                    seen_style_names = set(styles_list)
                    for parent_id in (plex_track.parent_id, plex_track.grandparent_id):
                        if parent_id is not None:
                            for sname in bulk_inherited_styles.get(parent_id, ()):
                                if sname not in seen_style_names:
                                    seen_style_names.add(sname)
                                    styles_list.append(sname)
                else:
                    tags = importer.get_track_tags(
                        plex_track.id,
                        album_id=plex_track.parent_id,
                        artist_id=plex_track.grandparent_id,
                    )
                    genres_list = tags["genres"]
                    moods_list = tags["moods"]
                    styles_list = tags["styles"]
                    mbid_list = tags["mbid"]

                # Set MBID if available
                if mbid_list:
                    track.mbid = mbid_list[0]
                    track.match_tier = 1  # Plex MBID = high confidence

                if not existing:
                    session.add(track)
                    pending_tracks.append(track)
                    existing_tracks[plex_track.id] = track
                    imported["tracks"] += 1
                    existing_genres: set[str] = set()
                    existing_moods: set[str] = set()
                    existing_styles: set[str] = set()
                else:
                    # Remember both keys: history joins by guid, stats by local id.
                    track_map[plex_track.id] = track.id
                    guid_to_track[plex_track.guid] = track.id
                    existing_genres = {g.name for g in track.genres}
                    existing_moods = {m.name for m in track.moods}
                    existing_styles = {s.name for s in track.styles}

                # Add genre associations
                for genre_name in genres_list:
                    genre = genre_cache.get(genre_name)
                    if genre is None:
                        genre = Genre(name=genre_name)
                        session.add(genre)
                        genre_cache[genre_name] = genre
                    if genre_name not in existing_genres:
                        existing_genres.add(genre_name)
                        track.genres.append(genre)

                # Add mood associations
                for mood_name in moods_list:
                    mood = mood_cache.get(mood_name)
                    if mood is None:
                        mood = Mood(name=mood_name)
                        session.add(mood)
                        mood_cache[mood_name] = mood
                    if mood_name not in existing_moods:
                        existing_moods.add(mood_name)
                        track.moods.append(mood)

                # Add style associations
                for style_name in styles_list:
                    style = style_cache.get(style_name)
                    if style is None:
                        style = Style(name=style_name)
                        session.add(style)
                        style_cache[style_name] = style
                    if style_name not in existing_styles:
                        existing_styles.add(style_name)
                        track.styles.append(style)

                progress.advance(track_task)
                tracks_seen += 1
                if progress_callback and tracks_seen % 100 == 0:
                    _flush_pending_tracks()
                    session.commit()
                    progress_callback(tracks_seen, counts["tracks"], "tracks")

            # Commit tracks before play history
            _flush_pending_tracks()
            session.commit()

            if progress_callback:
                progress_callback(tracks_seen, counts["tracks"], "tracks")

            # Import play history
            if _cancelled():
                logger.info("Cancellation requested after tracks import")
                session.commit()
                return imported
            history_task = progress.add_task(
                "Importing play history...", total=counts["play_history"]
            )
            existing_view_ids: set[int] = {
                view_id
                for (view_id,) in session.query(PlayHistory.plex_view_id)
                .filter(PlayHistory.plex_view_id.isnot(None))
                .all()
            }
            history_seen = 0
            play_counts: dict[int, int] = {}  # track_id -> count
            last_played: dict[int, datetime] = {}  # track_id -> last played

            # History rows are keyed by Plex guid; drop entries for tracks we didn't import.
            for entry in importer.get_play_history():
                plex_guid = entry["plex_guid"]
                if plex_guid not in guid_to_track:
                    progress.advance(history_task)
                    continue

                track_id = guid_to_track[plex_guid]
                view_id = entry["plex_view_id"]

                if view_id not in existing_view_ids:
                    existing_view_ids.add(view_id)
                    played_at = (
                        datetime.fromtimestamp(entry["viewed_at"])
                        if entry["viewed_at"]
                        else datetime.now()
                    )

                    play_entry = PlayHistory(
                        track_id=track_id,
                        played_at=played_at,
                        device_id=entry["device_id"],
                        plex_view_id=view_id,
                    )
                    session.add(play_entry)
                    imported["play_history"] += 1

                    # Track stats
                    play_counts[track_id] = play_counts.get(track_id, 0) + 1
                    if track_id not in last_played or played_at > last_played[track_id]:
                        last_played[track_id] = played_at

                progress.advance(history_task)
                history_seen += 1
                if progress_callback and history_seen % 200 == 0:
                    session.commit()
                    progress_callback(
                        history_seen, counts["play_history"], "play history"
                    )

            if progress_callback:
                session.commit()
                progress_callback(history_seen, counts["play_history"], "play history")

            # Update stats from only this run's new history (incremental, not a full recount).
            stats_task = progress.add_task("Updating track stats...", total=len(play_counts))
            stats_track_ids = list(play_counts)
            existing_stats: dict[int, TrackStats] = {}
            for start in range(0, len(stats_track_ids), 500):
                chunk = stats_track_ids[start : start + 500]
                for row in session.query(TrackStats).filter(TrackStats.track_id.in_(chunk)).all():
                    existing_stats[row.track_id] = row
            for track_id, count in play_counts.items():
                stats = existing_stats.get(track_id)
                if not stats:
                    stats = TrackStats(track_id=track_id)
                    session.add(stats)

                stats.play_count = count
                stats.last_played_at = last_played.get(track_id)
                progress.advance(stats_task)

            session.commit()

        return imported
    except Exception as e:
        logger.error(f"Error importing from Plex: {e}")
        logger.error(traceback.format_exc())
        raise e

    finally:
        importer.close()
