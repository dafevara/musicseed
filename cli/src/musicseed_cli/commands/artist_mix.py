"""``artist-mix`` command: preview or create a smart multi-artist Plex playlist."""

from typing import Annotated, Optional

import typer
from musicseed.exceptions import ConfigurationError, MusicSeedError, NotFoundError
from musicseed.logging_config import get_logger
from musicseed.recommender.artist_mix import DEFAULT_TRACKS_PER_ARTIST
from rich.table import Table

from musicseed_cli.console import console
from musicseed_cli.rendering import popularity_cell


def _print_artist_summary_table(artists: list) -> None:
    table = Table(title="Selected Artists")
    table.add_column("ID", justify="right", style="cyan")
    table.add_column("Artist", style="green")
    table.add_column("Selected", justify="right")
    table.add_column("Catalog", justify="right")
    table.add_column("Populated Pop.", justify="right")
    table.add_column("Sonic Vectors", justify="right")
    for artist in artists:
        table.add_row(
            str(artist.id),
            artist.name,
            str(artist.selected_tracks),
            str(artist.total_tracks),
            f"{artist.with_popularity}/{artist.total_tracks}",
            f"{artist.with_sonic}/{artist.total_tracks}",
        )
    console.print(table)


def _print_mix_table(tracks: list, *, explain: bool) -> None:
    table = Table(title="Artist Mix")
    table.add_column("#", justify="right", style="cyan")
    table.add_column("Score", justify="right", style="green")
    table.add_column("Artist")
    table.add_column("Track")
    table.add_column("Album")
    table.add_column("Year", justify="right")
    table.add_column("Popularity", justify="right")
    if explain:
        table.add_column("Breakdown")
    for position, item in enumerate(tracks, start=1):
        track = item.track
        score = item.score
        row = [
            str(position),
            f"{score.total:.3f}",
            track.artist or "",
            track.title,
            track.album or "",
            str(track.year or ""),
            popularity_cell(track),
        ]
        if explain:
            avail = score.availability
            pop_str = (
                f"pop={score.popularity:.2f}"
                if avail.get("popularity") == "observed"
                else "pop=fallback"
            )
            sonic_str = (
                f"sonic={score.sonic:.2f}"
                if avail.get("sonic") == "observed"
                else f"sonic={avail.get('sonic', 'n/a')}"
            )
            row.append(
                f"{pop_str} {sonic_str} plays={score.play_count} "
                f"(artist #{item.artist_rank})"
            )
        table.add_row(*row)
    console.print()
    console.print(table)


def artist_mix(
    artist: Annotated[
        Optional[list[str]],
        typer.Option("--artist", "-a", help="Artist name in your library (repeatable)"),
    ] = None,
    artist_id: Annotated[
        Optional[list[int]],
        typer.Option("--artist-id", help="Artist database ID (repeatable)"),
    ] = None,
    per_artist: Annotated[
        int,
        typer.Option("--per-artist", "-n", help="Top tracks to include per artist"),
    ] = DEFAULT_TRACKS_PER_ARTIST,
    name: Annotated[
        Optional[str],
        typer.Option("--name", help="Plex playlist name to create after confirmation"),
    ] = None,
    explain: Annotated[
        bool,
        typer.Option("--explain", help="Show popularity, sonic cohesion, and play counts"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview only; do not prompt or write to Plex"),
    ] = False,
) -> None:
    """Build a smart artist mix from each selected artist's top tracks.

    Selects up to ``--per-artist`` tracks (default 25) per artist using global
    popularity, cross-artist sonic cohesion, personal plays, interlude
    filtering, and soft album spread. Pass ``--name`` to confirm and save the
    previewed selection as a new Plex playlist.
    """
    from musicseed.services import artist_mix as artist_mix_service
    from musicseed.services.playlist_tracks import create_playlist_from_tracks

    if not artist and not artist_id:
        console.print("[red]Error: At least one --artist or --artist-id is required[/red]")
        raise typer.Exit(1)

    if per_artist <= 0:
        console.print("[red]Error: --per-artist must be positive[/red]")
        raise typer.Exit(1)

    console.print("\n[bold]Building artist mix[/bold]")
    if artist:
        console.print(f"  Artists: {', '.join(artist)}")
    if artist_id:
        console.print(f"  Artist IDs: {', '.join(map(str, artist_id))}")
    console.print(f"  Tracks per artist: {per_artist}\n")

    try:
        result = artist_mix_service.get_artist_mix(
            artist_names=artist,
            artist_ids=artist_id,
            tracks_per_artist=per_artist,
        )
    except (NotFoundError, ConfigurationError) as e:
        console.print(f"[red]Artist mix failed: {e}[/red]")
        raise typer.Exit(1)
    except Exception as e:
        log = get_logger("cli")
        log.exception(f"Artist mix failed: {e}")
        console.print(f"[red]✗ Artist mix failed: {e}[/red]")
        console.print("[dim]Check logs/latest.log for details[/dim]")
        raise typer.Exit(1)

    _print_artist_summary_table(result.artists)
    if not result.tracks:
        console.print("[yellow]No tracks found for the selected artists.[/yellow]\n")
        raise typer.Exit(0)

    _print_mix_table(result.tracks, explain=explain)
    console.print(
        f"\n[green]{len(result.tracks)} tracks selected across "
        f"{len(result.artists)} artist(s).[/green]\n"
    )

    if not name or dry_run:
        return

    if not typer.confirm(
        f"Create playlist '{name}' in Plex ({len(result.tracks)} tracks)?",
        default=False,
    ):
        console.print("[dim]Cancelled.[/dim]\n")
        raise typer.Exit(0)

    try:
        plex_result = create_playlist_from_tracks(
            name,
            [item.track.id for item in result.tracks],
        )
        console.print(
            f"\n[green]✓ Playlist '{plex_result.playlist.title}' created in Plex "
            f"({len(plex_result.tracks)} tracks).[/green]\n"
        )
    except ConfigurationError as e:
        console.print(f"[red]Error: {e}[/red]")
        raise typer.Exit(1)
    except MusicSeedError as e:
        console.print(f"\n[red]✗ {e}[/red]\n")
        raise typer.Exit(1)
    except Exception as e:
        log = get_logger("cli")
        log.exception(f"Plex playlist creation failed: {e}")
        console.print(f"\n[red]✗ Plex playlist creation failed: {e}[/red]")
        console.print("[dim]Check logs/latest.log for details[/dim]\n")
        raise typer.Exit(1)


def register(app: typer.Typer) -> None:
    """Attach the ``artist-mix`` command to the Typer app."""
    app.command(name="artist-mix")(artist_mix)
