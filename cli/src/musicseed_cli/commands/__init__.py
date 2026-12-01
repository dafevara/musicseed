"""CLI command modules.

Each module owns a single command and exposes a ``register(app)`` function
that attaches it to the shared Typer application.
"""

import typer

from musicseed_cli.commands import (
    artist_mix,
    enrich,
    import_library,
    import_sonic,
    init_db,
    optimize_db,
    playlist,
    playlists,
    plex_login,
    populate,
    recommend,
    sonic_probe,
    sonic_refresh,
    status,
)

_MODULES = (
    init_db,
    optimize_db,
    status,
    plex_login,
    import_library,
    import_sonic,
    sonic_probe,
    sonic_refresh,
    enrich,
    recommend,
    artist_mix,
    playlist,
    playlists,
    populate,
)


def register_all(app: typer.Typer) -> None:
    """Register every command module on the given Typer app."""
    for module in _MODULES:
        module.register(app)
