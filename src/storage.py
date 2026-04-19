"""SQLite-backed storage for the crawler + search system.

Uses WAL mode so readers (search) and the writer (crawler) don't block each
other. All schema creation is idempotent; first-time callers get a fresh DB,
subsequent callers attach to the existing one.
"""
from __future__ import annotations

import math
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id           TEXT PRIMARY KEY,
    origin       TEXT NOT NULL,
    max_depth    INTEGER NOT NULL,
    status       TEXT NOT NULL,
    started_at   REAL NOT NULL,
    finished_at  REAL
);

CREATE TABLE IF NOT EXISTS pages (
    url          TEXT NOT NULL,
    job_id       TEXT NOT NULL REFERENCES jobs(id),
    origin       TEXT NOT NULL,
    depth        INTEGER NOT NULL,
    status       TEXT NOT NULL,
    http_status  INTEGER,
    title        TEXT,
    content      TEXT,
    fetched_at   REAL,
    error        TEXT,
    PRIMARY KEY (url, job_id)
);
CREATE INDEX IF NOT EXISTS idx_pages_status ON pages(status);
CREATE INDEX IF NOT EXISTS idx_pages_job    ON pages(job_id, status);

CREATE TABLE IF NOT EXISTS postings (
    term       TEXT NOT NULL,
    page_rowid INTEGER NOT NULL,
    tf         INTEGER NOT NULL,
    in_title   INTEGER NOT NULL,
    PRIMARY KEY (term, page_rowid)
);
CREATE INDEX IF NOT EXISTS idx_postings_term ON postings(term);

