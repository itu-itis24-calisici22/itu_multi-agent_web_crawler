# Architecture Design Document

**Author:** Architect Agent
**Consumers:** Crawler Agent, Search Agent, Reviewer Agent, DX Agent.
**Status:** Design locked after review round 1.

---

## 1. Module layout

```
crawler-search/
├── src/crawlsearch/
│   ├── __init__.py
│   ├── storage.py       # SQLite schema, connection management, WAL mode
│   ├── robots.py        # robots.txt fetcher + parser (stdlib urllib.robotparser)
│   ├── fetcher.py       # HTTP GET with timeout, user-agent, content-type gate
│   ├── parser.py        # HTMLParser subclass: extract title, body text, links
│   ├── tokenizer.py     # case-fold, split, stop-words
│   ├── indexer.py       # TF-IDF inverted index builder (incremental)
│   ├── crawler.py       # BFS scheduler, worker pool, back-pressure, resume
│   ├── search.py        # query → ranked (url, origin, depth) triples
│   ├── cli.py           # argparse subcommands
│   └── web.py           # http.server-based dashboard
├── agents/              # multi-agent workflow artifacts
├── tests/               # unit + integration tests
└── data/                # runtime: crawl.db lives here
```

## 2. Data model (SQLite, WAL mode)

```sql
-- every job ever started
CREATE TABLE jobs (
    id           TEXT PRIMARY KEY,          -- uuid4 hex
    origin       TEXT NOT NULL,
    max_depth    INTEGER NOT NULL,
    status       TEXT NOT NULL,             -- 'running' | 'done' | 'stopped' | 'failed'
    started_at   REAL NOT NULL,
    finished_at  REAL
);

-- one row per unique normalized URL ever considered
-- (url, job_id) is unique; the same URL may appear under multiple jobs
-- with different (origin, depth) values. We keep the first-seen row per (url, job).
CREATE TABLE pages (
    url          TEXT NOT NULL,
    job_id       TEXT NOT NULL REFERENCES jobs(id),
    origin       TEXT NOT NULL,             -- copied from job for faster reads
    depth        INTEGER NOT NULL,
    status       TEXT NOT NULL,             -- 'queued' | 'fetching' | 'done' | 'error' | 'skipped'
    http_status  INTEGER,
    title        TEXT,
    content      TEXT,                      -- extracted body text
    fetched_at   REAL,
    error        TEXT,
    PRIMARY KEY (url, job_id)
);
CREATE INDEX idx_pages_status  ON pages(status);
CREATE INDEX idx_pages_job     ON pages(job_id, status);

-- inverted index: one row per (term, page_id)
-- we use a surrogate page_id = rowid of pages to keep this compact.
CREATE TABLE postings (
    term       TEXT NOT NULL,
    page_rowid INTEGER NOT NULL,
    tf         INTEGER NOT NULL,            -- raw term count in that page
    in_title   INTEGER NOT NULL,            -- 0/1 flag; title terms boosted at query time
    PRIMARY KEY (term, page_rowid)
);
CREATE INDEX idx_postings_term ON postings(term);

-- one row per term, caches document frequency for IDF
CREATE TABLE term_stats (
    term TEXT PRIMARY KEY,
    df   INTEGER NOT NULL                   -- # of pages containing the term
);

-- global counters
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- keys: 'total_docs' — int string; incremented as pages are indexed.
```

**Why SQLite + WAL:** WAL mode lets readers (search) proceed without blocking writers (indexer) and vice versa. This is the single design choice that makes concurrent search-during-index work without a separate in-memory cache or lock hierarchy. `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;` — durability is acceptable (lose at most the last uncommitted batch on crash).

**Why the frontier lives in the `pages` table, not a separate queue table:** a row with `status='queued'` *is* the frontier. On process restart, `SELECT url FROM pages WHERE status IN ('queued','fetching') AND job_id = ?` rebuilds the in-memory queue. Rows marked `fetching` at startup mean "the previous process died mid-fetch" — we reset them to `queued` during resume. No extra table, no migration needed, resumability is trivial.

## 3. Concurrency model

One **scheduler thread** + N **worker threads** + M **reader threads** (one per search request).

```
┌────────────┐   pops URL    ┌─────────────┐   HTTP GET    ┌───────┐
│ Scheduler  │ ──────────────▶   Worker    │ ─────────────▶│  Net  │
│ (thread-1) │               │ (N threads) │               └───────┘
└────────────┘               └─────────────┘                   │
      ▲                            │ parse, extract links      │
      │ new links                  ▼                           │
      └──────────── enqueue ── commit (pages + postings) ──────┘
                                                              │
                                                              ▼
                                                        ┌──────────┐
                                                        │ SQLite   │
                                                        └──────────┘
                                                              ▲
                                                              │ SELECT (WAL read)
                                                        ┌──────────┐
                                                        │ Searcher │
                                                        └──────────┘
```

**In-memory queue.** `queue.Queue(maxsize=max_queue_depth)`. `put()` blocks when full → this is exactly the back-pressure primitive we want; no custom semaphore needed. A scheduler loop pulls rows from `pages WHERE status='queued'` in batches of 100 and feeds them in.

**Rate limiting.**
- Token bucket for system-wide pages-per-minute (one `threading.Condition`-guarded counter).
- Per-host dict `{host: last_fetch_ts}` with per-entry `threading.Lock`. Worker acquires the host lock, sleeps until `now - last_fetch_ts >= per_host_delay_seconds`, then fetches.

**Dedup.** Before enqueueing, worker does `INSERT OR IGNORE INTO pages (url, job_id, status='queued', ...)`. The unique `(url, job_id)` constraint makes the dedup atomic without Python-side locking. `rowcount == 1` → newly inserted, push to queue; `0` → already seen, skip.

