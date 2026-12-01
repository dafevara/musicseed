"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { api } from "@/lib/api";
import { useSetupGate } from "@/lib/use-setup-gate";
import type {
  ArtistMixArtistSummary,
  ArtistMixResponse,
  ArtistMixScore,
  ArtistMixTrack,
  PlexPlaylist,
  TypeaheadArtist,
} from "@/lib/types";
import { ArtistTypeahead } from "@/components/artist-typeahead";
import { PageHeader } from "@/components/page-header";

const DEFAULT_PER_ARTIST = 25;

function mixScoreTooltip(score: ArtistMixScore, artistRank: number): string {
  const avail = score.availability ?? {};
  const popLine =
    avail.popularity === "observed"
      ? `popularity ${Math.round(score.popularity * 100)}% — observed`
      : "popularity — missing (using personal plays fallback)";
  const sonicLine =
    avail.sonic === "observed"
      ? `sonic cohesion ${Math.round(score.sonic * 100)}% — fit with other artists`
      : avail.sonic === "not_applicable"
        ? "sonic cohesion — n/a (add 2+ artists)"
        : "sonic cohesion — missing vector";
  const playsLine = `personal plays: ${score.play_count}`;
  return `${popLine}\n${sonicLine}\n${playsLine}\nartist rank: #${artistRank}`;
}

