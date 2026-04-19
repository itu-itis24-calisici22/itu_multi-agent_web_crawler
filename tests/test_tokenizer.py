"""Tokenizer tests."""
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import unittest
from src.tokenizer import tokenize, term_counts


class TokenizerTest(unittest.TestCase):
    def test_basic_split(self):
        self.assertEqual(tokenize("Hello, world!"), ["hello", "world"])

    def test_case_fold(self):
        self.assertEqual(tokenize("Python PYTHON python"),
                         ["python", "python", "python"])

    def test_unicode_accent_stripped(self):
        # café → cafe (NFKD + strip combining marks)
        self.assertEqual(tokenize("café naïve"), ["cafe", "naive"])

    def test_stopwords_removed(self):
        self.assertEqual(tokenize("the quick and brown fox"),
                         ["quick", "brown", "fox"])

    def test_short_tokens_dropped(self):
        self.assertEqual(tokenize("a I ok"), ["ok"])

    def test_apostrophes(self):
        # apostrophes are stripped; "stop" and "now" survive; "me" is a stopword.
        out = tokenize("don't stop me now")
        self.assertEqual(out, ["dont", "stop", "now"])

    def test_numbers_kept(self):
        # "3.11" splits on the period; "3" is dropped by min-length rule (good:
        # single-digit tokens are search-noise), "11" survives.
        self.assertEqual(tokenize("python 3.11 release"),
                         ["python", "11", "release"])

    def test_term_counts(self):
        self.assertEqual(term_counts("the cat the dog cat"),
                         {"cat": 2, "dog": 1})


if __name__ == "__main__":
    unittest.main()
