"""Tokenization for the indexer and the search query.

Rules:
  - Split on any non-letter, non-digit character (Unicode-aware).
  - Case-fold (handles German ß, Turkish I/İ, etc.).
  - Drop stop words and tokens shorter than 2 characters.
  - Keep Unicode letters as-is (no stemming, no transliteration).

Both the indexer and the searcher call `tokenize()`. They MUST use the same
rules or queries won't match postings.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter

# Split on runs of non-(letter|digit). Unicode-aware thanks to \w and re.UNICODE
# (default in Python 3). We use a hand-written regex that allows an apostrophe
# inside a token (don't → dont → "don't" folded to "dont"), and explicitly
# excludes underscore so URLs-like-this don't merge.
_TOKEN_RE = re.compile(r"[^\W_]+(?:'[^\W_]+)*", re.UNICODE)

_STOPWORDS = frozenset(
    """
    a an the and or but if then else for of to in on at by with as is are was were
    be been being have has had do does did will would should could can may might
    it its it's this that these those i you he she we they me him her us them
    my your his their our mine yours hers theirs not no nor so too very just
    from into onto over under out up down about against between through during
    after before above below why how where when what which who whom whose
    """.split()
)


def _normalize(tok: str) -> str:
    # casefold is stronger than lower() for Unicode; strip combining marks.
    tok = tok.casefold()
    # NFKD + drop combining chars: café → cafe. This improves recall for
    # queries typed without accents.
    tok = "".join(
        c for c in unicodedata.normalize("NFKD", tok)
        if not unicodedata.combining(c)
    )
    # Drop internal apostrophes: "don't" → "dont".
    tok = tok.replace("'", "")
    return tok


def tokenize(text: str) -> list[str]:
    if not text:
        return []
    out: list[str] = []
    for m in _TOKEN_RE.finditer(text):
        tok = _normalize(m.group(0))
        if len(tok) < 2:
            continue
        if tok in _STOPWORDS:
            continue
        out.append(tok)
    return out


def term_counts(text: str) -> dict[str, int]:
    return dict(Counter(tokenize(text)))
