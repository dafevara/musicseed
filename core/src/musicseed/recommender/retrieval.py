"""Exact constrained top-k scoring of streamed scalar metadata, without ORM graphs."""

from __future__ import annotations

import heapq
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, Sequence, TypeVar

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicseed.db.models import Genre, Style, Track, TrackGenre, TrackStats, TrackStyle
from musicseed.exceptions import CalculationCanceledError
from musicseed.recommender.scoring import (
    ScoreBreakdown,
    ScoreValues,
    SeedProfile,
    SonicCoverage,
    Weights,
    explain_score,
    popularity_value,
    prepared_sonic_evidence,
    weight_sum,
)
from musicseed.sonic import SonicVectors, prepare_vector

FEATURE_BATCH_SIZE = 500  # Also stays below older SQLite's 999 bind-variable limit.


@dataclass(frozen=True, slots=True)
class ScoredTrack:
    """Only selected IDs, artist identity and explanations survive the scalar scan."""

    id: int
    artist_id: int | None
    score: ScoreBreakdown
    votes: int = 0

    @property
    def rank(self) -> tuple[float, int, int]:
        """Rank by score, frequency vote count where relevant, then lower local ID."""
        return self.score.total, self.votes, -self.id


@dataclass(frozen=True, slots=True)
class _CandidateFacts:
    styles: set[str]
    genres: set[str]
    popularity: float | None
    year: int | None


@dataclass(frozen=True, slots=True)
class _ScoredCandidate:
    id: int
    artist_id: int | None
    score: ScoreValues
    facts: _CandidateFacts
    sonic_observed: bool

    @property
    def rank(self) -> tuple[float, int, int]:
        return self.score.total, 0, -self.id


Record = TypeVar("Record", ScoredTrack, _ScoredCandidate)


class ConstrainedTopK(Generic[Record]):
    """Exact streaming top-k under a per-artist cap, with O(limit) retained scores.

    An incoming track displaces the worst from its artist if that group is full;
    otherwise it displaces the global worst if the selection is full. This is
    the exchange rule for a cardinality-truncated partition constraint and is
    equivalent to globally sorting then applying the same artist cap.
    """

    def __init__(self, limit: int, artist_max: int) -> None:
        """Start an empty constrained selection with positive limits."""
        if limit <= 0 or artist_max <= 0:
            raise ValueError("limit and artist_max must be greater than zero")
        self.limit = limit
        self.artist_max = artist_max
        self.selected: dict[int, Record] = {}
        self.by_artist: dict[int | None, set[int]] = defaultdict(set)
        self.heap: list[tuple[tuple[float, int, int], int]] = []

    def add(self, record: Record) -> None:
        """Consider one distinct candidate; evicted score objects are not retained."""
        group = self.by_artist.get(record.artist_id, set())
        victim = None
        # Exchange rule: beat the worst of this artist's group if it's full, else the global worst.
        if len(group) >= self.artist_max:
            victim = min((self.selected[i] for i in group), key=lambda r: r.rank)
        elif len(self.selected) >= self.limit:
            # Lazily skip heap entries whose id was already evicted.
            while self.heap[0][1] not in self.selected:
                heapq.heappop(self.heap)
            victim = self.selected[self.heap[0][1]]
        if victim is not None:
            if record.rank <= victim.rank:
                return
            del self.selected[victim.id]
            old_group = self.by_artist[victim.artist_id]
            old_group.remove(victim.id)
            if not old_group:
                del self.by_artist[victim.artist_id]
        self.selected[record.id] = record
        self.by_artist[record.artist_id].add(record.id)
        heapq.heappush(self.heap, (record.rank, record.id))
        # Stale heap keys contain no scores; compact them to bound even those keys.
        if len(self.heap) > 2 * self.limit:
            self.heap = [(r.rank, r.id) for r in self.selected.values()]
            heapq.heapify(self.heap)

    def score_floor(self, min_score: float | None = None) -> float | None:
        """Return the minimum total score that could still enter the selection."""
        if len(self.selected) < self.limit:
            return min_score
        while self.heap[0][1] not in self.selected:
            heapq.heappop(self.heap)
        worst_total = self.selected[self.heap[0][1]].rank[0]
        return worst_total if min_score is None else max(min_score, worst_total)

    def results(self) -> list[Record]:
        """Return the exact selected set in deterministic descending rank order."""
        return sorted(self.selected.values(), key=lambda r: r.rank, reverse=True)


