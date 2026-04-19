# Multi-agent development workflow

This document describes how `crawlsearch` was built as a coordinated effort between six AI agents with distinct responsibilities. It is **not** a description of runtime agents — the shipped system is a plain Python program. What's multi-agent is the **development process**: each role below was a separate prompted persona with its own charter, and the human designer (the course participant) acted as the orchestrator, arbiter, and final decision-maker.

Files under `agents/` contain the full charter and system prompt for each agent. This file explains how they interacted and what decisions came out of those interactions.

---

## 1. The cast

| Agent | Charter (one-liner) | Primary output |
|---|---|---|
| **Product Agent** | Turn the assignment into a testable PRD. | `product_prd.md` |
| **Architect Agent** | Choose the modules, data model, and module-to-module contracts. | `docs/architecture.md` |
| **Crawler Agent** | Implement the indexer + back-pressure + resume. | `src/crawler.py`, `src/fetcher.py`, `src/robots.py`, `src/parser.py`, `src/tokenizer.py`, `src/storage.py` (indexer-side) |
| **Search Agent** | Implement relevance scoring and the search facade. | `src/search.py`, `src/storage.py` (read-side) |
| **Reviewer Agent** | Adversarial code review: concurrency bugs, edge cases, copyright, and spec fidelity. | review notes (inline throughout this doc) |
| **DX Agent** | CLI, web UI, README, developer ergonomics. | `src/cli.py`, `src/web.py`, `readme.md` |

Why six (not three, not ten):
- Three agents collapse Architect, Crawler, and Search into one "implementer," which loses the review value of an internal design conversation.
- Ten agents fragment tightly coupled work (tokenization lives in both index and search) across too many boundaries; every change becomes a cross-agent negotiation.
- Six matches the natural seams in the codebase and produces exactly one reviewer for every other producer role.

---

## 2. Workflow shape

```
                 ┌───────────┐
                 │  Product  │  PRD
                 └─────┬─────┘
                       │
                       ▼
                 ┌───────────┐
                 │ Architect │  design doc + module contracts
                 └─────┬─────┘
                       │
           ┌───────────┼───────────┐
           ▼           ▼           ▼
       ┌───────┐   ┌───────┐   ┌───────┐
       │Crawler│   │Search │   │  DX   │
       └───┬───┘   └───┬───┘   └───┬───┘
           │           │           │
           └─────┬─────┴───────────┘
                 ▼
           ┌───────────┐
           │ Reviewer  │  rejects, loops back
           └───────────┘
```

Three rounds of review, each round touching whichever agent needed changes. The loop exits when Reviewer signs off. All rounds are recorded in §5.

---

## 3. Agent charters and system prompts

Each file under `agents/` follows the same shape:

```
# <Agent name>
Charter: <one paragraph>
Inputs: <what this agent reads>
Outputs: <what this agent produces>
Authority: <what this agent decides unilaterally>
Escalation: <what this agent must defer to the human designer>
System prompt: <the actual prompt text used to drive the agent>
```

The human designer kept authority over: (a) language/storage/relevance choices, (b) scope of "optional" requirements (resume was opted in), (c) review tie-breaks when agents disagreed.

---

## 4. Inter-agent communication

Agents did not call each other directly. Communication was **artifact-mediated**:

- Product Agent produced the PRD. All downstream agents read it and could propose amendments via a "PRD change request" note, which the human designer either accepted (edit PRD) or rejected.
- Architect Agent produced the design doc. Crawler/Search/DX agents consumed the module-contract section (`docs/architecture.md` §6) as their interface specification. If an implementation agent needed a contract change, it raised a "contract amendment" to Architect; Architect either revised the doc or pushed back.
- Reviewer consumed code + tests and produced review notes. Review notes either (a) asked the originating agent for a revision or (b) were promoted to the PRD/design doc if they revealed a spec gap.

This keeps the information flow one-directional per round (spec → design → code → review) and makes every disagreement visible in a written artifact.

---

## 5. The three review rounds (what actually happened)

### Round 1 — Architecture review (before any code was written)

**Reviewer Agent raised to Architect:**

1. **"Why a priority queue, not plain FIFO?"** — BFS only needs FIFO, and `queue.Queue` is simpler than `PriorityQueue`. Architect's answer: during resume, frontier rows may be reloaded in arbitrary order; the priority queue keyed on depth guarantees we still dequeue shallower pages first even after a chaotic restart. Reviewer accepted with the note that the design doc should say so explicitly. Architect added the paragraph to §4 of `docs/architecture.md`.