CREATE TABLE IF NOT EXISTS term_stats (
    term TEXT PRIMARY KEY,
    df   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@dataclass
class SearchResult:
    url: str
    origin: str
    depth: int
    score: float


@dataclass
class JobStatus:
    job_id: str
    origin: str
    max_depth: int
    status: str
    pages_done: int
    pages_queued: int
    pages_fetching: int
    pages_error: int
    started_at: float
    finished_at: Optional[float]


class Storage:
    """Thread-safe SQLite wrapper.

    We use one connection per thread via thread-local storage. SQLite
    connections are not thread-safe to share, but multiple connections against
    the same DB file in WAL mode are explicitly supported and concurrent-safe.
    """

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        # One-time init: create schema with a throwaway conn.
        conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    # ---------- connection plumbing ----------

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.row_factory = sqlite3.Row
            self._local.conn = conn
        return conn

    def close_thread_local(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # ---------- job lifecycle ----------

    def create_job(self, job_id: str, origin: str, max_depth: int) -> None:
        self._conn().execute(
            "INSERT INTO jobs (id, origin, max_depth, status, started_at) "
            "VALUES (?, ?, ?, 'running', ?)",
            (job_id, origin, max_depth, time.time()),
        )

    def update_job_status(self, job_id: str, status: str) -> None:
        finished = time.time() if status in ("done", "stopped", "failed") else None
        self._conn().execute(
            "UPDATE jobs SET status=?, finished_at=? WHERE id=?",
            (status, finished, job_id),
        )

    def get_job(self, job_id: str) -> Optional[sqlite3.Row]:
        cur = self._conn().execute("SELECT * FROM jobs WHERE id=?", (job_id,))
        return cur.fetchone()

    def list_jobs(self) -> list[sqlite3.Row]:
        cur = self._conn().execute("SELECT * FROM jobs ORDER BY started_at DESC")
        return cur.fetchall()

    # ---------- frontier ----------

    def insert_queued(
        self, url: str, job_id: str, origin: str, depth: int
    ) -> bool:
        """Atomically claim a URL for this job. True iff newly inserted."""
        cur = self._conn().execute(
            "INSERT OR IGNORE INTO pages "
            "(url, job_id, origin, depth, status) VALUES (?, ?, ?, ?, 'queued')",
            (url, job_id, origin, depth),
        )
        return cur.rowcount == 1

    def claim_for_fetch(self, url: str, job_id: str) -> bool:
        """Mark a queued page as 'fetching' (single-transition, idempotent-safe).

        Returns False if the page is no longer in 'queued' state (e.g., another
        worker already claimed it). We don't actually need this for correctness
        — the in-memory queue already dedupes work — but it protects us during
        resume if two processes ever race on the same DB.
        """
        cur = self._conn().execute(
            "UPDATE pages SET status='fetching' "
            "WHERE url=? AND job_id=? AND status='queued'",
            (url, job_id),
        )
        return cur.rowcount == 1

    def reset_inflight_to_queued(self, job_id: str) -> int:
        """Used at resume: any page still marked 'fetching' from the previous
        process is not in flight anymore; put it back on the frontier."""
        cur = self._conn().execute(
            "UPDATE pages SET status='queued' WHERE job_id=? AND status='fetching'",
            (job_id,),
        )
        return cur.rowcount

    def get_frontier(self, job_id: str) -> list[sqlite3.Row]:
        cur = self._conn().execute(
            "SELECT url, depth FROM pages "
            "WHERE job_id=? AND status='queued' ORDER BY depth ASC, rowid ASC",
            (job_id,),
        )
        return cur.fetchall()

    # ---------- fetched page commit ----------

    def commit_fetched(
        self,
        url: str,
        job_id: str,
        http_status: int,
        title: str,
        content: str,
        body_terms: dict[str, int],
        title_terms: dict[str, int],
    ) -> None:
        """Atomic commit of a single page's fetch results.

        - Updates the pages row to status='done'.
        - Inserts postings rows.
        - Updates term_stats df for newly-seen terms in this document.
        - Bumps meta.total_docs.
        """
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE pages SET status='done', http_status=?, title=?, "
                "content=?, fetched_at=? WHERE url=? AND job_id=?",
                (http_status, title, content, time.time(), url, job_id),
            )
            row = conn.execute(
                "SELECT rowid FROM pages WHERE url=? AND job_id=?",
                (url, job_id),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return
            page_rowid = row["rowid"]

            # Union of terms (body and title). For each term, we write ONE
            # postings row, with in_title=1 if it appears in title.
            all_terms: dict[str, tuple[int, bool]] = {}
            for term, tf in body_terms.items():
                all_terms[term] = (tf, False)
            for term, tf in title_terms.items():
                base_tf, _ = all_terms.get(term, (0, False))
                all_terms[term] = (base_tf + tf, True)

            for term, (tf, in_title) in all_terms.items():
                conn.execute(
                    "INSERT OR REPLACE INTO postings "
                    "(term, page_rowid, tf, in_title) VALUES (?, ?, ?, ?)",
                    (term, page_rowid, tf, 1 if in_title else 0),
                )
                # df is number of unique pages containing this term.
                # Because (term, page_rowid) is unique, a new postings row
                # means df += 1. But INSERT OR REPLACE hides that signal,
                # so we recompute df for this term:
                conn.execute(
                    "INSERT INTO term_stats (term, df) VALUES (?, 1) "
                    "ON CONFLICT(term) DO UPDATE SET df = ("
                    "  SELECT COUNT(*) FROM postings WHERE term = ?"
                    ")",
                    (term, term),
                )

            # total_docs counter: bump once per page-fetch commit.
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('total_docs', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)"
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def commit_error(self, url: str, job_id: str, error: str, http_status: int | None) -> None:
        self._conn().execute(
            "UPDATE pages SET status='error', error=?, http_status=?, fetched_at=? "
            "WHERE url=? AND job_id=?",
            (error, http_status, time.time(), url, job_id),
        )

    def commit_skipped(self, url: str, job_id: str, reason: str) -> None:
        self._conn().execute(
            "UPDATE pages SET status='skipped', error=?, fetched_at=? "
            "WHERE url=? AND job_id=?",
            (reason, time.time(), url, job_id),
        )

    # ---------- status ----------

    def job_status(self, job_id: str) -> Optional[JobStatus]:
        job = self.get_job(job_id)
        if job is None:
            return None
        cur = self._conn().execute(
            "SELECT status, COUNT(*) AS n FROM pages WHERE job_id=? GROUP BY status",
            (job_id,),
        )
        counts = {r["status"]: r["n"] for r in cur.fetchall()}
        return JobStatus(
            job_id=job_id,
            origin=job["origin"],
            max_depth=job["max_depth"],
            status=job["status"],
            pages_done=counts.get("done", 0),
            pages_queued=counts.get("queued", 0),
            pages_fetching=counts.get("fetching", 0),
            pages_error=counts.get("error", 0),
            started_at=job["started_at"],
            finished_at=job["finished_at"],
        )

    def total_docs(self) -> int:
        cur = self._conn().execute("SELECT value FROM meta WHERE key='total_docs'")
        row = cur.fetchone()
        return int(row["value"]) if row else 0

    # ---------- search ----------

    def search(self, query_terms: list[str], limit: int = 100) -> list[SearchResult]:
        if not query_terms:
            return []
        # Build a small WITH q(term) AS (VALUES (?),(?),...) clause.
        placeholders = ", ".join(["(?)"] * len(query_terms))
        n_docs = max(self.total_docs(), 1)
        sql = f"""
        WITH q(term) AS (VALUES {placeholders}),
             stats(term, idf) AS (
               SELECT DISTINCT ts.term,
                      (LN((? + 1.0) / (ts.df + 1.0)) + 1.0)
               FROM term_stats ts JOIN q USING (term)
             ),
             scored(page_rowid, score) AS (
               SELECT p.page_rowid,
                      SUM(p.tf * s.idf *
                          CASE p.in_title WHEN 1 THEN 3.0 ELSE 1.0 END)
               FROM postings p JOIN stats s ON p.term = s.term
               GROUP BY p.page_rowid
             )
        SELECT pg.url, pg.origin, pg.depth, s.score
          FROM scored s
          JOIN pages pg ON pg.rowid = s.page_rowid
         WHERE pg.status='done' AND s.score > 0
         ORDER BY s.score DESC, pg.depth ASC
         LIMIT ?
        """
        params: list = list(query_terms) + [n_docs, limit * 3]  # oversample for dedup
        cur = self._conn().execute(sql, params)
        rows = cur.fetchall()

        # Collapse duplicate URLs (same URL under multiple jobs): keep the
        # row with the smallest depth. Preserve score ordering on first-seen.
        seen: dict[str, SearchResult] = {}
        for r in rows:
            url = r["url"]
            cand = SearchResult(
                url=url, origin=r["origin"], depth=r["depth"], score=r["score"]
            )
            if url not in seen or cand.depth < seen[url].depth:
                # Keep the better-provenance row, but preserve score from first hit
                if url in seen:
                    cand.score = seen[url].score
                seen[url] = cand
        # Re-rank by score desc (dedup may have changed insertion order implicitly — it hasn't, but be explicit)
        out = sorted(seen.values(), key=lambda x: (-x.score, x.depth))
        return out[:limit]

    # ---------- housekeeping ----------

    def global_snapshot(self) -> dict:
        conn = self._conn()
        total = self.total_docs()
        jobs = conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"]
        running = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE status='running'"
        ).fetchone()["n"]
        return {"total_docs": total, "jobs": jobs, "jobs_running": running}
