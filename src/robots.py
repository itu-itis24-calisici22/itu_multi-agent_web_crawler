"""robots.txt gate. Stdlib urllib.robotparser with per-host caching + a TTL."""
from __future__ import annotations

import threading
import time
import urllib.error
import urllib.robotparser
from urllib.parse import urlsplit

from .fetcher import USER_AGENT

_TTL_SECONDS = 60 * 60  # re-read robots once an hour


class RobotsCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._per_host: dict[str, tuple[float, urllib.robotparser.RobotFileParser]] = {}

    def _parser_for(self, host_root: str) -> urllib.robotparser.RobotFileParser:
        now = time.time()
        with self._lock:
            entry = self._per_host.get(host_root)
            if entry and now - entry[0] < _TTL_SECONDS:
                return entry[1]
        # Fetch outside the lock.
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(host_root + "/robots.txt")
        try:
            rp.read()
        except (urllib.error.URLError, TimeoutError, OSError):
            # If robots.txt is unreachable, the RFC says treat as fully allowed.
            # We follow that default behavior (stdlib does too).
            pass
        with self._lock:
            self._per_host[host_root] = (now, rp)
        return rp

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            return False
        host_root = f"{parts.scheme}://{parts.netloc}"
        rp = self._parser_for(host_root)
        try:
            return rp.can_fetch(USER_AGENT, url)
        except Exception:
            # RobotFileParser can raise on malformed rules; be permissive.
            return True
