from __future__ import annotations

import unittest
from tests import conftest  # noqa: F401

from query_cache import cache_clear, cache_get_or_set


class QueryCacheTests(unittest.TestCase):
    def tearDown(self) -> None:
        cache_clear()

    def test_caches_within_ttl(self) -> None:
        calls = {"n": 0}

        def factory() -> int:
            calls["n"] += 1
            return calls["n"]

        self.assertEqual(cache_get_or_set("k", 60, factory), 1)
        self.assertEqual(cache_get_or_set("k", 60, factory), 1)
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
