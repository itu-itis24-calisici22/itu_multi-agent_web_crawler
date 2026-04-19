# crawlsearch

A single-machine web crawler + search system, implemented with the Python standard library only. Built end-to-end through a structured multi-agent AI workflow (see [`multi_agent_workflow.md`](./multi_agent_workflow.md)).

- **`index(origin, k)`** — crawl every page reachable within `k` hops of a seed URL, exactly once each.
- **`search(query)`** — return relevance-ranked `(url, origin_url, depth)` triples.
- **Search during index** — readers (`search`) and the writer (`index`) don't block each other, thanks to SQLite WAL mode.
- **Back-pressure** — bounded in-memory frontier, global rate limit, per-host politeness delay.
- **Resumable** — kill the process at any moment, `resume` picks up exactly where it left off. No page is fetched twice.
- **CLI + Web UI** — both shipped, both stdlib-only.

## Requirements

- Python 3.10+ (for `int | None` syntax and `dict[str, ...]` generics).
- That's it. No `pip install` step, no virtualenv. Every runtime dependency is in the standard library.

## Quick start

```bash
git clone <this-repo>
cd crawler-search
export PYTHONPATH=$PWD

# Start a crawl (depth 2 from example.com, follow mode shows live status)
python -m src.cli index https://example.com 2

# Search the index (works while crawl is still running)
python -m src.cli search "example query"

# Web dashboard on http://localhost:8765
python -m src.cli serve
```

## CLI reference

```
python -m src.cli [global opts] <subcommand> [args]

Global options (must appear BEFORE the subcommand):
  --db PATH              SQLite DB path (default: data/crawl.db)
  --workers N            concurrent fetch threads (default: 8)
  --max-queue N          in-memory frontier bound; back-pressure trigger (default: 10000)
  --rate N               max pages/minute, system-wide (default: 120)
  --host-delay SEC       min seconds between fetches to same host (default: 1.0)

Subcommands:
  index ORIGIN DEPTH [--no-wait]
  search QUERY [--limit N] [--json]
  status [JOB_ID]
  list
  resume JOB_ID [--no-wait]
  stop JOB_ID
  serve [--host HOST] [--port PORT]
```

### Examples

```bash
# Small respectful crawl
python -m src.cli --rate 60 --host-delay 2.0 index https://docs.python.org/3/ 1

# Fast localhost crawl
python -m src.cli --rate 1200 --host-delay 0 --workers 16 index http://localhost:8080/ 3

# Search with JSON output (for piping into jq etc.)
python -m src.cli search "threading" --json --limit 5

# Start a crawl without following, then watch the web UI
python -m src.cli index https://example.com 2 --no-wait
python -m src.cli serve
```

## Web UI

Launch with `python -m src.cli serve` and open `http://localhost:8765/`. You get:

- **Start a crawl** — origin + depth form.
- **Search** — returns ranked results live, even while a crawl is in progress.
- **Jobs table** — every crawl ever started, status, pages done, queue depth, back-pressure state, and stop/resume buttons.
- **Live detail** — watch one job's queue depth, back-pressure events, errors, and throughput in real time (1-second polling).

## What's where

```
crawler-search/
├── product_prd.md              ← product requirements
├── multi_agent_workflow.md     ← how the agents built this
├── recommendation.md           ← production-deployment notes
├── readme.md                   ← (you are here)
├── agents/                     ← one .md per agent, with role + prompt
├── docs/architecture.md        ← architect agent's design doc
├── src/
│   ├── storage.py              ← SQLite WAL + inverted index
│   ├── fetcher.py              ← HTTP GET (urllib)
│   ├── robots.py               ← robots.txt cache + policy
│   ├── parser.py               ← html.parser → title, body, links
│   ├── tokenizer.py            ← Unicode-aware casefold + stopwords
│   ├── crawler.py              ← scheduler + worker pool + back-pressure + resume
│   ├── search.py               ← TF-IDF query facade
│   ├── cli.py                  ← argparse CLI
│   └── web.py                  ← stdlib http.server dashboard
├── tests/
│   ├── test_tokenizer.py
│   ├── test_parser.py
│   └── test_integration.py     ← end-to-end: real HTTP server, real crawl, resume
└── data/crawl.db               ← created at runtime; safe to delete to start over
```

