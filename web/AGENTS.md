# musicseed-web — Agent Guide

`web/` is the local web UI for MusicSeed: a **Next.js + React + TypeScript** single-page app. It is
a **thin rendering layer** — it calls the `musicseed-api` REST API over HTTP and renders JSON. No
business logic, database access, or Plex calls live here; anything that looks like logic belongs in
`core/services/` (orchestrated via `api/handlers/`).

Read the root `AGENTS.md` for product context and repo-wide safety rules, and `api/AGENTS.md` for
the API contract this app consumes. This file covers the web app only.

## Identity

- Distribution name: `musicseed-web`. Node/TypeScript app (no Python package).
- Stack: **Next.js 15 (App Router) + React 19 + TypeScript**, Tailwind CSS 4, all pages
  `"use client"` (client-rendered SPA — no server components, SSR, or server actions).
- Runtime: Node (`npm`) is a **build/dev** tool. `npm run dev` rewrites `/api/*` to the
  standalone API at `http://127.0.0.1:8789`. `npm run build` writes a static export to
  `web/out/` (gitignored); the API serves that directory at runtime. No Node at runtime.
- No dependency on `musicseed-core` or `musicseed-cli` — the only channel to the backend is HTTP.

## Why Next.js (deliberate)

The app is a fully client-rendered SPA. Next.js is the existing toolchain; production is a
static export (`output: "export"`) served by the Python API. `next dev` remains the contributor
hot-reload path and still rewrites `/api/*` so the client never hardcodes a port.

## Local startup

Contributor hot reload (two processes):

```bash
./scripts/dev.sh
```

This runs `musicseed --no-ui` on `127.0.0.1:8789` and `next dev` on `127.0.0.1:3000`. After
`npm run build`, the API also serves `web/out/` at `http://127.0.0.1:8789` (API at `/api`).

## Architecture

Every page is a thin client that talks to the JSON API through `src/lib/api.ts`. The API client is
the **single place** that parses error bodies (`{detail}`) and form-encodes POST bodies.

| Page | Calls |
|---|---|
| `src/app/setup/page.tsx` | `GET /discovery`, `GET /discovery/plex-servers`, `POST /discovery/config`, `POST /discovery/init-db`, `GET /library/status`, `POST /library/import`, `POST /enrichment/spotify` |
| `src/app/settings/page.tsx` | `GET /discovery`, `POST /discovery/config` |
| `src/app/quick-start/page.tsx` | No API calls; installation and scenario guides, accessible before setup |
| `src/app/page.tsx` (dashboard) | `GET /dashboard`, `GET /discovery`, `POST /library/import`, `POST /enrichment/spotify`, `POST /enrichment/listenbrainz`, `POST /sonic/import`, `DELETE /jobs/{job_id}` |
| `src/app/recommend/page.tsx` | `GET /recommend/presets`, `GET /recommend/typeahead`, `POST /recommend` |
| `src/app/artist-mix/page.tsx` | `GET /artist-mix/artists`, `POST /artist-mix`, `POST /artist-mix/create`, `GET /playlists`, `POST /playlists/{playlist_id}/populate` |
| `src/app/playlists/page.tsx` | `GET /playlists`, `POST /recommend` (create preview), `POST /playlists/create`, background population preview jobs, `POST /playlists/{playlist_id}/populate` |
| `src/app/playlists/populate/page.tsx` | Advanced populate for one playlist (`?id=`): strategy, weights, preview, confirm |

Shared components live in `src/components/` (`health-strip`, `job-list`, `job-progress`,
`typeahead`, `seed-chips`, `recommend-results`, `discovery-checks`, `setup-form`,
`plex-server-picker`, `weight-controls`, `nav`).
API shapes are typed in `src/lib/types.ts`.
`src/lib/use-playlist-preview.ts` connects both population screens to `PreviewRunner` in
`src/lib/preview-job.ts`: POST `/playlists/{playlist_id}/preview-jobs`, poll GET `/jobs/{job_id}`,
then GET `/playlists/preview-jobs/{job_id}/result`. The spinner is accessible and respects
reduced motion. Same-tab session storage retains request/job identity across refreshes;
parameter changes cancel and await the old job before replacement. Stale callers cannot publish
results. Offline runner tests cover recovery and cancellation with fake clients and timers.

