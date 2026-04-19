"""HTML parser tests."""
import os
import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import unittest
from src.parser import parse_html


class ParserTest(unittest.TestCase):
    def test_title_extraction(self):
        title, _, _ = parse_html("<html><title>Hello</title><body>x</body></html>",
                                 base_url="http://x.test/")
        self.assertEqual(title, "Hello")

    def test_scripts_and_styles_excluded(self):
        html = """
        <html><head><style>body{color:red}</style></head>
        <body>
            <script>var secret='do-not-index';</script>
            <p>visible text</p>
            <noscript>hidden too</noscript>
        </body></html>
        """
        _, body, _ = parse_html(html, base_url="http://x.test/")
        self.assertIn("visible text", body)
        self.assertNotIn("secret", body)
        self.assertNotIn("do-not-index", body)
        self.assertNotIn("hidden too", body)

    def test_link_absolutization(self):
        html = '<a href="/foo">x</a><a href="bar">y</a><a href="https://z.test/q">z</a>'
        _, _, links = parse_html(html, base_url="http://x.test/sub/")
        self.assertIn("http://x.test/foo", links)
        self.assertIn("http://x.test/sub/bar", links)
        self.assertIn("https://z.test/q", links)

    def test_fragment_stripped(self):
        html = '<a href="/page#section">x</a>'
        _, _, links = parse_html(html, base_url="http://x.test/")
        self.assertEqual(links, ["http://x.test/page"])

    def test_non_http_schemes_dropped(self):
        html = '<a href="mailto:x@y.com">x</a><a href="javascript:void(0)">y</a>'
        _, _, links = parse_html(html, base_url="http://x.test/")
        self.assertEqual(links, [])

    def test_links_deduped(self):
        html = '<a href="/a">x</a><a href="/a">y</a>'
        _, _, links = parse_html(html, base_url="http://x.test/")
        self.assertEqual(links, ["http://x.test/a"])

    def test_malformed_html_doesnt_crash(self):
        # Unclosed tags, stray </div> — html.parser tolerates
        _, body, _ = parse_html("<p>hello<p>world</div>", base_url="http://x.test/")
        self.assertIn("hello", body)
        self.assertIn("world", body)


if __name__ == "__main__":
    unittest.main()