## Running the test suite

```bash
cd crawler-search
PYTHONPATH=$PWD python -m unittest discover -v tests
```

Expected: 24 tests, all passing. The integration test spins up a local HTTP server and verifies, among other things, that `resume` after a mid-flight stop fetches **only** the not-yet-done pages — never re-fetching anything already in the index.

## How the pieces fit together

```
             ┌───────────┐                 ┌───────────┐
 CLI  ─────▶ │ Crawl     │  insert_queued  │           │
 Web  ─────▶ │ Manager   │ ───────────────▶│           │
             └─────┬─────┘                 │           │
                   │ start N workers       │  SQLite   │
                   ▼                       │  (WAL)    │
             ┌───────────┐  commit_fetched │           │
             │  Worker×N │ ───────────────▶│           │
             │  (threads)│                 │           │
             └─────┬─────┘                 │           │
                   │ HTTP GET              │           │
                   ▼                       │           │
             ┌───────────┐                 │           │
             │  Internet │                 │           │
             └───────────┘                 └─────▲─────┘
                                                 │
                                         read-only│ SELECT
                                                 │
                                           ┌──────┴──────┐
                                           │  search()   │
                                           └─────────────┘
```

- **Dedup** is atomic at the DB level: `INSERT OR IGNORE INTO pages(url, job_id, ...) VALUES ('queued', ...)`. The `(url, job_id)` primary key makes the first worker to enqueue the URL the winner; everyone else's `rowcount` is 0 and they move on.
- **Back-pressure** is a `queue.Queue(maxsize=N)` — when the in-memory frontier is full, the scheduler blocks on `put()`. Counter `backpressure_events` is exposed in `/api/status`.
- **Rate limiting** is a classic token bucket + per-host `last_fetch_ts` dict.
- **Resume** costs nothing extra to implement because the frontier *is* the `pages` table. On startup, any row with `status='fetching'` is reset to `'queued'` (it was in-flight when the previous process died), and the queue is reloaded from `WHERE status='queued'`.
- **Concurrent search** is free because SQLite's WAL mode lets readers and one writer coexist without locks. We tokenize the query with the *exact* same rules as the indexer, then compute TF-IDF scores in a single SQL query against the `postings` and `term_stats` tables.

For the full rationale (including rejected alternatives), see [`docs/architecture.md`](./docs/architecture.md). For production deployment thoughts, see [`recommendation.md`](./recommendation.md).

## Relevance model

We use TF-IDF with a title boost:

```
score(doc, query) = Σ_{t ∈ query} tf(t, doc) · idf(t) · weight(t, doc)
  where idf(t) = ln((N+1) / (df(t)+1)) + 1
        weight(t, doc) = 3 if t appears in <title>, else 1
```

Tokenization is Unicode-aware, case-folded (`casefold()` — handles German ß, Turkish I/İ correctly), with accents stripped (`café` → `cafe`) and a small English stop-word list applied. **No stemming** — `crawler` won't match `crawlers`. This is a conscious MVP trade-off documented in the PRD.

## Limits and known trade-offs

- **Single process, single machine.** Distribution is an explicit non-goal; see `recommendation.md` for how a production system would fan out.
- **No JavaScript.** We fetch the HTML the server sends. SPA content isn't rendered.
- **No content deduplication.** Two URLs serving the same content are indexed twice.
- **SQLite write contention** caps us at a few hundred commits/sec. Fine for 120 pages/min; a heavier setting would benefit from batched commits or a server-class DB.

## License

MIT (see `LICENSE` in repo root).
