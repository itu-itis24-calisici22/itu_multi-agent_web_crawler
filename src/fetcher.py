"""HTTP fetcher. Stdlib-only; uses urllib.request with a short timeout."""
from __future__ import annotations

import gzip
import io
from dataclasses import dataclass
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

USER_AGENT = "crawlsearch/1.0 (+https://github.com/example/crawlsearch)"
MAX_BYTES = 2_000_000  # 2 MB cap per page
TIMEOUT = 10.0


class FetchError(Exception):
    def __init__(self, reason: str, http_status: Optional[int] = None):
        super().__init__(reason)
        self.reason = reason
        self.http_status = http_status


@dataclass
class FetchResult:
    http_status: int
    content_type: str
    text: str


def fetch(url: str) -> FetchResult:
    req = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
            "Accept-Encoding": "gzip",
            "Accept-Language": "en-US,en;q=0.7",
        },
    )
    try:
        with urlopen(req, timeout=TIMEOUT) as resp:
            ctype = resp.headers.get("Content-Type", "").lower()
            # Only parse HTML. We still record non-HTML as fetched for
            # completeness, but we don't index their text.
            data = resp.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise FetchError("response too large", http_status=resp.status)
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                try:
                    data = gzip.GzipFile(fileobj=io.BytesIO(data)).read()
                except OSError as e:
                    raise FetchError(f"gzip decode: {e}", http_status=resp.status)
            charset = _charset_from_ctype(ctype) or "utf-8"
            try:
                text = data.decode(charset, errors="replace")
            except LookupError:
                text = data.decode("utf-8", errors="replace")
            return FetchResult(
                http_status=resp.status, content_type=ctype, text=text
            )
    except HTTPError as e:
        raise FetchError(f"HTTP {e.code}", http_status=e.code)
    except URLError as e:
        raise FetchError(f"URL error: {e.reason}")
    except TimeoutError:
        raise FetchError("timeout")
    except ConnectionError as e:
        raise FetchError(f"connection: {e}")
    except OSError as e:
        raise FetchError(f"socket: {e}")


def _charset_from_ctype(ctype: str) -> Optional[str]:
    # "text/html; charset=utf-8"
    for part in ctype.split(";"):
        part = part.strip()
        if part.startswith("charset="):
            return part.split("=", 1)[1].strip().strip('"')
    return None


def is_html(content_type: str) -> bool:
    ct = content_type.lower()
    return "html" in ct or "xhtml" in ct or ct.startswith("text/") and "plain" not in ct
