"""Web dashboard. Stdlib http.server; no Flask, no FastAPI.

Endpoints:
  GET  /                → HTML single-page dashboard
  GET  /api/jobs        → JSON list of jobs + live status
  GET  /api/status?id=  → JSON live status for one job
  POST /api/index       → start a crawl; body: {"origin": "...", "depth": 2}
  POST /api/stop        → stop a crawl; body: {"job_id": "..."}
  POST /api/resume      → resume; body: {"job_id": "..."}
  GET  /api/search?q=   → JSON search results

All endpoints return JSON with a consistent envelope. Thread-safe because
CrawlManager is thread-safe.
"""
from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .crawler import CrawlManager
from .search import search as do_search

log = logging.getLogger(__name__)

_DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>crawlsearch dashboard</title>
<style>
  :root {
    --bg: #0f1220; --fg: #e6e8f0; --muted: #8a90a6; --accent: #7cc4ff;
    --ok: #7ee787; --warn: #ffd866; --err: #ff7b72; --card: #1a1f36;
  }
  * { box-sizing: border-box; }
  body { margin:0; font:14px/1.45 ui-sans-serif, system-ui, sans-serif;
    background:var(--bg); color:var(--fg); }
  header { padding:16px 24px; border-bottom:1px solid #222840;
    display:flex; align-items:center; gap:16px; }
  header h1 { margin:0; font-size:18px; font-weight:600; }
  main { padding:24px; display:grid; gap:24px; max-width:1200px; margin:auto; }
  .grid { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
  .card { background:var(--card); border:1px solid #222840; border-radius:10px;
    padding:16px; }
  .card h2 { margin:0 0 12px; font-size:13px; text-transform:uppercase;
    letter-spacing:.06em; color:var(--muted); font-weight:600; }
  input, button, select { font:inherit; color:var(--fg); background:#0b0e1c;
    border:1px solid #2a3054; border-radius:6px; padding:8px 10px; }
  input:focus, button:focus { outline:2px solid var(--accent); }
  button { cursor:pointer; background:#1f2848; border-color:#2a3054; }
  button.primary { background:var(--accent); color:#0b0e1c; border-color:var(--accent); font-weight:600; }
  button:hover { filter:brightness(1.1); }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:6px 8px; border-bottom:1px solid #222840; }
  th { color:var(--muted); font-weight:500; }
  .row { display:flex; gap:8px; flex-wrap:wrap; }
  .pill { display:inline-block; padding:2px 8px; border-radius:99px;
    font-size:11px; font-weight:500; }
  .pill.running { background:#12381f; color:var(--ok); }
  .pill.done { background:#0d223a; color:var(--accent); }
  .pill.stopped,.pill.failed { background:#3a1a1f; color:var(--err); }
  .bp-on { color:var(--warn); }
  .bp-off { color:var(--muted); }
  .bar { height:6px; background:#0b0e1c; border-radius:99px; overflow:hidden; }
  .bar > div { height:100%; background:var(--accent); }
  .muted { color:var(--muted); }
  a { color:var(--accent); text-decoration:none; }
  a:hover { text-decoration:underline; }
  code { font:12px ui-monospace, monospace; color:#c7d0e8; }
  .err { color:var(--err); }
</style>
</head>
<body>
<header><h1>crawlsearch</h1><span class="muted">local web crawler + search</span></header>
<main>

  <section class="card">
    <h2>start a crawl</h2>
    <div class="row">
      <input id="origin" placeholder="https://example.com" style="flex:1 1 280px">
      <input id="depth"  type="number" value="1" min="0" style="width:80px">
      <button class="primary" onclick="startCrawl()">index</button>
    </div>
    <p class="muted" style="margin:8px 0 0">depth 0 = only origin; depth k = follow up to k hops.</p>
    <p id="start-msg" style="margin:8px 0 0"></p>
  </section>

  <div class="grid">
    <section class="card">
      <h2>search</h2>
      <div class="row">
        <input id="q" placeholder="query…" style="flex:1" onkeydown="if(event.key==='Enter')runSearch()">
        <button onclick="runSearch()">search</button>
      </div>
      <table id="results" style="margin-top:12px">
        <thead><tr><th>score</th><th>d</th><th>url</th></tr></thead>
        <tbody></tbody>
      </table>
      <p id="search-msg" class="muted"></p>
    </section>

    <section class="card">
      <h2>jobs</h2>
      <table id="jobs">
        <thead><tr><th>id</th><th>status</th><th>done</th><th>queued</th><th>bp</th><th>actions</th></tr></thead>
        <tbody></tbody>
      </table>
    </section>
  </div>

  <section class="card" id="detail-card" style="display:none">
    <h2>live status — <span id="detail-id"></span></h2>
    <div class="grid">
      <div>
        <div class="muted">queue depth</div>
        <div style="font-size:24px" id="d-queue"></div>
        <div class="bar"><div id="d-bar"></div></div>
      </div>
      <div>
        <div class="muted">pages done</div>
        <div style="font-size:24px" id="d-done"></div>
      </div>
      <div>
        <div class="muted">back-pressure</div>
        <div style="font-size:24px" id="d-bp"></div>
        <div class="muted">events: <span id="d-bpe"></span></div>
      </div>
      <div>
        <div class="muted">errors</div>
        <div style="font-size:24px" id="d-err"></div>
      </div>
    </div>
    <p class="muted" id="d-origin"></p>
  </section>

</main>

<script>
const $  = (s) => document.querySelector(s);
let selectedJob = null;

async function api(path, opts={}) {
  const r = await fetch(path, {
    ...opts,
    headers: {"Content-Type": "application/json", ...(opts.headers||{})}
  });
  if (!r.ok) throw new Error((await r.text()) || r.statusText);
  return r.json();
}

async function startCrawl() {
  const origin = $("#origin").value.trim();
  const depth  = parseInt($("#depth").value, 10);
  if (!origin) return;
  try {
    const r = await api("/api/index", {method:"POST", body:JSON.stringify({origin, depth})});
    $("#start-msg").textContent = "started " + r.job_id;
    selectedJob = r.job_id;
    refresh();
  } catch (e) {
    $("#start-msg").innerHTML = "<span class='err'>" + e.message + "</span>";
  }
}

async function runSearch() {
  const q = $("#q").value.trim();
  if (!q) return;
  const r = await api("/api/search?q=" + encodeURIComponent(q));
  const tbody = $("#results tbody");
  tbody.innerHTML = "";
  if (!r.results.length) {
    $("#search-msg").textContent = "(no results yet — keep crawling)";
    return;
  }
  $("#search-msg").textContent = r.results.length + " results";
  for (const h of r.results) {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${h.score.toFixed(2)}</td>`
      + `<td>${h.depth}</td>`
      + `<td><a href="${h.url}" target="_blank" rel="noopener">${h.url}</a>`
      + `<div class="muted">origin: <code>${h.origin}</code></div></td>`;
    tbody.appendChild(tr);
  }
}

async function stopJob(id) { await api("/api/stop", {method:"POST", body:JSON.stringify({job_id:id})}); refresh(); }
async function resumeJob(id) { await api("/api/resume", {method:"POST", body:JSON.stringify({job_id:id})}); refresh(); }

function renderJobs(jobs) {
  const tbody = $("#jobs tbody");
  tbody.innerHTML = "";
  for (const j of jobs) {
    const st = j.live;
    const tr = document.createElement("tr");
    const actions = st.db.status === "running"
      ? `<button onclick="stopJob('${j.id}')">stop</button> <button onclick="select('${j.id}')">watch</button>`
      : `<button onclick="resumeJob('${j.id}')">resume</button> <button onclick="select('${j.id}')">watch</button>`;
    tr.innerHTML = `
      <td><code>${j.id.slice(0,8)}</code><div class="muted">${j.origin}</div></td>
      <td><span class="pill ${st.db.status}">${st.db.status}</span></td>
      <td>${st.db.pages_done}</td>
      <td>${st.db.pages_queued}</td>
      <td><span class="${st.backpressure_active?'bp-on':'bp-off'}">${st.backpressure_active?'ON':'off'}</span></td>
      <td>${actions}</td>`;
    tbody.appendChild(tr);
  }
}

function renderDetail(st) {
  $("#detail-card").style.display = "";
  $("#detail-id").textContent = st.job_id.slice(0,12) + "…";
  $("#d-queue").textContent = st.queue_depth + " / " + st.queue_capacity;
  $("#d-bar").style.width = Math.round(st.queue_utilization*100) + "%";
  $("#d-done").textContent  = st.db.pages_done;
  $("#d-bp").innerHTML      = st.backpressure_active
      ? '<span class="bp-on">ON</span>' : '<span class="bp-off">off</span>';
  $("#d-bpe").textContent   = st.backpressure_events;
  $("#d-err").textContent   = st.db.pages_error;
  $("#d-origin").textContent = "origin: " + st.origin + " · max depth: " + st.max_depth;
}

function select(id) { selectedJob = id; refresh(); }

async function refresh() {
  try {
    const jobs = await api("/api/jobs");
    renderJobs(jobs.jobs);
    if (selectedJob) {
      const st = await api("/api/status?id=" + selectedJob);
      if (st.status) renderDetail(st.status);
    }
  } catch (e) { /* ignore transient */ }
}

refresh();
setInterval(refresh, 1000);
</script>
</body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    manager: CrawlManager  # set by run_server

    # silence default access log; use python logging instead
    def log_message(self, format, *args):
        log.debug("%s %s", self.address_string(), format % args)

    # ---------- helpers ----------

    def _send_json(self, code: int, payload) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, html: str) -> None:
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            return {}

    # ---------- GET ----------

    def do_GET(self):  # noqa: N802 (BaseHTTPRequestHandler API)
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            return self._send_html(_DASHBOARD_HTML)

        if path == "/api/jobs":
            jobs = self.manager.list_jobs()
            out = []
            for j in jobs:
                st = self.manager.status(j["id"]) or {}
                out.append({
                    "id": j["id"], "origin": j["origin"],
                    "max_depth": j["max_depth"],
                    "started_at": j["started_at"],
                    "finished_at": j["finished_at"],
                    "live": st,
                })
            return self._send_json(200, {"jobs": out})

        if path == "/api/status":
            jid = (qs.get("id") or [""])[0]
            if not jid:
                return self._send_json(400, {"error": "id required"})
            st = self.manager.status(jid)
            return self._send_json(200, {"status": st})

        if path == "/api/search":
            q = (qs.get("q") or [""])[0]
            limit = int((qs.get("limit") or ["20"])[0])
            hits = do_search(self.manager.storage, q, limit=limit)
            return self._send_json(200, {
                "results": [
                    {"url": h.url, "origin": h.origin,
                     "depth": h.depth, "score": h.score}
                    for h in hits
                ]
            })

        return self._send_json(404, {"error": "not found"})

    # ---------- POST ----------

    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        body = self._read_json()

        if path == "/api/index":
            origin = body.get("origin", "").strip()
            depth = int(body.get("depth", 1))
            if not origin:
                return self._send_json(400, {"error": "origin required"})
            try:
                jid = self.manager.start(origin, depth)
                return self._send_json(200, {"job_id": jid})
            except Exception as e:
                return self._send_json(500, {"error": str(e)})

        if path == "/api/stop":
            jid = body.get("job_id", "")
            self.manager.stop(jid)
            return self._send_json(200, {"ok": True})

        if path == "/api/resume":
            jid = body.get("job_id", "")
            try:
                self.manager.resume(jid)
                return self._send_json(200, {"ok": True})
            except Exception as e:
                return self._send_json(400, {"error": str(e)})

        return self._send_json(404, {"error": "not found"})


def run_server(manager: CrawlManager, host: str = "127.0.0.1", port: int = 8765) -> None:
    _Handler.manager = manager
    server = ThreadingHTTPServer((host, port), _Handler)
    print(f"dashboard: http://{host}:{port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down…")
        server.shutdown()
