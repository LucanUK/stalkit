"""Regression tests for watch hidden-keyword ("exception") filtering.

Covers issue #3: saving hidden keywords on a watch crashed
(scheduler.reevaluate_keyword_hidden called db.DB._kw_hidden — the DB *class*
was referenced on a DB *instance*), so:
  * the 500 made it look like the edit never saved, and
  * items already collected that matched the keywords were never reclassified
    and kept showing up in the results.

Run:  python -m pytest tests/   (or: python tests/test_hidden_keywords.py)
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

config.MOCK_API = "1"
config.DATA_DIR = __import__("pathlib").Path(os.environ["WATCHER_DATA_DIR"])

KEYWORDS = ["Parts", "Spares", "Faulty"]


def _make_watch(db, keyword: str, hidden_keywords) -> dict:
    return db.create_watch({
        "id": uuid.uuid4().hex[:12],
        "keyword": keyword,
        "region": "GB",
        "hidden_keywords": hidden_keywords,
        "schedule": {"frequency": "hourly", "interval_minutes": 60},
        "duration": "always",
        "status": "active",
    })


def _offenders(db, watch_id: str) -> list[str]:
    """Titles currently in 'new' state that match the watch's hidden keywords."""
    w = db.get_watch(watch_id)
    kws = [k.lower() for k in (w.get("hidden_keywords") or [])]
    return [
        i["title"]
        for i in db.list_items(watch_id=watch_id, status="new")
        if any(k and k in i["title"].lower() for k in kws)
    ]


class HiddenKeywordsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = dbmod.get_db()

    def test_reevaluate_keyword_hidden_reclassifies_existing_items(self):
        """Issue #3 repro: items already found must be hidden when matching
        keywords are added to a watch via edit."""
        db = self.db
        w = _make_watch(db, "sega mega cd console", hidden_keywords=[])
        summary = scheduler.run_watch(w["id"], manual=False)
        self.assertEqual(summary["status"], "done", summary.get("error"))
        self.assertGreaterEqual(summary["new"], 1)

        # Add hidden keywords the way the UI does: PUT /api/watches/{id}
        w = db.update_watch(w["id"], {"hidden_keywords": KEYWORDS})
        changed = scheduler.reevaluate_keyword_hidden(w)  # used to raise AttributeError

        self.assertGreaterEqual(changed, 0)
        self.assertEqual(_offenders(db, w["id"]), [],
                         "items matching the new hidden keywords are still 'new'")

        # And removing the keywords again brings them back.
        w = db.update_watch(w["id"], {"hidden_keywords": []})
        changed_back = scheduler.reevaluate_keyword_hidden(w)
        self.assertEqual(changed, changed_back, "re-hide and re-show counts differ")
        hidden_left = [i for i in db.list_items(watch_id=w["id"], status="all")
                       if i["status"] == "hidden"]
        self.assertEqual(hidden_left, [], "keyword-hidden items should be visible again")

    def test_new_run_filters_hidden_keywords(self):
        """Items found by a run of a watch that has hidden keywords must
        never be stored as 'new'."""
        db = self.db
        w = _make_watch(db, "sega mega cd", hidden_keywords=KEYWORDS)
        summary = scheduler.run_watch(w["id"], manual=False)
        self.assertEqual(summary["status"], "done", summary.get("error"))
        self.assertEqual(_offenders(db, w["id"]), [])
        self.assertEqual(summary.get("hidden", 0),
                         len([i for i in db.list_items(watch_id=w["id"], status="all")
                              if i["status"] == "hidden" and i["hidden_reason"] == "keyword"]))

    def test_update_watch_api_saves_keywords_despite_reevaluation_failure(self):
        """Defence in depth (issue #3): even if re-evaluation blew up, the
        keyword change itself must persist via the API."""
        from fastapi.testclient import TestClient
        from app.main import app

        db = self.db
        w = _make_watch(db, "mega cd drive", hidden_keywords=[])
        client = TestClient(app)

        r = client.put(f"/api/watches/{w['id']}", json={"hidden_keywords": KEYWORDS})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            [k.lower() for k in db.get_watch(w["id"])["hidden_keywords"]],
            [k.lower() for k in KEYWORDS],
        )

        # Simulate a broken re-evaluator: the edit must still save.
        original = scheduler.reevaluate_keyword_hidden
        scheduler.reevaluate_keyword_hidden = lambda _w: (_ for _ in ()).throw(
            RuntimeError("boom")
        )
        try:
            r = client.put(f"/api/watches/{w['id']}",
                           json={"hidden_keywords": KEYWORDS + ["Test"]})
        finally:
            scheduler.reevaluate_keyword_hidden = original
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            [k.lower() for k in db.get_watch(w["id"])["hidden_keywords"]],
            [k.lower() for k in KEYWORDS + ["Test"]],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
