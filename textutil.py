"""Normalization helpers shared by label matching and app-name guards."""

from __future__ import annotations

import unicodedata


def spelling(text: str) -> str:
    """Lowercase words with single spaces, preserving punctuation inside labels."""
    return " ".join(str(text).lower().split())


def search_key(text: str) -> str:
    """Loose search key: ignore case, diacritics and punctuation."""
    folded = unicodedata.normalize("NFKD", str(text)).casefold()
    chars = [" " if not (c.isalnum()) else c for c in folded if not unicodedata.combining(c)]
    return " ".join("".join(chars).split())
