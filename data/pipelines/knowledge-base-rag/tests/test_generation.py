import httpx
import pytest

import config
from generation import GenerationServiceError, generate_answer


@pytest.fixture(autouse=True)
def gateway_env(monkeypatch):
    monkeypatch.setenv("LLM_GATEWAY_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("LLM_GATEWAY_API_KEY", "test-key")


def _fake_chat_response(content, status_code=200):
    request = httpx.Request("POST", "https://llm.example.test/v1/chat/completions")
    return httpx.Response(status_code, json={"choices": [{"message": {"content": content}}]}, request=request)


def test_empty_context_returns_honest_fallback_without_calling_the_model(monkeypatch):
    def _fail(*args, **kwargs):
        raise AssertionError("generate_answer() must not call the gateway with empty context")

    monkeypatch.setattr(httpx, "post", _fail)

    answer = generate_answer("What are the loyalty tiers?", [])

    assert isinstance(answer, str)
    assert config.COMPANY_NAME in answer


def test_generate_answer_calls_gateway_with_context(monkeypatch):
    captured = {}

    def _fake_post(url, headers, json, timeout):
        captured["url"] = url
        captured["json"] = json
        return _fake_chat_response("Bronze, Silver, Gold.")

    monkeypatch.setattr(httpx, "post", _fake_post)

    context = [{"source_document": "loyalty.en.md", "section": "Program tiers", "text": "Bronze, Silver, Gold tiers exist."}]
    answer = generate_answer("What are the loyalty tiers?", context)

    assert answer == "Bronze, Silver, Gold."
    assert captured["url"].endswith("/chat/completions")
    assert captured["json"]["model"] == config.GENERATION_MODEL
    user_message = captured["json"]["messages"][-1]["content"]
    assert "Bronze, Silver, Gold tiers exist." in user_message
    assert "loyalty.en.md" in user_message


def test_system_prompt_restricts_answers_to_context_and_flags_injection_risk(monkeypatch):
    captured = {}

    def _fake_post(url, headers, json, timeout):
        captured["json"] = json
        return _fake_chat_response("ok")

    monkeypatch.setattr(httpx, "post", _fake_post)

    generate_answer("q", [{"source_document": "d", "section": "s", "text": "t"}])

    system_message = captured["json"]["messages"][0]["content"]
    assert "ONLY" in system_message
    assert "Never invent" in system_message
    assert "reference material" in system_message
    assert config.COMPANY_NAME in system_message


def test_generate_answer_rejects_empty_question():
    with pytest.raises(ValueError):
        generate_answer("", [{"source_document": "d", "section": "s", "text": "t"}])


def test_generate_answer_rejects_none_context():
    with pytest.raises(ValueError):
        generate_answer("q", None)


def test_generate_answer_raises_on_http_error(monkeypatch):
    def _raise(*args, **kwargs):
        request = httpx.Request("POST", "https://llm.example.test/v1/chat/completions")
        response = httpx.Response(500, request=request)
        raise httpx.HTTPStatusError("boom", request=request, response=response)

    monkeypatch.setattr(httpx, "post", _raise)

    with pytest.raises(GenerationServiceError, match="HTTP 500"):
        generate_answer("q", [{"source_document": "d", "section": "s", "text": "t"}])


def test_context_assembly_drops_whole_chunks_not_partial_text(monkeypatch):
    captured = {}

    def _fake_post(url, headers, json, timeout):
        captured["json"] = json
        return _fake_chat_response("ok")

    monkeypatch.setattr(httpx, "post", _fake_post)
    monkeypatch.setattr(config, "MAX_CONTEXT_CHARS", 50)

    context = [
        {"source_document": "a.en.md", "section": "s", "text": "short chunk one."},
        {"source_document": "b.en.md", "section": "s", "text": "this second chunk is much longer and should not fit in the tiny budget."},
    ]
    generate_answer("q", context)

    user_message = captured["json"]["messages"][-1]["content"]
    assert "short chunk one." in user_message
    assert "this second chunk is much longer" not in user_message
