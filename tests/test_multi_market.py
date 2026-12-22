"""Tests for multi-market watches (issue #10).

A watch can now search several eBay markets at once (``markets`` list) instead
of a single ``region``. The same keyword is allowed on *different* markets but
still conflicts when the market sets overlap. Legacy watches (no ``markets``)
fall back to their single ``region`` so they behave exactly as before.

Covered here:
  * DB: markets normalisation, legacy fallback, persistence + update.
  * Client: ``search_watch`` queries every market and tags ``item_market``;
    one bad market does not sink the whole run.
  * API: create/update duplicate detection is market-aware.

Run:  python -m pytest tests/   (or: python tests/test_multi_market.py)
No network, no eBay tokens — uses a throwaway SQLite DB + the mock client.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid

# Isolated data dir + forced mock mode, before the app modules are imported.
os.environ["WATCHER_DATA_DIR"] = tempfile.mkdtemp(prefix="stalkit-mm-")
os.environ["MOCK_API"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import config  # noqa: E402
import app.db as dbmod  # noqa: E402
from app import ebay_client  # noqa: E402

config.MOCK_API = "1"
config.DATA_DIR = __import__("pathlib").Path(os.environ["WATCHER_DATA_DIR"])


def _watch_payload(keyword: str, region: str = "US", markets=None, **kw):
    d = {
        "id": uuid.uuid4().hex[:12],
        "keyword": keyword,
        "region": region,
        "hidden_keywords": [],
        "schedule": {"frequency": "hourly", "interval_minutes": 60},
        "duration": "always",
        "status": "active",
    }
    if markets is not None:
        d["markets"] = markets
    d.update(kw)
    return d


class MarketsSerializationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = dbmod.get_db()

    def test_markets_are_uppercased_and_deduped(self):
        w = self.db.create_watch(_watch_payload("mm-dedup", region="GB", markets=["gb", "US", "gb", "DE"]))
        self.assertEqual(w["markets"], ["GB", "US", "DE"])

    def test_legacy_watch_without_markets_falls_back_to_region(self):
        w = self.db.create_watch(_watch_payload("mm-legacy", region="DE"))
        # No markets supplied -> region becomes the one-element list.
        self.assertEqual(w["markets"], ["DE"])
        # The helper the client uses agrees.
        self.assertEqual(dbmod.watch_markets(w), ["DE"])

    def test_region_is_kept_as_primary_for_legacy_display(self):
        w = self.db.create_watch(_watch_payload("mm-primary", region="GB", markets=["US", "GB"]))
        # region is preserved as the watch's primary/legacy market.
        self.assertEqual(w["region"], "GB")
        # and the full market list is what gets searched.
        self.assertEqual(dbmod.watch_markets(w), ["US", "GB"])

    def test_update_watch_changes_markets(self):
        w = self.db.create_watch(_watch_payload("mm-update", region="US", markets=["US"]))
        self.assertEqual(w["markets"], ["US"])
        w2 = self.db.update_watch(w["id"], {"markets": ["US", "GB", "us"]})
        self.assertEqual(w2["markets"], ["US", "GB"])


class MultiMarketSearchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = ebay_client.MockEbayClient()

    def test_search_covers_every_market_and_tags_items(self):
        watch = {"id": "mm-search", "keyword": "vintage camera", "region": "GB",
                 "markets": ["GB", "US"], "min_price": None, "max_price": None}
        items = self.client.search_watch(watch, [])
        self.assertTrue(items, "expected items from both markets")
        mkts = {it["item_market"] for it in items}
        self.assertEqual(mkts, {"GB", "US"})
        # Every item carries a market tag from the watch's list.
        self.assertTrue(all(it["item_market"] in ("GB", "US") for it in items))

    def test_legacy_single_region_watch_searches_one_market(self):
        watch = {"id": "mm-legacy-search", "keyword": "vintage camera", "region": "DE",
                 "min_price": None, "max_price": None}
        items = self.client.search_watch(watch, [])
        self.assertTrue(items)
        self.assertEqual({it["item_market"] for it in items}, {"DE"})

    def test_one_bad_market_does_not_sink_the_run(self):
        # Force the GB market to fail, keep US working. The real client catches
        # per-market errors; assert the same contract here via a monkeypatched
        # _search_market on a real client instance (no network call made).
        from app.ebay_client import EbayClient
        c = EbayClient.__new__(EbayClient)  # skip __init__ (no auth needed)

        calls = {"n": 0}

        def fake_search_market(watch, market, keyword, hidden_keywords, dry_run):
            calls["n"] += 1
            if market == "GB":
                raise RuntimeError("simulated GB outage")
            return [{"item_id": "ok-1", "title": "fine", "price": 10.0, "browse_item_id": None}]

        c._search_market = fake_search_market
        watch = {"id": "mm-failover", "keyword": "x", "region": "GB",
                 "markets": ["GB", "US"], "min_price": None, "max_price": None}
        items = c.search_watch(watch, [])
        # GB failed but US still returned its item, tagged correctly.
        self.assertEqual([it["item_id"] for it in items], ["ok-1"])
        self.assertEqual(items[0]["item_market"], "US")
        self.assertEqual(calls["n"], 2)

    def test_all_markets_failing_raises(self):
        from app.ebay_client import EbayClient
        c = EbayClient.__new__(EbayClient)

        def _fail(*a, **k):
            raise RuntimeError("boom")

        c._search_market = _fail
        watch = {"id": "mm-allfail", "keyword": "x", "region": "GB",
                 "markets": ["GB", "US"], "min_price": None, "max_price": None}
        with self.assertRaises(RuntimeError):
            c.search_watch(watch, [])


class MarketDuplicateDetectionTest(unittest.TestCase):
    """API-level duplicate detection is market-aware (the core issue #10 bug)."""

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        from app.main import app
        cls.db = dbmod.get_db()
        cls.client = TestClient(app)

    def _create(self, keyword, region, markets):
        return self.client.post(
            "/api/watches",
            json={"keyword": keyword, "region": region, "markets": markets,
                  "schedule": {"frequency": "hourly", "interval_minutes": 60},
                  "duration": "always"},
        )

    def test_same_keyword_different_markets_allowed(self):
        # The exact scenario from the issue: watch for a keyword on GB, then
        # the SAME keyword on US must NOT be rejected as a duplicate.
        r1 = self._create("mm-dup-keyword", "GB", ["GB"])
        self.assertEqual(r1.status_code, 201, r1.text)
        r2 = self._create("mm-dup-keyword", "US", ["US"])
        self.assertEqual(r2.status_code, 201, r2.text)
        self.assertNotEqual(r1.json()["id"], r2.json()["id"])

    def test_same_keyword_overlapping_markets_conflicts(self):
        r1 = self._create("mm-dup-overlap", "GB", ["GB"])
        self.assertEqual(r1.status_code, 201, r1.text)
        # GB already searched -> conflict, even though US is also requested.
        r2 = self._create("mm-dup-overlap", "US", ["US", "GB"])
        self.assertEqual(r2.status_code, 409, r2.text)

    def test_same_keyword_same_market_conflicts(self):
        r1 = self._create("mm-dup-same", "GB", ["GB"])
        self.assertEqual(r1.status_code, 201, r1.text)
        r2 = self._create("mm-dup-same", "GB", ["GB"])
        self.assertEqual(r2.status_code, 409, r2.text)

    def test_update_conflicts_with_another_watch(self):
        # Same keyword on two disjoint markets is allowed at creation...
        a = self._create("mm-upd-same-kw", "GB", ["GB"]).json()
        b = self._create("mm-upd-same-kw", "US", ["US"]).json()
        # ...but editing b to ALSO cover GB now overlaps a -> conflict.
        r = self.client.put(f"/api/watches/{b['id']}", json={"markets": ["US", "GB"]})
        self.assertEqual(r.status_code, 409, r.text)
        # b keeping its own (disjoint) markets is fine.
        r2 = self.client.put(f"/api/watches/{b['id']}", json={"markets": ["US"]})
        self.assertEqual(r2.status_code, 200, r2.text)
        # a's markets untouched by b's failed edit.
        self.assertEqual(a["markets"], ["GB"])

    def test_user_adds_market_to_their_own_watch(self):
        # The exact issue #10 scenario: a user already has a GB watch and wants
        # to search US too. Editing the same watch to add a market is always
        # allowed (it never conflicts with itself).
        a = self._create("mm-self-extend", "GB", ["GB"]).json()
        r = self.client.put(f"/api/watches/{a['id']}", json={"markets": ["GB", "US"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["markets"], ["GB", "US"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
