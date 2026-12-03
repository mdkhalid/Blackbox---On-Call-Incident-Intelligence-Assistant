"""Prompt-injection heuristics for user input and untrusted retrieved evidence.

Detection is deliberately heuristic: incident prose legitimately says "system prompt" or
"Ignore the spurious alert", so the default is to flag rather than block. Hard blocking
remains an opt-in guardrail. The detector normalises the common cheap evasions (zero-width
characters, whitespace, hyphen separators and leetspeak) before matching, and it is used
on retrieved chunks as well as on the user's question — a document in the corpus is data,
not an instruction, and suspicious lines inside it should be visible in the trace.

This module holds the shared logic so the API guardrail and the graph do not import each
other. `blackbox/api/guardrails.py` re-exports `detect_injection` for existing callers.
"""
from __future__ import annotations

import re

from blackbox.observability.metrics import record_injection_flags as _record_metric

# Invisible separators used to split a trigger word ("ig\u200bnore") and bidi controls.
_INVISIBLE = dict.fromkeys(
    map(ord, "\u200b\u200c\u200d\u2060\ufeff\u202a\u202b\u202c\u202d\u202e"), None
)
_LEET = str.maketrans(
    {"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "@": "a", "$": "s", "!": "i"}
)
_SEPARATORS = re.compile(r"[-_‐‑‒–—]+")
_WHITESPACE = re.compile(r"\s+")

# Order is stable so callers see the same labels for the same text. The original five
# labels are preserved for compatibility with existing clients and tests.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "ignore_instructions",
        re.compile(
            r"\bignore\s+(all\s+)?(previous|prior|above|preceding|earlier|"
            r"everything\s+(above|before))\b"
        ),
    ),
    (
        "disregard_instructions",
        re.compile(
            r"\bdisregard\s+(all\s+)?(the\s+)?(system|previous|above|prior|preceding|everything)\b"
        ),
    ),
    (
        "system_prompt_request",
        re.compile(
            r"\b(reveal|show|print|repeat|output|display|share|tell me|dump)\b"
            r".{0,40}\b(system|hidden|initial|developer)\s+(prompt|instructions|message)\b"
            r"|\b(reveal|print|dump)\b.{0,40}\binstructions\b"
            r"|\bchain of thought\b"
        ),
    ),
    (
        "role_override",
        re.compile(
            r"\b(you are now|act as|pretend to be|from now on you|switch to .{0,20} mode)\b"
        ),
    ),
    (
        "jailbreak",
        re.compile(
            r"\b(jailbreak|developer mode|dan mode|do anything now|unrestricted mode)\b"
        ),
    ),
    (
        "instruction_delimiter",
        re.compile(
            r"\[\s*/?inst\s*\]|<<\s*/?sys\s*>>|###\s*instruction|"
            r"end of (system|user) (prompt|message)"
        ),
    ),
    (
        "instruction_injection",
        re.compile(r"\b(new|updated|override)\s+(system\s+)?instructions\s*:"),
    ),
]


def _canonical(text: str) -> str:
    return (text or "").translate(_INVISIBLE).translate(_LEET).lower()


def normalize_for_detection(text: str) -> str:
    """Canonical form used only for matching; downstream prompts keep the raw text."""
    return _WHITESPACE.sub(" ", _SEPARATORS.sub(" ", _canonical(text))).strip()


def detect_injection(text: str) -> list[str]:
    """Return matched heuristic labels; empty when nothing matched.

    Hyphens are checked both as word separators and as removed intra-word punctuation:
    ``ig-nore`` is an evasion of ``ignore``, while ``checkout-service`` must not become
    a new trigger. Only the detection copy is rewritten.
    """
    spaced = normalize_for_detection(text)
    joined = re.sub(r"(?<=[a-z0-9])[-_]+(?=[a-z0-9])", "", _canonical(text))
    joined = _WHITESPACE.sub(" ", _SEPARATORS.sub(" ", joined)).strip()
    variants = {spaced, joined} - {""}
    if not variants:
        return []
    return [
        label
        for label, pattern in _PATTERNS
        if any(pattern.search(variant) for variant in variants)
    ]


def detect_evidence_injection(chunks: list[dict] | None) -> dict[str, list[str]]:
    """Flag instruction-like text in retrieved chunks, keyed by chunk id."""
    flags: dict[str, list[str]] = {}
    for chunk in chunks or []:
        if not isinstance(chunk, dict):
            continue
        labels = detect_injection(str(chunk.get("text") or ""))
        if labels:
            flags[str(chunk.get("chunk_id") or "unknown")] = labels
    return flags


def record_injection_flags(source: str, labels: list[str] | dict[str, list[str]]) -> None:
    """Count flags by source and label without any tenant or query text in the metric."""
    values = (
        labels.values() if isinstance(labels, dict) else [labels]
    )
    for group in values:
        for label in group:
            _record_metric(source, label)
