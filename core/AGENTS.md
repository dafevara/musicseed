# musicseed-core — Agent Guide

`core/` is the reusable library that holds **all** of MusicSeed's logic: Plex import, metadata
enrichment, the recommender, database access, and configuration. It has no
user interface. Every app surface (the `cli/`, `api/`, `web/`, and future `mcp/`) depends on
this package and drives it through the `services/` layer.

Read the root `AGENTS.md` first for product context, monorepo layout, and repo-wide safety rules.
This file covers the core library only.

## Identity

- Distribution name: `musicseed-core`. **Import name: `musicseed`** (e.g. `from musicseed.services
  import recommend`). Distribution and import names differ on purpose — keep the import name.
- Library only: **no `[project.scripts]`**, no Typer/Rich CLI command flow. Progress output uses
  `rich` (see below), but there is no console command here.
- Own `pyproject.toml` + `uv.lock` + `.venv`. Run `uv` commands from inside `core/`.

## Architecture: the `services/` seam

`services/` is the **surface-agnostic application layer** — this is the public API of core, and the
only layer app surfaces should call. Each service function:

- resolves its runtime context — an optional ``context: MusicSeedContext`` kwarg defaulting
  to the default context — and opens/closes a DB session via ``context.session()``. The
  legacy ``get_session()`` / ``get_config()`` / ``get_sonic_vectors()`` conveniences remain
  as thin wrappers over the operation-bound context (or process default),
- accepts plain kwargs (plus a `recommender.scoring.Weights` object where relevant),
- returns a **Pydantic result model**, and
- raises typed exceptions (`NotFoundError`, `ConfigurationError`, `clients.plex_api.PlexAPIError`)
  that a surface maps to its own error convention.

Service entry points:

- `services/library.py`: `initialize_database`, `optimize_database`, `import_library`,
  `get_status`, `get_import_coverage` (Plex vs local artist/album/track counts).
- `services/discovery.py`: `discover` — read-only local environment probe (MusicSeed DB path,
  Plex library/blobs DB candidates — local, or fetched over SSH via `plex_db_ssh` — plus
  Plex server reachability/auth/library). Returns frozen
  Pydantic models with machine-readable `Reason` codes; expected failures are data, not
  exceptions. Accepts per-call overrides (never mutates global config) and never includes the
  Plex token in results. `read_plex_token` reads a token from the local Plex install
  (`Preferences.xml` → `PlexOnlineToken`, falling back to `.LocalAdminToken`); `discover` uses
  it when no token is configured and reports `plex_server.token_source`. Also reports
  `enrichers` (Spotify credential and ListenBrainz token presence), `sonic_vectors` (count of
  locally imported vectors), `missing_inputs` (machine-readable keys like `plex_token`,
  `enrichment_credentials`, `plex_unreachable`, `db_location`), and a derived `first_run`
  status (`no_config` / `db_missing` / `library_empty` / `import_incomplete`). Coverage uses
  read-only queries and the same effective overrides, never migrations. Prefer `can_import`,
  `can_recommend`, and `can_write_playlists` over the legacy all-checks `ready` summary.
  Missing blobs do not block metadata import or local recommendations.
- `services/plex_discovery.py`: `discover_plex_servers` — passive, read-only Plex discovery.
  Local network via GDM multicast (`239.0.0.250:32414`) + SSDP fallback
  (`239.255.255.250:1900`, stdlib `socket` only), plus — when a Plex token is supplied —
  cross-subnet discovery via `plex.tv/api/resources` (httpx). Returns
  `list[DiscoveredPlexServer]` deduplicated by address (empty when nothing responds, never
  raises). A separate, opt-in probe — not part of `discovery.discover()`. The first-run
  wizard consumes it.
  - **Every usable connection is listed, not just Plex's preferred one, and `verify=True`
    probes them.** A server advertises its own interfaces, so the address Plex ranks best (its
    192.168.x LAN address) is routinely unreachable from the machine running MusicSeed, while the
    VPN/CGNAT address it ranks last is the one that works. `verify_servers` probes `/identity`
    in parallel, sets `reachable`, and sorts answerers first; the wizard's picker uses it so a
    wrong-but-plausible address can't be picked silently. Relay connections, `.0`/`.255` network
    addresses, and Docker bridge addresses are still filtered out.
