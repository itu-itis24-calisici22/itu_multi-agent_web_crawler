"""The crawler: scheduler, worker pool, back-pressure, rate limit, resume.

Design highlights:
  - queue.Queue(maxsize=...) gives us back-pressure for free: put() blocks
    when full, so the scheduler stalls until workers drain the queue.
  - A token-bucket rate limiter caps system-wide fetches per minute.
  - A per-host-delay lock enforces politeness (min interval per host).
  - A threading.Event is the single stop signal. SIGINT handlers set it.
  - State lives in SQLite. The in-memory queue is a cache of rows where
    pages.status='queued'. Resume replays that cache on startup.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urldefrag, urlsplit

from .fetcher import FetchError, fetch, is_html
from .parser import parse_html
from .robots import RobotsCache
from .storage import Storage
from .tokenizer import term_counts

log = logging.getLogger(__name__)


# ---------- configuration ----------

@dataclass
class CrawlConfig:
    max_queue_depth: int = 10_000
    max_workers: int = 8
    max_pages_per_minute: int = 120
    per_host_delay_seconds: float = 1.0
    low_water_mark_ratio: float = 0.8  # queue drains to 80% before enqueue resumes


# ---------- back-pressure primitives ----------

class TokenBucket:
    """Classic token bucket. Refills `rate_per_min` tokens per minute, capped
    at `rate_per_min` (one minute's worth). `acquire()` blocks until a token
    is available. Thread-safe."""

    def __init__(self, rate_per_min: int):
        self.rate_per_min = rate_per_min
        self._tokens = float(rate_per_min)
        self._last = time.monotonic()
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last
        self._last = now
        self._tokens = min(
            float(self.rate_per_min),
            self._tokens + elapsed * (self.rate_per_min / 60.0),
        )

    def acquire(self, stop: threading.Event) -> bool:
        """Blocks for a token. Returns False if stop was signaled."""
        with self._cv:
            while True:
                if stop.is_set():
                    return False
                self._refill()
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return True
                # Sleep for the time until at least one more token accrues.
                needed = 1.0 - self._tokens
                wait_s = max(0.05, needed * (60.0 / self.rate_per_min))
                self._cv.wait(timeout=min(wait_s, 1.0))


class HostThrottle:
    """Per-host minimum interval between fetches."""

    def __init__(self, min_interval: float):
        self.min_interval = min_interval
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, host: str, stop: threading.Event) -> bool:
        with self._lock:
            last = self._last.get(host, 0.0)
        now = time.monotonic()
        gap = now - last
        if gap < self.min_interval:
            remain = self.min_interval - gap
            # Sleep in small increments so we can honor stop quickly.
            end = time.monotonic() + remain
            while time.monotonic() < end:
                if stop.is_set():
                    return False
                time.sleep(min(0.1, end - time.monotonic()))
        with self._lock:
            self._last[host] = time.monotonic()
        return True


# ---------- URL utilities ----------

def normalize_url(u: str) -> str:
    """Canonicalize: strip fragment, lowercase scheme+host, keep path/query as-is."""
    u, _ = urldefrag(u.strip())
    parts = urlsplit(u)
    if not parts.scheme or not parts.netloc:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return ""
    netloc = parts.netloc.lower()
    # Drop default ports
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    elif netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]
    path = parts.path or "/"
    return parts._replace(scheme=scheme, netloc=netloc, path=path, fragment="").geturl()


# ---------- work items ----------

@dataclass(order=True)
class WorkItem:
    # Lower depth first → BFS. `sort_key` is computed automatically.
    sort_key: int = field(init=False, repr=False)
    depth: int
    url: str
    job_id: str
    origin: str

    def __post_init__(self) -> None:
        self.sort_key = self.depth


# ---------- the scheduler/manager ----------

class CrawlJob:
    """A single crawl run. Lifecycle: start → run → (done | stopped | failed)."""

    def __init__(
        self,
        storage: Storage,
        config: CrawlConfig,
        origin: str,
        max_depth: int,
        job_id: Optional[str] = None,
        robots: Optional[RobotsCache] = None,
    ):
        self.storage = storage
        self.config = config
        self.origin = normalize_url(origin)
        self.max_depth = max_depth
        self.job_id = job_id or uuid.uuid4().hex
        self.robots = robots or RobotsCache()

        # Priority queue so shallower pages go first (stays BFS even if
        # enqueue order gets shuffled across depths during resume).
        self._queue: queue.PriorityQueue[WorkItem] = queue.PriorityQueue(
            maxsize=config.max_queue_depth
        )
        self._stop = threading.Event()
        self._workers: list[threading.Thread] = []
        self._token_bucket = TokenBucket(config.max_pages_per_minute)
        self._host_throttle = HostThrottle(config.per_host_delay_seconds)

        # Counters for status (separate from DB counts — cheap, lock-free-ish)
        self._counters_lock = threading.Lock()
        self._fetches_ok = 0
        self._fetches_err = 0
        self._fetches_skipped = 0
        self._backpressure_events = 0

    # ---------- lifecycle ----------

    def start(self, resume: bool = False) -> None:
        if not resume:
            self.storage.create_job(self.job_id, self.origin, self.max_depth)
            # Seed.
            if self.storage.insert_queued(self.origin, self.job_id, self.origin, 0):
                self._enqueue_mem(WorkItem(depth=0, url=self.origin,
                                           job_id=self.job_id, origin=self.origin))
        else:
            # Resume: any 'fetching' rows are from the previous process; requeue.
            self.storage.reset_inflight_to_queued(self.job_id)
            for row in self.storage.get_frontier(self.job_id):
                self._enqueue_mem(WorkItem(
                    depth=row["depth"], url=row["url"],
                    job_id=self.job_id, origin=self.origin,
                ))
            self.storage.update_job_status(self.job_id, "running")

        for i in range(self.config.max_workers):
            t = threading.Thread(
                target=self._worker_loop, name=f"worker-{i}", daemon=True
            )
            t.start()
            self._workers.append(t)

    def stop(self, grace_seconds: float = 10.0) -> None:
        self._stop.set()
        end = time.monotonic() + grace_seconds
        for t in self._workers:
            remaining = end - time.monotonic()
            if remaining > 0:
                t.join(timeout=remaining)
        self.storage.update_job_status(self.job_id, "stopped")

    def wait(self) -> None:
        """Block until the crawl naturally finishes (queue empty & no workers busy)."""
        # Simple approach: poll both the queue and active-fetch count via DB.
        while not self._stop.is_set():
            time.sleep(0.5)
            if self._queue.empty():
                st = self.storage.job_status(self.job_id)
                if st and st.pages_fetching == 0 and st.pages_queued == 0:
                    break
        # Tell workers to wrap up.
        self._stop.set()
        for t in self._workers:
            t.join(timeout=5.0)
        if self.storage.job_status(self.job_id).status == "running":
            self.storage.update_job_status(self.job_id, "done")

    # ---------- worker body ----------

    def _worker_loop(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    item = self._queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                try:
                    self._process(item)
                except Exception:
                    log.exception("worker crashed on %s", item.url)
                finally:
                    self._queue.task_done()
        finally:
            self.storage.close_thread_local()

    def _process(self, item: WorkItem) -> None:
        if item.depth > self.max_depth:
            return
        if not self.storage.claim_for_fetch(item.url, item.job_id):
            return  # someone else claimed it

        # robots.txt gate
        if not self.robots.allowed(item.url):
            self.storage.commit_skipped(item.url, item.job_id, "robots disallow")
            with self._counters_lock:
                self._fetches_skipped += 1
            return

        # Rate limits
        if not self._token_bucket.acquire(self._stop):
            return
        host = urlsplit(item.url).netloc
        if not self._host_throttle.wait(host, self._stop):
            return

        # Fetch
        try:
            result = fetch(item.url)
        except FetchError as e:
            self.storage.commit_error(item.url, item.job_id, e.reason, e.http_status)
            with self._counters_lock:
                self._fetches_err += 1
            return

        # Parse (only if HTML)
        title, body, links = "", "", []
        if is_html(result.content_type):
            title, body, links = parse_html(result.text, base_url=item.url)

        body_tf = term_counts(body)
        title_tf = term_counts(title)
        self.storage.commit_fetched(
            url=item.url, job_id=item.job_id,
            http_status=result.http_status, title=title, content=body,
            body_terms=body_tf, title_terms=title_tf,
        )
        with self._counters_lock:
            self._fetches_ok += 1

        # Enqueue children if we have depth budget.
        if item.depth < self.max_depth:
            for link in links:
                norm = normalize_url(link)
                if not norm:
                    continue
                if self.storage.insert_queued(
                    norm, item.job_id, item.origin, item.depth + 1
                ):
                    self._enqueue_mem(WorkItem(
                        depth=item.depth + 1, url=norm,
                        job_id=item.job_id, origin=item.origin,
                    ))

    def _enqueue_mem(self, wi: WorkItem) -> None:
        """Put on the in-memory queue. Blocks under back-pressure."""
        while not self._stop.is_set():
            try:
                self._queue.put(wi, timeout=0.5)
                return
            except queue.Full:
                with self._counters_lock:
                    self._backpressure_events += 1
                continue

    # ---------- status ----------

    def live_status(self) -> dict:
        """Cheap in-memory snapshot + DB aggregate for the dashboard."""
        db = self.storage.job_status(self.job_id)
        with self._counters_lock:
            return {
                "job_id": self.job_id,
                "origin": self.origin,
                "max_depth": self.max_depth,
                "queue_depth": self._queue.qsize(),
                "queue_capacity": self.config.max_queue_depth,
                "queue_utilization": self._queue.qsize() / self.config.max_queue_depth,
                "backpressure_active": self._queue.qsize() >= int(
                    self.config.max_queue_depth * self.config.low_water_mark_ratio
                ),
                "backpressure_events": self._backpressure_events,
                "workers": len(self._workers),
                "fetches_ok": self._fetches_ok,
                "fetches_err": self._fetches_err,
                "fetches_skipped": self._fetches_skipped,
                "rate_limit_per_min": self.config.max_pages_per_minute,
                "db": {
                    "status": db.status if db else "unknown",
                    "pages_done": db.pages_done if db else 0,
                    "pages_queued": db.pages_queued if db else 0,
                    "pages_fetching": db.pages_fetching if db else 0,
                    "pages_error": db.pages_error if db else 0,
                    "started_at": db.started_at if db else 0,
                    "finished_at": db.finished_at if db else None,
                },
            }


# ---------- top-level manager (what CLI/web uses) ----------

class CrawlManager:
    def __init__(self, db_path: str, config: Optional[CrawlConfig] = None):
        self.storage = Storage(db_path)
        self.config = config or CrawlConfig()
        self.robots = RobotsCache()
        self._jobs_lock = threading.Lock()
        self._jobs: dict[str, CrawlJob] = {}

    def start(self, origin: str, max_depth: int) -> str:
        job = CrawlJob(self.storage, self.config, origin, max_depth,
                       robots=self.robots)
        job.start(resume=False)
        with self._jobs_lock:
            self._jobs[job.job_id] = job
        # Spawn a background waiter so the job marks itself done
        threading.Thread(target=job.wait, daemon=True).start()
        return job.job_id

    def resume(self, job_id: str) -> str:
        row = self.storage.get_job(job_id)
        if not row:
            raise ValueError(f"unknown job {job_id}")
        job = CrawlJob(self.storage, self.config, row["origin"], row["max_depth"],
                       job_id=job_id, robots=self.robots)
        job.start(resume=True)
        with self._jobs_lock:
            self._jobs[job_id] = job
        threading.Thread(target=job.wait, daemon=True).start()
        return job_id

    def stop(self, job_id: str) -> None:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job:
            job.stop()

    def status(self, job_id: str) -> Optional[dict]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is not None:
            return job.live_status()
        db = self.storage.job_status(job_id)
        if not db:
            return None
        return {
            "job_id": job_id, "origin": db.origin, "max_depth": db.max_depth,
            "queue_depth": 0, "queue_capacity": self.config.max_queue_depth,
            "queue_utilization": 0.0, "backpressure_active": False,
            "backpressure_events": 0, "workers": 0,
            "fetches_ok": 0, "fetches_err": 0, "fetches_skipped": 0,
            "rate_limit_per_min": self.config.max_pages_per_minute,
            "db": {
                "status": db.status, "pages_done": db.pages_done,
                "pages_queued": db.pages_queued, "pages_fetching": db.pages_fetching,
                "pages_error": db.pages_error, "started_at": db.started_at,
                "finished_at": db.finished_at,
            },
        }

    def list_jobs(self) -> list[dict]:
        return [dict(r) for r in self.storage.list_jobs()]
