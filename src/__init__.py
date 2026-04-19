"""crawlsearch: a single-machine web crawler + search system."""
import logging
import os

__version__ = "1.0.0"

DEFAULT_DB_PATH = os.environ.get(
    "CRAWLSEARCH_DB",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "crawl.db"),
)

logging.basicConfig(
    level=os.environ.get("CRAWLSEARCH_LOG", "INFO"),
    format="%(asctime)s %(levelname)-5s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
