"""Tests for sold/ended item handling (issue #9).

The eBay Browse `item_summary/search` response has NO per-item status field
(verified live), so the reliable "this listing has sold/ended" signal is its
price dropping to 0.00. These tests cover:

  * `_is_ended()` - the price-based detector (0.0 -> True, >0 / None -> False)
  * `_normalize_item()` - flags a 0.00 summary as `ended`
  * `db.upsert_item(ended=True)` - a sold item is kept out of the user's
    results (stored/updated hidden with reason='ended'), and resurfaces when
    its price returns to a positive value
  * API layer - a sold item does not appear under `status=new` / `active`

Run:  python -m pytest tests/   (or: python tests/test_ended_items.py)
No network, no eBay tokens - uses a throwaway SQLite DB.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid

# Isolated data dir + forced mock mode, before the app modules are imported.
os.environ["WATCHER_DATA_DIR"] = tempfile.mkdtemp(prefix="stalkit-ended-")
os.environ["MOCK_API"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import config  # noqa: E402
import app.db as dbmod  # noqa: E402
import app.scheduler as scheduler  # noqa: E402
from app import ebay_client  # noqa: E402

config.MOCK_API = "1"
config.DATA_DIR = __import__("pathlib").Path(os.environ["WATCHER_DATA_DIR"])


def _item(item_id: str, title: str, price, ended: bool) -> dict:
    """A normalized item dict shaped like what the Browse client returns."""
    return {
        "item_id": item_id,
        "browse_item_id": f"v1|{item_id}|0",
        "title": title,
        "price": price,
        "currency": "GBP",
        "image_url": "",
        "item_url": "https://www.ebay.co.uk/itm/x",
        "condition": "Used",
        "shipping_cost": 0.0,
        "shipping_free": True,
        "location": "GB",
        "seller_name": "seller",
        "seller_rating": 99.0,
        "best_offer": False,
        "ended": ended,
        "listings_count": 1,
        "watch_id": "",
        "first_seen_at": "",
        "last_seen_at": "",
    }


class IsEndedTest(unittest.TestCase):
    def test_zero_price_is_ended(self):
        self.assertTrue(ebay_client._is_ended(0.0))

    def test_positive_price_not_ended(self):
        self.assertFalse(ebay_client._is_ended(12.5))
        self.assertFalse(ebay_client._is_ended(999.99))

    def test_missing_price_not_ended(self):
        # A partial/unknown price must not be treated as sold.
        self.assertFalse(ebay_client._is_ended(None))


class NormalizeItemEndedTest(unittest.TestCase):
    def test_zero_price_summary_flagged_ended(self):
        raw = {
            "itemId": "v1|123|0",
            "legacyItemId": "123",
            "title": "Sold auction item",
            "price": {"value": "0.00", "currency": "GBP"},
            "buyingOptions": ["BEST_OFFER"],
            "itemWebUrl": "https://www.ebay.co.uk/itm/123",
        }
        norm = ebay_client._normalize_item(raw, "watch-x")
        self.assertIsNotNone(norm)
        self.assertEqual(norm["price"], 0.0)
        self.assertTrue(norm["ended"])

    def test_positive_price_summary_not_ended(self):
        raw = {
            "itemId": "v1|124|0",
            "legacyItemId": "124",
            "title": "Live buy-it-now item",
            "price": {"value": "49.99", "currency": "GBP"},
            "buyingOptions": ["FIXED_PRICE"],
            "itemWebUrl": "https://www.ebay.co.uk/itm/124",
        }
        norm = ebay_client._normalize_item(raw, "watch-x")
        self.assertEqual(norm["price"], 49.99)
        self.assertFalse(norm["ended"])


class UpsertEndedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = dbmod.get_db()

    def _watch(self, keyword: str) -> str:
        return self.db.create_watch({
            "id": uuid.uuid4().hex[:12],
            "keyword": keyword,
            "region": "GB",
            "hidden_keywords": [],
            "schedule": {"frequency": "hourly", "interval_minutes": 60},
            "duration": "always",
            "status": "active",
        })["id"]

    def _state(self, wid: str, item_id: str):
        row = self.db.get_item(item_id)
        return (row["status"], row["hidden_reason"])

    def test_new_sold_item_is_hidden_not_new(self):
        wid = self._watch("sold-widget-a")
        iid = uuid.uuid4().hex[:12]
        res = self.db.upsert_item(wid, _item(iid, "sold auction", 0.0, ended=True), hidden_keywords=[])
        self.assertEqual(res, "hidden")
        self.assertEqual(self._state(wid, iid), ("hidden", "ended"))
        # Must never appear as a 'new' result (the default Items-tab view).
        new_titles = [i["title"] for i in self.db.list_items(watch_id=wid, status="new")]
        self.assertNotIn("sold auction", new_titles)

    def test_live_item_becoming_sold_flips_to_hidden(self):
        wid = self._watch("sold-widget-b")
        iid = uuid.uuid4().hex[:12]
        # First run: a live, priced listing -> stored 'new'.
        self.assertEqual(self.db.upsert_item(wid, _item(iid, "live item", 120.0, ended=False), hidden_keywords=[]), "new")
        self.assertEqual(self._state(wid, iid), ("new", None))
        # It sells on the next run (price -> 0.00) -> hidden (ended).
        self.assertEqual(self.db.upsert_item(wid, _item(iid, "live item", 0.0, ended=True), hidden_keywords=[]), "hidden")
        self.assertEqual(self._state(wid, iid), ("hidden", "ended"))

    def test_sold_item_resurfaces_when_price_returns(self):
        wid = self._watch("sold-widget-c")
        iid = uuid.uuid4().hex[:12]
        self.db.upsert_item(wid, _item(iid, "flipping item", 0.0, ended=True), hidden_keywords=[])
        self.assertEqual(self._state(wid, iid), ("hidden", "ended"))
        # Re-listed / price back to positive -> resurfaces to 'new'.
        self.assertEqual(self.db.upsert_item(wid, _item(iid, "flipping item", 85.0, ended=False), hidden_keywords=[]), "resurfaced")
        self.assertEqual(self._state(wid, iid), ("new", None))

    def test_repeated_sold_stays_ended_hidden(self):
        wid = self._watch("sold-widget-d")
        iid = uuid.uuid4().hex[:12]
        self.db.upsert_item(wid, _item(iid, "still sold", 0.0, ended=True), hidden_keywords=[])
        # A later run still sees 0.00 -> stays hidden (ended), no resurface.
        self.assertEqual(self.db.upsert_item(wid, _item(iid, "still sold", 0.0, ended=True), hidden_keywords=[]), "updated")
        self.assertEqual(self._state(wid, iid), ("hidden", "ended"))

    def test_explicit_ended_param_overrides_data(self):
        wid = self._watch("sold-widget-e")
        iid = uuid.uuid4().hex[:12]
        # data has no 'ended' key but the explicit flag says sold.
        data = _item(iid, "explicit ended", 0.0, ended=False)
        data.pop("ended", None)
        self.assertEqual(self.db.upsert_item(wid, data, hidden_keywords=[], ended=True), "hidden")
        self.assertEqual(self._state(wid, iid), ("hidden", "ended"))

    def test_run_watch_flags_sold_items(self):
        """End-to-end through the scheduler: a 0.00 item from the client is
        never stored as 'new'."""
        wid = self._watch("sold-widget-run")
        db = self.db
        client = ebay_client.get_client()
        original = client.search_watch
        client.search_watch = lambda watch, hidden_keywords, dry_run=False: [
            _item(uuid.uuid4().hex[:12], "sold via run", 0.0, ended=True),
            _item(uuid.uuid4().hex[:12], "live via run", 55.0, ended=False),
        ]
        try:
            summary = scheduler.run_watch(wid, manual=False)
        finally:
            client.search_watch = original
        self.assertEqual(summary["status"], "done", summary.get("error"))
        new_titles = [i["title"] for i in db.list_items(watch_id=wid, status="new")]
        self.assertIn("live via run", new_titles)
        self.assertNotIn("sold via run", new_titles)
        ended = [i for i in db.list_items(watch_id=wid, status="all") if i["hidden_reason"] == "ended"]
        self.assertEqual(len(ended), 1)
        self.assertEqual(ended[0]["title"], "sold via run")


class ApiEndedTest(unittest.TestCase):
    def test_sold_item_not_in_active_api(self):
        from fastapi.testclient import TestClient
        from app.main import app

        db = dbmod.get_db()
        wid = db.create_watch({
            "id": uuid.uuid4().hex[:12],
            "keyword": "sold-widget-api",
            "region": "GB",
            "hidden_keywords": [],
            "schedule": {"frequency": "hourly", "interval_minutes": 60},
            "duration": "always",
            "status": "active",
        })["id"]
        iid = uuid.uuid4().hex[:12]
        db.upsert_item(wid, _item(iid, "sold api item", 0.0, ended=True), hidden_keywords=[])

        client = TestClient(app)
        r = client.get(f"/api/items?watch_id={wid}&status=new")
        self.assertEqual(r.status_code, 200, r.text)
        titles = [i["title"] for i in r.json()]
        self.assertNotIn("sold api item", titles)
        # ...but it is present (and manageable) under the hidden view.
        r = client.get(f"/api/items?watch_id={wid}&status=hidden")
        self.assertIn("sold api item", [i["title"] for i in r.json()])


if __name__ == "__main__":
    unittest.main(verbosity=2)