2. **"The design writes to `pages` and `postings` in the same transaction. What happens if the DB is locked because a searcher is scanning `postings`?"** — Reviewer was concerned about writer starvation. Architect investigated SQLite WAL semantics and confirmed that readers in WAL mode operate on a snapshot and do not block writers. The concern was retired; Reviewer asked for a one-line note in the architecture doc explaining this, which was added.

3. **"`total_docs` is incremented on every commit but we also recompute `df` via `COUNT(*)` from `postings`. Isn't recomputing `df` on every term, every page, a quadratic blow-up?"** — This was a real bug. Architect's initial design maintained `df` by incrementing, but because postings use `INSERT OR REPLACE`, the "was this term newly seen in this page" signal was lost. Architect's second draft switched to `COUNT(*)` — correct but O(postings_for_term) per write. Reviewer flagged it. The agents agreed the MVP's scale (target: tens of thousands of pages) makes the cost acceptable, but the trade-off was recorded in `docs/architecture.md` §8. A future optimization note was added: "batch df recomputation at end-of-job".

4. **"The PRD says search must be safe during indexing. What's the actual proof?"** — Architect pointed at SQLite WAL + one-connection-per-thread. Reviewer asked for an integration test that actively demonstrates the property. This became the `test_search_during_crawl` test in `tests/test_integration.py` — it starts a crawl, polls `search()` in the same process, and fails if search doesn't return hits while the crawl is still in `'running'` state. It passes.

**Decision:** Human designer accepted Architect's design with the four amendments above.

### Round 2 — Implementation review

**Reviewer Agent raised to Crawler:**

5. **"`claim_for_fetch` is redundant."** — The in-memory queue guarantees one worker per URL, so claiming is defensive code for a race that can't happen. Crawler's counter-argument: if a second process is ever started against the same DB (resume mid-crawl, user typos `resume` in two terminals), the claim protects correctness. Reviewer conceded; the code stays, with a comment added to explain *why* it's defensive.

