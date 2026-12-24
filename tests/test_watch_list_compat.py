"""Compatibility tests for the watch list (issue #16).

A watch created before the multi-market field was serialised (or served by a
stale backend) can carry ``markets`` as the raw JSON string ``"[]"``. The
frontend used to call ``.filter`` on it, which threw and blanked the whole
Watches tab even though the watch existed and ran fine.

Covered here:
  * DB layer: legacy string-valued ``markets`` rows deserialise to a proper
    list, and ``watch_markets`` always returns a clean list of codes.
  * API layer: ``GET /api/watches`` never exposes a string ``markets`` —
    the exact payload that crashed the UI renders a market chip.

Run:  python -m pytest tests/   (or: python tests/test_watch_list_compat.py)
No network, no eBay tokens — uses a throwaway SQLite DB + the mock client.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import uuid

# Isolated data dir + forced mock mode, before the app modules are imported.
os.environ["WATCHER_DATA_DIR"] = tempfile.mkdtemp(prefix="stalkit-wl-")
os.environ["MOCK_API"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import config  # noqa: E402
import app.db as dbmod  # noqa: E402

config.MOCK_API = "1"
config.DATA_DIR = __import__("pathlib").Path(os.environ["WATCHER_DATA_DIR"])


def _watch_payload(keyword: str, region: str = "GB") -> dict:
    return {
        "id": uuid.uuid4().hex[:12],
        "keyword": keyword,
        "region": region,
        "hidden_keywords": [],
        "schedule": {"frequency": "hourly", "interval_minutes": 60},
        "duration": "always",
        "status": "active",
    }


class NormalizeMarketsTest(unittest.TestCase):
    def test_none_and_empty_become_empty_list(self):
        self.assertEqual(dbmod.normalize_markets(None), [])
        self.assertEqual(dbmod.normalize_markets(""), [])
        self.assertEqual(dbmod.normalize_markets([]), [])

    def test_plain_list_is_normalised(self):
        self.assertEqual(dbmod.normalize_markets(["gb", "US", "gb"]), ["GB", "US"])

    def test_json_string_is_parsed(self):
        # The exact shape a pre-#13 API returns for a legacy row.
        self.assertEqual(dbmod.normalize_markets("[]"), [])
        self.assertEqual(dbmod.normalize_markets('["GB", "US"]'), ["GB", "US"])

    def test_bare_code_string_becomes_one_element_list(self):
        self.assertEqual(dbmod.normalize_markets("GB"), ["GB"])

    def test_garbage_becomes_empty_list(self):
        self.assertEqual(dbmod.normalize_markets("[not json"), [])
        self.assertEqual(dbmod.normalize_markets(123), [])


class LegacyMarketsRowTest(unittest.TestCase):
    """A row whose ``markets`` column holds the raw string ``"[]"``."""

    @classmethod
    def setUpClass(cls):
        cls.db = dbmod.get_db()

    def _make_legacy_row(self, keyword: str, region: str = "GB") -> str:
        w = self.db.create_watch(_watch_payload(keyword, region))
        # Emulate a row written by the pre-multi-market schema: the column
        # exists but holds the default JSON string "[]", and the API layer
        # (old code) would have returned that string untouched.
        with self.db._write() as conn:
            conn.execute("UPDATE watches SET markets=? WHERE id=?", ("[]", w["id"]))
        return w["id"]

    def test_get_watch_returns_market_list_not_string(self):
        wid = self._make_legacy_row("wl-legacy-get")
        w = self.db.get_watch(wid)
        self.assertEqual(w["markets"], ["GB"], "markets must be a list of codes")

    def test_list_watches_returns_market_lists(self):
        wid = self._make_legacy_row("wl-legacy-list")
        rows = self.db.list_watches()
        mine = [r for r in rows if r["id"] == wid]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["markets"], ["GB"])

    def test_watch_markets_falls_back_to_region(self):
        wid = self._make_legacy_row("wl-legacy-helper")
        self.assertEqual(dbmod.watch_markets(self.db.get_watch(wid)), ["GB"])

    def test_update_heals_the_row(self):
        wid = self._make_legacy_row("wl-legacy-heal")
        self.db.update_watch(wid, {"markets": ["GB", "US"]})
        w = self.db.get_watch(wid)
        self.assertEqual(w["markets"], ["GB", "US"])


class ApiWatchListCompatTest(unittest.TestCase):
    """The exact payload that crashed the UI: a legacy row through the API."""

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        from app.main import app
        cls.db = dbmod.get_db()
        cls.client = TestClient(app)

    def test_get_watches_never_returns_string_markets(self):
        r = self.client.post(
            "/api/watches",
            json={"keyword": "wl-api-string", "region": "GB",
                  "schedule": {"frequency": "hourly", "interval_minutes": 60},
                  "duration": "always"},
        )
        self.assertEqual(r.status_code, 201, r.text)
        wid = r.json()["id"]
        # Emulate a row written before the multi-market field was serialised.
        with self.db._write() as conn:
            conn.execute("UPDATE watches SET markets=? WHERE id=?", ("[]", wid))

        resp = self.client.get("/api/watches")
        self.assertEqual(resp.status_code, 200)
        row = next(w for w in resp.json() if w["id"] == wid)
        self.assertEqual(row["markets"], ["GB"])

    def test_frontend_render_contract(self):
        """Every watch from /api/watches must render the market-chip line.

        Mirrors ``normMarkets`` + the chip join in app/static/index.html —
        the code path that threw ``TypeError: .filter is not a function``
        and blanked the Watches tab.
        """
        resp = self.client.get("/api/watches")
        self.assertEqual(resp.status_code, 200)
        for w in resp.json():
            m = w.get("markets")
            if isinstance(m, str):
                m = json.loads(m)
            if not isinstance(m, list) or not m:
                m = [w["region"]]
            chips = [c for c in m if c]  # .filter(Boolean)
            self.assertTrue(chips, f"watch {w['id']} has no renderable market")


if __name__ == "__main__":
    unittest.main(verbosity=2)
