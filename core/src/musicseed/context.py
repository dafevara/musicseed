"""Runtime context that bundles config with its derived database and sonic resources.

MusicSeed's services used to read three pieces of process-global state
directly: the resolved ``Config``, a database engine/session factory, and a
cached ``SonicVectors`` matrix (loaded from the local database). The engine
and session factory are derived from config; hiding all three behind module
singletons made service behavior depend on call order and forced config
changes to reach into ``reset_engine()``.

``MusicSeedContext`` groups them into one object that a surface (or a test)
can construct explicitly and hand to a service. The module-level default
context keeps the existing convenience entry points working without passing a
context everywhere.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Generator

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from musicseed.config import Config, get_config
from musicseed.db.session import create_engine_for_url, create_session_factory, ensure_schema
from musicseed.sonic import SonicVectors, sonic_vectors_from_rows


@dataclass
class MusicSeedContext:
    """A resolved config plus the lazily-created database and sonic resources.

    The session factory and sonic vectors are built on first use and cached on
    the instance, so a context is cheap to create and safe to reuse across
    many service calls. It is intentionally not frozen: the lazily-populated
    fields are implementation details, not part of its identity.
    """

    config: Config

    _engine: Engine | None = field(default=None, init=False, repr=False)
    _session_factory: sessionmaker | None = field(default=None, init=False, repr=False)
    _sonic_cache: tuple[int, SonicVectors] | None = field(default=None, init=False, repr=False)

    @property
    def engine(self) -> Engine:
        """The SQLite engine for this context's database (created on first use)."""
        if self._engine is None:
            self._engine = create_engine_for_url(self.config.database.url)
        return self._engine

    @property
    def session_factory(self) -> sessionmaker:
        """A ``sessionmaker`` bound to this context's engine."""
        if self._session_factory is None:
            self._session_factory = create_session_factory(self.engine)
        return self._session_factory

    @contextmanager
    def session(self) -> Generator[Session, None, None]:
        """Open a database session with commit/rollback/close semantics.

        Mirrors ``musicseed.db.session.get_session`` but is bound to this
        context's engine rather than the process-global default.
        """
        session = self.session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    @property
    def sonic_vectors(self) -> SonicVectors:
        """Plex sonic vectors persisted in this context's database.

        Loaded from the local ``track_vectors`` table and cached until the
        persisted generation changes, including imports by another process.
        Returns an empty ``SonicVectors`` when none are stored.
        """
        from musicseed.db.models import RuntimeState

        cached = self._sonic_cache
        if cached is None:
            ensure_schema(self)
        with self.session() as session:
            generation = session.get(RuntimeState, "sonic_generation")
            revision = generation.value if generation else 0
        if cached is None or cached[0] != revision:
            # Publish revision and matrix together, including concurrent API reads.
            cached = (revision, self._load_sonic_vectors())
            self._sonic_cache = cached
        return cached[1]

    def _load_sonic_vectors(self) -> SonicVectors:
        from sqlalchemy import case, select

        from musicseed.db.models import TrackVector

        # Additive-create the track_vectors table if this database predates it;
        # this is the single choke point for sonic-vector reads, so it must be
        # safe on a pre-MUS-83 database as well as a fresh one.
        ensure_schema(self)
        with self.session() as session:
            rows = session.execute(
                select(
                    TrackVector.plex_id,
                    TrackVector.vector_blob,
                    case(
                        (TrackVector.vector_blob.is_(None), TrackVector.vector),
                        else_=None,
                    ),
                )
            ).all()
        return sonic_vectors_from_rows(rows)

    def reset_sonic_vectors(self) -> None:
        """Drop this context's cached vectors so the next access reloads them."""
        self._sonic_cache = None


# The default context used by the legacy module-level convenience functions
# (config.get_config, db.session.get_session, sonic.get_sonic_vectors).
_default_context: MusicSeedContext | None = None
_bound_context: ContextVar[MusicSeedContext | None] = ContextVar("musicseed_context", default=None)


def get_bound_context() -> MusicSeedContext | None:
    """An operation's context, if explicitly bound (never constructs globals)."""
    return _bound_context.get()


@contextmanager
def use_context(context: MusicSeedContext):
    """Bind legacy helpers and callbacks to one operation, including in worker threads."""
    token = _bound_context.set(context)
    try:
        yield context
    finally:
        _bound_context.reset(token)


def get_context() -> MusicSeedContext:
    """Return the default context, building it from the global config on first use."""
    global _default_context
    bound = get_bound_context()
    if bound is not None:
        return bound
    if _default_context is None:
        _default_context = MusicSeedContext(get_config())
    return _default_context


def set_context(context: MusicSeedContext) -> None:
    """Install ``context`` as the default context for the process."""
    global _default_context
    _default_context = context


def reset_context() -> None:
    """Drop the default context so the next access rebuilds it from current config."""
    global _default_context
    _default_context = None
