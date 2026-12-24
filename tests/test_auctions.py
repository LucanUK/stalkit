"""Tests for auction prices + sort/filter (issue #11).

The Browse search response already carries BOTH prices (top-level ``price`` =
buy-it-now, ``currentBidPrice`` = current bid), so auctions are now included in
searches and each item stores ``is_auction`` / ``auction_price`` / ``bid_count``
/ ``item_end_date``. The UI shows both prices, and the Items tab can sort by the
current auction bid (non-auctions sort last).

Covered here:
  * Client: ``_normalize_item`` parses real-shaped auction summaries; the browse
    filter now includes AUCTION.
  * DB: auction fields persist through insert + update, and the auction
    price sort orders bids with non-auctions last.
  * API: ``GET /api/items?sort=auction_asc|auction_desc`` works.

Run:  python -m pytest tests/   (or: python tests/test_auctions.py)
No network, no eBay tokens — uses a throwaway SQLite DB + the mock client.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid

# Isolated data dir + forced mock mode, before the app modules are imported.
os.environ["WATCHER_DATA_DIR"] = tempfile.mkdtemp(prefix="stalkit-auc-")
os.environ["MOCK_API"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import config  # noqa: E402
import app.db as dbmod  # noqa: E402
from app import ebay_client  # noqa: E402

config.MOCK_API = "1"
config.DATA_DIR = __import__("pathlib").Path(os.environ["WATCHER_DATA_DIR"])


def _auction_summary(**over):
    """A real-shaped Browse itemSummary for an auction (matches the live probe)."""
    base = {
        "itemId": "v1|227669206367|0",
        "legacyItemId": "227669206367",
        "title": "VINTAGE NETTAR ZEISS IKON CAMERA",
        "price": {"value": "12.94", "currency": "GBP"},
        "buyingOptions": ["FIXED_PRICE", "AUCTION"],
        "bidCount": 3,
        "currentBidPrice": {"value": "8.66", "currency": "GBP"},
        "itemEndDate": "2026-12-29T16:23:22.000Z",
        "itemWebUrl": "https://www.ebay.co.uk/itm/227669206367",
        "seller": {"username": "humanos-7", "feedbackPercentage": "99.8"},
        "itemLocation": {"country": "GB", "postalCode": "PH16"},
    }
    base.update(over)
    return base


class NormalizeAuctionTest(unittest.TestCase):
    def test_auction_summary_parses_both_prices(self):
        n = ebay_client._normalize_item(_auction_summary(), "w")
        self.assertEqual(n["price"], 12.94)            # buy-it-now
        self.assertTrue(n["is_auction"])
        self.assertEqual(n["auction_price"], 8.66)     # current bid
        self.assertEqual(n["bid_count"], 3)
        self.assertEqual(n["item_end_date"], "2026-12-29T16:23:22.000Z")
        # A live auction keeps a positive buy-it-now price -> NOT ended (#9).
        self.assertFalse(n["ended"])

    def test_non_auction_has_no_auction_fields(self):
        n = ebay_client._normalize_item(
            _auction_summary(buyingOptions=["FIXED_PRICE"], currentBidPrice=None, bidCount=None), "w")
        self.assertFalse(n["is_auction"])
        self.assertIsNone(n["auction_price"])
        self.assertEqual(n["bid_count"], 0)
        self.assertFalse(n["ended"])

    def test_live_auction_with_no_bids_not_ended(self):
        # A brand-new auction: currentBidPrice absent, bidCount 0, but the
        # buy-it-now price is still positive, so it must not be hidden.
        n = ebay_client._normalize_item(
            _auction_summary(bidCount=0, currentBidPrice=None), "w")
        self.assertTrue(n["is_auction"])
        self.assertIsNone(n["auction_price"])
        self.assertFalse(n["ended"])

    def test_browse_filter_includes_auctions(self):
        f = ebay_client._browse_filters({"min_price": None, "max_price": None}, "GBP")
        self.assertIn("AUCTION", f)
        self.assertIn("FIXED_PRICE", f)


class PureAuctionEndedTest(unittest.TestCase):
    """Pure auctions (no buy-it-now price) - the shape that exposed the
    live-auction-hidden bug.

    A *pure* auction carries no buy-it-now price at all (verified live: `price`
    is absent, only `currentBidPrice` is set), so the 0.00-price "sold" signal
    cannot apply to it whether it is live or sold. Before the fix, every live
    pure auction was coerced to price 0.00 and hidden as "sold". The reliable
    signal for a pure auction is `itemEndDate` having passed.
    """

    def _pure(self, end_date, **over):
        # Matches the live Browse summary shape for a pure auction exactly.
        base = {
            "itemId": "v1|111|0",
            "legacyItemId": "111",
            "title": "Pure auction",
            "buyingOptions": ["AUCTION"],
            "currentBidPrice": {"value": "50.00", "currency": "GBP"},
            "bidCount": 2,
            "itemEndDate": end_date,
            "itemWebUrl": "https://www.ebay.co.uk/itm/111",
        }
        base.update(over)
        return base

    def test_live_pure_auction_is_not_ended(self):
        # The regression: a live pure auction (no buy-it-now price, future end
        # date) must NOT be flagged as sold/ended.
        n = ebay_client._normalize_item(
            self._pure("2030-01-01T00:00:00.000Z"), "w")
        self.assertTrue(n["is_auction"])
        self.assertIsNone(n["price"], "a pure auction has no buy-it-now price")
        self.assertEqual(n["auction_price"], 50.0)
        self.assertFalse(n["ended"], "a LIVE pure auction must not be hidden as sold")

    def test_sold_pure_auction_is_ended(self):
        # A pure auction whose end date has passed is over -> ended.
        n = ebay_client._normalize_item(
            self._pure("2020-01-01T00:00:00.000Z", title="Sold pure auction"), "w")
        self.assertTrue(n["is_auction"])
        self.assertTrue(n["ended"], "a pure auction past its end date is ended")

    def test_pure_auction_with_unknown_end_date_is_not_ended(self):
        # No usable end date -> do not hide a possibly-live auction.
        n = ebay_client._normalize_item(self._pure(None), "w")
        self.assertFalse(n["ended"])

    def test_hybrid_auction_judged_by_buyitnow_price_not_end_date(self):
        # Buy-it-now + auction: while the buy-it-now price is positive the
        # listing is still available even if the auction portion ended, so it
        # is NOT ended (the auction end date must not drive the verdict).
        n = ebay_client._normalize_item(
            self._pure("2020-01-01T00:00:00.000Z",
                       price={"value": "25.00", "currency": "GBP"},
                       buyingOptions=["FIXED_PRICE", "AUCTION"]), "w")
        self.assertTrue(n["is_auction"])
        self.assertEqual(n["price"], 25.0)
        self.assertFalse(n["ended"])

    def test_hybrid_auction_sold_when_buyitnow_price_zero(self):
        # Buy-it-now + auction where the fixed price has sold (0.00) -> ended,
        # even though an end date is present and in the future.
        n = ebay_client._normalize_item(
            self._pure("2030-01-01T00:00:00.000Z",
                       price={"value": "0.00", "currency": "GBP"},
                       buyingOptions=["FIXED_PRICE", "AUCTION"]), "w")
        self.assertTrue(n["ended"])


class MockAuctionsTest(unittest.TestCase):
    def test_mock_client_yields_auction_items(self):
        c = ebay_client.MockEbayClient()
        watch = {"id": "auc-mock", "keyword": "vintage camera", "region": "GB",
                 "markets": ["GB"], "min_price": None, "max_price": None}
        items = c.search_watch(watch, [])
        auctions = [it for it in items if it.get("is_auction")]
        self.assertTrue(auctions, "expected at least one auction item in the mock")
        for it in auctions:
            self.assertIsNotNone(it["auction_price"])
            self.assertTrue(it.get("item_end_date"))
            # A hybrid auction (buy-it-now + auction) has a positive buy-it-now
            # price the bid is under; a pure auction has no buy-it-now price.
            if it["price"] is not None:
                self.assertLessEqual(it["auction_price"], it["price"])

    def test_mock_client_yields_pure_auctions(self):
        # The mock must mirror the real Browse API: some auctions are *pure*
        # (no buy-it-now price, only a current bid). This is the exact shape
        # that exposed the live-auction-hidden bug, so it must exist for the
        # regression test below to be meaningful.
        c = ebay_client.MockEbayClient()
        watch = {"id": "auc-mock-pure", "keyword": "vintage camera", "region": "GB",
                 "markets": ["GB"], "min_price": None, "max_price": None}
        items = c.search_watch(watch, [])
        pure = [it for it in items if it.get("is_auction") and it["price"] is None]
        self.assertTrue(pure, "expected at least one pure auction (no buy-it-now price) in the mock")
        for it in pure:
            self.assertIsNotNone(it["auction_price"])
            # A live pure auction must NOT be flagged as ended (the bug).
            self.assertFalse(it["ended"], "a live pure auction must not be treated as sold")


def _mk_auction_item(db, watch_id, title, price, auction_price, bid_count, first_seen, end_date=None):
    """Insert one item with a controlled auction shape (deterministic sort)."""
    iid = f"it-{uuid.uuid4().hex[:10]}"
    db.upsert_item(watch_id, {
        "item_id": iid,
        "title": title,
        "price": price,
        "currency": "GBP",
        "is_auction": auction_price is not None,
        "auction_price": auction_price,
        "bid_count": bid_count,
        "item_end_date": end_date,
        "item_market": "GB",
        "ended": False,
    }, hidden_keywords=[])
    return iid


class AuctionPersistenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = dbmod.get_db()

    def _seed_watch(self, keyword):
        return self.db.create_watch({
            "id": uuid.uuid4().hex[:12], "keyword": keyword, "region": "GB",
            "markets": ["GB"], "hidden_keywords": [],
            "schedule": {"frequency": "hourly", "interval_minutes": 60},
            "duration": "always", "status": "active",
        })

    def test_auction_fields_persist(self):
        w = self._seed_watch("auc-persist")
        iid = _mk_auction_item(self.db, w["id"], "Auction cam", 12.94, 8.66, 3,
                               "2026-01-01T00:00:00Z", "2026-01-09T00:00:00Z")
        row = self.db.get_item(iid)
        self.assertEqual(row["is_auction"], 1)
        self.assertEqual(row["auction_price"], 8.66)
        self.assertEqual(row["bid_count"], 3)
        self.assertEqual(row["item_end_date"], "2026-01-09T00:00:00Z")
        self.assertEqual(row["item_market"], "GB")
        self.assertEqual(row["price"], 12.94)

    def test_bid_updates_on_refresh_and_market_preserved(self):
        w = self._seed_watch("auc-refresh")
        iid = _mk_auction_item(self.db, w["id"], "Refresh cam", 20.0, 5.0, 1, "2026-01-01T00:00:00Z")
        # A later search returns a higher bid but omits item_market -> the
        # stored market is preserved, the new bid is applied.
        self.db.upsert_item(w["id"], {
            "item_id": iid, "title": "Refresh cam", "price": 20.0, "currency": "GBP",
            "is_auction": True, "auction_price": 9.5, "bid_count": 4,
            "ended": False,
        }, hidden_keywords=[])
        row = self.db.get_item(iid)
        self.assertEqual(row["auction_price"], 9.5)
        self.assertEqual(row["bid_count"], 4)
        self.assertEqual(row["item_market"], "GB")

    def test_non_auction_item_has_null_auction_price(self):
        w = self._seed_watch("auc-non")
        iid = _mk_auction_item(self.db, w["id"], "BN only", 50.0, None, 0, "2026-01-01T00:00:00Z")
        row = self.db.get_item(iid)
        self.assertEqual(row["is_auction"], 0)
        self.assertIsNone(row["auction_price"])
        self.assertEqual(row["bid_count"], 0)

    def test_auction_sort_orders_bids_with_non_auctions_last(self):
        w = self._seed_watch("auc-sort")
        _mk_auction_item(self.db, w["id"], "high-bid", 100.0, 90.0, 10, "2026-01-01T00:00:00Z")
        _mk_auction_item(self.db, w["id"], "low-bid", 50.0, 4.5, 1, "2026-01-02T00:00:00:00Z")
        _mk_auction_item(self.db, w["id"], "mid-bid", 60.0, 30.0, 5, "2026-01-03T00:00:00Z")
        _mk_auction_item(self.db, w["id"], "bn-only", 75.0, None, 0, "2026-01-04T00:00:00Z")

        asc = [r["title"] for r in self.db.list_items(watch_id=w["id"], status="new", sort="auction_asc")]
        self.assertEqual(asc, ["low-bid", "mid-bid", "high-bid", "bn-only"])
        desc = [r["title"] for r in self.db.list_items(watch_id=w["id"], status="new", sort="auction_desc")]
        self.assertEqual(desc, ["high-bid", "mid-bid", "low-bid", "bn-only"])


class AuctionApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        from app.main import app
        cls.db = dbmod.get_db()
        cls.client = TestClient(app)
        cls.w = cls.db.create_watch({
            "id": uuid.uuid4().hex[:12], "keyword": "auc-api", "region": "GB",
            "markets": ["GB"], "hidden_keywords": [],
            "schedule": {"frequency": "hourly", "interval_minutes": 60},
            "duration": "always", "status": "active",
        })
        _mk_auction_item(cls.db, cls.w["id"], "api-high", 100.0, 90.0, 10, "2026-01-01T00:00:00Z")
        _mk_auction_item(cls.db, cls.w["id"], "api-low", 50.0, 4.5, 1, "2026-01-02T00:00:00Z")
        _mk_auction_item(cls.db, cls.w["id"], "api-bn", 75.0, None, 0, "2026-01-03T00:00:00Z")

    def test_api_auction_sort(self):
        r = self.client.get(f"/api/items?watch_id={self.w['id']}&status=new&sort=auction_asc")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([i["title"] for i in r.json()], ["api-low", "api-high", "api-bn"])

        r = self.client.get(f"/api/items?watch_id={self.w['id']}&status=new&sort=auction_desc")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([i["title"] for i in r.json()], ["api-high", "api-low", "api-bn"])

    def test_api_items_include_auction_fields(self):
        r = self.client.get(f"/api/items?watch_id={self.w['id']}&status=new")
        self.assertEqual(r.status_code, 200, r.text)
        by_title = {i["title"]: i for i in r.json()}
        self.assertEqual(by_title["api-high"]["auction_price"], 90.0)
        self.assertEqual(by_title["api-high"]["bid_count"], 10)
        self.assertEqual(by_title["api-high"]["item_market"], "GB")
        self.assertEqual(by_title["api-high"]["is_auction"], 1)
        self.assertIsNone(by_title["api-bn"]["auction_price"])
        self.assertEqual(by_title["api-bn"]["is_auction"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
