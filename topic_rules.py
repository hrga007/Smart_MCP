"""Local topic vocabulary. Rules describe subjects, never a claim's validity.

Prefer narrow identifiers to broad words. Never use a shared person, session,
project, attachment, or the text appended by reconcile() as a grouping key.
"""
from __future__ import annotations

import re
import unicodedata


def fold(text: str) -> str:
    text = unicodedata.normalize("NFD", text.casefold().replace("đ", "d"))
    return "".join(ch for ch in text if not unicodedata.combining(ch))