export default function ArtistMixPage() {
  const [selectedArtists, setSelectedArtists] = useState<TypeaheadArtist[]>([]);
  const [artistIds, setArtistIds] = useState<number[]>([]);
  const [tracksPerArtist, setTracksPerArtist] = useState(DEFAULT_PER_ARTIST);

  const [summaries, setSummaries] = useState<ArtistMixArtistSummary[]>([]);
  const [tracks, setTracks] = useState<ArtistMixTrack[]>([]);
  const [sonicCoverage, setSonicCoverage] = useState<{
    candidates: number;
    with_vector: number;
  } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const requestSeq = useRef(0);

  // Save-to-Plex state
  const [playlists, setPlaylists] = useState<PlexPlaylist[]>([]);
  const [playlistName, setPlaylistName] = useState("");
  const [appendTarget, setAppendTarget] = useState("");
  const [creating, setCreating] = useState(false);
  const [appending, setAppending] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saveNotice, setSaveNotice] = useState<string | null>(null);

  const gate = useSetupGate();

  const loadPlaylists = useCallback(() => {
    api
      .get<PlexPlaylist[]>("/playlists")
      .then(setPlaylists)
      .catch(() => {});
  }, []);

  useEffect(() => {
    loadPlaylists();
  }, [loadPlaylists]);

  const addArtist = useCallback(
    (artist: TypeaheadArtist) => {
      if (artistIds.includes(artist.id)) return;
      setSelectedArtists((prev) => [...prev, artist]);
      setArtistIds((prev) => [...prev, artist.id]);
    },
    [artistIds],
  );

  const removeArtist = useCallback((id: number) => {
    setSelectedArtists((prev) => prev.filter((a) => a.id !== id));
    setArtistIds((prev) => prev.filter((aid) => aid !== id));
  }, []);

  useEffect(() => {
    if (artistIds.length === 0) {
      requestSeq.current += 1;
      setSummaries([]);
      setTracks([]);
      setSonicCoverage(null);
      setError(null);
      setLoading(false);
      return;
    }

    const seq = ++requestSeq.current;
    const timer = setTimeout(async () => {
      setLoading(true);
      try {
        const data = await api.post<ArtistMixResponse>("/artist-mix", {
          artist_ids: artistIds.join(","),
          tracks_per_artist: tracksPerArtist,
        });
        if (seq !== requestSeq.current) return;
        setSummaries(data.artists);
        setTracks(data.tracks);
        setSonicCoverage(data.sonic_coverage ?? null);
        setError(null);
        setSaveError(null);
        setSaveNotice(null);
      } catch (e) {
        if (seq !== requestSeq.current) return;
        setError(String(e).replace("Error: ", ""));
        setSummaries([]);
        setTracks([]);
        setSonicCoverage(null);
      } finally {
        if (seq === requestSeq.current) setLoading(false);
      }
    }, 250);

    return () => clearTimeout(timer);
  }, [artistIds, tracksPerArtist]);

  function removeTrack(trackId: number) {
    setTracks((prev) => prev.filter((t) => t.track_id !== trackId));
    setSaveError(null);
    setSaveNotice(null);
  }

  async function handleCreatePlaylist() {
    if (!playlistName.trim() || tracks.length === 0) return;
    setCreating(true);
    setSaveError(null);
    setSaveNotice(null);
    try {
      const result = await api.post<{ name: string; track_count: number }>(
        "/artist-mix/create",
        {
          name: playlistName.trim(),
          track_ids: tracks.map((t) => t.track_id).join(","),
        },
      );
      setSaveNotice(
        `Created “${result.name}” with ${result.track_count} track${result.track_count === 1 ? "" : "s"}.`,
      );
      setPlaylistName("");
      loadPlaylists();
    } catch (e) {
      setSaveError(String(e).replace("Error: ", ""));
    } finally {
      setCreating(false);
    }
  }

  async function handleAppendToPlaylist() {
    if (!appendTarget || tracks.length === 0) return;
    setAppending(true);
    setSaveError(null);
    setSaveNotice(null);
    try {
      const result = await api.post<{ playlist_name: string; added_count: number }>(
        `/playlists/${encodeURIComponent(appendTarget)}/populate`,
        { track_ids: tracks.map((t) => t.track_id).join(",") },
      );
      setSaveNotice(`Added ${result.added_count} tracks to “${result.playlist_name}”.`);
      setAppendTarget("");
      loadPlaylists();
    } catch (e) {
      setSaveError(String(e).replace("Error: ", ""));
    } finally {
      setAppending(false);
    }
  }

  if (gate !== "ready") {
    return (
      <div className="panel">
        <p className="muted">Loading…</p>
      </div>
    );
  }

  const targetTotal = artistIds.length * tracksPerArtist;
  const summaryById = new Map(summaries.map((artist) => [artist.id, artist]));

  return (
    <>
      <PageHeader
        eyebrow="Curate"
        title="Artist Mix"
        description="Pick artists and build a smart mix of their top tracks — blending popularity, cross-artist sonic cohesion, your listening history, and album spread."
      />

      {/* Step 1 — artists and per-artist count */}
      <section className="panel">
        <div className="flex items-center gap-2.5 mb-2">
          <span className="step-badge">1</span>
          <h2 className="mt-0 mb-0 text-lg font-semibold">Pick your artists</h2>
        </div>
        <p className="muted text-sm">
          Each artist contributes up to {tracksPerArtist} top tracks
          {artistIds.length > 0 ? ` (up to ${targetTotal} tracks total)` : ""}.
        </p>

        <ArtistTypeahead selectedIds={artistIds} onSelect={addArtist} />

        {selectedArtists.length > 0 && (
          <ul className="list-none m-0 p-0 mb-4 flex flex-wrap gap-2">
            {selectedArtists.map((artist) => (
              <li
                key={artist.id}
                className="inline-flex items-center gap-1.5 pl-2.5 pr-1 py-1 rounded-full text-sm bg-[var(--border)] text-[var(--fg)] max-w-xs"
              >
                <span className="truncate">
                  <strong>{artist.name}</strong>
                  <span className="text-[var(--muted)]"> ({artist.track_count})</span>
                </span>
                <button
                  type="button"
                  onClick={() => removeArtist(artist.id)}
                  className="inline-flex items-center justify-center w-5 h-5 border-none rounded-full text-sm cursor-pointer bg-transparent text-[var(--muted)] hover:bg-[var(--status-problem)] hover:text-white shrink-0"
                  title={`Remove ${artist.name}`}
                  aria-label={`Remove ${artist.name}`}
                >
                  ×
                </button>
              </li>
            ))}
          </ul>
        )}

        <div className="flex flex-wrap items-end gap-4">
          <label className="grid gap-0.5 text-sm text-[var(--muted)]">
            Tracks per artist
            <input
              type="number"
              value={tracksPerArtist}
              onChange={(e) => {
                const parsed = Number(e.target.value);
                if (Number.isFinite(parsed) && parsed >= 1) {
                  setTracksPerArtist(Math.min(200, Math.floor(parsed)));
                }
              }}
              min={1}
              max={200}
              className="w-24"
            />
          </label>
          {tracksPerArtist !== DEFAULT_PER_ARTIST && (
            <button
              type="button"
              className="btn btn-secondary text-xs"
              onClick={() => setTracksPerArtist(DEFAULT_PER_ARTIST)}
            >
              Reset to {DEFAULT_PER_ARTIST}
            </button>
          )}
        </div>
      </section>

      {error && <div className="flash flash-error">{error}</div>}

      {!artistIds.length && !error && (
        <p className="muted">Add one or more artists above to preview an artist mix.</p>
      )}

      {loading && artistIds.length > 0 && <p className="muted">Building your mix&hellip;</p>}

      {!loading &&
        artistIds.length > 1 &&
        sonicCoverage &&
        sonicCoverage.with_vector === 0 && (
          <div className="flash flash-warn">
            No tracks from these artists have local sonic vectors yet, so tracks are ranked by
            popularity, personal plays, and album spread. Import Plex sonic vectors from Library to
            add cross-artist sonic cohesion.
          </div>
        )}

      {/* Step 2 — review mix */}
      {!loading && tracks.length > 0 && (
        <section className="panel">
          <div className="flex items-center gap-2.5 mb-2">
            <span className="step-badge">2</span>
            <h2 className="mt-0 mb-0 text-lg font-semibold">Review your mix</h2>
            <span className="badge badge-running">{tracks.length}</span>
          </div>
          <p className="muted text-sm mb-3">
            {tracks.length} track{tracks.length === 1 ? "" : "s"} across {summaries.length} artist
            {summaries.length === 1 ? "" : "s"} — click × on a track to drop it before saving.
          </p>

          {summaries.length > 0 && (
            <div className="flex flex-wrap gap-2 mb-4">
              {summaries.map((artist) => (
                <span key={artist.id} className="badge">
                  {artist.name}: {artist.selected_tracks}/{artist.total_tracks}
                </span>
              ))}
            </div>
          )}

          <ol className="list-none m-0 p-0 grid gap-2">
            {tracks.map((item, index) => {
              const pct = Math.round(item.score.total * 100);
              const meta = [
                item.album,
                item.year,
                item.popularity != null ? `Popularity ${Math.round(item.popularity)}` : null,
                item.score.play_count > 0
                  ? `${item.score.play_count} play${item.score.play_count === 1 ? "" : "s"}`
                  : null,
              ].filter(Boolean);
              const avail = item.score.availability ?? {};
              const artistHasPop = (summaryById.get(item.artist_id)?.with_popularity ?? 0) > 0;
              const popShare = artistHasPop ? 0.65 * item.score.popularity : 0;
              const sonicShare = avail.sonic === "observed" ? 0.2 * item.score.sonic : 0;
              const affShare =
                avail.affinity === "observed"
                  ? (artistHasPop ? 0.15 : 0.65) * item.score.affinity
                  : 0;
              const shareTotal = popShare + sonicShare + affShare;

              return (
                <li key={item.track_id} className="result-card flex items-start gap-3">
                  <span className="result-rank" aria-hidden>
                    {String(index + 1).padStart(2, "0")}
                  </span>
                  <div className="min-w-0 flex-1">
                    <p className="m-0 text-sm truncate">
                      <span className="font-semibold">{item.title}</span>
                      <span className="text-[var(--muted)]">
                        {" "}
                        — {item.artist || "Unknown Artist"}
                      </span>
                    </p>
                    {meta.length > 0 && (
                      <p className="m-0 text-xs text-[var(--muted)] truncate">
                        {meta.join(" · ")}
                      </p>
                    )}
                    {shareTotal > 0 && (
                      <div
                        className="signal-track"
                        title={mixScoreTooltip(item.score, item.artist_rank)}
                      >
                        {popShare > 0 && (
                          <span
                            className="signal-segment"
                            style={{
                              width: `${((popShare / shareTotal) * 100).toFixed(2)}%`,
                              background: "#60a5fa",
                            }}
                          />
                        )}
                        {sonicShare > 0 && (
                          <span
                            className="signal-segment"
                            style={{
                              width: `${((sonicShare / shareTotal) * 100).toFixed(2)}%`,
                              background: "#f2b632",
                            }}
                          />
                        )}
                        {affShare > 0 && (
                          <span
                            className="signal-segment"
                            style={{
                              width: `${((affShare / shareTotal) * 100).toFixed(2)}%`,
                              background: "#34d399",
                            }}
                          />
                        )}
                      </div>
                    )}
                  </div>
                  <div className="shrink-0 text-right">
                    <div className="result-score">
                      {pct}
                      <span className="result-score-unit">%</span>
                    </div>
                    <div className="result-score-caption">mix fit</div>
                  </div>
                  <button
                    type="button"
                    className="activity-delete self-start"
                    title="Remove from mix"
                    aria-label={`Remove ${item.title}`}
                    onClick={() => removeTrack(item.track_id)}
                  >
                    ×
                  </button>
                </li>
              );
            })}
          </ol>
        </section>
      )}

      {/* Step 3 — save to Plex */}
      {!loading && tracks.length > 0 && (
        <section className="panel">
          <div className="flex items-center gap-2.5 mb-2">
            <span className="step-badge">3</span>
            <h2 className="mt-0 mb-0 text-lg font-semibold">Save to Plex</h2>
          </div>
          <p className="muted text-sm mb-4">
            Save these {tracks.length} tracks as a new Plex playlist or append them to an existing
            one.
          </p>

          {saveNotice && (
            <div className="flash flash-ok">
              {saveNotice}{" "}
              <Link href="/playlists" className="underline">
                View playlists
              </Link>
            </div>
          )}
          {saveError && <div className="flash flash-error">{saveError}</div>}

          <div className="grid gap-3 lg:grid-cols-2">
            <div className="p-3 border border-[var(--border)] rounded-lg bg-[var(--bg)]">
              <p className="text-sm font-semibold mb-2">Create a new playlist</p>
              <p className="muted text-xs mb-3">
                Creates a playlist with the {tracks.length} track
                {tracks.length === 1 ? "" : "s"} shown above.
              </p>
              <input
                type="text"
                value={playlistName}
                onChange={(e) => setPlaylistName(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void handleCreatePlaylist();
                }}
                placeholder="Playlist name, e.g. Late Night Artist Mix"
                aria-label="New playlist name"
                className="w-full mb-2"
              />
              <button
                type="button"
                className="btn btn-primary w-full"
                onClick={() => void handleCreatePlaylist()}
                disabled={creating || !playlistName.trim()}
              >
                {creating ? "Creating…" : "Create a new playlist"}
              </button>
            </div>

            <div className="p-3 border border-[var(--border)] rounded-lg bg-[var(--bg)]">
              <p className="text-sm font-semibold mb-2">Append to playlist</p>
              <p className="muted text-xs mb-3">
                Adds these {tracks.length} track{tracks.length === 1 ? "" : "s"} to an existing
                Plex playlist.
              </p>
              {playlists.length === 0 ? (
                <p className="muted text-xs m-0">
                  No Plex playlists found — create a new one first.
                </p>
              ) : (
                <>
                  <select
                    value={appendTarget}
                    onChange={(e) => setAppendTarget(e.target.value)}
                    aria-label="Existing playlist"
                    className="w-full mb-2"
                  >
                    <option value="">Choose a playlist…</option>
                    {playlists.map((p) => (
                      <option key={p.rating_key} value={p.rating_key}>
                        {p.name} ({p.track_count} track{p.track_count === 1 ? "" : "s"})
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    className="btn btn-secondary w-full"
                    onClick={() => void handleAppendToPlaylist()}
                    disabled={appending || !appendTarget}
                  >
                    {appending ? "Appending…" : "Append to playlist"}
                  </button>
                </>
              )}
            </div>
          </div>
        </section>
      )}
    </>
  );
}
