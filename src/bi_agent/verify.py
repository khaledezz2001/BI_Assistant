"""Check that the figures in an answer really came from a tool result."""

from __future__ import annotations

import math
import re

_THRESHOLD_BEFORE = re.compile(
    r"\b(over|more than|less than|under|at least|above|below|older than|newer than|up to)\s*(aed\s*)?$",
    re.IGNORECASE,
)
_NUM_PATTERN = re.compile(r"(?<![\w.])-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![\w.])-?\d+(?:\.\d+)?")


_ANY_DIGIT = re.compile(r"\d+(?:[.,]\d+)*")
# Document-style codes: AD2600282, T-2026-001, Q-2210
_CODE = re.compile(r"\b[A-Z]{1,6}-?\d[\d-]*\d(?:CR)?\b")


def has_new_figures(answer: str, sources: list[str]) -> bool:
    """True when the answer holds any figure, however small, that no source text has."""
    known = {m.replace(",", "") for text in sources for m in _ANY_DIGIT.findall(text or "")}
    return any(m.replace(",", "") not in known for m in _ANY_DIGIT.findall(answer or ""))


def _numbers(text: str) -> set[float]:
    return {round(float(m.replace(",", "")), 2) for m in _NUM_PATTERN.findall(text or "")}


def unverified_numbers(answer: str, sources: list[str]) -> list[str]:
    """Numbers (>= 100, not a year) and document codes in the answer that appear in no source text.

    Dropping the cents or the minus sign is fine; round thresholds ("over 700 days") are skipped.
    A sum the model worked out itself is reported too: totals must come from the data.
    """
    seen: set[float] = set()
    for text in sources:
        for n in _numbers(text):
            seen |= {abs(n), float(math.floor(abs(n))), float(math.floor(abs(n) + 0.5))}
    flagged: list[str] = []
    for m in _NUM_PATTERN.finditer(answer or ""):
        raw = m.group(0)
        val = abs(round(float(raw.replace(",", "")), 2))
        is_year = "," not in raw and "." not in raw and 1900 <= val <= 2100
        is_threshold = bool(_THRESHOLD_BEFORE.search(answer[max(0, m.start() - 20):m.start()])) and val % 10 == 0
        if val < 100 or is_year or is_threshold or val in seen:
            continue
        if raw not in flagged:
            flagged.append(raw)
    everything = " ".join(sources).upper()
    for code in _CODE.findall(answer or ""):
        if sum(ch.isdigit() for ch in code) >= 4 and code.upper() not in everything and code not in flagged:
            flagged.append(code)
    return flagged
