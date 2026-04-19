# Product Requirements Document: Local Web Crawler & Search System

**Version:** 1.0
**Status:** Final
**Audience:** AI coding agents (and human reviewers) who will implement the system.

---

## 1. One-line summary

A single-machine web crawler that indexes pages reachable within `k` hops of a seed URL, plus a search interface that returns relevance-ranked results as `(relevant_url, origin_url, depth)` triples — with search remaining available while indexing is in progress.

## 2. Goals

1. **Correctness.** A `/index` call must visit every page reachable within `k` hops of the origin exactly once, then terminate.
2. **Controlled load.** The crawler must expose and respect back-pressure signals (max queue depth, max concurrent fetches, max pages per minute). It must never thrash a target site.
3. **Concurrent availability.** `/search` must return consistent, monotonically-improving results while `/index` is still running on the same dataset.
4. **Language-native.** Core behavior (HTTP, HTML parsing, tokenization, ranking, storage, concurrency, UI) must be implemented with the standard library of the chosen language. External libraries are permitted only for things that are orthogonal to the exercise (e.g. a logger).
5. **Resumable.** If the process is killed mid-crawl, restarting it must pick up where it left off without re-crawling already-visited pages.
6. **Observable.** The operator must be able to see, at any time: pages crawled, queue depth, active workers, back-pressure status, errors.

## 3. Non-goals

- Distributed crawling across multiple machines.
- JavaScript rendering (headless browser).
- Authentication-gated or paywalled content.
- Deduplication by content hash (only URL-level dedup is required).
- "Web-scale" relevance (no PageRank, no learned ranker).
- A polished consumer-grade UI.

## 4. Users and use cases

| User | Use case |
|---|---|
| Course reviewer | Runs `python -m crawlsearch.cli index https://example.com 2`, then `search "some query"`, then checks status while crawl runs. |
| Developer on laptop | Indexes a documentation site, searches it offline. |
| Operator monitoring load | Opens web UI at `http://localhost:8765/` to watch queue depth and throttle status in real time. |

## 5. Functional requirements

### 5.1 `index(origin: str, k: int) -> job_id: str`

- Accepts an absolute URL `origin` (http or https only) and a non-negative integer `k`.
- Begins a breadth-first crawl. Pages at depth 0 = `origin` only. Pages at depth `d` are those discovered by following `<a href>` links on a page at depth `d-1`.
- Never crawls the same normalized URL twice, across all concurrent jobs against the same database.
- Respects `robots.txt` for each host (MVP: honor `Disallow` rules for our user-agent).
- Follows only same-scheme `http`/`https` links. Fragments (`#foo`) are stripped before dedup. Query strings are preserved.
- Terminates when the frontier is empty OR when a cancellation signal is received.
- Returns a `job_id` the caller can poll.

### 5.2 `search(query: str) -> List[Tuple[url, origin_url, depth]]`

- Returns results ordered by relevance, best first.
- Must be safe to call while any number of index jobs are running.
- Relevance definition (MVP): TF-IDF over page title + body text, with the title weighted 3× the body. Tokenization is Unicode-aware, case-folded, stripped of a small built-in English stop-word list. Results with zero score are excluded.
- Each result row includes the `origin_url` and `depth` from the crawl that discovered it. If the same URL was discovered by multiple crawls, report the one with the **smallest depth** (shortest-path provenance).

### 5.3 Back-pressure

The indexer must expose four configurable limits:

| Limit | Default | Purpose |
|---|---|---|
| `max_queue_depth` | 10,000 | When reached, the enqueue operation blocks until the queue drains below a low-water mark (80% of max). |
| `max_workers` | 8 | Upper bound on concurrent HTTP fetches. |
| `max_pages_per_minute` | 120 (system-wide) | Token-bucket rate limit. |
| `per_host_delay_seconds` | 1.0 | Minimum interval between fetches to the same host (politeness). |

The system must expose a `status` endpoint that reports current values against these limits so the operator can see when back-pressure is active.

### 5.4 UI

Two interfaces, both mandatory:

- **CLI**: subcommands `index`, `search`, `status`, `resume`, `stop`.
- **Web UI**: a single-page dashboard served from `localhost:8765` that shows job list, live queue depth, throttle status, and a search box.

### 5.5 Resumability

- All crawl state (visited URLs, frontier, per-job metadata) must be persisted to disk during normal operation, not just at shutdown.
- `resume <job_id>` must reload the frontier and continue crawling.
- If the process is SIGKILLed, restarting and running `resume <job_id>` must not re-crawl any page that was already committed.

## 6. Non-functional requirements

- **Single process, single machine.** No external services (no Redis, no separate DB server).
- **Cold start.** `python -m crawlsearch.cli index ... ` must start crawling within 2 seconds on a modern laptop.
- **Memory.** Steady-state memory must stay under 500 MB for crawls up to 100k pages.
- **Graceful shutdown.** SIGINT must finish in-flight fetches, commit their results, then exit within 10 seconds.
- **Failure isolation.** A single bad page (timeout, malformed HTML, 500) must not kill the crawl.

## 7. Assumptions

- Pages are HTML or can be treated as such. Non-HTML content types are downloaded-but-not-parsed (still recorded, zero search tokens).
- Text is small-to-medium English; no per-language tokenization. Non-ASCII is preserved but not stemmed.
- The operator trusts their own seed URLs. No SSRF protection beyond "http/https only".
- Disk is cheap. Storing full page text is fine.

## 8. Success criteria

The implementation is considered complete when all of the following pass:

1. `index https://example.com 1` completes and the crawl DB contains exactly the pages reachable in ≤1 hop.
2. `search "..."` run during an active crawl on a 1000-page site returns results in under 200 ms and reflects newly-crawled pages without a restart.
3. Killing the process mid-crawl and running `resume` does not re-fetch any already-crawled URL (verified by fetch counter).
4. The web UI shows queue depth dropping in real time when the rate limit is hit.
5. Crawling a site with a `Disallow: /` robots.txt fetches zero pages from that host (except `/robots.txt` itself).

## 9. Out of scope — explicitly deferred

- Production deployment, multi-machine sharding, and shared-nothing scaling: covered separately in `recommendation.md`.
- Query syntax beyond a whitespace-split bag of words (no quoted phrases, no boolean operators).
- Incremental re-indexing of already-crawled pages.
