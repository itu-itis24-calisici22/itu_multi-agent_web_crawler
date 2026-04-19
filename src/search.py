"""Search interface. Returns (url, origin, depth) triples ranked by TF-IDF.

This is a thin facade: the heavy lifting happens in Storage.search(). We
tokenize the query with the same rules as the indexer (critical for match
correctness) and shape the output into the contract triples.
"""
from __future__ import annotations

from dataclasses import dataclass

from .storage import Storage
from .tokenizer import tokenize


@dataclass(frozen=True)
class SearchHit:
    url: str
    origin: str
    depth: int
    score: float

    def as_triple(self) -> tuple[str, str, int]:
        return (self.url, self.origin, self.depth)


def search(storage: Storage, query: str, limit: int = 100) -> list[SearchHit]:
    terms = tokenize(query)
    if not terms:
        return []
    # Dedup query terms to keep the SQL clause small; repeating a term
    # doesn't improve scoring in our model.
    terms = list(dict.fromkeys(terms))
    raw = storage.search(terms, limit=limit)
    return [SearchHit(r.url, r.origin, r.depth, r.score) for r in raw]
