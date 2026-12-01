"use client";

import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import type { TypeaheadArtist } from "@/lib/types";

export function ArtistTypeahead({
  selectedIds,
  onSelect,
}: {
  selectedIds: number[];
  onSelect: (artist: TypeaheadArtist) => void;
}) {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<TypeaheadArtist[]>([]);
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const trimmed = query.trim();
    if (trimmed.length < 2) {
      setResults([]);
      setOpen(false);
      return;
    }

    let cancelled = false;
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const artists = await api.get<TypeaheadArtist[]>(
          `/artist-mix/artists?q=${encodeURIComponent(trimmed)}&exclude=${selectedIds.join(",")}`,
          { signal: controller.signal },
        );
        if (cancelled) return;
        setResults(artists);
        setOpen(artists.length > 0);
      } catch {
        if (!cancelled) setOpen(false);
      }
    }, 200);

    return () => {
      cancelled = true;
      clearTimeout(timer);
      controller.abort();
    };
  }, [query, selectedIds]);

  useEffect(() => {
    function handleClick(e: MouseEvent) {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    }
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, []);

  return (
    <div ref={containerRef} className="relative mb-3">
      <input
        type="search"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        onFocus={() => results.length > 0 && setOpen(true)}
        placeholder="Search for an artist in your library…"
        autoComplete="off"
        className="w-full"
      />
      {open && (
        <div className="absolute top-full left-0 right-0 z-10 bg-[var(--panel)] border border-[var(--border)] rounded-md shadow-lg max-h-80 overflow-y-auto">
          <ul className="list-none m-0 p-0">
            {results.map((artist) => (
              <li key={artist.id}>
                <button
                  type="button"
                  className="flex items-baseline justify-between w-full text-left px-3 py-2 text-[0.95rem] bg-transparent border-none cursor-pointer text-[var(--fg)] hover:bg-[var(--bg)] leading-relaxed"
                  onClick={() => {
                    onSelect(artist);
                    setQuery("");
                    setOpen(false);
                  }}
                >
                  <strong>{artist.name}</strong>
                  <span className="text-[var(--muted)] text-xs">
                    {artist.track_count} track{artist.track_count === 1 ? "" : "s"}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
