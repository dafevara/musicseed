// ── Discovery ──────────────────────────────

export interface CheckCandidate {
  path: string;
  source: string;
  reason?: string;
  detail?: string | null;
}

export interface CheckResult {
  ok: boolean;
  reason: string;
  path: string;
  source: string;
  detail: string | null;
  selected: { path: string; source: string } | null;
  candidates: CheckCandidate[];
  exists: boolean;
  creatable: boolean;
}

export interface PlexServerCheck {
  ok: boolean;
  url: string;
  source: string;
  server_version: string | null;
  library: string | null;
  token_configured: boolean;
  token_source: string;
  reason: string | null;
  detail: string | null;
}

export interface DiscoveredPlexServer {
  name: string;
  host: string;
  port: number;
  product: string;
  version: string | null;
  machine_identifier: string | null;
  scheme: string;
  /** Result of probing this address from the API host; null when not probed. */
  reachable: boolean | null;
}

export interface SpotifyCredentialsCheck {
  configured: boolean;
  client_id_set: boolean;
  client_secret_set: boolean;
}

export interface ListenBrainzTokenCheck {
  configured: boolean;
}

export interface EnrichmentDiscovery {
  spotify: SpotifyCredentialsCheck;
  listenbrainz: ListenBrainzTokenCheck;
}

export interface FirstRunStatus {
  no_config: boolean;
  db_missing: boolean;
  library_empty: boolean;
  import_incomplete?: boolean;
  is_first_run: boolean;
  reasons: string[];
}

export interface CountCompare {
  plex: number;
  local: number;
}

export interface ImportCoverage {
  artists: CountCompare;
  albums: CountCompare;
  tracks: CountCompare;
  ever_succeeded: boolean;
  verified?: boolean;
}

export interface SonicVectorsDiscovery {
  imported_count: number;
}

export interface DiscoveryResult {
  can_import: boolean;
  can_recommend: boolean;
  can_write_playlists: boolean;
  musicseed_db: CheckResult;
  plex_library_db: CheckResult;
  plex_blobs_db: CheckResult;
  sonic_vectors: SonicVectorsDiscovery;
  plex_server: PlexServerCheck;
  enrichers: EnrichmentDiscovery;
  first_run: FirstRunStatus;
  missing_inputs: string[];
}

export interface DiscoveryResponse {
  ready: boolean;
  result: DiscoveryResult;
}

export interface PlexServersResponse {
  servers: DiscoveredPlexServer[];
}

// ── Plex sign-in (plex.tv PIN flow) ────────

export interface PlexLinkStart {
  pin_id: number;
  code: string;
  handoff: "forward" | "link";
  auth_url: string;
  link_url: string;
  expires_in: number;
}

export interface PlexAccount {
  id: number | null;
  username: string | null;
  title: string | null;
  email: string | null;
}

export interface PlexLinkResult {
  linked: boolean;
  pending: boolean;
  expired: boolean;
  token_saved: boolean;
  url_saved: string | null;
  account: PlexAccount | null;
  servers: DiscoveredPlexServer[];
}

export interface PlexAccountResponse {
  linked: boolean;
  account: PlexAccount | null;
}

// ── Dashboard ──────────────────────────────

export interface EnrichmentCoverage {
  tracks_with_spotify: number;
  tracks_with_listenbrainz: number;
  tracks_with_sonic: number;
  spotify_attempted: number;
  listenbrainz_attempted: number;
}

export interface LibrarySnapshot {
  track_count: number;
  album_count: number;
  artist_count: number;
  play_count: number;
  enrichment: EnrichmentCoverage;
  import_coverage?: ImportCoverage | null;
}

export interface LibraryStatus {
  track_count: number;
  album_count?: number;
  artist_count?: number;
  import_coverage?: ImportCoverage | null;
}

export interface JobPhaseProgress {
  current: number;
  total: number;
}

export interface JobSummary {
  id: number;
  kind: string;
  state: string;
  checkpoint: string | null;
  progress_current: number;
  progress_total: number;
  progress_phases?: Record<string, JobPhaseProgress> | null;
  error_summary: string | null;
  result_summary: string | null;
  created_at: string | null;
  updated_at: string | null;
  started_at: string | null;
  completed_at: string | null;
}

export interface DashboardSnapshot {
  library: LibrarySnapshot;
  discovery: {
    plex_server: PlexServerCheck;
  };
  active_jobs: JobSummary[];
  recent_jobs: JobSummary[];
  last_sync: JobSummary | null;
}

// ── Recommend ──────────────────────────────

export interface TypeaheadTrack {
  id: number;
  title: string;
  artist: string | null;
  album: string | null;
  year: number | null;
}

export interface ScoreBreakdown {
  total: number;
  sonic: number;
  popularity: number;
  style: number;
  genre: number;
  era: number;
  novelty: number;
  availability?: Record<string,
    "observed" | "neutral_missing" | "not_applicable" | "missing" | "mixed" | "unknown">;
}

export interface RecommendationItem {
  track_id: number;
  title: string;
  artist: string | null;
  album?: string | null;
  year?: number | null;
  popularity?: number | null;
  plex_id?: number | null;
  sources?: string[];
  score: ScoreBreakdown;
}

export interface RecommendResponse {
  seed_track_ids: number[];
  method?: RecommendMethod;
  recommendations: RecommendationItem[];
  sonic_coverage?: { candidates: number; with_vector: number };
  weights?: Record<string, number>;
}

export interface PlexPlaylist {
  name: string;
  rating_key: string;
  track_count: number;
}

export type PopulateMethod = "average" | "frequency";

export type RecommendMethod = "average" | "frequency";

// ── Artist Mix ─────────────────────────────

export interface TypeaheadArtist {
  id: number;
  name: string;
  track_count: number;
}

export interface ArtistMixScore {
  total: number;
  popularity: number;
  sonic: number;
  affinity: number;
  play_count: number;
  availability?: Record<
    string,
    "observed" | "neutral_missing" | "not_applicable" | "missing" | "mixed" | "unknown"
  >;
}

export interface ArtistMixArtistSummary {
  id: number;
  name: string;
  total_tracks: number;
  selected_tracks: number;
  with_popularity: number;
  with_sonic: number;
}

export interface ArtistMixTrack {
  track_id: number;
  artist_id: number;
  artist_rank: number;
  title: string;
  artist: string | null;
  album?: string | null;
  year?: number | null;
  popularity?: number | null;
  plex_id?: number | null;
  score: ArtistMixScore;
}

export interface ArtistMixResponse {
  artists: ArtistMixArtistSummary[];
  tracks_per_artist: number;
  sonic_coverage?: { candidates: number; with_vector: number };
  tracks: ArtistMixTrack[];
}

export interface PopulatePreview {
  playlist_id: string;
  playlist_name: string;
  playlist_track_count: number;
  matched_track_count: number;
  method?: PopulateMethod;
  weights?: Record<string, number>;
  recommendations: RecommendationItem[];
}
