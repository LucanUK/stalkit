"""Tests for the Items-tab sort dropdown (issue #6).

Adds a ``sort`` control to the Items tab: newest/oldest first and price
low->high / high->low. Verified at the DB layer (deterministic rows) and at the
API layer (``GET /api/items?sort=...``).

Run:  python -m pytest tests/   (or: python tests/test_items_sort.py)
No network, no eBay tokens — uses a throwaway SQLite DB.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid

# Isolated data dir + forced mock mode, before the app modules are imported.
os.environ["WATCHER_DATA_DIR"] = tempfile.mkdtemp(prefix="stalkit-sort-")
os.environ["MOCK_API"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import config  # noqa: E402
import app.db as dbmod  # noqa: E402

config.MOCK_API = "1"
config.DATA_DIR = __import__("pathlib").Path(os.environ["WATCHER_DATA_DIR"])


def _mk_item(db, watch_id, price, first_seen, title):
    """Insert one item directly with a controlled price + timestamp so the
    ordering is deterministic (the mock client is date-dependent). Goes through
    the DB write context so it is committed (and visible to the API thread)."""
    with db._write() as conn:
        conn.execute(
            """INSERT INTO items
               (item_id, title, price, currency, image_url, item_url, condition,
                shipping_cost, shipping_free, location, seller_name, seller_rating,
                best_offer, listings_count, watch_id, first_seen_at, last_seen_at,
                status, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"it-{uuid.uuid4().hex[:10]}", title, price, "GBP", "", "url", "",
                0.0, 1, "", "", None, 0, 1, watch_id, first_seen, first_seen,
                "new", first_seen,
            ),
        )
    return db


class ItemsSortTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = dbmod.get_db()

    def _seed(self, keyword):
        db = self.db
        w = db.create_watch({
            "id": uuid.uuid4().hex[:12],
            "keyword": keyword,
            "region": "GB",
            "hidden_keywords": [],
            "schedule": {"frequency": "hourly", "interval_minutes": 60},
            "duration": "always",
            "status": "active",
        })
        rows = [
            ("cheap", 10.0, "2026-01-01T00:00:00Z"),
            ("mid", 50.0, "2026-01-02T00:00:00Z"),
            ("no-price", None, "2026-01-03T00:00:00Z"),
            ("expensive", 900.0, "2026-01-04T00:00:00Z"),
        ]
        for title, price, ts in rows:
            _mk_item(db, w["id"], price, ts, f"{keyword} {title}")
        return w["id"]

    def _ids(self, rows):
        return [r["title"] for r in rows]

    def test_newest_first_is_default_and_oldest_is_reversed(self):
        wid = self._seed("sort-widget-newest")
        newest = self.db.list_items(watch_id=wid, status="new", sort="newest_first")
        self.assertEqual(self._ids(newest),
                         ["sort-widget-newest expensive", "sort-widget-newest no-price",
                          "sort-widget-newest mid", "sort-widget-newest cheap"])
        # default (no sort) == newest_first
        default = self.db.list_items(watch_id=wid, status="new")
        self.assertEqual(self._ids(default), self._ids(newest))
        oldest = self.db.list_items(watch_id=wid, status="new", sort="oldest_first")
        self.assertEqual(self._ids(oldest),
                         ["sort-widget-newest cheap", "sort-widget-newest mid",
                          "sort-widget-newest no-price", "sort-widget-newest expensive"])

    def test_price_asc_and_desc_with_nulls_last(self):
        wid = self._seed("sort-widget-price")
        asc = self.db.list_items(watch_id=wid, status="new", sort="price_asc")
        self.assertEqual(self._ids(asc),
                         ["sort-widget-price cheap", "sort-widget-price mid",
                          "sort-widget-price expensive", "sort-widget-price no-price"])
        desc = self.db.list_items(watch_id=wid, status="new", sort="price_desc")
        self.assertEqual(self._ids(desc),
                         ["sort-widget-price expensive", "sort-widget-price mid",
                          "sort-widget-price cheap", "sort-widget-price no-price"])

    def test_unknown_sort_falls_back_to_default(self):
        wid = self._seed("sort-widget-unknown")
        bogus = self.db.list_items(watch_id=wid, status="new", sort="nonsense")
        default = self.db.list_items(watch_id=wid, status="new", sort="newest_first")
        self.assertEqual(self._ids(bogus), self._ids(default))

    def test_api_items_accepts_sort_param(self):
        from fastapi.testclient import TestClient
        from app.main import app

        wid = self._seed("sort-widget-api")
        client = TestClient(app)

        r = client.get(f"/api/items?watch_id={wid}&status=new&sort=price_asc")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._ids(r.json()),
                         ["sort-widget-api cheap", "sort-widget-api mid",
                          "sort-widget-api expensive", "sort-widget-api no-price"])

        r = client.get(f"/api/items?watch_id={wid}&status=new&sort=price_desc")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()[0]["title"], "sort-widget-api expensive")


if __name__ == "__main__":
    unittest.main(verbosity=2)