- `services/plex_link.py`: `start_plex_link`, `poll_plex_link`, `wait_for_plex_link`,
  `fetch_account`, `get_plex_account`, `unlink_plex`, `require_plex_token`, plus
  `PlexLinkError`. Implements plex.tv's PIN device-linking flow so surfaces can offer
  "sign in with Plex" instead of a pasted token: `forward` (strong PIN → `app.plex.tv/auth`,
  with an optional `forwardUrl`) and `link` (short PIN → `plex.tv/link`). Generates and persists
  `plex.client_identifier` once, validates the retrieved token against `GET /api/v2/user`
  *before* writing anything, and saves the token (plus a server URL when the account has exactly
  one server and the configured URL is unset or still the default) through `save_config`. The URL
  is only taken from a connection that answered a reachability probe, so a fresh sign-in never
  leaves MusicSeed pointed at an address that only works on Plex's own network. This is
  the write path that makes one credential store serve the web UI, CLI, and MCP. Use
  `require_plex_token(config)` from Plex write paths instead of checking `plex.token` directly —
  it re-reads the config file so a long-running MCP/CLI process sees a link completed elsewhere,
  and raises the user-facing guidance (no raw config keys) when Plex isn't linked.
- `services/enrichment.py`: `enrich_tracks` (**calls `asyncio.run()` internally — never call it
  from inside a running event loop; offload to a thread**).
- `services/evaluation.py`: `evaluate_recommendations` — deterministic synthetic fixtures,
  production/baseline/exhaustive comparisons, and JSON-safe metrics. Disposable databases only;
  no owner context or network. Run `scripts/evaluate_recommendations.py` from the core environment;
  see `docs/resolvers/recommendation-evaluation.md`. Safety passes are not listening-quality proof.
- `services/recommend.py`: `get_recommendations`, `create_playlist` (generate-and-write).
- `services/artist_mix.py`: `get_artist_mix` — smart multi-artist mix selecting up to
  `tracks_per_artist` (default 25) top tracks per artist using popularity, cross-artist sonic
  cohesion, personal play-count fallback/affinity, interlude filtering, and soft album spread.
- `services/typeahead.py`: `search_tracks`, `search_artists` — autocomplete lookups.
- `services/playlist_tracks.py`: `create_playlist_from_tracks` writes approved IDs in order
  without recommending again; validates the entire selection before any Plex write.
- `services/populate.py`: `list_plex_playlists`, `get_populate_recommendations`,
  `populate_playlist` — keyed by Plex playlist `rating_key`, not title.
- `services/preview_jobs.py`: `start_preview`, `get_preview_result` — background playlist
  previews with idempotent submission, scan progress, cooperative cancellation, and persisted
  JSON results. Both average and frequency use the existing synchronous scoring pipeline.
- `services/plex_analysis.py`: `get_sonic_status`, `probe_sonic_trigger`,
  `probe_butler_trigger`, `refresh_album`, `refresh_sonic_analysis` — inspect Plex sonic
  analysis coverage over the HTTP API (`musicAnalysisVersion`) and trigger it on demand via
  `POST /butler/MusicAnalysis` (proven to work; per-item `analyze` does NOT trigger sonic
  analysis). The Butler task always processes Plex's whole pending backlog; date windows only
  scope watching/reporting.
- `services/sonic_vectors.py`: `import_plex_sonic` — reads the Plex blobs DB once and upserts
  vectors into the local `track_vectors` table in committed batches of 500 (idempotent).
  Progress/cancellation run between transactions; each batch increments a persisted generation.
- `services/jobs.py`: one persisted writer claim per SQLite database, shared by API workers and
  synchronous import/enrichment services. Worker config is deep-copied and bound through
  `use_context` so work, callbacks, cancellation and job writes cannot switch databases.
  `pending`, `running`, and `cancel_requested` all reserve the writer. Dead-owner rows become
  `interrupted`; terminal results from targets are deferred until the target returns.
  Playlist preview jobs reserve a separate slot (one per database), permitting one calculation
  alongside a writer. Completed result payloads are deferred ORM fields, excluded from polling.
- `services/import_state.py`: source/library-specific completion and phase checkpoints,
  independent of deletable job history. Matching aggregate counts alone do not verify an import.

## Code Map

- `config.py`: Pydantic YAML config + `${ENV}`/`~` expansion. `get_config()`/`set_config()`/
  `load_config()`/`get_config_path()` global singleton (the resolved-config source for the
  default context; `set_config` also resets that context). `get_config_path()` returns the
  resolved config file path (or `None` when no file was found) — discovery uses it for the
  `no_config` first-run signal. `plex.db_ssh_target` (optional) is an scp-style SSH target for
  a remote Plex host; when set it takes precedence over the local `db_path`. This is the CLI's config
  mechanism; future apps may populate the same `Config` from `.env` instead.