Tailwind 4 runs through `@tailwindcss/postcss`; it handles imports and prefixing itself.
`globals.css` explicitly imports the theme, preflight, and utilities and loads the existing
`tailwind.config.ts` with `@config`. Preflight/utilities stay unlayered to preserve the app's
existing CSS cascade. Custom font sizes specify line-height to retain the original spacing.
Tailwind 4 requires Safari 16.4+, Chrome 111+, or Firefox 128+.

Next.js 15 still pins an older PostCSS internally. The scoped `next.postcss` npm override uses
the patched direct PostCSS dependency; remove it only once upstream resolves a patched version.
Keep `package-lock.json` in sync and verify `npm ci` then `npm audit --audit-level=high` after
dependency changes. Do not lower the CI audit threshold to accommodate vulnerable packages.

## Particularities to respect

- **No business logic.** Pages parse input, call the API, and render. Recommendation weights,
  scoring, and playlist/populate logic all live in core behind the API. Keep it that way.
- **Mutations require a preview + confirmation.** Playlist create and populate show a preview of
  the exact changes and require an explicit confirm before the mutating POST. Send approved
  `track_ids`; creation also sends the preview's resolved `seed_track_ids`, not a fresh scoring
  request. Invalidate previews when seeds change and ignore outdated preview responses. Cancel
  leaves Plex untouched.
- **Secrets never render.** The Plex token and Spotify secret travel in POST bodies only; the UI
  shows configured/not-set, never the value. Plex sign-in (`components/plex-signin.tsx`) is the
  intended path: the browser only ever holds a PIN code and the pending `pin_id`
  (`localStorage`, shared across this origin's tabs so returning from app.plex.tv resumes the
  poll); the token is written to
  `config.yaml` by core and never reaches the client.
- **Server pickers show reachability.** A Plex server advertises addresses that only work on its
  own network, so `plex-server-picker.tsx` labels and orders entries by the API's
  `reachable` probe result and marks the address currently in use. Never present an unverified
  address as if it works — that is what produced "Plex isn't responding" on a valid server.
- **Config fields never hide behind a placeholder.** Where a URL or path is already in effect
  (Plex server URL in `setup-form.tsx` and Settings), seed the input from the effective value so
  the user can see and correct it; a placeholder alone looks greyed-out and cannot be submitted.
- **Polling is back-off aware.** The dashboard only polls `/dashboard` while jobs are active and
  skips polls when `document.visibilityState` is hidden. The Plex server probe runs once on mount
  and on window focus, not every poll.
- **Error messages come from the API client.** `src/lib/api.ts` already extracts `{detail}`; pages
  just show `String(e).replace("Error: ", "")`. Do not re-parse error JSON in pages.
- **First-run gating.** `src/lib/use-setup-gate.ts` redirects to `/setup` when discovery reports a
  missing or empty library (`first_run.db_missing` / `first_run.library_empty`); the dashboard
  applies the same check on mount. The gate fails open (treats as ready) when discovery is
  unreachable.

## Run / verify (from `web/`)

```bash
npm install
npm run dev          # Next.js dev server on http://127.0.0.1:3000 (proxies /api to :8789)
npx tsc --noEmit     # type-check
npm test            # offline setup/recovery state tests (Node 22.18+; native TS stripping)
npm run lint         # ESLint
npm run build        # static export to web/out/ (not committed)
```

After a build, `cd ../api && uv run musicseed` serves the UI and JSON together. There is no
browser test framework dependency — offline state and job runner tests use Node's test runner,
the API contract is covered by `api/tests/`, and the UI is type-checked with `tsc`.
