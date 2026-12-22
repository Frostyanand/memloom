"""Unicode-aware word splitting shared by retrieval, grounding, the hash embedder and normalisation.

The first versions used `[a-z0-9]+` everywhere, which silently turned every Hindi, Arabic, Cyrillic or Chinese sentence into the empty
string: all such texts shared one hash (so one statement tombstoned or de-duplicated every other), had no lexical vector and could not
be grounded. A word is a run of letters/digits/underscore plus the combining marks that belong to them (Devanagari vowel signs etc.)."""
from __future__ import annotations

import unicodedata


def _keep(c: str) -> bool:
    return c.isalnum() or c == "_" or unicodedata.category(c)[0] == "M"


def words(text: str, *, underscore: bool = True) -> list[str]:
    """Lower-cased words of `text`. Every character that is not a letter, digit or combining mark separates words."""
    out, cur = [], []
    for c in unicodedata.normalize("NFKC", text or ""):
        if _keep(c) and (underscore or c != "_"):
            cur.append(c)
        elif cur:
            out.append("".join(cur).casefold())
            cur = []
    if cur:
        out.append("".join(cur).casefold())
    return out
