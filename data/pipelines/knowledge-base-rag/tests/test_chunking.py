import pytest

from chunking import (
    KnowledgeBaseError,
    chunk_all_documents,
    chunk_document,
    parse_documents,
)


def test_discover_and_parse_real_documents():
    from pathlib import Path

    real_kb_dir = Path(__file__).resolve().parents[4] / "docs" / "company-knowledge-base"
    docs = parse_documents(real_kb_dir)
    assert len(docs) == 4
    filenames = {d.filename for d in docs}
    assert "brasaland-loyalty-program.en.md" in filenames
    assert "brasaland-supplier-ordering.es.md" in filenames
    languages = {d.filename: d.language for d in docs}
    assert languages["brasaland-loyalty-program.en.md"] == "en"
    assert languages["brasaland-supplier-ordering.es.md"] == "es"


def test_missing_kb_dir_raises_clear_error(tmp_path):
    missing = tmp_path / "does-not-exist"
    with pytest.raises(KnowledgeBaseError, match="not found"):
        parse_documents(missing)


def test_empty_kb_dir_raises_clear_error(tmp_path):
    with pytest.raises(KnowledgeBaseError, match="empty"):
        parse_documents(tmp_path)


def test_unsupported_format_is_reported_clearly(tmp_path):
    (tmp_path / "notes.en.pdf").write_bytes(b"%PDF-1.4 fake")
    with pytest.raises(KnowledgeBaseError, match="Unsupported document format"):
        parse_documents(tmp_path)


def test_missing_language_tag_is_reported_clearly(tmp_path):
    (tmp_path / "policy.md").write_text("# Policy\n\nSome content.\n", encoding="utf-8")
    with pytest.raises(KnowledgeBaseError, match="language tag"):
        parse_documents(tmp_path)


def test_pseudo_heading_requires_a_following_list(tmp_path):
    """A sentence that merely wraps at a colon must not be mistaken for a
    'label:' pseudo-heading — only a colon-line directly followed by a
    list item counts."""
    (tmp_path / "doc.en.md").write_text(
        "# Doc Title\n\n"
        "Every item must be logged in three categories:\n"
        "expiration, error, and shrinkage.\n\n"
        "Daily procedure:\n- Step one\n- Step two\n",
        encoding="utf-8",
    )
    doc = parse_documents(tmp_path)[0]
    chunks = chunk_document(doc, max_chunk_chars=700)

    first = chunks[0]
    assert first.section == "Doc Title"
    assert "three categories" in first.text

    second = chunks[1]
    assert second.section == "Daily procedure"
    assert "Step one" in second.text


def test_list_block_stays_intact(tmp_path):
    (tmp_path / "doc.en.md").write_text(
        "# Doc Title\n\nTiers:\n- Bronze\n- Silver\n- Gold\n",
        encoding="utf-8",
    )
    doc = parse_documents(tmp_path)[0]
    chunks = chunk_document(doc, max_chunk_chars=700)

    tier_chunks = [c for c in chunks if "Bronze" in c.text]
    assert len(tier_chunks) == 1
    assert "Silver" in tier_chunks[0].text
    assert "Gold" in tier_chunks[0].text


def test_chunk_is_prefixed_with_title_and_section_for_standalone_context(tmp_path):
    (tmp_path / "doc.en.md").write_text(
        "# Waste Protocol\n\nRules:\n- Rule one\n- Rule two\n",
        encoding="utf-8",
    )
    doc = parse_documents(tmp_path)[0]
    chunks = chunk_document(doc, max_chunk_chars=700)
    rule_chunk = [c for c in chunks if "Rule one" in c.text][0]
    assert rule_chunk.text.startswith("Waste Protocol — Rules")


def test_leading_block_header_is_not_duplicated(tmp_path):
    (tmp_path / "doc.en.md").write_text("# Waste Protocol\n\nIntro paragraph.\n", encoding="utf-8")
    doc = parse_documents(tmp_path)[0]
    chunks = chunk_document(doc, max_chunk_chars=700)
    assert chunks[0].text.startswith("Waste Protocol\n\n")
    assert chunks[0].text.count("Waste Protocol") == 1


def test_oversized_section_is_split_not_truncated(tmp_path):
    sentence = "This is one sentence about Brasaland operations and nothing else. "
    big_paragraph = sentence * 40  # comfortably over any reasonable chunk budget
    (tmp_path / "doc.en.md").write_text(f"# Big Doc\n\n{big_paragraph}\n", encoding="utf-8")
    doc = parse_documents(tmp_path)[0]

    chunks = chunk_document(doc, max_chunk_chars=200)

    assert len(chunks) > 1
    assert all(c.was_split_oversized for c in chunks)
    assert all(len(c.text) <= 200 + len("Big Doc\n\n") for c in chunks)
    # No content lost: every sentence fragment from the source reappears somewhere.
    reconstructed = " ".join(c.text.split("\n\n", 1)[1] for c in chunks)
    assert reconstructed.count("Brasaland operations") == 40


def test_chunk_index_is_sequential_per_document(tmp_path):
    (tmp_path / "doc.en.md").write_text(
        "# Doc\n\nFirst.\n\nSecond.\n\nThird.\n",
        encoding="utf-8",
    )
    doc = parse_documents(tmp_path)[0]
    chunks = chunk_document(doc, max_chunk_chars=700)
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))


def test_chunk_all_documents_keys_by_filename(tmp_path):
    (tmp_path / "a.en.md").write_text("# A\n\nContent A.\n", encoding="utf-8")
    (tmp_path / "b.es.md").write_text("# B\n\nContenido B.\n", encoding="utf-8")
    result = chunk_all_documents(tmp_path, max_chunk_chars=700)
    assert set(result.keys()) == {"a.en.md", "b.es.md"}
