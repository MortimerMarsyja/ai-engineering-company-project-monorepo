"""Compliance rules — §5 of docs/brasaland-BRIEFING-arbitraje.es.md,
applied by the compliance evaluator (evaluators.py).

Deterministic, not an LLM call — same rationale Milestone 8's
guardrails.py and question_router.py already documented in this repo:
an LLM judging compliance against brand/legal rules is exactly the kind
of decision-with-real-effects (it gates whether a section can be sent to
a client) this codebase keeps in code, not model judgment. Every rule is
a pure function: section text in, (passed, violations) out.

PENDIENTE DE VERIFICACIÓN: the briefing says "ninguna propuesta puede
mencionar nombres de competidores" but never names Brasaland's actual
competitors anywhere in any document available to this pipeline. The
names below are explicitly ILLUSTRATIVE PLACEHOLDERS used only to prove
the no-competitor-names MECHANISM works — they are not a verified,
real list of Brasaland's competitors, and this rule as shipped will not
catch a real competitor name absent from this placeholder list. A real
roster (or a lookup service) would need to come from the business, not
be invented here.

Rule-level checks are deliberately applied per SECTION, not to a merged
final document — a documented simplification over the more natural
reading of "toda propuesta" (the whole synthesized proposal, which would
be Part 3/synthesis' concern once sections are merged). See
docs/designs/rfp-response-generation.md for why.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_MONEY_RE = re.compile(r"(\$\s?\d[\d.,]*|\b\d[\d.,]*\s*(USD|COP|d[oó]lares|pesos)\b)", re.IGNORECASE)
_USD_RE = re.compile(r"\bUSD\b|\bd[oó]lares\b|US\$", re.IGNORECASE)
_COP_RE = re.compile(r"\bCOP\b|\bpesos\b", re.IGNORECASE)

_QUALITY_RE = re.compile(r"calidad\s+consistente", re.IGNORECASE)
_WARMTH_RE = re.compile(r"experiencia\s+c[áa]lida", re.IGNORECASE)
_SPEED_RE = re.compile(r"velocidad\s+de\s+servicio", re.IGNORECASE)

_SLA_DAYS_RE = re.compile(r"(\d+)\s*d[ií]as?(?:\s+h[áa]biles)?", re.IGNORECASE)
_SLA_CONTEXT_RE = re.compile(r"montaje|instalaci[oó]n|entrega|implementaci[oó]n", re.IGNORECASE)

# PLACEHOLDER names only — see module docstring.
_COMPETITOR_NAMES = ("QuickServe Catering Co.", "Fiesta Catering Group")

_VALIDITY_RE = re.compile(
    r"v[aá]lid[ao]\s+por\s+30\s+d[ií]as|vigencia\s+de\s+30\s+d[ií]as|validez.{0,20}30\s+d[ií]as",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RuleViolation:
    rule_id: str
    reason: str
    excerpt: str


def _excerpt(text: str, start: int, end: int, *, window: int = 40) -> str:
    return text[max(0, start - window) : end + window].strip()


def check_price_dual_currency(text: str) -> list[RuleViolation]:
    """Rule `price-dual-currency`: any price mentioned must appear with
    both COP and USD somewhere in the section. A section with no price
    at all has nothing to flag — passes trivially."""
    match = _MONEY_RE.search(text)
    if match is None:
        return []
    has_usd = bool(_USD_RE.search(text))
    has_cop = bool(_COP_RE.search(text))
    if has_usd and has_cop:
        return []
    missing = [c for c, present in (("USD", has_usd), ("COP", has_cop)) if not present]
    return [
        RuleViolation(
            rule_id="price-dual-currency",
            reason=f"A price is mentioned without both currencies; missing: {', '.join(missing)}.",
            excerpt=_excerpt(text, match.start(), match.end()),
        )
    ]


def check_brand_pillars_mentioned(text: str) -> list[RuleViolation]:
    """Rule `brand-pillars-mentioned`: the three brand pillars must each
    be mentioned, verbatim, at least once."""
    missing = [
        label
        for label, pattern in (
            ("calidad consistente", _QUALITY_RE),
            ("experiencia cálida", _WARMTH_RE),
            ("velocidad de servicio", _SPEED_RE),
        )
        if not pattern.search(text)
    ]
    if not missing:
        return []
    return [
        RuleViolation(
            rule_id="brand-pillars-mentioned",
            reason=f"Missing brand pillar phrase(s): {', '.join(missing)}.",
            excerpt=text[:80].strip(),
        )
    ]


def check_min_setup_sla(text: str) -> list[RuleViolation]:
    """Rule `min-setup-sla-10-days`: no setup/delivery/installation
    promise under 10 business days."""
    violations: list[RuleViolation] = []
    for match in _SLA_DAYS_RE.finditer(text):
        days = int(match.group(1))
        window_text = _excerpt(text, match.start(), match.end(), window=60)
        if days < 10 and _SLA_CONTEXT_RE.search(window_text):
            violations.append(
                RuleViolation(
                    rule_id="min-setup-sla-10-days",
                    reason=f"Promises a {days}-day setup/delivery time (minimum is 10 business days).",
                    excerpt=window_text,
                )
            )
    return violations


def check_no_competitor_names(text: str) -> list[RuleViolation]:
    """Rule `no-competitor-names` (see module docstring's PENDIENTE DE
    VERIFICACIÓN note on the placeholder name list)."""
    violations = []
    lowered = text.lower()
    for name in _COMPETITOR_NAMES:
        idx = lowered.find(name.lower())
        if idx != -1:
            violations.append(
                RuleViolation(
                    rule_id="no-competitor-names",
                    reason=f"Mentions a competitor name: {name!r}.",
                    excerpt=_excerpt(text, idx, idx + len(name)),
                )
            )
    return violations


def check_offer_validity(text: str) -> list[RuleViolation]:
    """Rule `offer-validity-30-days`: the offer's 30-day validity period
    must be stated."""
    if _VALIDITY_RE.search(text):
        return []
    return [
        RuleViolation(
            rule_id="offer-validity-30-days",
            reason="No 30-day offer validity period is stated.",
            excerpt=text[:80].strip(),
        )
    ]


# Order matters only for reporting (rule_ids reflects this order);
# evaluation itself is independent per rule.
RULE_CHECKS = (
    ("price-dual-currency", check_price_dual_currency),
    ("brand-pillars-mentioned", check_brand_pillars_mentioned),
    ("min-setup-sla-10-days", check_min_setup_sla),
    ("no-competitor-names", check_no_competitor_names),
    ("offer-validity-30-days", check_offer_validity),
)
