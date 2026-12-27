"""Plex sonic analysis vectors, imported from Plex and stored locally.

Plex stores a sonic-analysis vector per analyzed track in
``com.plexapp.plugins.library.blobs.db``. ``load_sonic_vectors`` reads those
vectors straight from that database once — it is the import reader used by
``services.sonic_vectors.import_plex_sonic`` — and ``sonic_vectors_from_mapping``
rebuilds the in-memory L2-normalized matrix from the locally persisted
``track_vectors`` table. Recommendations read the local store, so the blobs
database is only needed when importing (or re-importing) vectors.

Both Plex databases are opened read-only and are in WAL mode, so loading vectors
neither blocks nor is blocked by a running Plex Media Server.
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from musicseed.exceptions import NotFoundError
from musicseed.logging_config import get_logger

logger = get_logger("sonic")

# Plex blob/metadata discriminators (see importers.plex for the metadata_type map).
PLEX_SONIC_BLOB_TYPE = 7
METADATA_TYPE_TRACK = 10
MUSIC_SECTION_TYPE = 8

# Plex sonic vectors are natively 50-dimensional.
PLEX_SONIC_DIM = 50
_VECTOR_BLOB_BYTES = PLEX_SONIC_DIM * 4


def encode_vector_blob(vector: np.ndarray) -> bytes:
    """Pack a 50-dim vector as little-endian float32 bytes for SQLite BLOB storage."""
    return np.asarray(vector, dtype="<f4").tobytes()


def decode_vector_blob(blob: bytes | memoryview) -> np.ndarray | None:
    """Unpack a little-endian float32 BLOB into a 1-D float32 view, or None if invalid."""
    raw = memoryview(blob)
    if raw.nbytes != _VECTOR_BLOB_BYTES:
        return None
    return np.frombuffer(raw, dtype="<f4", count=PLEX_SONIC_DIM)

#: Upper bound on one decompressed Plex sonic blob. A real vector is a CSV of 50
#: floats (~hundreds of bytes); this cap turns a malformed/adversarial gzip blob
#: into a decode failure instead of a zip-bomb expansion.
MAX_SONIC_BLOB_BYTES = 64 * 1024

_VECTOR_QUERY = """
    SELECT mi.id AS plex_id, b.blob
    FROM blobs b
    JOIN mainlib.metadata_items mi
      ON b.linked_type = 'metadata_item' AND b.linked_id = mi.id
    JOIN mainlib.library_sections ls ON ls.id = mi.library_section_id
    WHERE b.blob_type = ?
      AND b.blob IS NOT NULL
      AND mi.metadata_type = ?
      AND mi.deleted_at IS NULL
      AND ls.name = ?
      AND ls.section_type = ?
    ORDER BY mi.id
