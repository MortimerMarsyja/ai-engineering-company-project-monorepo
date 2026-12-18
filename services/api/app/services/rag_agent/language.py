"""Resolves which language ("es"|"en") a turn's user-facing text should
be written in — docs/company-knowledge-base/brasaland-memory-politics.md
("Company constraints"): Brasaland operates bilingually, and the whole
propose/confirm/reject/expire/permission flow, not just the main
RAG/tool answer, must follow the conversation's own base language. O-M11
(docs/designs/agent-memory.md §9) tracked this as a real, found-but-not-
yet-fixed gap; this module is what closes it.

Resolution order, cheapest/most-certain signal first (never an LLM call —
same "deterministic, no extra gateway round-trip" reasoning
question_router.py's own docstring gives for using rules over a model
here):

  1. An explicit request in the message itself ("responde en inglés" /
     "answer in english") — a small, conservative phrase list, same
     philosophy as question_router.py's own intent word lists: a false
     negative just falls through to step 2 (safe), a false positive only
     changes which language the SAME content is shown in (never changes
     what gets classified/saved).
  2. The message's own language, by a lightweight, deterministic lexical
     heuristic (diacritics + a short, curated function-word list on each
     side). Never a tie-breaker word shared by both languages (a bare
     "ok"/"sí" alone resolves to neither — see step 3, this is
     intentional, not a gap: the task's own example, "OK", must fall
     through to the conversation's previous language, not get guessed).
  3. For a short/ambiguous reply the heuristic can't call either way,
     the previous turn's resolved language for this SAME conversation,
     if one was recorded (tracing.get_conversation_language).
  4. "es" — this codebase's long-standing default, only when none of the
     above apply (a brand-new conversation's first, genuinely ambiguous
     turn, with no previous language on record).
"""

from __future__ import annotations

import re
from typing import Literal

Language = Literal["es", "en"]

_EXPLICIT_REQUEST: dict[Language, tuple[str, ...]] = {
    "es": ("en español", "en espanol", "responde en español", "contesta en español"),
    "en": ("in english", "answer in english", "respond in english", "reply in english"),
}

# Deliberately NOT included on either side: "ok", "sí"/"yes" alone,
# "ticket", or any other word genuinely common to both languages in this
# domain — those must fall through to the previous-turn fallback (step
# 3), never get silently guessed one way. Scored by TOKEN membership
# (not substring), so a Spanish proper noun inside an English sentence
# (e.g. "Medellín" in the briefing's own literal example 1) doesn't
# wrongly flip the whole sentence's language on its own — a diacritic
# only adds ONE point toward "es", same weight as any other single
# stopword hit, so it's outvoted by the sentence's real, dominant
# language rather than deciding it outright.
_SPANISH_STOPWORDS = frozenset(
    {
        "el", "la", "los", "las", "de", "del", "en", "un", "una", "su", "sus", "con",
        "por", "para", "que", "esta", "estan", "son", "es", "al", "se", "lo", "le",
        "les", "tu", "mi", "nos", "pero", "como", "desde", "hasta", "sobre", "entre",
        "sucursal", "proveedor", "entrega", "entregan", "horario", "cierra", "abre",
        "necesito", "puedes", "tienes", "gracias", "corrige", "guardalo",
        "qué", "cómo", "cuál", "dónde", "está", "política", "corrección",
        "guárdalo",
    }
)
_ENGLISH_STOPWORDS = frozenset(
    {
        "the", "is", "was", "were", "that", "this", "now", "and", "to", "of", "for",
        "at", "on", "in", "with", "has", "have", "had", "changed", "closes", "opens",
        "location", "weekends", "month", "last", "please", "can", "could", "do",
        "does", "need", "what", "how", "where", "which", "branch", "supplier",
        "delivery", "delivers", "hours", "save", "policy", "correct", "wrong",
    }
)

_SPANISH_CHARS = re.compile(r"[áéíóúñ¿¡]")
_WORD_RE = re.compile(r"[a-záéíóúñ]+")


def detect_explicit_request(text: str) -> Language | None:
    normalized = text.lower()
    for lang, phrases in _EXPLICIT_REQUEST.items():
        if any(phrase in normalized for phrase in phrases):
            return lang
    return None


def _lexical_guess(text: str) -> Language | None:
    tokens = _WORD_RE.findall(text.lower())
    es_hits = sum(1 for t in tokens if t in _SPANISH_STOPWORDS)
    en_hits = sum(1 for t in tokens if t in _ENGLISH_STOPWORDS)
    if _SPANISH_CHARS.search(text):
        es_hits += 1
    if es_hits == 0 and en_hits == 0:
        return None
    if es_hits > en_hits:
        return "es"
    if en_hits > es_hits:
        return "en"
    return None  # a genuine tie is still ambiguous — step 3 decides


def resolve_language(text: str, *, previous_language: Language | None) -> Language:
    explicit = detect_explicit_request(text)
    if explicit is not None:
        return explicit
    guess = _lexical_guess(text)
    if guess is not None:
        return guess
    if previous_language is not None:
        return previous_language
    return "es"
