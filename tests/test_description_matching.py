"""Regression tests for opt-in description matching on watch hidden keywords.

Covers issue #5: watch hidden keywords only matched item *titles* because the
Browse *search* response contains no description text. Descriptions are only
available via the per-item detail endpoint (one extra call per item), so this
is an opt-in per watch: `match_description` (default off). When on, each run
fetches descriptions for up to `DESC_CHECK_MAX` items and hides the ones whose
description matches a hidden keyword.

The mock client mirrors the real API: its search results carry a
`browse_item_id` and a description that is NOT part of the search payload
(search_watch never looks at it) — only `get_description` returns it.

Each test uses its own watch keyword: the mock derives item ids from the
keyword, so a shared keyword would make tests collide on item primary keys.

Run:  python tests/test_description_matching.py   (or: python -m pytest tests/)
No network, no eBay tokens — uses the deterministic mock client and a
throwaway SQLite DB.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid

# Isolated data dir + forced mock mode, before the app modules are imported.
os.environ["WATCHER_DATA_DIR"] = tempfile.mkdtemp(prefix="stalkit-test-")
os.environ["MOCK_API"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import config  # noqa: E402
import app.db as dbmod  # noqa: E402
import app.scheduler as scheduler  # noqa: E402
from app.ebay_client import MockEbayClient  # noqa: E402

config.MOCK_API = "1"
config.DATA_DIR = __import__("pathlib").Path(os.environ["WATCHER_DATA_DIR"])

# A word that appears in every mock item's *description* ("Ships in 1-2
# days.") but never in their *titles* for the watch keyword used below — so
# title matching can't produce a match, only description matching can.
DESC_ONLY_KW = ["ships"]


def _make_watch(db, keyword: str, hidden_keywords, match_description: bool) -> dict:
    return db.create_watch({
        "id": uuid.uuid4().hex[:12],
        "keyword": keyword,
        "region": "GB",
        "hidden_keywords": hidden_keywords,
        "match_description": match_description,
        "schedule": {"frequency": "hourly", "interval_minutes": 60},
        "duration": "always",
        "status": "active",
    })


def _hidden_keyword_items(db, watch_id: str) -> list:
    return [
        i for i in db.list_items(watch_id=watch_id, status="all")
        if i["status"] == "hidden" and i["hidden_reason"] == "keyword"
    ]


class DescriptionMatchingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = dbmod.get_db()

    def test_off_by_default_title_only(self):
        """With match_description off (default) nothing is description-checked
        and desc-only matches stay 'new' — the pre-existing behaviour."""
        db = self.db
        w = _make_watch(db, "desc off console", DESC_ONLY_KW, match_description=False)
        summary = scheduler.run_watch(w["id"], manual=False)
        self.assertEqual(summary["status"], "done", summary.get("error"))
        self.assertGreaterEqual(summary["new"], 1)
        self.assertEqual(summary.get("desc_checked", 0), 0)
        self.assertNotIn("desc_check_capped", summary)
        self.assertEqual(_hidden_keyword_items(db, w["id"]), [])

    def test_opt_in_hides_description_matches(self):
        """With match_description on, items whose description (but not title)
        matches a hidden keyword are hidden with reason=keyword."""
        db = self.db
        w = _make_watch(db, "desc optin console", DESC_ONLY_KW, match_description=True)
        summary = scheduler.run_watch(w["id"], manual=False)
        self.assertEqual(summary["status"], "done", summary.get("error"))
        self.assertGreaterEqual(summary.get("desc_checked", 0), 1)
        self.assertNotIn("desc_check_capped", summary)
        self.assertGreaterEqual(summary["total_seen"], 1)
        hidden = _hidden_keyword_items(db, w["id"])
        self.assertEqual(len(hidden), summary["total_seen"],
                         "every desc-matching item should be keyword-hidden")
        self.assertEqual(summary.get("hidden"), len(hidden))
        # No item is 'new' with a matching description still visible.
        self.assertEqual(summary.get("new"), 0)

    def test_title_matching_still_works_with_opt_in(self):
        """Title matching is independent of the opt-in and still works."""
        db = self.db
        # "for parts" appears in ~30% of mock *titles* (and descriptions).
        w = _make_watch(db, "desc title console", ["for parts"], match_description=True)
        summary = scheduler.run_watch(w["id"], manual=False)
        self.assertEqual(summary["status"], "done", summary.get("error"))
        new_items = [i for i in db.list_items(watch_id=w["id"], status="new")]
        for it in new_items:
            self.assertNotIn("for parts", it["title"].lower())
            desc = MockEbayClient().get_description(w, it.get("browse_item_id"))
            self.assertNotIn("for parts", (desc or "").lower())

    def test_per_run_cap_and_warning(self):
        """Above DESC_CHECK_MAX items: only the first cap get a description
        check and the run reports it was capped."""
        db = self.db
        old_max, old_delay = config.DESC_CHECK_MAX, config.DESC_CHECK_DELAY
        config.DESC_CHECK_MAX, config.DESC_CHECK_DELAY = 3, 0.0
        try:
            w = _make_watch(db, "desc cap console", DESC_ONLY_KW, match_description=True)
            summary = scheduler.run_watch(w["id"], manual=False)
            self.assertEqual(summary["status"], "done", summary.get("error"))
            self.assertEqual(summary["desc_checked"], 3)
            self.assertTrue(summary.get("desc_check_capped"))
            self.assertEqual(summary.get("desc_check_skipped"), summary["total_seen"] - 3)
            # Only the first 3 (the ones that were checked) can be hidden.
            self.assertEqual(len(_hidden_keyword_items(db, w["id"])), 3)
        finally:
            config.DESC_CHECK_MAX, config.DESC_CHECK_DELAY = old_max, old_delay

    def test_cap_zero_disables_description_matching(self):
        """DESC_CHECK_MAX=0 disables the description check entirely."""
        db = self.db
        old_max = config.DESC_CHECK_MAX
        config.DESC_CHECK_MAX = 0
        try:
            w = _make_watch(db, "desc zero console", DESC_ONLY_KW, match_description=True)
            summary = scheduler.run_watch(w["id"], manual=False)
            self.assertEqual(summary["status"], "done", summary.get("error"))
            self.assertEqual(summary.get("desc_checked", 0), 0)
            self.assertEqual(_hidden_keyword_items(db, w["id"]), [])
        finally:
            config.DESC_CHECK_MAX = old_max

    def test_dry_run_never_fetches_descriptions(self):
        """A dry run ('test now' preview) never pays for detail calls."""
        db = self.db
        old_delay = config.DESC_CHECK_DELAY
        config.DESC_CHECK_DELAY = 0.0
        try:
            w = _make_watch(db, "desc dryrun console", DESC_ONLY_KW, match_description=True)
            summary = scheduler.run_watch(w["id"], manual=True, dry_run=True)
            self.assertEqual(summary["status"], "done", summary.get("error"))
            self.assertEqual(summary.get("desc_checked", 0), 0)
            self.assertNotIn("desc_check_capped", summary)
        finally:
            config.DESC_CHECK_DELAY = old_delay

    def test_mock_get_description(self):
        """The mock detail call returns the catalog description for a known
        browse_item_id and None for unknown/missing ids."""
        db = self.db
        w = _make_watch(db, "desc probe console", [], match_description=False)
        client = MockEbayClient()
        items = client.search_watch(w, hidden_keywords=[])
        self.assertGreater(len(items), 0)
        desc = client.get_description(w, items[0].get("browse_item_id"))
        self.assertTrue(desc, "known browse_item_id should return a description")
        self.assertIn("ships", desc.lower())
        self.assertIsNone(client.get_description(w, "v1|999999999|0"))
        self.assertIsNone(client.get_description(w, None))

    def test_watch_api_persists_match_description(self):
        """The flag round-trips through the API and defaults to off."""
        from fastapi.testclient import TestClient
        from app.main import app

        db = self.db
        client = TestClient(app)

        r = client.post("/api/watches", json={
            "keyword": "desc api watch", "region": "GB",
            "hidden_keywords": DESC_ONLY_KW, "match_description": True,
        })
        self.assertEqual(r.status_code, 201, r.text)
        wid = r.json()["id"]
        try:
            self.assertTrue(db.get_watch(wid)["match_description"])
            r = client.put(f"/api/watches/{wid}", json={"match_description": False})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertFalse(db.get_watch(wid)["match_description"])

            # Omitted in the payload -> left untouched (partial update).
            r = client.put(f"/api/watches/{wid}", json={"region": "US"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertFalse(db.get_watch(wid)["match_description"])
        finally:
            db.delete_watch(wid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
