"""MCP surface smoke tests — tool registration and adapter mapping (no DB/Plex)."""

import asyncio

import pytest
from musicseed_mcp import tools

EXPECTED_TOOLS = {
    "get_status",
    "list_presets",
    "search_tracks",
    "search_artists",
    "list_playlists",
    "preview_playlist",
    "preview_artist_mix",
    "create_playlist",
    "preview_populate",
    "populate_playlist",
}


def _registered_tools() -> dict[str, object]:
    import musicseed_mcp.server as server

    async def fetch():
        return {t.name: t for t in await server.mcp.list_tools()}

    return asyncio.run(fetch())


def test_server_registers_every_tool():
    assert set(_registered_tools()) == EXPECTED_TOOLS


def test_every_tool_has_a_description():
    for name, tool in _registered_tools().items():
        assert (tool.description or "").strip(), f"{name} has an empty description"


def test_presets_are_the_authoritative_set():
    assert set(tools.list_presets()) == {"balanced", "sonic", "discovery", "popular"}


def test_balanced_preset_is_default_weights():
    from musicseed.recommender.scoring import Weights

    assert tools._weights("balanced") == Weights()


def test_sonic_preset_prefers_sonic_signal():
    assert tools._weights("sonic").sonic > tools._weights("balanced").sonic


def test_unknown_preset_raises_with_choices():
    with pytest.raises(ValueError, match="balanced"):
        tools._weights("bogus")


def test_transport_security_loopback_defers_to_sdk():
    from musicseed_mcp.server import _transport_security

    assert _transport_security("127.0.0.1") is None
    assert _transport_security("localhost") is None
    assert _transport_security("::1") is None


def test_transport_security_lan_enforces_allowlist():
    from musicseed_mcp.server import _transport_security

    security = _transport_security("192.168.1.10")
    assert security is not None
    assert security.enable_dns_rebinding_protection is True
    assert "192.168.1.10:*" in security.allowed_hosts
    assert "http://192.168.1.10:*" in security.allowed_origins


def test_artist_mix_tools_delegate_to_core(monkeypatch):
    from musicseed.recommender.artist_mix import ArtistMixScore
    from musicseed.recommender.scoring import SonicCoverage
    from musicseed.services import artist_mix as artist_mix_service
    from musicseed.services import typeahead as typeahead_service
    from musicseed.services.artist_mix import (
        ArtistMixArtistSummary,
        ArtistMixResult,
        ServiceArtistMixTrack,
    )
    from musicseed.services.schemas import ServiceTrack
    from musicseed.services.typeahead import TypeaheadArtist

    monkeypatch.setattr(
        typeahead_service,
        "search_artists",
        lambda q, limit=10: [TypeaheadArtist(id=1, name="Radiohead", track_count=40)],
    )
    assert tools.search_artists("radio", limit=5) == [
        {"id": 1, "name": "Radiohead", "track_count": 40}
    ]

    sample = ArtistMixResult(
        artists=[
            ArtistMixArtistSummary(
                id=1,
                name="Radiohead",
                total_tracks=40,
                selected_tracks=1,
                with_popularity=40,
                with_sonic=30,
            )
        ],
        tracks=[
            ServiceArtistMixTrack(
                track=ServiceTrack(
                    id=5,
                    title="Idioteque",
                    artist="Radiohead",
                    album="Kid A",
                    year=2000,
                    popularity=85.0,
                    plex_id=500,
                ),
                artist_id=1,
                artist_rank=1,
                score=ArtistMixScore(
                    total=0.88,
                    popularity=0.85,
                    sonic=0.92,
                    affinity=0.90,
                    play_count=10,
                    availability={
                        "popularity": "observed",
                        "sonic": "observed",
                        "affinity": "observed",
                    },
                ),
            )
        ],
        tracks_per_artist=25,
        sonic_coverage=SonicCoverage(candidates=40, with_vector=30),
    )
    captured = {}

    def fake_mix(*, artist_ids=None, artist_names=None, tracks_per_artist=25):
        captured.update(
            artist_ids=artist_ids,
            artist_names=artist_names,
            tracks_per_artist=tracks_per_artist,
        )
        return sample

    monkeypatch.setattr(artist_mix_service, "get_artist_mix", fake_mix)
    data = tools.preview_artist_mix(artist_ids=[1], tracks_per_artist=25)
    assert captured == {"artist_ids": [1], "artist_names": None, "tracks_per_artist": 25}
    assert data["tracks"][0]["track"]["title"] == "Idioteque"
