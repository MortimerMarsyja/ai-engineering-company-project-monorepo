import pipeline
from pipeline import query


def test_query_calls_retrieve_exactly_once_and_passes_result_to_generate_answer(monkeypatch):
    retrieve_calls = []
    generate_calls = []
    sentinel_context = [{"source_document": "d", "section": "s", "text": "t"}]

    def fake_retrieve(question, *, k, min_score):
        retrieve_calls.append((question, k, min_score))
        return sentinel_context

    def fake_generate_answer(question, context):
        generate_calls.append((question, context))
        return "final answer"

    monkeypatch.setattr(pipeline, "retrieve", fake_retrieve)
    monkeypatch.setattr(pipeline, "generate_answer", fake_generate_answer)

    result = query("What are the loyalty tiers?")

    assert result == "final answer"
    assert len(retrieve_calls) == 1
    assert retrieve_calls[0][0] == "What are the loyalty tiers?"
    assert len(generate_calls) == 1
    assert generate_calls[0][1] is sentinel_context


def test_query_passes_empty_context_through_honestly(monkeypatch):
    monkeypatch.setattr(pipeline, "retrieve", lambda question, *, k, min_score: [])

    received = {}

    def fake_generate_answer(question, context):
        received["context"] = context
        return "no info"

    monkeypatch.setattr(pipeline, "generate_answer", fake_generate_answer)

    result = query("unrelated question")

    assert result == "no info"
    assert received["context"] == []
