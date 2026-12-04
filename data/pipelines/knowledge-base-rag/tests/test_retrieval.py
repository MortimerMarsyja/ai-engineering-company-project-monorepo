import pytest

import config
import retrieval
from fakes import FakeQdrantClient, FakeScoredPoint
from retrieval import RetrievalServiceError, retrieve


@pytest.fixture(autouse=True)
def fake_backend(monkeypatch):
    client = FakeQdrantClient()
    monkeypatch.setattr(retrieval, "get_qdrant_client", lambda: client)
    monkeypatch.setattr(retrieval, "embed", lambda text: [0.1] * config.EMBEDDING_DIM)
    return client


def _point(score, source="doc.en.md", section="Intro", text="chunk text", chunk_index=0):
    return FakeScoredPoint(
        id=f"{source}:{chunk_index}",
        payload={
            "source_document": source,
            "section": section,
            "company": "Brasaland",
            "language": "en",
            "chunk_index": chunk_index,
            "text": text,
        },
        score=score,
    )


def test_retrieve_returns_plain_dicts_not_sdk_objects(fake_backend):
    fake_backend.next_query_points = [_point(0.8)]

    results = retrieve("some question", k=5, min_score=0.3)

    assert isinstance(results, list)
    assert isinstance(results[0], dict)
    assert results[0]["source_document"] == "doc.en.md"
    assert results[0]["score"] == 0.8


def test_retrieve_filters_out_hits_below_min_score(fake_backend):
    fake_backend.next_query_points = [_point(0.8), _point(0.1)]

    results = retrieve("q", k=5, min_score=0.3)

    assert len(results) == 1
    assert results[0]["score"] == 0.8


def test_retrieve_preserves_relevance_order(fake_backend):
    fake_backend.next_query_points = [_point(0.5), _point(0.9), _point(0.6)]

    results = retrieve("q", k=5, min_score=0.0)

    assert [r["score"] for r in results] == [0.9, 0.6, 0.5]


def test_retrieve_rejects_empty_query():
    with pytest.raises(ValueError):
        retrieve("   ", k=5, min_score=0.3)


def test_retrieve_rejects_invalid_k():
    with pytest.raises(ValueError):
        retrieve("q", k=0, min_score=0.3)


def test_retrieve_rejects_invalid_min_score():
    with pytest.raises(ValueError):
        retrieve("q", k=5, min_score=5.0)


def test_retrieve_empty_hits_returns_empty_list_not_an_error(fake_backend):
    fake_backend.next_query_points = []

    results = retrieve("q", k=5, min_score=0.3)

    assert results == []


def test_retrieve_wraps_backend_failures_distinctly(monkeypatch, fake_backend):
    def _raise(*args, **kwargs):
        raise RuntimeError("qdrant unreachable")

    monkeypatch.setattr(fake_backend, "query_points", _raise)

    with pytest.raises(RetrievalServiceError):
        retrieve("q", k=5, min_score=0.3)