"""


def decode_sonic_blob(blob: bytes) -> list[float] | None:
    """Decode one Plex sonic blob (gzipped ASCII CSV) into a float vector.

    Decompression is bounded by :data:`MAX_SONIC_BLOB_BYTES`, so a blob that
    expands past that returns None rather than allocating unbounded memory.
    Returns None when the blob is unreadable or is not the expected dimension.
    """
    try:
        decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)  # gzip stream
        text_bytes = decompressor.decompress(blob, MAX_SONIC_BLOB_BYTES + 1)
        if len(text_bytes) > MAX_SONIC_BLOB_BYTES or decompressor.unconsumed_tail:
            return None
        text_bytes += decompressor.flush()
        text = text_bytes.decode("ascii")
        values = [float(value) for value in text.split(",") if value]
    except (OSError, UnicodeDecodeError, ValueError, zlib.error):
        return None

    if len(values) != PLEX_SONIC_DIM:
        return None

    return values


@dataclass(frozen=True, slots=True)
class PreparedVector:
    """Finite float64 vector and its norm, preserving scalar scoring precision."""

    values: np.ndarray
    norm: float


def prepare_vector(value: object) -> PreparedVector | None:
    """Validate a vector once for repeated cosine comparisons."""
    if value is None:
        return None
    try:
        vector = np.asarray(value, dtype=float)
    except (ValueError, TypeError):
        return None
    if vector.ndim != 1 or vector.size == 0 or not np.isfinite(vector).all():
        return None
    with np.errstate(over="ignore", invalid="ignore"):
        norm = float(np.linalg.norm(vector))
    return PreparedVector(vector, norm) if np.isfinite(norm) and norm > 0 else None


class SonicVectors:
    """An in-memory view of a Plex music library's sonic vectors.

    Vectors are stored as one L2-normalized ``(n_tracks, PLEX_SONIC_DIM)`` matrix
    so similarity search is a single matrix multiplication.
    """

    def __init__(self, plex_ids: list[int], matrix: np.ndarray) -> None:
        self._index_by_plex_id = {plex_id: i for i, plex_id in enumerate(plex_ids)}
        self._plex_ids = np.asarray(plex_ids, dtype=np.int64)
        self._matrix = matrix
        self._prepared: dict[int, PreparedVector | None] = {}
        self._f64_cache: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        self._normalized = matrix / np.where(norms == 0, 1.0, norms)

    def __len__(self) -> int:
        return len(self._index_by_plex_id)

    def __contains__(self, plex_id: object) -> bool:
        return plex_id in self._index_by_plex_id

    @property
    def plex_ids(self) -> set[int]:
        """Every Plex track id that has a sonic vector."""
        return set(self._index_by_plex_id)

    def get(self, plex_id: int | None) -> np.ndarray | None:
        """Return the raw vector for a Plex track id, or None if it has none."""
        if plex_id is None:
            return None
        index = self._index_by_plex_id.get(plex_id)
        if index is None:
            return None
        return self._matrix[index]

    def get_prepared(self, plex_id: int | None) -> PreparedVector | None:
        """Reuse validated vectors/norms for this vector-cache snapshot."""
        if plex_id is None or plex_id not in self._index_by_plex_id:
            return None
        if plex_id not in self._prepared:
            self._prepared[plex_id] = prepare_vector(self.get(plex_id))
        return self._prepared[plex_id]

    def _get_f64_cache(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Lazily cache float64 vectors, norms, and usability mask for exact batch scoring."""
        if self._f64_cache is None:
            mat = np.asarray(self._matrix, dtype=np.float64)
            if mat.ndim != 2:
                mat = mat.reshape((-1, PLEX_SONIC_DIM))
            finite = np.isfinite(mat).all(axis=1)
            safe_mat = np.where(finite[:, None], mat, 0.0)
            with np.errstate(over="ignore", invalid="ignore"):
                norms = np.linalg.norm(safe_mat, axis=1)
            valid = finite & np.isfinite(norms) & (norms > 0) & (mat.shape[1] > 0)
            self._f64_cache = (safe_mat, norms, valid)
        return self._f64_cache

    def batch_sonic_evidence(
        self,
        plex_ids: list[int | None],
        seed_vectors: list[PreparedVector | None],
    ) -> tuple[np.ndarray, np.ndarray]:
        """Compute exact cosine scores and validity flags for ``(candidates, seeds)``.

        Matches ``prepared_sonic_evidence`` semantics (float64 dot divided by
        ``left.norm * right.norm``, neutral ``0.5`` when missing, non-finite,
        zero-norm, or dimension-mismatched).
        """
        n_rows = len(plex_ids)
        n_seeds = len(seed_vectors)
        scores = np.full((n_rows, n_seeds), 0.5, dtype=np.float64)
        observed = np.zeros((n_rows, n_seeds), dtype=bool)
        if n_rows == 0 or n_seeds == 0 or len(self) == 0:
            return scores, observed

        index_map = self._index_by_plex_id
        cand_pos: list[int] = []
        mat_idx: list[int] = []
        for pos, pid in enumerate(plex_ids):
            if pid is not None:
                idx = index_map.get(pid)
                if idx is not None:
                    cand_pos.append(pos)
                    mat_idx.append(idx)
        if not cand_pos:
            return scores, observed

        mat, norms, valid = self._get_f64_cache()
        dim = mat.shape[1]

        seed_pos: list[int] = []
        seed_vecs: list[np.ndarray] = []
        seed_norms: list[float] = []
        for spos, sv in enumerate(seed_vectors):
            if sv is not None and sv.values.shape == (dim,):
                seed_pos.append(spos)
                seed_vecs.append(sv.values)
                seed_norms.append(sv.norm)
        if not seed_pos:
            return scores, observed

        idx_arr = np.asarray(mat_idx, dtype=np.int64)
        sub_valid = valid[idx_arr]
        if not sub_valid.any():
            return scores, observed

        valid_local = np.flatnonzero(sub_valid)
        valid_mat_idx = idx_arr[valid_local]
        valid_cand_pos = np.asarray(cand_pos, dtype=np.int64)[valid_local]
        valid_seed_pos = np.asarray(seed_pos, dtype=np.int64)

        sub_mat = mat[valid_mat_idx]
        sub_norms = norms[valid_mat_idx]
        seed_mat = np.stack(seed_vecs, axis=0)
        seed_norm_arr = np.asarray(seed_norms, dtype=np.float64)

        # Divide after the matmul to match float(np.dot(a, b) / (norm_a * norm_b)).
        dots = sub_mat @ seed_mat.T
        denoms = sub_norms[:, None] * seed_norm_arr[None, :]
        ok = np.isfinite(denoms) & (denoms > 0)
        with np.errstate(divide="ignore", invalid="ignore"):
            raw = np.where(ok, dots / denoms, 0.0)
        normed = np.clip((raw + 1.0) / 2.0, 0.0, 1.0)

        row_ix = valid_cand_pos[:, None]
        col_ix = valid_seed_pos[None, :]
        scores[row_ix, col_ix] = np.where(ok, normed, 0.5)
        observed[row_ix, col_ix] = ok
        return scores, observed

    def count_usable(self, plex_ids: list[int | None]) -> int:
        """Count how many ``plex_ids`` map to a finite, nonzero cached vector."""
        if not plex_ids or len(self) == 0:
            return 0
        _, _, valid = self._get_f64_cache()
        index_map = self._index_by_plex_id
        total = 0
        for pid in plex_ids:
            if pid is not None:
                idx = index_map.get(pid)
                if idx is not None and valid[idx]:
                    total += 1
        return total

    def nearest(
        self, query: np.ndarray, limit: int, *, allowed: set[int] | None = None
    ) -> list[int]:
        """Return the Plex ids most cosine-similar to ``query``, best first.

        Args:
            query: the seed embedding (L2-normalized here).
            limit: maximum number of neighbors to return.
            allowed: optional set of Plex ids to restrict the search to. Ids
                without a stored vector are ignored. When ``None``, every
                stored vector is a candidate.
        """
        if limit <= 0 or len(self) == 0:
            return []

        vector = np.asarray(query, dtype=np.float32)
        norm = float(np.linalg.norm(vector))
        if norm == 0:
            return []

        if allowed is None:
            matrix = self._normalized
            plex_ids = self._plex_ids
        else:
            indices = [
                self._index_by_plex_id[plex_id]
                for plex_id in allowed
                if plex_id in self._index_by_plex_id
            ]
            if not indices:
                return []
            idx = np.asarray(indices, dtype=np.int64)
            matrix = self._normalized[idx]
            plex_ids = self._plex_ids[idx]

        similarities = matrix @ (vector / norm)
        limit = min(limit, similarities.shape[0])
        top = np.argpartition(-similarities, limit - 1)[:limit]
        top = top[np.argsort(-similarities[top])]
        return [int(plex_id) for plex_id in plex_ids[top]]


