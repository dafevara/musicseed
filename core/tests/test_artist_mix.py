"""Unit tests for the smart Artist Mix recommender and service."""

import json

import pytest
from musicseed.config import Config
from musicseed.context import MusicSeedContext
from musicseed.db.models import Album, Artist, Track, TrackStats, TrackVector
from musicseed.db.session import init_db
from musicseed.exceptions import ConfigurationError, NotFoundError
from musicseed.services.artist_mix import get_artist_mix


def _vec(x: float, y: float = 0.0) -> list[float]:
    return [x, y, *([0.0] * 48)]


@pytest.fixture
def ctx(tmp_path):
    context = MusicSeedContext(
        Config.model_validate({"database": {"path": str(tmp_path / "mix.db")}})
    )
    init_db(context)
    yield context
    context.engine.dispose()


def test_default_25_per_artist_and_interleaved_order(ctx):
    with ctx.session() as session:
        artists = [Artist(name=f"Artist {i}") for i in range(3)]
        session.add_all(artists)
        session.flush()
        plex_id = 1
        for a_idx, artist in enumerate(artists):
            for t_idx in range(30):
                session.add(
                    Track(
                        title=f"A{a_idx}-T{t_idx:02d}",
                        artist_id=artist.id,
                        plex_id=plex_id,
                        duration_ms=200_000,
                        popularity_score=(t_idx + 1) / 30.0,
                    )
                )
                plex_id += 1
        artist_ids = [a.id for a in artists]

    result = get_artist_mix(artist_ids=artist_ids, context=ctx)
    assert result.tracks_per_artist == 25
    assert len(result.tracks) == 75
    assert [a.selected_tracks for a in result.artists] == [25, 25, 25]
    assert [a.total_tracks for a in result.artists] == [30, 30, 30]
    # Round-robin interleaving: first 3 tracks come from the 3 distinct artists.
    assert [t.artist_id for t in result.tracks[:3]] == artist_ids
    assert [t.artist_rank for t in result.tracks[:3]] == [1, 1, 1]


def test_artist_with_fewer_tracks_does_not_backfill(ctx):
    with ctx.session() as session:
        big = Artist(name="Big Catalog")
        small = Artist(name="Small Catalog")
        session.add_all([big, small])
        session.flush()
        for i in range(15):
            session.add(
                Track(
                    title=f"Big {i}",
                    artist_id=big.id,
                    plex_id=100 + i,
                    duration_ms=180_000,
                    popularity_score=0.5,
                )
            )
        for i in range(3):
            session.add(
                Track(
                    title=f"Small {i}",
                    artist_id=small.id,
                    plex_id=200 + i,
                    duration_ms=180_000,
                    popularity_score=0.5,
                )
            )
        ids = [big.id, small.id]

    result = get_artist_mix(artist_ids=ids, tracks_per_artist=10, context=ctx)
    assert len(result.tracks) == 13
    by_name = {a.name: a for a in result.artists}
    assert by_name["Big Catalog"].selected_tracks == 10
    assert by_name["Small Catalog"].selected_tracks == 3


def test_cross_artist_sonic_cohesion_lifts_matching_tracks(ctx):
    with ctx.session() as session:
        radiohead = Artist(name="Radiohead")
        massive = Artist(name="Massive Attack")
        session.add_all([radiohead, massive])
        session.flush()

        # Radiohead has 2 equally popular tracks: one electronic (matches Massive Attack),
        # one rock (orthogonal/opposite).
        rh_elec = Track(
            title="Idioteque",
            artist_id=radiohead.id,
            plex_id=10,
            duration_ms=300_000,
            popularity_score=0.80,
        )
        rh_rock = Track(
            title="Creep",
            artist_id=radiohead.id,
            plex_id=11,
            duration_ms=240_000,
            popularity_score=0.80,
        )
        ma_elec = Track(
            title="Teardrop",
            artist_id=massive.id,
            plex_id=20,
            duration_ms=330_000,
            popularity_score=0.90,
        )
        session.add_all([rh_elec, rh_rock, ma_elec])
        session.add_all([
            TrackVector(plex_id=10, vector=_vec(1.0, 0.0)),
            TrackVector(plex_id=11, vector=_vec(-1.0, 0.0)),
            TrackVector(plex_id=20, vector=_vec(1.0, 0.0)),
        ])

    result = get_artist_mix(
        artist_names=["Radiohead", "Massive Attack"],
        tracks_per_artist=1,
        context=ctx,
    )
    rh_pick = next(t for t in result.tracks if t.track.artist == "Radiohead")
    assert rh_pick.track.title == "Idioteque"
    assert rh_pick.score.availability["sonic"] == "observed"
    assert rh_pick.score.sonic == pytest.approx(1.0)
    assert result.sonic_coverage.candidates == 3
    assert result.sonic_coverage.with_vector == 3


