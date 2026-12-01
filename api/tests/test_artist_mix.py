"""Offline tests for artist-mix handlers and JSON routes."""

import musicseed_api.handlers.artist_mix as mix_handlers
import musicseed_api.routes.artist_mix as mix_routes
import pytest
from fastapi.testclient import TestClient
from musicseed.clients.plex import Playlist
from musicseed.exceptions import ConfigurationError, NotFoundError
from musicseed.recommender.artist_mix import ArtistMixScore
from musicseed.recommender.scoring import SonicCoverage
from musicseed.services.artist_mix import (
    ArtistMixArtistSummary,
    ArtistMixResult,
    ServiceArtistMixTrack,
)
from musicseed.services.playlist_tracks import PlaylistTracksResult
from musicseed.services.schemas import ServiceTrack
from musicseed.services.typeahead import TypeaheadArtist
from musicseed_api.app import create_app


def _sample_result() -> ArtistMixResult:
    track = ServiceTrack(
        id=10,
        title="Idioteque",
        artist="Radiohead",
        album="Kid A",
        year=2000,
        popularity=82.0,
        plex_id=1010,
    )
    score = ArtistMixScore(
        total=0.86,
        popularity=0.82,
        sonic=0.95,
        affinity=0.90,
        play_count=12,
        availability={"popularity": "observed", "sonic": "observed", "affinity": "observed"},
    )
    return ArtistMixResult(
        artists=[
            ArtistMixArtistSummary(
                id=1,
                name="Radiohead",
                total_tracks=80,
                selected_tracks=1,
                with_popularity=75,
                with_sonic=70,
            ),
        ],
        tracks=[
            ServiceArtistMixTrack(
                track=track,
                artist_id=1,
                artist_rank=1,
                score=score,
            )
        ],
        tracks_per_artist=25,
        sonic_coverage=SonicCoverage(candidates=80, with_vector=70),
    )


def test_artist_typeahead_route(monkeypatch):
    seen = {}

    def fake_search(q, exclude_ids=None, limit=10):
        seen.update(q=q, exclude_ids=exclude_ids, limit=limit)
        return [TypeaheadArtist(id=1, name="Radiohead", track_count=80)]

    monkeypatch.setattr(mix_routes, "search_mix_artists", fake_search)
    resp = TestClient(create_app()).get("/artist-mix/artists?q=radio&exclude=2,3&limit=999")
    assert resp.status_code == 200
    assert resp.json() == [{"id": 1, "name": "Radiohead", "track_count": 80}]
    assert seen == {"q": "radio", "exclude_ids": [2, 3], "limit": 50}


def test_preview_artist_mix_route(monkeypatch):
    captured = {}

    def fake_run(artist_ids, tracks_per_artist=25):
        captured.update(artist_ids=artist_ids, tracks_per_artist=tracks_per_artist)
        return _sample_result()

    monkeypatch.setattr(mix_routes, "run_artist_mix", fake_run)
    resp = TestClient(create_app()).post(
        "/artist-mix",
        data={"artist_ids": "1,2,1", "tracks_per_artist": "25"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert captured == {"artist_ids": [1, 2], "tracks_per_artist": 25}
    assert body["tracks_per_artist"] == 25
    assert body["artists"][0]["name"] == "Radiohead"
    assert body["tracks"][0]["track_id"] == 10
    assert body["tracks"][0]["score"]["play_count"] == 12


def test_preview_artist_mix_validation_and_limits():
    client = TestClient(create_app())

    bad_ids = client.post("/artist-mix", data={"artist_ids": "abc"})
    assert bad_ids.status_code == 400

    bad_count = client.post("/artist-mix", data={"artist_ids": "1", "tracks_per_artist": "0"})
    assert bad_count.status_code == 400

    too_large = client.post(
        "/artist-mix",
        data={"artist_ids": ",".join(str(i) for i in range(1, 25)), "tracks_per_artist": "25"},
    )
    assert too_large.status_code == 400


def test_preview_artist_mix_maps_not_found(monkeypatch):
    def missing(*_args, **_kwargs):
        raise NotFoundError("Artist ID(s) not found: [999]")

    monkeypatch.setattr(mix_routes, "run_artist_mix", missing)
    resp = TestClient(create_app()).post("/artist-mix", data={"artist_ids": "999"})
    assert resp.status_code == 404
    assert "999" in resp.json()["detail"]


def test_create_artist_mix_playlist_route_and_handler(monkeypatch):
    written_calls = []

    def fake_write(name, track_ids):
        written_calls.append((name, list(track_ids)))
        return PlaylistTracksResult(
            playlist=Playlist(rating_key="pl-1", title=name, leaf_count=len(track_ids)),
            tracks=[
                ServiceTrack(
                    id=tid,
                    title=f"Track {tid}",
                    artist="Artist",
                    album=None,
                    year=None,
                    popularity=None,
                    plex_id=1000 + tid,
                )
                for tid in track_ids
            ],
        )

    monkeypatch.setattr(mix_handlers, "create_playlist_from_tracks", fake_write)
    resp = TestClient(create_app()).post(
        "/artist-mix/create",
        data={"name": "  Indie Mix  ", "track_ids": "10, 20, 10"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"name": "Indie Mix", "track_count": 2}
    assert written_calls == [("Indie Mix", [10, 20])]


def test_create_artist_mix_rejects_blank_name_and_empty_ids():
    client = TestClient(create_app())
    blank = client.post("/artist-mix/create", data={"name": "  ", "track_ids": "10"})
    assert blank.status_code == 400
    bad_ids = client.post("/artist-mix/create", data={"name": "Mix", "track_ids": "  "})
    assert bad_ids.status_code == 400
    empty = client.post("/artist-mix/create", data={"name": "Mix", "track_ids": ""})
    assert empty.status_code == 422


def test_handler_rejects_empty_artist_ids():
    with pytest.raises(ConfigurationError):
        mix_handlers.run_artist_mix([])