def load_sonic_vectors(
    plex_db_path: Path,
    blobs_db_path: Path,
    library_name: str,
) -> SonicVectors:
    """Read every sonic vector for one Plex music library.

    Raises:
        NotFoundError: if either Plex database file is missing or unreadable.
    """
    if not plex_db_path.exists():
        raise NotFoundError(f"Plex database not found at {plex_db_path}")
    if not blobs_db_path.exists():
        raise NotFoundError(
            f"Plex sonic analysis database not found at {blobs_db_path}. "
            "MusicSeed reads sonic vectors directly from Plex; recommendations "
            "need this file."
        )

    try:
        conn = sqlite3.connect(f"file:{blobs_db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("ATTACH DATABASE ? AS mainlib", (f"file:{plex_db_path}?mode=ro",))
    except sqlite3.Error as e:
        raise NotFoundError(
            f"Could not open the Plex databases ({blobs_db_path}, {plex_db_path}): {e}"
        ) from e

    plex_ids: list[int] = []
    vectors: list[list[float]] = []
    invalid = 0
    try:
        cursor = conn.execute(
            _VECTOR_QUERY,
            (PLEX_SONIC_BLOB_TYPE, METADATA_TYPE_TRACK, library_name, MUSIC_SECTION_TYPE),
        )
        for row in cursor:
            vector = decode_sonic_blob(row["blob"])
            if vector is None:
                invalid += 1
                continue
            plex_ids.append(row["plex_id"])
            vectors.append(vector)
    finally:
        conn.close()

    if invalid:
        logger.warning(f"Skipped {invalid} Plex sonic blobs that could not be decoded")

    matrix = (
        np.asarray(vectors, dtype=np.float32)
        if vectors
        else np.empty((0, PLEX_SONIC_DIM), dtype=np.float32)
    )
    logger.info(f"Loaded {len(plex_ids)} Plex sonic vectors for library '{library_name}'")
    return SonicVectors(plex_ids, matrix)


def sonic_vectors_from_mapping(vectors: dict[int, list[float]]) -> SonicVectors:
    """Build a ``SonicVectors`` matrix from a ``{plex_id: vector}`` mapping.

    Used to reconstruct the in-memory matrix from the locally persisted
    ``track_vectors`` table. Every vector must already be ``PLEX_SONIC_DIM``
    long (``load_sonic_vectors`` guarantees this via ``decode_sonic_blob``).
    """
    plex_ids = list(vectors)
    matrix = (
        np.asarray([vectors[pid] for pid in plex_ids], dtype=np.float32)
        if plex_ids
        else np.empty((0, PLEX_SONIC_DIM), dtype=np.float32)
    )
    return SonicVectors(plex_ids, matrix)


def sonic_vectors_from_rows(
    rows: Iterable[tuple[int, bytes | memoryview | None, list[float] | str | None]],
) -> SonicVectors:
    """Build ``SonicVectors`` from ``(plex_id, vector_blob, vector_json)`` tuples.

    Prefers the packed little-endian float32 ``vector_blob`` (zero JSON
    parsing); falls back to ``vector_json`` for rows written before BLOB
    storage was introduced.
    """
    plex_ids: list[int] = []
    chunks: list[np.ndarray] = []
    for plex_id, blob, raw_json in rows:
        vec: np.ndarray | None = None
        if blob is not None:
            vec = decode_vector_blob(blob)
        if vec is None and raw_json is not None:
            parsed = json.loads(raw_json) if isinstance(raw_json, (str, bytes)) else raw_json
            vec = np.asarray(parsed, dtype=np.float32)
        if vec is None:
            continue
        plex_ids.append(plex_id)
        chunks.append(vec)

    if not chunks:
        return SonicVectors([], np.empty((0, PLEX_SONIC_DIM), dtype=np.float32))
    first_dim = chunks[0].shape[0]
    if all(chunk.shape == (first_dim,) for chunk in chunks):
        matrix = np.stack(chunks, axis=0).astype(np.float32, copy=False)
    else:
        matrix = np.asarray([chunk.tolist() for chunk in chunks], dtype=np.float32)
    return SonicVectors(plex_ids, matrix)


def get_sonic_vectors() -> SonicVectors:
    """Get the default context's sonic vector store, loading it on first use.

    Thin wrapper over ``musicseed.context.get_context().sonic_vectors`` so
    callers that don't pass an explicit context keep working during the
    context migration.
    """
    from musicseed.context import get_context

    return get_context().sonic_vectors


def reset_sonic_vectors() -> None:
    """Drop the default context's cached vectors (testing / config changes)."""
    from musicseed.context import get_context

    get_context().reset_sonic_vectors()