def test_missing_popularity_falls_back_to_personal_play_count(ctx):
    with ctx.session() as session:
        artist = Artist(name="Unenriched Band")
        session.add(artist)
        session.flush()
        low = Track(title="Never Played", artist_id=artist.id, plex_id=1, duration_ms=200_000)
        high = Track(title="Personal Favorite", artist_id=artist.id, plex_id=2, duration_ms=200_000)
        session.add_all([low, high])
        session.flush()
        session.add(TrackStats(track_id=low.id, play_count=0))
        session.add(TrackStats(track_id=high.id, play_count=42))

    result = get_artist_mix(artist_names=["Unenriched Band"], tracks_per_artist=1, context=ctx)
    assert len(result.tracks) == 1
    picked = result.tracks[0]
    assert picked.track.title == "Personal Favorite"
    assert picked.score.play_count == 42
    assert picked.score.availability["popularity"] == "missing"
    assert picked.score.availability["affinity"] == "observed"
    assert picked.score.availability["sonic"] == "not_applicable"


def test_interludes_skipped_unless_needed_to_fill_quota(ctx):
    with ctx.session() as session:
        artist = Artist(name="Concept Band")
        session.add(artist)
        session.flush()
        session.add_all([
            Track(
                title="Short Intro",
                artist_id=artist.id,
                plex_id=1,
                duration_ms=25_000,
                popularity_score=0.99,
            ),
            Track(
                title="Real Song A",
                artist_id=artist.id,
                plex_id=2,
                duration_ms=210_000,
                popularity_score=0.70,
            ),
            Track(
                title="Real Song B",
                artist_id=artist.id,
                plex_id=3,
                duration_ms=240_000,
                popularity_score=0.60,
            ),
        ])

    # Quota of 2 skips the 25-second intro even though it has higher popularity.
    two = get_artist_mix(artist_names=["Concept Band"], tracks_per_artist=2, context=ctx)
    assert [t.track.title for t in two.tracks] == ["Real Song A", "Real Song B"]

    # Quota of 3 falls back to the short intro rather than dropping below available tracks.
    three = get_artist_mix(artist_names=["Concept Band"], tracks_per_artist=3, context=ctx)
    assert [t.track.title for t in three.tracks] == [
        "Real Song A",
        "Real Song B",
        "Short Intro",
    ]


def test_soft_album_spread_prevents_single_album_monopoly(ctx):
    with ctx.session() as session:
        artist = Artist(name="Career Artist")
        session.add(artist)
        session.flush()
        blockbuster = Album(title="Blockbuster", artist_id=artist.id, year=2000)
        classic = Album(title="Classic", artist_id=artist.id, year=2004)
        session.add_all([blockbuster, classic])
        session.flush()

        # 5 tracks on Blockbuster (0.80..0.76) and 3 tracks on Classic (0.75..0.73).
        # With tracks_per_artist=4 and 2 albums, soft_cap=2 so Classic tracks enter
        # ahead of the 3rd-4th Blockbuster tracks.
        for i in range(5):
            session.add(
                Track(
                    title=f"Blockbuster {i}",
                    artist_id=artist.id,
                    album_id=blockbuster.id,
                    plex_id=10 + i,
                    duration_ms=200_000,
                    popularity_score=0.80 - i * 0.01,
                )
            )
        for i in range(3):
            session.add(
                Track(
                    title=f"Classic {i}",
                    artist_id=artist.id,
                    album_id=classic.id,
                    plex_id=20 + i,
                    duration_ms=200_000,
                    popularity_score=0.75 - i * 0.01,
                )
            )

    result = get_artist_mix(artist_names=["Career Artist"], tracks_per_artist=4, context=ctx)
    albums = [t.track.album for t in result.tracks]
    assert albums.count("Blockbuster") == 2
    assert albums.count("Classic") == 2


def test_result_serializes_after_engine_disposal(ctx, monkeypatch):
    with ctx.session() as session:
        artist = Artist(name="Detached Artist")
        album = Album(title="Detached Album", year=2010)
        session.add_all([artist, album])
        session.flush()
        session.add(
            Track(
                title="Detached Song",
                artist_id=artist.id,
                album_id=album.id,
                plex_id=501,
                year=2010,
                duration_ms=200_000,
                popularity_score=0.75,
            )
        )

    result = get_artist_mix(artist_names=["Detached Artist"], tracks_per_artist=5, context=ctx)
    ctx.engine.dispose()

    def no_more_sessions():
        raise AssertionError("serialization must not access ORM state")

    monkeypatch.setattr(ctx, "session", no_more_sessions)
    data = json.loads(result.model_dump_json())
    assert data["tracks"][0]["track"]["album"] == "Detached Album"
    assert data["tracks"][0]["track"]["popularity"] == 75.0


def test_validation_and_resolution_errors(ctx):
    with ctx.session() as session:
        session.add_all([Artist(name="The National"), Artist(name="National Velvet")])

    with pytest.raises(ConfigurationError):
        get_artist_mix(artist_ids=[], context=ctx)

    with pytest.raises(ConfigurationError):
        get_artist_mix(artist_names=["The National"], tracks_per_artist=0, context=ctx)

    with pytest.raises(NotFoundError, match="not found"):
        get_artist_mix(artist_ids=[9999], context=ctx)

    with pytest.raises(NotFoundError, match="ambiguous"):
        get_artist_mix(artist_names=["National"], context=ctx)

    with pytest.raises(NotFoundError, match="No artist matched"):
        get_artist_mix(artist_names=["Nonexistent Band"], context=ctx)
