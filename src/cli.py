"""Command-line interface for crawlsearch.

Subcommands:
  index   Start a crawl and (by default) wait for it to finish.
  search  Query the index. Works while a crawl is running.
  status  Print current state of one or all jobs.
  resume  Continue a previously-stopped/killed crawl.
  stop    Ask a running job to stop gracefully.
  list    List all jobs in the DB.
  serve   Start the web dashboard.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time

from . import DEFAULT_DB_PATH
from .crawler import CrawlConfig, CrawlManager
from .search import search as do_search


def _make_manager(args: argparse.Namespace) -> CrawlManager:
    os.makedirs(os.path.dirname(args.db) or ".", exist_ok=True)
    cfg = CrawlConfig(
        max_queue_depth=args.max_queue,
        max_workers=args.workers,
        max_pages_per_minute=args.rate,
        per_host_delay_seconds=args.host_delay,
    )
    return CrawlManager(args.db, cfg)


def cmd_index(args: argparse.Namespace) -> int:
    mgr = _make_manager(args)
    job_id = mgr.start(args.origin, args.depth)
    print(f"started job {job_id}")
    if args.no_wait:
        return 0
    _install_sigint_handler(mgr, job_id)
    _follow(mgr, job_id)
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    mgr = _make_manager(args)
    mgr.resume(args.job_id)
    print(f"resumed job {args.job_id}")
    if args.no_wait:
        return 0
    _install_sigint_handler(mgr, args.job_id)
    _follow(mgr, args.job_id)
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    mgr = _make_manager(args)
    hits = do_search(mgr.storage, args.query, limit=args.limit)
    if args.json:
        print(json.dumps([{
            "url": h.url, "origin": h.origin, "depth": h.depth, "score": h.score,
        } for h in hits], indent=2))
    else:
        if not hits:
            print("(no results)")
        for h in hits:
            print(f"{h.score:6.3f}  d={h.depth}  {h.url}   (origin={h.origin})")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    mgr = _make_manager(args)
    if args.job_id:
        st = mgr.status(args.job_id)
        if not st:
            print(f"no such job: {args.job_id}", file=sys.stderr)
            return 1
        print(json.dumps(st, indent=2))
        return 0
    rows = mgr.list_jobs()
    if not rows:
        print("(no jobs)")
        return 0
    for r in rows:
        st = mgr.status(r["id"])
        print(
            f"{r['id'][:8]}  {r['status']:<8}  d={r['max_depth']}  "
            f"done={st['db']['pages_done']:<5} q={st['db']['pages_queued']:<5} "
            f"err={st['db']['pages_error']:<3}  {r['origin']}"
        )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    mgr = _make_manager(args)
    for r in mgr.list_jobs():
        print(f"{r['id']}  {r['status']:<8}  depth={r['max_depth']}  {r['origin']}")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    mgr = _make_manager(args)
    mgr.stop(args.job_id)
    print(f"stop requested for {args.job_id}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .web import run_server
    mgr = _make_manager(args)
    run_server(mgr, host=args.host, port=args.port)
    return 0


# ---------- follow mode: live status while a crawl runs ----------

def _follow(mgr: CrawlManager, job_id: str) -> None:
    try:
        while True:
            st = mgr.status(job_id)
            if not st:
                print(f"job {job_id} disappeared")
                return
            bp = "ON " if st["backpressure_active"] else "off"
            print(
                f"\r[{st['db']['status']:<7}] done={st['db']['pages_done']:<5} "
                f"q={st['queue_depth']:<4}/{st['queue_capacity']} "
                f"fetching={st['db']['pages_fetching']:<2} "
                f"err={st['db']['pages_error']:<3}  "
                f"bp={bp}  ok/min~{_approx_rate(st)}  ",
                end="", flush=True,
            )
            if st["db"]["status"] != "running":
                print()
                return
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\ninterrupt received; asking job to stop...")
        mgr.stop(job_id)


_rate_win: list[tuple[float, int]] = []


def _approx_rate(st: dict) -> int:
    now = time.time()
    _rate_win.append((now, st["fetches_ok"]))
    # keep last 60s
    while _rate_win and now - _rate_win[0][0] > 60:
        _rate_win.pop(0)
    if len(_rate_win) < 2:
        return 0
    dt = _rate_win[-1][0] - _rate_win[0][0]
    dn = _rate_win[-1][1] - _rate_win[0][1]
    return int(dn * 60 / dt) if dt > 0 else 0


def _install_sigint_handler(mgr: CrawlManager, job_id: str) -> None:
    def _handle(signum, frame):
        print("\nSIGINT received; asking job to stop...", flush=True)
        mgr.stop(job_id)
    signal.signal(signal.SIGINT, _handle)


# ---------- argparse plumbing ----------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="crawlsearch", description=__doc__)
    p.add_argument("--db", default=DEFAULT_DB_PATH, help="path to SQLite DB")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--max-queue", type=int, default=10_000)
    p.add_argument("--rate", type=int, default=120,
                   help="max pages/minute (system-wide)")
    p.add_argument("--host-delay", type=float, default=1.0,
                   help="min seconds between fetches to the same host")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("index", help="start a crawl")
    sp.add_argument("origin")
    sp.add_argument("depth", type=int)
    sp.add_argument("--no-wait", action="store_true")
    sp.set_defaults(func=cmd_index)

    sp = sub.add_parser("resume", help="resume a stopped/killed job")
    sp.add_argument("job_id")
    sp.add_argument("--no-wait", action="store_true")
    sp.set_defaults(func=cmd_resume)

    sp = sub.add_parser("search", help="query the index")
    sp.add_argument("query")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("status", help="show job status")
    sp.add_argument("job_id", nargs="?")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("list", help="list all jobs")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("stop", help="stop a running job")
    sp.add_argument("job_id")
    sp.set_defaults(func=cmd_stop)

    sp = sub.add_parser("serve", help="run the web dashboard")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8765)
    sp.set_defaults(func=cmd_serve)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