- `context.py`: `MusicSeedContext` bundles a resolved `Config` with a lazily-created SQLite
  engine/session factory and a lazily-loaded `SonicVectors` cache backed by the local
  `track_vectors` table. `get_context()`/`set_context()`/`reset_context()` manage the
  process-default context. `use_context` binds legacy helpers within one operation. Services
  take an optional ``context`` kwarg. Cached vectors check `runtime_state.sonic_generation`
  before reuse, so imports by another context/process invalidate the cache without a restart.
- `exceptions.py`: `MusicSeedError` (base), `ConfigurationError`, `NotFoundError`.
- `logging_config.py`: `setup_logging`/`get_logger`. Default log dir is
  `~/.local/share/musicseed/logs/` (or `$XDG_DATA_HOME/musicseed/logs`). Pass `log_dir` to
  override.
- `db/models.py`: SQLAlchemy 2.0 ORM (Artist, Album, Track, tag tables, play history, stats,
  playlists, jobs). `TrackVector` persists Plex sonic vectors locally (MUS-83), keyed by
  `plex_id`. `ImportState` stores source-specific import provenance; `RuntimeState` stores
  the vector-cache generation. These are additive tables, not a new migration framework.
- `db/session.py`: pure `create_engine_for_url` (SQLite, sets `journal_mode=WAL` +
  `foreign_keys=ON` on connect) and `create_session_factory` (`expire_on_commit=False`);
  `get_engine`/`get_session_factory`/`get_session` are thin wrappers over the default context.
  `init_db` (creates the DB file's parent dir), `ensure_schema` (additive migrations via
  `PRAGMA table_info`), and `create_indexes` accept an optional ``context``. `reset_engine`
  drops the whole default context (engine + sonic cache) — kept as a test/config-change hook.
- `importers/plex.py`: Plex SQLite metadata import. Track years fall back to the album year when
  Plex doesn't set one on the track row.
- `plex_db_source.py`: `resolve_plex_dbs(config, refresh=..., on_progress=...)` returns local
  files or stable SSH snapshot generations under `~/.cache/musicseed/plex-dbs/snapshots-v1/`. The
  remote `_plex_snapshot.py` helper uses Python's SQLite backup API and streams standalone files;
  never copy live DB/WAL/SHM files. Validate staged generations before atomic publication,
  preserve previous readers, and verify known SSH host keys. Remote Python3/SQLite is required.
  Used by import/coverage/sonic-import; the recommendation runtime never calls it.
  - **Progress is part of the contract.** A refresh reports `(percent, 100, phase)` for
    `PREPARE_PHASE` (the host's backups — minutes of silence otherwise, so the helper emits
    `MUSICSEED_PROGRESS <done> <total>` bytes on stderr and the client drains it on a thread to
    avoid stalling the shared channel window) and for each `_DOWNLOAD_PHASES` entry (per-file
    transfer). `SNAPSHOT_PHASES` is exported so the API layer can pass these phase names through
    instead of prefixing them with "importing". Failures arrive as one `MUSICSEED_ERROR <code>`
    line mapped by `REMOTE_ERROR_HINTS`; raw stderr is never echoed to a surface.
    - Gotcha: `exec_command` opens stdout/stderr in text mode (`makefile_stderr("r")`), so
      `readline()` returns `str` while `read()` returns `bytes`. Always go through
      `_stderr_lines` (which handles both and ends on `""` *or* `b""`) — iterating with a bytes
      sentinel never terminates on a text stream. The drain loop also logs and skips unparsable
      lines rather than dying: an undrained buffer blocks the transfer on the channel window.
  - Targets are normalized by `parse_ssh_target`: a pasted database *file* path means its
    directory, and quotes/escapes/trailing slashes/`~` are tolerated so an `scp` line can be
    pasted as-is (all spellings share one cache identity).
- `enrichers/`: ListenBrainz and Spotify clients + the async enrichment pipeline. (The old
  MusicBrainz MBID→Spotify cross-reference client was removed; it was never wired in.)
- `sonic.py`: `load_sonic_vectors` reads Plex sonic-analysis vectors from the Plex blobs DB
  (used only by `import_plex_sonic`); `sonic_vectors_from_mapping` rebuilds the in-memory
  L2-normalized `SonicVectors` matrix (keyed by `plex_id`) from the local `track_vectors` table.
  `get_sonic_vectors()` / `reset_sonic_vectors()` are thin wrappers over the default context.
