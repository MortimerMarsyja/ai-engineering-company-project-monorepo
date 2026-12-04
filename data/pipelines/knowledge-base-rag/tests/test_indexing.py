import pytest
from qdrant_client.models import Distance, VectorParams

import config
import indexing
from fakes import FakeQdrantClient
from indexing import CollectionMismatchError, setup


def _fake_embed(text):
    # Deterministic, content-independent — these tests exercise
    # reconciliation/idempotency, not real similarity.
    return [0.1] * config.EMBEDDING_DIM


@pytest.fixture(autouse=True)
def fake_backend(monkeypatch, tmp_path):
    client = FakeQdrantClient()
    monkeypatch.setattr(indexing, "get_qdrant_client", lambda: client)
    monkeypatch.setattr(indexing, "embed", _fake_embed)
    monkeypatch.setattr(config, "KB_DIR", tmp_path)
    return client, tmp_path


def _write_doc(kb_dir, name, body):
    (kb_dir / name).write_text(body, encoding="utf-8")


def test_setup_creates_collection_and_indexes_all_chunks(fake_backend):
    client, kb_dir = fake_backend
    _write_doc(kb_dir, "a.en.md", "# Doc A\n\nFirst.\n\nSecond.\n")
    _write_doc(kb_dir, "b.es.md", "# Doc B\n\nContenido.\n")

    report = setup()

    assert client.exists is True
    assert report.documents_processed == 2
    assert report.chunks_indexed == len(client.points)
    assert report.stale_points_removed == 0


def test_payload_has_all_required_fields(fake_backend):
    client, kb_dir = fake_backend
    _write_doc(kb_dir, "a.en.md", "# Doc A\n\nSome content here.\n")

    setup()

    assert len(client.points) == 1
    (point,) = client.points.values()
    required = {"source_document", "section", "company", "language", "chunk_index", "text"}
    assert required.issubset(point.payload.keys())
    assert point.payload["source_document"] == "a.en.md"
    assert point.payload["language"] == "en"
    assert point.payload["company"] == config.COMPANY_NAME


def test_setup_is_idempotent_no_duplicate_points(fake_backend):
    client, kb_dir = fake_backend
    _write_doc(kb_dir, "a.en.md", "# Doc A\n\nFirst.\n\nSecond.\n\nThird.\n")

    setup()
    ids_after_first = set(client.points.keys())
    count_after_first = len(client.points)

    setup()
    ids_after_second = set(client.points.keys())

    assert len(client.points) == count_after_first
    assert ids_after_first == ids_after_second


def test_setup_removes_stale_chunks_when_document_shrinks(fake_backend):
    client, kb_dir = fake_backend
    _write_doc(kb_dir, "a.en.md", "# Doc A\n\nFirst.\n\nSecond.\n\nThird.\n")
    setup()
    assert len(client.points) == 3

    _write_doc(kb_dir, "a.en.md", "# Doc A\n\nOnly paragraph now.\n")
    report = setup()

    assert len(client.points) == 1
    assert report.stale_points_removed == 2


def test_setup_removes_points_for_a_removed_document(fake_backend):
    client, kb_dir = fake_backend
    _write_doc(kb_dir, "a.en.md", "# Doc A\n\nContent A.\n")
    _write_doc(kb_dir, "b.es.md", "# Doc B\n\nContenido B.\n")
    setup()
    assert len(client.points) == 2

    (kb_dir / "b.es.md").unlink()
    report = setup()

    assert len(client.points) == 1
    assert report.documents_removed == ["b.es.md"]
    remaining = next(iter(client.points.values()))
    assert remaining.payload["source_document"] == "a.en.md"


def test_incompatible_existing_collection_is_reported_not_deleted(fake_backend):
    client, kb_dir = fake_backend
    _write_doc(kb_dir, "a.en.md", "# Doc A\n\nContent A.\n")
    client.create_collection("x", vectors_config=VectorParams(size=4, distance=Distance.EUCLID))

    with pytest.raises(CollectionMismatchError):
        setup()

    # Nothing was deleted/recreated as a side effect of the mismatch.
    assert client.vectors_config.size == 4
    assert client.vectors_config.distance == Distance.EUCLID


def test_rebuild_true_explicitly_recreates_the_collection(fake_backend):
    client, kb_dir = fake_backend
    _write_doc(kb_dir, "a.en.md", "# Doc A\n\nContent A.\n")
    client.create_collection("x", vectors_config=VectorParams(size=4, distance=Distance.EUCLID))

    report = setup(rebuild=True)

    assert client.vectors_config.size == config.EMBEDDING_DIM
    assert client.vectors_config.distance == Distance.COSINE
    assert report.chunks_indexed == len(client.points)