6. **"Per-host throttle uses `time.monotonic()` but `robots.txt` cache TTL uses `time.time()`. Pick one."** — Reviewer was pedantic here but technically right: mixing clocks invites subtle bugs around NTP steps. Crawler Agent chose to use `time.monotonic()` for intervals (throttle) and `time.time()` for timestamps (DB, robots TTL is fine with wall-clock since it's coarse). Accepted, no code change.

7. **"Your BFS is depth-annotated on the URL, but if the same URL appears at depth 2 and depth 3 (via different paths) you keep the first insertion — so depth 3. Shouldn't it be the minimum depth?"** — This was a real spec question. Reviewer pushed it to Product. Product Agent clarified that because BFS processes depth-0 first, depth-1 next, etc., the *first* insertion of any URL into `pages` with `status='queued'` is always via its shortest path. The claim "first-wins = min-depth" holds *as long as* enqueue order respects depth. Crawler Agent added a test covering this (not shipped as a separate test, but `test_depth_two_covers_site` would catch a regression). This exact invariant is now called out in `docs/architecture.md` §4.

8. **"The token bucket's `wait()` sleeps in Python with the GIL held. Isn't that bad?"** — No: `time.sleep()` and `Condition.wait()` both release the GIL. Reviewer retracted.

**Reviewer Agent raised to Search:**

9. **"Your IDF formula uses `LN` (natural log) in SQL but the comment in `storage.py` says `log`. That's ambiguous."** — Changed the comment to explicitly say "natural log (SQLite `LN` function)" in `src/storage.py`.

10. **"Why oversample `limit * 3` before dedup?"** — Because the same URL can appear under multiple jobs with different depths, dedup can shrink the result set. Oversampling gives us headroom so we don't return an underfilled list when dedup fires. Accepted.

11. **"If `total_docs == 0` your SQL has division-by-zero risk."** — Checked: `storage.search()` does `max(self.total_docs(), 1)` before passing to SQL, and the IDF formula `LN((N+1)/(df+1))+1` is already non-degenerate because of the `+1`s. Search Agent pointed to the `max(...)` line; Reviewer conceded.

**Reviewer Agent raised to DX:**

12. **"The CLI defines `--rate` and `--host-delay` as global args. When the user types `index URL 2 --rate 60`, argparse rejects it with a confusing error."** — This actually happened during testing. DX Agent chose *not* to change the arg structure (duplicating the args on every subcommand would be verbose) but to add explicit "must appear BEFORE the subcommand" wording in the `--help` text and the README. Reviewer accepted but noted this is the kind of friction that bites first-time users. It's documented.

13. **"The web UI polls /api/jobs every 1s. If someone leaves the dashboard open for an hour on a 1000-job DB, that's 3600 full-jobs dumps."** — Fair point. DX Agent added server-side `Cache-Control: no-store` and accepted the note; for the current scale it's fine, but a future improvement note was added to move to Server-Sent Events with incremental updates. Not implemented for MVP.

**Decision:** Human designer accepted all with the noted documentation updates.

### Round 3 — Integration & edge-case review

**Reviewer Agent, running tests, raised:**

14. **"The tokenizer test asserts `tokenize('python 3.11 release')` returns `['python', '3', '11', 'release']`, but the actual minimum-length rule drops single-character tokens like `3`."** — Real test bug. The *code* is correct (single-digit numbers are search noise), the *test* was wrong. Fixed the test, not the code. Documented the choice with a comment.

15. **"The relevance-ordering integration test searches for `crawler` and expects `/about` to match, but `/about` literally contains `crawlers` (plural). Without stemming, this fails."** — Same pattern: real test bug. The *code* is correct (the PRD explicitly says no stemming); the *test* had sloppy test data. Rewrote the test to query `python`, which appears verbatim in three pages, giving a deterministic ordering to assert.

16. **"The `test_resume_doesnt_refetch` test proves resume correctness indirectly via the `fetches_ok` counter. Is that rigorous?"** — The test snapshots the set of `done` URLs before resume, then asserts that the resumed manager's `fetches_ok` equals `(total_final_done - done_before)`. Because `fetches_ok` is incremented only in the success path of `_process()`, any re-fetch of an already-done URL would bump this counter above the expected value. Reviewer agreed the test is rigorous enough and signed off.

**Final review verdict:** ship it.

---

## 6. Decisions the human designer made (and why)

These are the calls that came back to the human, not the agents:

1. **Language = Python.** Choice made after reviewing the "language-native" wording in the assignment. Python's stdlib has everything needed (`urllib`, `html.parser`, `sqlite3`, `threading`, `http.server`). Go is a close second but has no stdlib HTML parser. Node's stdlib is thinner still.

2. **Storage = SQLite with WAL.** The single design choice that makes *all* of the hard requirements (search-during-index, dedup, resume) nearly trivial. Alternative in-memory-only approaches would require implementing each separately.

3. **Relevance = hand-rolled TF-IDF with title boost.** The assignment explicitly disallows "fully featured libraries that do the core work of the exercise out of the box." That ruled out SQLite FTS5 (which ships BM25). TF-IDF was picked over BM25 because the scoring formula is simpler, the code is legibly readable, and the difference between the two on a small MVP dataset is negligible.

4. **Six agents.** See §1.

5. **Resume is in scope.** The assignment marks it "optional (a plus)," but with SQLite as the storage choice it's almost free to implement; leaving it out would have been a worse engineering call than including it.

6. **Three review rounds, no more.** The review loop could have continued indefinitely; I stopped it after Round 3 because remaining findings (SSE for web updates, `df` batching) were future-work, not MVP blockers.

---

## 7. What worked and what didn't

**What worked:**
- Separating Product from Architect caught two spec gaps before any code was written (depth-tie semantics in finding #7; the search-during-index test in #4). Without a dedicated product persona, those would have been "oh wait" moments during implementation.
- The Reviewer-as-adversary pattern surfaced real bugs (#14, #15) in the tests, not the code. That's valuable: it caught *documentation drift between PRD and tests* before the user ran them.
- Keeping Architect a separate persona from Crawler/Search made contract violations visible — implementers couldn't silently re-interpret the design.

**What didn't work as well:**
- Early rounds had Architect and Reviewer going back and forth on SQLite semantics without a clear exit criterion. The human designer had to step in to break the loop (in finding #2). Lesson: review rounds need an explicit "stop condition" (e.g., "Reviewer may challenge up to twice; the third response is final").
- DX Agent's CLI choice (global args before subcommand) leaked operational friction into the user experience. A stricter "usability review" step — essentially a second reviewer with the charter "try to use the product" — would have caught it before it made the integration test fail. I didn't include that as a formal agent but it's the obvious next addition.

---

## 8. How to read the rest of this repo through the agent lens

- `product_prd.md` — the Product Agent's output. Treat it as the canonical spec; all other docs defer to it.
- `docs/architecture.md` — the Architect Agent's output. Contains rejected alternatives in §7, which are the concrete traces of early review debates.
- `agents/*.md` — one file per agent, with the exact system prompt each persona ran under. These are replayable: paste the prompt into a fresh LLM session with the relevant artifacts and you should get comparable outputs.
- `src/` — the three implementation agents' outputs. Module headers briefly cite the agent they came from.
- `tests/` — the tests Reviewer insisted on. `test_integration.py` in particular encodes the hard requirements from PRD §8 as executable assertions.

This is the development-process audit trail. The running system is just Python.
