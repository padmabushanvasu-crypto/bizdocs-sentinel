"""Remove personal and financial details from text before it leaves the server.

Kept on purpose: document numbers (GRN-26-27/614, DC-1087), item codes (230331 F1),
quantities. Those are what the investigation needs, and they are 8 digits or fewer.
Screenshots cannot be redacted this way; that limitation is documented.
"""
from __future__ import annotations

import re

_RULES = [
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "[email]"),
    (re.compile(r"\b[\w.-]{2,}@(ok|ax|yb|ib|upi|pay|paytm|ybl|apl|axl|okicici|oksbi|okhdfcbank|okaxis)\w*\b", re.I), "[upi]"),
    (re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b"), "[ifsc]"),
    (re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b"), "[pan]"),
    (re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]Z[0-9A-Z]\b"), "[gstin]"),
    (re.compile(r"(?<![\w/-])\+?\d[\d -]{8,}\d(?![\w/-])"), "PHONE_RULE"),  # phones, accounts, Aadhaar
]


PHONE_SHAPES = {(5, 5), (3, 3, 4), (4, 3, 3), (2, 3, 4)}  # Indian mobile; UAE mobile and landline


def _long_number(m: re.Match) -> str:
    """Mask phone/account/Aadhaar-like numbers, but keep item-code and quantity lists."""
    raw = m.group(0)
    groups = [g for g in re.split(r"[ -]+", raw.lstrip("+")) if g]
    digits = sum(len(g) for g in groups)
    if raw.startswith("+"):
        return "[number]" if digits >= 9 else raw      # international phone
    if len(groups) == 1:
        return "[number]" if digits >= 10 else raw     # 9840950950, account numbers
    if groups[0] in ("91", "0", "971", "00971", "0091") and len(groups) > 1:
        groups = groups[1:]
    return "[number]" if tuple(len(g) for g in groups) in PHONE_SHAPES else raw


def redact_text(text: str | None) -> str:
    if not text:
        return ""
    for pattern, repl in _RULES:
        text = pattern.sub(_long_number if repl == "PHONE_RULE" else repl, text)
    return text
