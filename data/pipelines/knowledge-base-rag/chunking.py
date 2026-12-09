"""Parse docs/company-knowledge-base/ documents into semantic chunks.

Chunking strategy (documented here because setup()'s idempotency and
retrieve()'s usefulness both depend on it):

1. A document is split into "blocks" on blank lines. A block is the unit
   of meaning this module never splits apart unless it is itself oversized
   (see below) — a bullet list together with its lead-in label (e.g.
   "Program tiers:\n- Bronze...\n- Silver...") has no blank line between
   the label and the list in these documents, so it is already one block,
   keeping that rule and its items intact.
2. Each block is assigned a `section` label: the nearest Markdown heading
   above it (#, ##, ###), or — since this corpus mostly uses plain
   paragraphs rather than Markdown subheadings — a short "label:" line
   that directly introduces a block (e.g. "Daily procedure:"), carried
   forward to any later unlabeled block until the next heading/label.
   Falls back to the document's H1 title for the leading block(s).
3. A block under MAX_CHUNK_CHARS becomes exactly one chunk. A block over
   that budget is split at sentence boundaries into multiple chunks —
   never truncated — and `was_split_oversized=True` is reported so this
   is visible, not silent; a single sentence longer than the budget (not
   expected in prose, but handled rather than crashing) is split at word
   boundaries as a last resort, flagged the same way.
4. Each chunk's stored text is prefixed with its document title and
   section ("<title> — <section>\n\n<block text>") so it reads as a
   coherent, standalone unit if retrieved on its own — per the heading
   words also becoming part of what gets embedded, which improves
   retrieval for heading-shaped queries too.

Supported formats: .md and .txt, in the two-letter-language-tagged form
used by this corpus (`<name>.en.md` / `<name>.es.md`) — see
`parse_documents()` for why the language tag is required, not inferred.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

SUPPORTED_SUFFIXES = {".md", ".txt"}
_LANGUAGE_SUFFIX_RE = re.compile(r"\.([a-z]{2})\.(md|txt)$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
# A short, colon-terminated line that is not itself a full sentence (no
# other sentence-ending punctuation) acts as an informal section label in
# this corpus, e.g. "Program tiers:" or "Categorías de proveedores...:".
_PSEUDO_HEADING_RE = re.compile(r"^(?!#)([^.!?:]{1,78}):\s*$")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


class KnowledgeBaseError(ValueError):
    """Raised for a missing corpus directory, unsupported format, or a
    filename that doesn't carry the required language tag — always with a
    specific, actionable message, never a silent skip."""


@dataclass(frozen=True)
class RawDocument:
    path: Path
    filename: str
    title: str
    language: str
    body: str


@dataclass(frozen=True)
class Chunk:
    text: str
    section: str
    chunk_index: int
    source_document: str
    language: str
    was_split_oversized: bool = False


def discover_documents(kb_dir: Path) -> list[Path]:
    """List the corpus files in `kb_dir`, reporting problems explicitly.

    Raises KnowledgeBaseError if the directory is missing, empty, or
    contains a file whose format/filename this module can't parse —
    callers must see that clearly rather than have setup() silently index
    a partial corpus.
    """
    if not kb_dir.exists():
        raise KnowledgeBaseError(f"Knowledge-base directory not found: {kb_dir}")
    entries = sorted(p for p in kb_dir.iterdir() if p.is_file() and not p.name.startswith("."))
    if not entries:
        raise KnowledgeBaseError(f"Knowledge-base directory is empty: {kb_dir}")

    unsupported = [p for p in entries if p.suffix not in SUPPORTED_SUFFIXES]
    if unsupported:
        names = ", ".join(p.name for p in unsupported)
        raise KnowledgeBaseError(
            f"Unsupported document format(s) in {kb_dir}: {names} "
            f"(supported: {sorted(SUPPORTED_SUFFIXES)})"
        )

    untagged = [p for p in entries if not _LANGUAGE_SUFFIX_RE.search(p.name)]
    if untagged:
        names = ", ".join(p.name for p in untagged)
        raise KnowledgeBaseError(
            f"Document(s) missing a language tag (expected '<name>.<lang>.md', "
            f"e.g. 'policy.en.md'): {names}"
        )
    return entries


def load_document(path: Path) -> RawDocument:
    match = _LANGUAGE_SUFFIX_RE.search(path.name)
    assert match is not None  # guaranteed by discover_documents()
    language = match.group(1)

    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        raise KnowledgeBaseError(f"Document is empty: {path}")

    lines = raw.splitlines()
    heading_match = _HEADING_RE.match(lines[0])
    if heading_match and heading_match.group(1) == "#":
        title = heading_match.group(2).strip()
        body = "\n".join(lines[1:]).strip()
    else:
        title = path.stem.split(".")[0].replace("-", " ").replace("_", " ").title()
        body = raw
    if not body:
        raise KnowledgeBaseError(f"Document has a title but no body content: {path}")

    return RawDocument(path=path, filename=path.name, title=title, language=language, body=body)


def parse_documents(kb_dir: Path) -> list[RawDocument]:
    return [load_document(p) for p in discover_documents(kb_dir)]


def _split_blocks(body: str) -> list[str]:
    blocks = re.split(r"\n\s*\n", body)
    return [b.strip() for b in blocks if b.strip()]


def _block_section_and_text(block: str, carried_section: str) -> tuple[str, str]:
    """Return (section_label, block_text), resolving a leading Markdown
    heading or pseudo-heading line, or falling back to the section label
    carried forward from the previous block."""
    first_line, _, rest = block.partition("\n")
    heading_match = _HEADING_RE.match(first_line)
    if heading_match:
        return heading_match.group(2).strip(), rest.strip() or first_line
    pseudo_match = _PSEUDO_HEADING_RE.match(first_line)
    if pseudo_match and _looks_like_list_intro(rest):
        return pseudo_match.group(1).strip(), block
    return carried_section, block


def _looks_like_list_intro(rest: str) -> bool:
    """True only when the line right after a candidate 'label:' line is
    itself a list item — distinguishes a real pseudo-heading (e.g.
    "Program tiers:" before a bullet list) from a sentence that simply
    wraps at a colon (e.g. "...in three categories:\nexpiration, ...")."""
    stripped = rest.strip()
    if not stripped:
        return False
    return bool(re.match(r"^(-|\*|\d+\.)\s+", stripped.splitlines()[0]))


def _split_oversized(text: str, max_chars: int) -> list[str]:
    """Split text that exceeds max_chars at sentence boundaries, packing
    greedily; a single sentence longer than max_chars is split at word
    boundaries as a last resort. Never drops or truncates content."""
    sentences = [s for s in _SENTENCE_SPLIT_RE.split(text) if s]
    pieces: list[str] = []
    current = ""
    for sentence in sentences:
        candidate = f"{current} {sentence}".strip() if current else sentence
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            pieces.append(current)
            current = ""
        if len(sentence) <= max_chars:
            current = sentence
        else:
            words = sentence.split(" ")
            word_chunk = ""
            for word in words:
                word_candidate = f"{word_chunk} {word}".strip() if word_chunk else word
                if len(word_candidate) <= max_chars:
                    word_chunk = word_candidate
                else:
                    if word_chunk:
                        pieces.append(word_chunk)
                    word_chunk = word
            if word_chunk:
                current = word_chunk
    if current:
        pieces.append(current)
    return pieces


def chunk_document(doc: RawDocument, *, max_chunk_chars: int) -> list[Chunk]:
    chunks: list[Chunk] = []
    carried_section = doc.title
    chunk_index = 0

    for block in _split_blocks(doc.body):
        section, block_text = _block_section_and_text(block, carried_section)
        carried_section = section

        if len(block_text) <= max_chunk_chars:
            pieces, was_split = [block_text], False
        else:
            pieces, was_split = _split_oversized(block_text, max_chunk_chars), True

        header = doc.title if section == doc.title else f"{doc.title} — {section}"
        for piece in pieces:
            chunks.append(
                Chunk(
                    text=f"{header}\n\n{piece}",
                    section=section,
                    chunk_index=chunk_index,
                    source_document=doc.filename,
                    language=doc.language,
                    was_split_oversized=was_split,
                )
            )
            chunk_index += 1

    return chunks


def chunk_all_documents(kb_dir: Path, *, max_chunk_chars: int) -> dict[str, list[Chunk]]:
    """Return {filename: chunks} for every document currently in kb_dir."""
    return {doc.filename: chunk_document(doc, max_chunk_chars=max_chunk_chars) for doc in parse_documents(kb_dir)}