**Graceful shutdown.** SIGINT sets a `threading.Event` stop flag. Workers check between fetches; scheduler stops enqueueing; outstanding fetches are allowed to complete (up to a 10s budget) and commit.

## 4. Crawler algorithm (pseudocode)

```
def crawl(origin, k, job_id):
    seed(origin, depth=0, job_id)
    start N workers
    start scheduler loop
    wait for stop_event OR no-queued-or-fetching-pages
    mark job 'done'

def worker():
    while not stop_event:
        page = queue.get()
        if page.depth > k: continue
        if not robots_allows(page.url): mark 'skipped'; continue
        acquire per-host politeness lock
        acquire global rate-limit token
        html = fetch(page.url)
        title, body, links = parse(html)
        terms = tokenize(body); title_terms = tokenize(title)
        with db.transaction():
            update pages set status='done', title, content, fetched_at
            for term, tf in term_counts(terms):
                insert postings (term, page_rowid, tf, in_title=0)
                update term_stats df +=1 if newly-seen-in-this-doc
            for term, tf in term_counts(title_terms):
                insert postings (term, page_rowid, tf, in_title=1) ON CONFLICT merge
            increment meta.total_docs
            if page.depth < k:
                for link in links:
                    norm = normalize(link, base=page.url)
                    INSERT OR IGNORE INTO pages (url, job_id, origin, depth+1, 'queued')
                    if inserted: enqueue(norm)
```

## 5. Search algorithm

```
def search(query):
    q_terms = tokenize(query)
    if not q_terms: return []
    N = meta.total_docs
    # compute per-doc score in SQL with a weighted sum
    # score = Σ_t (tf_t * idf_t * (TITLE_BOOST if in_title else 1))
    # where idf_t = log((N+1)/(df_t+1)) + 1  (smoothed)
    rows = db.execute("""
        WITH q(term) AS (VALUES (?), (?), ...),
             stats(term, idf) AS (
               SELECT ts.term, log((? + 1.0) / (ts.df + 1.0)) + 1.0
               FROM term_stats ts JOIN q USING (term)
             ),
             scored(page_rowid, score) AS (
               SELECT p.page_rowid,
                      SUM(p.tf * s.idf * CASE p.in_title WHEN 1 THEN 3.0 ELSE 1.0 END)
               FROM postings p JOIN stats s ON p.term = s.term
               GROUP BY p.page_rowid
             )
        SELECT pg.url, pg.origin, pg.depth, s.score
          FROM scored s
          JOIN pages pg ON pg.rowid = s.page_rowid
         WHERE pg.status = 'done' AND s.score > 0
         ORDER BY s.score DESC, pg.depth ASC
         LIMIT 100
    """, (...q_terms..., N))
    # collapse duplicates across jobs: keep smallest-depth row per url
    return dedupe_by_url_keeping_min_depth(rows)
```

Rationale: doing the scoring in SQL avoids pulling the whole postings table into Python. `log((N+1)/(df+1))+1` is the standard "smoothed IDF" that avoids div-by-zero and stays positive.

## 6. Inter-module contracts

| From → To | Interface | Notes |
|---|---|---|
| `crawler` → `storage` | `Storage.insert_queued(url, origin, depth, job_id) → bool` | Returns True iff newly inserted. |
| `crawler` → `storage` | `Storage.commit_fetched(url, job_id, title, body, http_status, terms_with_tf, title_terms_with_tf)` | Atomic write of page + postings + term_stats + total_docs. |
| `crawler` → `fetcher` | `Fetcher.get(url) → (status_code, content_type, text)` | Raises `FetchError` with reason. Timeout 10s. |
| `crawler` → `robots` | `Robots.allowed(url) → bool` | Caches parsed robots.txt per host. |
| `crawler` → `parser` | `parse_html(text, base_url) → (title, body_text, [abs_links])` | Links are resolved+normalized here. |
| `search` → `storage` | `Storage.search(query_terms, limit=100) → [SearchResult]` | Read-only; uses WAL snapshot. |
| `cli`, `web` → `crawler` | `CrawlManager.start(origin, k) → job_id`, `.status(job_id)`, `.stop(job_id)`, `.resume(job_id)` | Thread-safe. |

## 7. Rejected alternatives (reviewer-raised)

- **`multiprocessing` instead of threads.** Rejected: the workload is I/O-bound (HTTP), the GIL doesn't bite, and shared SQLite access is much easier with threads than with processes.
- **A separate `frontier` table.** Rejected: duplicates state, needs migrations, and offers no benefit over using `pages.status='queued'`.
- **Pickle the in-memory queue at shutdown for resume.** Rejected: fragile across Python versions; we have SQLite anyway, and the queue is a cache of `pages WHERE status='queued'`.
- **`asyncio` / `aiohttp`.** Rejected on "language-native" grounds — `aiohttp` is not stdlib. Threads + `urllib` are.
- **`concurrent.futures.ThreadPoolExecutor`.** Considered, deferred. We want custom back-pressure and graceful shutdown; a hand-rolled worker pool is clearer about those.
- **BeautifulSoup / lxml for parsing.** Rejected on "language-native" grounds. `html.parser.HTMLParser` is sufficient for title/body/links.

## 8. Known trade-offs we accept

- **SQLite write contention** caps us around a few hundred commits/sec. For our scale (120 pages/min default) this is a non-issue, but a production version would batch commits or switch to a server DB (see `recommendation.md`).
- **No link-text anchor.** We don't use `<a>` anchor text as a signal. Adding it is a half-day change but out of MVP scope.
- **TF-IDF ignores document length.** BM25 would be better; we document this as a known future improvement.
- **Single-machine only.** Distribution is explicitly a non-goal.
