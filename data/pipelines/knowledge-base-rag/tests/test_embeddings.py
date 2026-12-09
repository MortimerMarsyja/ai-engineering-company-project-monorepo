import httpx
import pytest

import config
from embeddings import EmbeddingServiceError, embed


@pytest.fixture(autouse=True)
def gateway_env(monkeypatch):
    monkeypatch.setenv("LLM_GATEWAY_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("LLM_GATEWAY_API_KEY", "test-key")


def _fake_response(vector, status_code=200):
    request = httpx.Request("POST", "https://llm.example.test/v1/embeddings")
    return httpx.Response(status_code, json={"data": [{"embedding": vector}]}, request=request)


def test_embed_rejects_empty_string():
    with pytest.raises(ValueError):
        embed("")


def test_embed_rejects_whitespace_only_string():
    with pytest.raises(ValueError):
        embed("   \n\t ")


def test_embed_returns_vector_on_success(monkeypatch):
    expected = [0.1] * config.EMBEDDING_DIM
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _fake_response(expected))

    result = embed("hola")

    assert result == expected


def test_embed_rejects_dimension_mismatch(monkeypatch):
    wrong_size_vector = [0.1] * (config.EMBEDDING_DIM - 1)
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _fake_response(wrong_size_vector))

    with pytest.raises(EmbeddingServiceError, match="dimensions"):
        embed("hola")


def test_embed_rejects_empty_vector(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _fake_response([]))

    with pytest.raises(EmbeddingServiceError, match="empty or invalid"):
        embed("hola")


def test_embed_raises_on_http_error(monkeypatch):
    def _raise(*args, **kwargs):
        request = httpx.Request("POST", "https://llm.example.test/v1/embeddings")
        response = httpx.Response(500, request=request)
        raise httpx.HTTPStatusError("boom", request=request, response=response)

    monkeypatch.setattr(httpx, "post", _raise)

    with pytest.raises(EmbeddingServiceError, match="HTTP 500"):
        embed("hola")


def test_embed_raises_on_connection_error(monkeypatch):
    def _raise(*args, **kwargs):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "post", _raise)

    with pytest.raises(EmbeddingServiceError, match="Could not reach"):
        embed("hola")


def test_embed_missing_gateway_config_fails_loudly(monkeypatch):
    monkeypatch.delenv("LLM_GATEWAY_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_GATEWAY_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="LLM_GATEWAY_BASE_URL"):
        embed("hola")
