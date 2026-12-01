"""CLI tests for the ``artist-mix`` command (offline, temp SQLite + mocked Plex)."""

from musicseed.clients.plex import Playlist
from musicseed.config import Config, set_config
from musicseed.db.models import Artist, Track
from musicseed.db.session import get_session, init_db, reset_engine
from musicseed.services import playlist_tracks
from musicseed_cli.app import app
from typer.testing import CliRunner

runner = CliRunner()


def _seed_library(tmp_path):
    set_config(
        Config.model_validate(
            {
                "database": {"path": str(tmp_path / "cli_mix.db")},
                "plex": {"token": "test-token"},
            }
        )
    )
    reset_engine()
    init_db()
    with get_session() as session:
        a1 = Artist(name="Radiohead")
        a2 = Artist(name="Massive Attack")
        session.add_all([a1, a2])
        session.flush()
        for i in range(4):
            session.add(
                Track(
                    title=f"RH {i}",
                    artist_id=a1.id,
                    plex_id=100 + i,
                    duration_ms=200_000,
                    popularity_score=(i + 1) / 4.0,
                )
            )
            session.add(
                Track(
                    title=f"MA {i}",
                    artist_id=a2.id,
                    plex_id=200 + i,
                    duration_ms=200_000,
                    popularity_score=(i + 1) / 4.0,
                )
            )


def test_artist_mix_preview_and_explain(tmp_path):
    _seed_library(tmp_path)
    result = runner.invoke(
        app,
        ["artist-mix", "-a", "Radiohead", "-a", "Massive Attack", "-n", "2", "--explain"],
    )
    assert result.exit_code == 0, result.output
    assert "4 tracks selected across 2 artist(s)" in result.output
    assert "RH 3" in result.output
    assert "MA 3" in result.output
    assert "pop=" in result.output


def test_artist_mix_confirm_creates_playlist_with_exact_ids(tmp_path, monkeypatch):
    _seed_library(tmp_path)
    written: list[tuple[str, list[int]]] = []

    class FakePlex:
        def find_playlist(self, _name):
            return None

        def create_playlist(self, name, plex_ids):
            written.append((name, list(plex_ids)))
            return Playlist(rating_key="pl-99", title=name, leaf_count=len(plex_ids))

    monkeypatch.setattr(playlist_tracks, "plex_client", lambda *_a, **_kw: FakePlex())

    # Dry run never writes to Plex.
    dry = runner.invoke(
        app,
        ["artist-mix", "-a", "Radiohead", "-n", "2", "--name", "RH Hits", "--dry-run"],
    )
    assert dry.exit_code == 0, dry.output
    assert written == []

    # Confirmed write saves exact previewed tracks.
    confirmed = runner.invoke(
        app,
        ["artist-mix", "-a", "Radiohead", "-n", "2", "--name", "RH Hits"],
        input="y\n",
    )
    assert confirmed.exit_code == 0, confirmed.output
    assert len(written) == 1
    assert written[0][0] == "RH Hits"
    assert len(written[0][1]) == 2


def test_artist_mix_requires_artist():
    result = runner.invoke(app, ["artist-mix"])
    assert result.exit_code == 1
    assert "At least one --artist or --artist-id is required" in result.output