- `recommender/`: `scoring.py` (`Weights`, `ScoreBreakdown`, `SeedProfile`, shared `score_values`,
  deferred `explain_score`, `score_signals` and ORM adapter `calculate_score`);
  `retrieval.py` (`score_eligible_tracks`, `score_eligible_profiles`, `ConstrainedTopK`)
  streams eligible scalar facts and retains exact constrained top-k scores. `playlist.py`
  (`Recommendation`, `recommend_tracks`, `recommend_from_profile`, `resolve_seed_tracks`) loads
  ORM scoring metadata for seeds and artist/album relationships for final selections only;
  ID lookup lists are bounded. `populate.py`
  (`PopulateMethod = "average" | "frequency"`, `populate_playlist_recommendations`) reuses this
  pipeline. `candidates.py` / `build_candidate_pool` is an offline historical reference, not a
  production fallback. See `docs/resolvers/retrieval-decision.md` for measurements and limits.
- `clients/plex_api.py`: thin synchronous Plex HTTP client (httpx). Raises `PlexAPIError`;
  `check_connection()` is the non-raising probe used by discovery/setup flows.

## Particularities to respect

- **Service results are JSON-safe DTOs.** `ServiceTrack` contains scalar artist/album/year,
  popularity (0–100), and local/Plex IDs. `ServiceRecommendation` adds the score and copied
  candidate sources. Map ORM objects **inside** the producing session, using `services/schemas.py`;
  results must serialize after session closure and engine disposal. Only internal recommender
  `Recommendation` objects embed ORM tracks; never return them directly from services.
- **Explanations must survive aggregation.** Availability distinguishes observed, neutral-missing,
  missing candidate tags (historical zero score), not-applicable, mixed votes, and legacy unknown
  evidence. Frequency-populate averages numeric scores unchanged and aggregates these statuses.
- **Approved selections are not new recommendation requests.** CLI/API confirmation paths pass
  the displayed IDs to exact-selection writes. Missing/unmapped IDs reject the whole write;
  empty selections never trigger regeneration.
- **Retrieval is exact and deterministic.** Score all year-eligible non-seeds; no source budgets.
  Retain artist-constrained top-k using score, frequency vote count where relevant, then local ID.
  Normal/average sources say `eligible`; sonic coverage covers all eligible candidates before
  score/artist constraints. Frequency excludes the whole playlist before voting, reads candidate batches once,
  and scores each candidate against every distinct seed, so prefer average for large playlists. Component math is shared and unchanged.
- **Recommendation signals are exactly six**: sonic, popularity, style, genre, era, novelty. There
  is no "mood" signal (it was removed). `Weights`/`ScoreBreakdown` are frozen Pydantic models.
- **`rich` is a real core dependency** — the import/enrich pipelines render progress with it.
  Keep it in core deps even though it's UI-flavored.
- **Everything is synchronous** (sync SQLAlchemy + httpx), except the enrichment pipeline which is
  async internally and wrapped by `asyncio.run()` in the service.

## Dependencies

`rich`, `sqlalchemy>=2.0`, `pyyaml`, `httpx`, `numpy`, `pydantic>=2.0`; dev group: `pytest`.
After changing deps: `uv lock && uv sync`
in `core/`, then re-lock dependent Python apps (`cd ../cli && uv lock`, same for `api/`).

The database is a single SQLite file (`database.path` in config, default
`~/.local/share/musicseed/musicseed.db`). Postgres/pgvector were removed (see
`docs/musicseed-dependency-architecture.html`); `scripts/migrate_pg_to_sqlite.py` migrates an old
Postgres database one-shot.

## Verify (from `core/`)

```bash
uv run ruff check src tests
uv run pytest tests -q                 # offline unit tests (tmp files + mocked Plex HTTP)
python3 -m compileall -q src/musicseed
uv run python -c "import musicseed; from musicseed.services import library, enrichment, recommend, populate, discovery; print('ok')"
```

DB-touching work needs a configured `database.path`; `musicseed-cli init-db` creates the SQLite
file. No server or containers are involved.

## Change guidelines

- Keep `services/` surface-agnostic: no Typer, no `print` for user output, no HTTP framework
  imports. Return result models and raise typed exceptions; let surfaces format and map them.
- Schema changes: prefer additive migrations / `ensure_schema()`-style compatibility for this
  local project unless a real migration system is introduced intentionally.
- Recommendation changes: preserve explainability — update `ScoreBreakdown` and the resolver docs
  when adding or changing a signal.
- If you add a new service, expose it as a function returning a Pydantic model so every surface
  (cli, api, web) can adopt it without reaching into `recommender/`/`db/` directly.
