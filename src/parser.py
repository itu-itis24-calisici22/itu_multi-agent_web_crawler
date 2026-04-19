"""HTML parsing using the standard library only.

Extracts title, whitespace-normalized body text, and absolute links.
"""
from __future__ import annotations

from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit

# Tags whose text content should NOT be considered body text.
_SKIP_TAGS = {"script", "style", "noscript", "template"}


class _PageParser(HTMLParser):
    def __init__(self, base_url: str):
        # convert_charrefs=True converts &amp; etc to actual text.
        super().__init__(convert_charrefs=True)
        self.base = base_url
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.links: list[str] = []
        self._in_title = False
        self._skip_depth = 0

    # ---- tag state ----

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag == "title":
            self._in_title = True
        elif tag == "a":
            for k, v in attrs:
                if k.lower() == "href" and v:
                    self._record_link(v)
                    break
        elif tag in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            # Treat block boundaries as whitespace so adjacent words don't glue.
            self.text_parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # Self-closing tags (e.g., <br/>): reuse starttag semantics.
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if tag == "title":
            self._in_title = False

    # ---- text ----

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        else:
            self.text_parts.append(data)

    # ---- link normalization ----

    def _record_link(self, href: str) -> None:
        try:
            absolute = urljoin(self.base, href.strip())
        except ValueError:
            return
        absolute, _ = urldefrag(absolute)  # strip fragment
        parts = urlsplit(absolute)
        if parts.scheme not in ("http", "https"):
            return
        if not parts.netloc:
            return
        # Rebuild to canonicalize (removes trailing ?)
        cleaned = parts._replace(fragment="").geturl()
        self.links.append(cleaned)


def parse_html(text: str, base_url: str) -> tuple[str, str, list[str]]:
    """Returns (title, body_text, absolute_links).

    On any parser error, returns whatever was successfully extracted so far.
    """
    p = _PageParser(base_url)
    try:
        p.feed(text)
        p.close()
    except Exception:
        # html.parser can raise AssertionError on some malformed inputs.
        pass
    title = _collapse_ws("".join(p.title_parts))
    body = _collapse_ws("".join(p.text_parts))
    # dedup links while preserving discovery order
    seen: set[str] = set()
    links: list[str] = []
    for l in p.links:
        if l not in seen:
            seen.add(l)
            links.append(l)
    return title, body, links


def _collapse_ws(s: str) -> str:
    return " ".join(s.split())
