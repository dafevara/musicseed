"""The sonic-vector import persists Plex vectors locally (MUS-83)."""

import gzip

import numpy as np
from musicseed.config import Config
from musicseed.context import MusicSeedContext
from musicseed.db.models import TrackVector
from musicseed.db.session import init_db
from musicseed.services import sonic_vectors as svc
from musicseed.sonic import MAX_SONIC_BLOB_BYTES, SonicVectors, decode_sonic_blob


def test_decode_sonic_blob_decodes_a_valid_vector():
    vector = [0.5] * 50
    blob = gzip.compress(",".join(str(v) for v in vector).encode("ascii"))
    assert decode_sonic_blob(blob) == vector


def test_decode_sonic_blob_rejects_a_zip_bomb():
    # A tiny gzip payload that would expand far past the cap must not allocate.
    payload = b"0.1," * 1_000_000  # ~4 MB uncompressed, ~KBs compressed
    bomb = gzip.compress(payload)
    assert len(bomb) < MAX_SONIC_BLOB_BYTES
    assert decode_sonic_blob(bomb) is None


def _context_for(tmp_path) -> MusicSeedContext:
    return MusicSeedContext(
        Config.model_validate({"database": {"path": str(tmp_path / "musicseed.db")}})
    )


def _fake_vectors() -> SonicVectors:
    matrix = np.asarray([[0.01] * 50, [0.02] * 50], dtype=np.float32)
    return SonicVectors([1, 2], matrix)


def test_import_plex_sonic_persists_vectors(monkeypatch, tmp_path):
    ctx = _context_for(tmp_path)
    init_db(ctx)
    monkeypatch.setattr(svc, "load_sonic_vectors", lambda **kwargs: _fake_vectors())

    result = svc.import_plex_sonic(context=ctx)
    assert result.total == 2
    assert result.imported == 2
    assert result.updated == 0

    with ctx.session() as session:
        rows = session.query(TrackVector).order_by(TrackVector.plex_id).all()
    assert [row.plex_id for row in rows] == [1, 2]
    assert all(len(row.vector) == 50 for row in rows)
    assert all(row.vector_blob is not None and len(row.vector_blob) == 200 for row in rows)

    # Context cache loads via the binary BLOB path without needing JSON parsing.
    loaded = ctx.sonic_vectors
    assert len(loaded) == 2
    assert np.allclose(loaded.get(1), [0.01] * 50)

    # Idempotent: re-running refreshes in place instead of inserting.
    again = svc.import_plex_sonic(context=ctx)
    assert again.imported == 0
    assert again.updated == 2
    with ctx.session() as session:
        assert session.query(TrackVector).count() == 2


def test_sonic_vectors_from_rows_prefers_blob_and_falls_back_to_json():
    from musicseed.sonic import encode_vector_blob, sonic_vectors_from_rows

    v1 = np.linspace(0.0, 1.0, 50, dtype=np.float32)
    v2 = [0.25] * 50
    vectors = sonic_vectors_from_rows([
        (1, encode_vector_blob(v1), None),
        (2, None, v2),
        (3, b"bad", v2),
    ])
    assert len(vectors) == 3
    assert np.allclose(vectors.get(1), v1)
    assert np.allclose(vectors.get(2), v2)
    assert np.allclose(vectors.get(3), v2)


def test_batch_sonic_evidence_matches_prepared_scalar_evidence():
    from musicseed.recommender.scoring import prepared_sonic_evidence
    from musicseed.sonic import prepare_vector

    rng = np.random.default_rng(123)
    mat = rng.normal(0, 1, (20, 50)).astype(np.float32)
    mat[5] = 0.0  # zero vector
    vectors = SonicVectors(list(range(1, 21)), mat)
    seeds = [prepare_vector(mat[0]), prepare_vector(np.zeros(50)), None]
    query_ids: list[int | None] = [1, 6, 999, None, 15]
    scores, observed = vectors.batch_sonic_evidence(query_ids, seeds)
    for rpos, pid in enumerate(query_ids):
        for spos, sv in enumerate(seeds):
            exp_score, exp_obs = prepared_sonic_evidence(vectors.get_prepared(pid), sv)
            assert bool(observed[rpos, spos]) is exp_obs
            assert np.isclose(scores[rpos, spos], exp_score, rtol=0, atol=1e-14)
    assert vectors.count_usable(query_ids) == 2
