"""End-to-end integration test.

Spins up a local HTTP server serving a small synthetic site, runs a crawl
against it, and exercises:
  - BFS within depth k, never visiting same URL twice
  - search returns (url, origin, depth) triples ordered by relevance
  - search works while indexing is still running
  - resume after interruption doesn't re-fetch done pages
  - robots.txt Disallow is honored
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.crawler import CrawlConfig, CrawlManager
from src.search import search


# ---------- synthetic site ----------

SITE = {
    "/": ("Home", """
        <h1>Welcome</h1>
        <p>This is the home page about python programming.</p>
        <a href="/about">About</a>
        <a href="/docs">Docs</a>
        <a href="/blocked">Blocked</a>
    """),
    "/about": ("About Us", """
        <h1>About</h1>
        <p>We write about crawlers and search engines.</p>
        <a href="/team">Team</a>
        <a href="/">Home</a>
    """),
    "/docs": ("Documentation", """
        <h1>Docs</h1>
        <p>Python tutorial: how to build a crawler with threads.</p>
        <a href="/docs/advanced">Advanced</a>
    """),
    "/docs/advanced": ("Advanced Docs", """
        <h1>Advanced</h1>
        <p>Deep dive into back-pressure and rate limiting.</p>
    """),
    "/team": ("Team Page", """
        <h1>Team</h1>
        <p>Engineers who love python.</p>
    """),
    "/blocked": ("Blocked", "<p>you should not see this</p>"),
}


class _SiteHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # silence

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/robots.txt":
            body = b"User-agent: *\nDisallow: /blocked\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path not in SITE:
            self.send_response(404)
            self.end_headers()
            return
        title, body = SITE[path]
        html = f"<!doctype html><html><head><title>{title}</title></head><body>{body}</body></html>"
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Server:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _SiteHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


# ---------- tests ----------

class IntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = _Server()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def _fresh_manager(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        cfg = CrawlConfig(
            max_queue_depth=100, max_workers=4,
            max_pages_per_minute=1200,  # high for tests
            per_host_delay_seconds=0.0,  # no politeness delay for localhost
        )
        return CrawlManager(tmp.name, cfg), tmp.name

    def test_depth_zero_only_origin(self):
        mgr, _ = self._fresh_manager()
        jid = mgr.start(self.server.base + "/", 0)
        self._wait_done(mgr, jid)
        st = mgr.status(jid)
        self.assertEqual(st["db"]["pages_done"], 1)

    def test_depth_one_reaches_children(self):
        mgr, _ = self._fresh_manager()
        jid = mgr.start(self.server.base + "/", 1)
        self._wait_done(mgr, jid)
        st = mgr.status(jid)
        # / (done) + /about + /docs = 3. /blocked is skipped by robots, not "done".
        self.assertEqual(st["db"]["pages_done"], 3)
        self.assertGreaterEqual(st["fetches_skipped"], 1)  # /blocked

    def test_depth_two_covers_site(self):
        mgr, _ = self._fresh_manager()
        jid = mgr.start(self.server.base + "/", 2)
        self._wait_done(mgr, jid)
        st = mgr.status(jid)
        # /, /about, /docs, /team, /docs/advanced = 5 done
        self.assertEqual(st["db"]["pages_done"], 5)

    def test_no_duplicate_crawls(self):
        """Run a depth-2 crawl, then observe fetches_ok equals unique pages."""
        mgr, _ = self._fresh_manager()
        jid = mgr.start(self.server.base + "/", 2)
        self._wait_done(mgr, jid)
        st = mgr.status(jid)
        self.assertEqual(st["fetches_ok"], 5)  # each page fetched exactly once

    def test_search_returns_triples(self):
        mgr, _ = self._fresh_manager()
        jid = mgr.start(self.server.base + "/", 2)
        self._wait_done(mgr, jid)
        hits = search(mgr.storage, "python")
        self.assertGreater(len(hits), 0)
        for h in hits:
            self.assertTrue(h.url.startswith("http://"))
            self.assertEqual(h.origin, self.server.base + "/")
            self.assertIsInstance(h.depth, int)
        # as_triple contract
        triple = hits[0].as_triple()
        self.assertEqual(len(triple), 3)

    def test_search_relevance_ordering(self):
        mgr, _ = self._fresh_manager()
        jid = mgr.start(self.server.base + "/", 2)
        self._wait_done(mgr, jid)
        # "python" appears in /, /docs, and /team. All three should be in the
        # top hits. (No stemming by design — documented in PRD.)
        hits = search(mgr.storage, "python")
        urls = [h.url for h in hits]
        self.assertTrue(any(u.endswith("/") for u in urls))
        self.assertTrue(any("/docs" in u for u in urls))
        self.assertTrue(any("/team" in u for u in urls))
        # Scores must be monotonically non-increasing.
        scores = [h.score for h in hits]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_search_during_crawl(self):
        """Kick off crawl, poll search; must see results before crawl completes."""
        mgr, _ = self._fresh_manager()
        # slow the crawl down so search can catch it in progress
        mgr.config.per_host_delay_seconds = 0.2
        jid = mgr.start(self.server.base + "/", 2)

        saw_results_while_running = False
        deadline = time.time() + 10
        while time.time() < deadline:
            st = mgr.status(jid)
            if st["db"]["status"] != "running":
                break
            hits = search(mgr.storage, "python")
            if hits and st["db"]["pages_done"] < 5:
                saw_results_while_running = True
                break
            time.sleep(0.05)

        self._wait_done(mgr, jid)
        self.assertTrue(saw_results_while_running,
                        "search should return hits while crawl is still running")

    def test_robots_disallow_respected(self):
        mgr, _ = self._fresh_manager()
        jid = mgr.start(self.server.base + "/", 2)
        self._wait_done(mgr, jid)
        # /blocked should be in pages with status='skipped', not 'done'
        conn = mgr.storage._conn()
        row = conn.execute(
            "SELECT status FROM pages WHERE url=? AND job_id=?",
            (self.server.base + "/blocked", jid),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "skipped")

    def test_resume_doesnt_refetch(self):
        """Start a crawl, stop it mid-flight, resume it, verify fetches_ok
        on the resumed job never includes pages that were 'done' before."""
        mgr, db_path = self._fresh_manager()
        mgr.config.per_host_delay_seconds = 0.3  # slow enough to catch mid-crawl
        jid = mgr.start(self.server.base + "/", 2)

        # Wait until at least 2 pages are done, then stop.
        deadline = time.time() + 10
        while time.time() < deadline:
            st = mgr.status(jid)
            if st["db"]["pages_done"] >= 2:
                break
            time.sleep(0.05)
        mgr.stop(jid)
        # Snapshot the 'done' URLs so we can assert resume doesn't re-fetch them.
        conn = mgr.storage._conn()
        done_before = {
            r["url"] for r in conn.execute(
                "SELECT url FROM pages WHERE job_id=? AND status='done'", (jid,)
            ).fetchall()
        }
        self.assertGreaterEqual(len(done_before), 2)

        # Simulate process restart: new manager against the SAME DB file.
        mgr.storage.close_thread_local()
        cfg2 = CrawlConfig(max_queue_depth=100, max_workers=4,
                           max_pages_per_minute=1200, per_host_delay_seconds=0.0)
        mgr2 = CrawlManager(db_path, cfg2)
        mgr2.resume(jid)
        self._wait_done(mgr2, jid, timeout=15)

        # The resumed job's fetches_ok counter (in-memory, scoped to the new
        # manager) counts ONLY re-fetches done after resume. It must never
        # include any URL that was 'done' before resume.
        st2 = mgr2.status(jid)
        # Total done should now be 5; before resume it was < 5.
        self.assertEqual(st2["db"]["pages_done"], 5)
        # fetches_ok on the resumed manager should equal (5 - len(done_before))
        self.assertEqual(st2["fetches_ok"], 5 - len(done_before))

    # ---------- helper ----------

    def _wait_done(self, mgr, jid, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = mgr.status(jid)
            if st and st["db"]["status"] in ("done", "stopped", "failed"):
                return
            time.sleep(0.05)
        self.fail(f"crawl {jid} did not finish within {timeout}s")


if __name__ == "__main__":
    unittest.main()
