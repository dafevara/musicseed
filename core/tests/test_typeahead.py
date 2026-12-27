"""Typeahead search service tests."""

import musicseed.config as config_module
import pytest
from musicseed.config import Config, set_config
from musicseed.db.models import Artist, Track
from musicseed.db.session import get_session, init_db, reset_engine
from musicseed.services.typeahead import search_artists, search_tracks


@pytest.fixture(autouse=True)
def seeded_db(tmp_path):
    cfg = Config.model_validate({"database": {"path": str(tmp_path / "musicseed.db")}})
    set_config(cfg)
    reset_engine()
    init_db()
    with get_session() as session:
        beatles = Artist(name="The Beatles")
        radiohead = Artist(name="Radiohead")
        session.add_all([beatles, radiohead])
        session.flush()
        session.add_all([
            Track(title="Abbey Road", artist_id=beatles.id, year=1969),
            Track(title="Revolver", artist_id=beatles.id, year=1966),
            Track(title="OK Computer", artist_id=radiohead.id, year=1997),
            Track(title="Kid A", artist_id=radiohead.id, year=2000),
        ])
        session.add_all(
            [Track(title=f"Song {i:02d}") for i in range(1, 13)]
        )
    yield
    config_module._config = None
    reset_engine()


def test_short_query_returns_empty():
    assert search_tracks("a") == []
    assert search_tracks("") == []


def test_search_by_title():
    results = search_tracks("abbey")
    assert [r.title for r in results] == ["Abbey Road"]


def test_search_by_artist():
    results = search_tracks("radiohead")
    assert {r.title for r in results} == {"OK Computer", "Kid A"}
    assert all(r.artist == "Radiohead" for r in results)


def test_ordering_by_title():
    results = search_tracks("beatles")
    assert [r.title for r in results] == ["Abbey Road", "Revolver"]


def test_exclusions():
    all_results = search_tracks("radiohead")
    excluded_id = all_results[0].id
    results = search_tracks("radiohead", exclude_ids=[excluded_id])
    assert all(r.id != excluded_id for r in results)
    assert len(results) == len(all_results) - 1


def test_default_limit_is_ten():
    results = search_tracks("song")
    assert len(results) == 10


def test_explicit_limit():
    results = search_tracks("song", limit=5)
    assert len(results) == 5


def test_search_artists_matches_and_counts_tracks():
    with get_session() as session:
        session.add(Artist(name="Empty Artist"))
    assert search_artists("a") == []
    assert search_artists("empty") == []

    results = search_artists("beatles")
    assert len(results) == 1
    assert results[0].name == "The Beatles"
    assert results[0].track_count == 2


def test_search_artists_exclusions_and_limit():
    all_matches = search_artists("ea")
    assert any(a.name == "The Beatles" for a in all_matches)
    excluded = [all_matches[0].id]
    filtered = search_artists("ea", exclude_ids=excluded, limit=1)
    assert all(a.id != excluded[0] for a in filtered)
    assert len(filtered) <= 1


def test_fts5_trigram_substring_punctuation_and_artist_rename():
    # Mid-word substring (>= 3 chars) matches via FTS5 trigram index.
    assert [r.title for r in search_tracks("bby")] == []
    assert [r.title for r in search_tracks("bbe")] == ["Abbey Road"]
    assert [r.name for r in search_artists("dioh")] == ["Radiohead"]

    # Punctuation / quotes must not break FTS5 MATCH parsing.
    assert search_tracks('abbey"') == []
    assert search_artists('" OR 1=1') == []

    # Updating an artist name syncs tracks_fts via trigger.
    with get_session() as session:
        artist = session.query(Artist).filter_by(name="Radiohead").one()
        artist.name = "On A Friday"
    assert search_tracks("radiohead") == []
    assert {r.title for r in search_tracks("friday")} == {"OK Computer", "Kid A"}
    assert [a.name for a in search_artists("friday")] == ["On A Friday"]


def test_typeahead_falls_back_cleanly_when_fts_tables_missing():
    from sqlalchemy import text

    with get_session() as session:
        session.execute(text("DROP TABLE tracks_fts"))
        session.execute(text("DROP TABLE artists_fts"))

    # Both FTS queries fail with OperationalError; rollback must let ILIKE succeed.
    assert [r.title for r in search_tracks("abbey")] == ["Abbey Road"]
    assert [a.name for a in search_artists("beatles")] == ["The Beatles"]


def test_ensure_schema_survives_fts_setup_failure(tmp_path):
    from musicseed.config import Config
    from musicseed.context import MusicSeedContext
    from musicseed.db.models import Base
    from musicseed.db.session import ensure_schema
    from sqlalchemy import text

    ctx = MusicSeedContext(
        Config.model_validate({"database": {"path": str(tmp_path / "broken_fts.db")}})
    )
    try:
        Base.metadata.create_all(ctx.engine)
        with ctx.engine.connect() as conn:
            # A view is absent from sqlite_master type='table', so _ensure_fts5
            # attempts to backfill tracks_fts and hits OperationalError.
            conn.execute(text("CREATE VIEW tracks_fts AS SELECT 1 AS x"))
            conn.execute(text("ALTER TABLE track_vectors RENAME TO track_vectors_old"))
            conn.execute(
                text(
                    "CREATE TABLE track_vectors ("
                    "plex_id INTEGER PRIMARY KEY, vector TEXT NOT NULL, updated_at DATETIME)"
                )
            )
            conn.execute(text("DROP TABLE track_vectors_old"))
            conn.commit()
        ensure_schema(ctx)
        # Additive column migration was committed even though FTS setup rolled back.
        with ctx.engine.connect() as conn:
            cols = {row[1] for row in conn.execute(text("PRAGMA table_info(track_vectors)"))}
        assert "vector_blob" in cols
    finally:
        ctx.engine.dispose()
