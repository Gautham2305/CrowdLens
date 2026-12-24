"""Deterministic comparisons for human-readable, observed task evidence."""

import unicodedata


def normalize_visible_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).casefold().split())


def matches_visible_name(expected: str, observed: list[str]) -> bool:
    target = normalize_visible_text(expected)
    return bool(target and any(normalize_visible_text(name) == target for name in observed))