def score_eligible_tracks(
    session: Session,
    seed: SeedProfile,
    vectors: SonicVectors,
    *,
    limit: int,
    weights: Weights,
    year_min: int | None = None,
    year_max: int | None = None,
    max_tracks_per_artist: int = 3,
    min_score: float | None = None,
    exclude_ids: set[int] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[list[ScoredTrack], SonicCoverage]:
    """Score one profile using the shared batched candidate scan."""
    selections, coverage = score_eligible_profiles(
        session, [seed], vectors, limit=limit, weights=weights,
        year_min=year_min, year_max=year_max,
        max_tracks_per_artist=max_tracks_per_artist, min_score=min_score,
        exclude_ids=exclude_ids, on_progress=on_progress, should_cancel=should_cancel,
    )
    return selections[0], coverage


def score_eligible_profiles(
    session: Session,
    seeds: Sequence[SeedProfile],
    vectors: SonicVectors,
    *,
    limit: int,
    weights: Weights,
    year_min: int | None = None,
    year_max: int | None = None,
    max_tracks_per_artist: int = 3,
    min_score: float | None = None,
    exclude_ids: set[int] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[list[list[ScoredTrack]], SonicCoverage]:
    """Read each candidate batch once and retain exact top-k for every profile.

    All profile seeds are excluded before tag reads and per-profile selection.
    Memory retains one metadata/tag batch and at most limit scores per profile.
    """
    profiles = [
        (seed, prepare_vector(seed.embedding),
         ConstrainedTopK[_ScoredCandidate](limit, max_tracks_per_artist))
        for seed in seeds
    ]
    if not profiles:
        return [], SonicCoverage(candidates=0, with_vector=0)
    total_weight = weight_sum(weights)
    w_sonic = weights.sonic
    w_pop = weights.popularity
    w_style = weights.style
    w_genre = weights.genre
    w_era = weights.era
    w_novelty = weights.novelty
    seed_vectors = [seed_vector for _, seed_vector, _ in profiles]
    n_seeds = len(profiles)

    # Pre-encode seed tag universes into compact integer bitmasks so Jaccard
    # avoids per-(candidate, seed) Python set intersections and unions.
    style_bits: dict[str, int] = {}
    genre_bits: dict[str, int] = {}
    seed_style_masks: list[int] = []
    seed_style_lens: list[int] = []
    seed_genre_masks: list[int] = []
    seed_genre_lens: list[int] = []
    seed_pops = np.full(n_seeds, np.nan, dtype=np.float64)
    seed_years = np.full(n_seeds, np.nan, dtype=np.float64)
    for spos, (seed, _, _) in enumerate(profiles):
        smask = 0
        for name in seed.styles:
            bit = style_bits.get(name)
            if bit is None:
                bit = 1 << len(style_bits)
                style_bits[name] = bit
            smask |= bit
        seed_style_masks.append(smask)
        seed_style_lens.append(len(seed.styles))

        gmask = 0
        for name in seed.genres:
            bit = genre_bits.get(name)
            if bit is None:
                bit = 1 << len(genre_bits)
                genre_bits[name] = bit
            gmask |= bit
        seed_genre_masks.append(gmask)
        seed_genre_lens.append(len(seed.genres))

        if seed.popularity is not None:
            seed_pops[spos] = seed.popularity
        if seed.year is not None:
            seed_years[spos] = float(seed.year)
    seed_pop_present = ~np.isnan(seed_pops)
    seed_year_present = ~np.isnan(seed_years)

    excluded = set(exclude_ids or set()).union(*(seed.track_ids for seed in seeds))
    query = (
        select(
            Track.id,
            Track.artist_id,
            Track.plex_id,
            Track.year,
            Track.popularity_score,
            Track.spotify_popularity,
            TrackStats.play_count,
        )
        .outerjoin(TrackStats, TrackStats.track_id == Track.id)
        .order_by(Track.id)
    )
    if year_min is not None:
        query = query.where(Track.year >= year_min)
    if year_max is not None:
        query = query.where(Track.year <= year_max)
    total = processed = 0
    if on_progress:
        count_query = query.with_only_columns(func.count(Track.id)).order_by(None)
        total = session.execute(count_query).scalar_one()
        on_progress(0, total)
    count = with_vector = 0
    for batch in session.execute(
        query.execution_options(yield_per=FEATURE_BATCH_SIZE)
    ).partitions():
        if should_cancel and should_cancel():
            raise CalculationCanceledError("Calculation canceled.")
        processed += len(batch)
        rows = [row for row in batch if row.id not in excluded]
        if not rows:
            if on_progress:
                on_progress(processed, total)
            continue
        n_rows = len(rows)
        ids = [row.id for row in rows]
        plex_ids = [row.plex_id for row in rows]
        # Fetch tag names for the whole batch in two joins, then map them back per track.
        styles: dict[int, set[str]] = defaultdict(set)
        genres: dict[int, set[str]] = defaultdict(set)
        for track_id, name in session.execute(
            select(TrackStyle.track_id, Style.name).join(Style).where(TrackStyle.track_id.in_(ids))
        ):
            styles[track_id].add(name)
        for track_id, name in session.execute(
            select(TrackGenre.track_id, Genre.name).join(Genre).where(TrackGenre.track_id.in_(ids))
        ):
            genres[track_id].add(name)

        count += n_rows
        with_vector += vectors.count_usable(plex_ids)

        # Compute exact float64 sonic cosine similarities in one BLAS matmul per batch.
        sonic_mat, _ = vectors.batch_sonic_evidence(plex_ids, seed_vectors)

        cand_pops: list[float | None] = []
        cand_pop_arr = np.full(n_rows, np.nan, dtype=np.float64)
        cand_year_arr = np.full(n_rows, np.nan, dtype=np.float64)
        play_counts = np.zeros(n_rows, dtype=np.float64)
        cand_style_masks: list[int] = []
        cand_style_lens: list[int] = []
        cand_genre_masks: list[int] = []
        cand_genre_lens: list[int] = []
        for rpos, row in enumerate(rows):
            pop = popularity_value(row.popularity_score, row.spotify_popularity)
            cand_pops.append(pop)
            if pop is not None:
                cand_pop_arr[rpos] = pop
            if row.year is not None:
                cand_year_arr[rpos] = float(row.year)
            if row.play_count:
                play_counts[rpos] = float(row.play_count)

            c_styles = styles.get(row.id)
            if c_styles:
                smask = 0
                for name in c_styles:
                    bit = style_bits.get(name)
                    if bit is not None:
                        smask |= bit
                cand_style_masks.append(smask)
                cand_style_lens.append(len(c_styles))
            else:
                cand_style_masks.append(0)
                cand_style_lens.append(0)

            c_genres = genres.get(row.id)
            if c_genres:
                gmask = 0
                for name in c_genres:
                    bit = genre_bits.get(name)
                    if bit is not None:
                        gmask |= bit
                cand_genre_masks.append(gmask)
                cand_genre_lens.append(len(c_genres))
            else:
                cand_genre_masks.append(0)
                cand_genre_lens.append(0)

        novelty_arr = 1.0 / (1.0 + play_counts * 0.2)

        # Vectorized popularity and era proximity across (n_rows, n_seeds).
        cand_pop_present = ~np.isnan(cand_pop_arr)
        pop_ok = cand_pop_present[:, None] & seed_pop_present[None, :]
        pop_mat = np.where(
            pop_ok,
            np.clip(1.0 - np.abs(seed_pops[None, :] - cand_pop_arr[:, None]) / 100.0, 0.0, 1.0),
            0.5,
        )

        cand_year_present = ~np.isnan(cand_year_arr)
        year_ok = cand_year_present[:, None] & seed_year_present[None, :]
        era_mat = np.where(
            year_ok,
            np.clip(1.0 - np.abs(seed_years[None, :] - cand_year_arr[:, None]) / 50.0, 0.0, 1.0),
            0.5,
        )

        # Integer bitmask Jaccard across (n_rows, n_seeds); no set allocations.
        style_mat = np.full((n_rows, n_seeds), 0.5, dtype=np.float64)
        genre_mat = np.full((n_rows, n_seeds), 0.5, dtype=np.float64)
        for spos in range(n_seeds):
            s_len = seed_style_lens[spos]
            if s_len:
                s_mask = seed_style_masks[spos]
                style_mat[:, spos] = [
                    0.0
                    if c_len == 0
                    else (inter := (c_mask & s_mask).bit_count()) / (c_len + s_len - inter)
                    for c_mask, c_len in zip(cand_style_masks, cand_style_lens, strict=True)
                ]
            g_len = seed_genre_lens[spos]
            if g_len:
                g_mask = seed_genre_masks[spos]
                genre_mat[:, spos] = [
                    0.0
                    if c_len == 0
                    else (inter := (c_mask & g_mask).bit_count()) / (c_len + g_len - inter)
                    for c_mask, c_len in zip(cand_genre_masks, cand_genre_lens, strict=True)
                ]

        total_mat = (
            sonic_mat * w_sonic
            + pop_mat * w_pop
            + style_mat * w_style
            + genre_mat * w_genre
            + era_mat * w_era
            + novelty_arr[:, None] * w_novelty
        ) / total_weight

        # Exact threshold pruning per seed skips Python allocations for rows
        # guaranteed to lose to the current top-k floor. A tiny ULPs margin
        # absorbs BLAS dgemm-vs-ddot rounding; surviving hits are refined with
        # prepared_sonic_evidence for bit-exact parity with cosine_similarity.
        for spos, (_, seed_vector, selected) in enumerate(profiles):
            floor = selected.score_floor(min_score)
            totals_col = total_mat[:, spos]
            prune_floor = None if floor is None else floor - 1e-12
            hit_positions = (
                range(n_rows)
                if prune_floor is None
                else np.flatnonzero(totals_col >= prune_floor).tolist()
            )
            if not hit_positions:
                continue
            for rpos in hit_positions:
                row = rows[rpos]
                track_id = row.id
                exact_sonic, exact_obs = prepared_sonic_evidence(
                    vectors.get_prepared(row.plex_id), seed_vector,
                )
                pop_val = float(pop_mat[rpos, spos])
                style_val = float(style_mat[rpos, spos])
                genre_val = float(genre_mat[rpos, spos])
                era_val = float(era_mat[rpos, spos])
                novelty_val = float(novelty_arr[rpos])
                exact_total = (
                    exact_sonic * w_sonic
                    + pop_val * w_pop
                    + style_val * w_style
                    + genre_val * w_genre
                    + era_val * w_era
                    + novelty_val * w_novelty
                ) / total_weight
                if min_score is not None and exact_total < min_score:
                    continue
                score = ScoreValues(
                    exact_total, exact_sonic, pop_val, style_val, genre_val, era_val, novelty_val,
                )
                facts = _CandidateFacts(
                    styles[track_id], genres[track_id], cand_pops[rpos], row.year,
                )
                selected.add(
                    _ScoredCandidate(track_id, row.artist_id, score, facts, exact_obs),
                )
        if on_progress:
            on_progress(processed, total)
    if should_cancel and should_cancel():
        raise CalculationCanceledError("Calculation canceled.")
    return (
        [
            [
                ScoredTrack(
                    record.id, record.artist_id,
                    explain_score(
                        record.score, seed=seed,
                        candidate_styles=record.facts.styles, candidate_genres=record.facts.genres,
                        candidate_popularity=record.facts.popularity,
                        candidate_year=record.facts.year,
                        sonic_observed=record.sonic_observed,
                    ),
                )
                for record in selected.results()
            ]
            for seed, _, selected in profiles
        ],
        SonicCoverage(candidates=count, with_vector=with_vector),
    )
