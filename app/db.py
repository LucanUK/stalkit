"""SQLite storage layer (stdlib sqlite3, thread-local connections)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from .config import DATA_DIR

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS watches (
    id                TEXT PRIMARY KEY,
    keyword           TEXT NOT NULL COLLATE NOCASE,
    region            TEXT NOT NULL DEFAULT 'US',   -- primary market (kept for legacy single-market watches)
    markets           TEXT NOT NULL DEFAULT '[]',   -- JSON list: markets searched per run (issue #10)
    category_id       TEXT,
    min_price         REAL,
    max_price         REAL,
    hidden_keywords   TEXT NOT NULL DEFAULT '[]',   -- JSON list: titles containing these are auto-excluded
    match_description INTEGER NOT NULL DEFAULT 0,   -- opt-in: also match hidden keywords against the description (per-item detail calls)
    schedule          TEXT NOT NULL DEFAULT '{"frequency":"hourly","interval_minutes":60}',
    duration          TEXT NOT NULL DEFAULT 'always',
    duration_ends     TEXT,
    status            TEXT NOT NULL DEFAULT 'active',  -- active | paused | expired
    last_run_at       TEXT,
    last_error        TEXT,
    last_error_at     TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    run_count         INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS items (
    item_id         TEXT PRIMARY KEY,
    browse_item_id  TEXT,                          -- Browse API itemId (v1|...) needed for the per-item detail call
    title           TEXT NOT NULL,
    price           REAL,
    currency        TEXT,
    image_url       TEXT,
    item_url        TEXT,
    condition       TEXT,
    shipping_cost   REAL,
    shipping_free   INTEGER NOT NULL DEFAULT 0,
    location        TEXT,
    seller_name     TEXT,
    seller_rating   REAL,
    best_offer      INTEGER NOT NULL DEFAULT 0,
    is_auction      INTEGER NOT NULL DEFAULT 0,      -- 1 when the listing is (or is also) an auction (issue #11)
    auction_price   REAL,                            -- current auction bid, null when not an auction (issue #11)
    bid_count       INTEGER NOT NULL DEFAULT 0,
    item_end_date   TEXT,                            -- auction end (ISO), null when unknown
    item_market     TEXT,                            -- market this listing came from (issue #10)
    listings_count  INTEGER NOT NULL DEFAULT 1,
    watch_id        TEXT NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
    first_seen_at   TEXT NOT NULL,
    last_seen_at    TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'new',   -- new | hidden | expired
    hidden_reason   TEXT,                          -- user | keyword
    hidden_at       TEXT,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_items_watch_status ON items(watch_id, status, first_seen_at);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id    TEXT NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    new_items   INTEGER NOT NULL DEFAULT 0,
    resurfaced  INTEGER NOT NULL DEFAULT 0,
    total_seen  INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'running',  -- running | done | error
    error       TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_watch ON runs(watch_id, started_at);

-- Which items each run found (new / resurfaced) — powers per-run CSV export.
-- Older runs have no rows here; the export falls back to first_seen_at.
CREATE TABLE IF NOT EXISTS run_items (
    run_id    INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    item_id   TEXT NOT NULL REFERENCES items(item_id) ON DELETE CASCADE,
    kind      TEXT NOT NULL,   -- new | resurfaced
    PRIMARY KEY (run_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_run_items_run ON run_items(run_id);

-- Simple key/value store (e.g. the eBay refresh token captured via the
-- in-app "Connect eBay" OAuth flow, which may not be in .env).
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

WATCH_JSON_FIELDS = ("schedule", "hidden_keywords", "markets")


def _serialize_watch(d: Dict[str, Any]) -> Dict[str, Any]:
    d = dict(d)
    d["schedule"] = json.dumps(d.get("schedule") or {"frequency": "hourly", "interval_minutes": 60})
    d["hidden_keywords"] = json.dumps(d.get("hidden_keywords") or [])
    # Multi-market (issue #10): normalise to a deduped list. Legacy watches
    # (no markets stored) fall back to their single `region` so every watch
    # has at least one market to search.
    d["markets"] = json.dumps(_normalize_markets(d.get("markets") or [(d.get("region") or "US").upper()]))
    return d


def _normalize_markets(mkts: Any) -> List[str]:
    """Uppercase + de-dupe a market list, preserving order."""
    seen: set = set()
    out: List[str] = []
    for m in (mkts or []):
        m = str(m).strip().upper()
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    return out


def watch_markets(w: Dict[str, Any]) -> List[str]:
    """The list of markets a watch searches, in order (issue #10).

    A legacy watch stored only a single `region` (markets = '[]'); treat that
    as a one-element market list so old watches behave exactly as before."""
    mkts = normalize_markets(w.get("markets"))
    if not mkts:
        return [(w.get("region") or "US").upper()]
    return [m for m in mkts if m]


def normalize_markets(v: Any) -> List[str]:
    """Coerce a stored ``markets`` value to a clean list of market codes.

    Tolerates the shapes this field can hold in the wild (issue #16): a JSON
    list (normal), a raw JSON string like ``"[\"GB\"]"`` (rows written before
    the field was JSON-serialised, or served by a pre-#13 API), a single
    bare code string, and ``None``/empty. Anything unrecognised becomes
    ``[]`` so callers can fall back to the watch's ``region``."""
    if v is None:
        return []
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                v = json.loads(s)
            except (json.JSONDecodeError, TypeError):
                return []
        else:
            v = [s]
    if not isinstance(v, (list, tuple)):
        return []
    return _normalize_markets(v)


def _deserialize_watch(row: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(row)
    for f in WATCH_JSON_FIELDS:
        raw = row.get(f)
        # markets may be a bare JSON string in older rows (issue #16);
        # normalise it first so the parse below always sees a real list.
        if f == "markets":
            raw = json.dumps(normalize_markets(raw)) if isinstance(raw, str) else raw
        try:
            row[f] = json.loads(raw or ("[]" if f in ("hidden_keywords", "markets") else "{}"))
        except (json.JSONDecodeError, TypeError):
            row[f] = []
    # Keep the deserialised markets list consistent (legacy '[]' -> [region])
    row["markets"] = normalize_markets(row.get("markets")) or [
        (row.get("region") or "US").upper()
    ]
    return row


class DB:
    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        self._write_lock = threading.Lock()
        with self._write() as conn:
            conn.executescript(SCHEMA)
            # migrate older DBs that lack the new columns
            cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
            if "hidden_reason" not in cols:
                conn.execute("ALTER TABLE items ADD COLUMN hidden_reason TEXT")
            if "browse_item_id" not in cols:
                conn.execute("ALTER TABLE items ADD COLUMN browse_item_id TEXT")
            wcols = {r[1] for r in conn.execute("PRAGMA table_info(watches)").fetchall()}
            if "hidden_keywords" not in wcols:
                conn.execute("ALTER TABLE watches ADD COLUMN hidden_keywords TEXT NOT NULL DEFAULT '[]'")
            if "match_description" not in wcols:
                conn.execute("ALTER TABLE watches ADD COLUMN match_description INTEGER NOT NULL DEFAULT 0")
            # issue #10: multi-market watches (JSON list of market codes)
            if "markets" not in wcols:
                conn.execute("ALTER TABLE watches ADD COLUMN markets TEXT NOT NULL DEFAULT '[]'")
            # issue #11: auction flag/price display + issue #10 market tag
            if "is_auction" not in cols:
                conn.execute("ALTER TABLE items ADD COLUMN is_auction INTEGER NOT NULL DEFAULT 0")
            if "auction_price" not in cols:
                conn.execute("ALTER TABLE items ADD COLUMN auction_price REAL")
            if "bid_count" not in cols:
                conn.execute("ALTER TABLE items ADD COLUMN bid_count INTEGER NOT NULL DEFAULT 0")
            if "item_end_date" not in cols:
                conn.execute("ALTER TABLE items ADD COLUMN item_end_date TEXT")
            if "item_market" not in cols:
                conn.execute("ALTER TABLE items ADD COLUMN item_market TEXT")

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    @contextmanager
    def _write(self):
        """Yield a connection for a write, serialized through a process-wide
        lock. WAL mode keeps readers unblocked while a write is in flight, and
        the lock guarantees only one in-process writer at a time — so a stuck
        lock surfaces as a brief wait (up to the 30 s connect timeout) instead
        of racing other writers into `sqlite3.OperationalError: database is
        locked`."""
        with self._write_lock:
            with self._conn() as conn:
                yield conn

    @staticmethod
    def now_iso() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # ---------------------------------------------------------------- watches
    def create_watch(self, data: Dict[str, Any]) -> Dict[str, Any]:
        now = self.now_iso()
        d = _serialize_watch(data)
        with self._write() as conn:
            conn.execute(
                """INSERT INTO watches
                   (id, keyword, region, markets, category_id, min_price, max_price, hidden_keywords,
                    match_description, schedule, duration, duration_ends, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    d["id"], d["keyword"], d.get("region", "US"), d["markets"], d.get("category_id") or None,
                    d.get("min_price"), d.get("max_price"), d["hidden_keywords"],
                    1 if d.get("match_description") else 0, d["schedule"],
                    d.get("duration", "always"), d.get("duration_ends") or None,
                    d.get("status", "active"), now, now,
                ),
            )
        return self.get_watch(d["id"])  # type: ignore[return-value]

    def get_watch(self, watch_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn().execute("SELECT * FROM watches WHERE id=?", (watch_id,)).fetchone()
        return _deserialize_watch(dict(row)) if row else None

    def list_watches(self) -> List[Dict[str, Any]]:
        rows = self._conn().execute("SELECT * FROM watches ORDER BY created_at DESC").fetchall()
        return [_deserialize_watch(dict(r)) for r in rows]

    def update_watch(self, watch_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        fields = dict(fields)
        if fields.get("schedule") is not None:
            fields["schedule"] = json.dumps(fields["schedule"])
        if "hidden_keywords" in fields and fields["hidden_keywords"] is not None:
            fields["hidden_keywords"] = json.dumps(fields["hidden_keywords"])
        if "markets" in fields and fields["markets"] is not None:
            fields["markets"] = json.dumps(_normalize_markets(fields["markets"]))
        for k in ("category_id", "duration_ends", "last_error"):
            if k in fields and not fields[k]:
                fields[k] = None
        sets = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [self.now_iso(), watch_id]
        with self._write() as conn:
            conn.execute(f"UPDATE watches SET {sets}, updated_at=? WHERE id=?", vals)
        return self.get_watch(watch_id)

    def delete_watch(self, watch_id: str) -> bool:
        with self._write() as conn:
            cur = conn.execute("DELETE FROM watches WHERE id=?", (watch_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------ items
    def get_item(self, item_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn().execute("SELECT * FROM items WHERE item_id=?", (item_id,)).fetchone()
        return dict(row) if row else None

    # Item-list ordering (see the Items tab sort dropdown). The default keeps
    # new items first and within that the newest first; the price orders sort
    # by price and push items with no known price to the bottom. The
    # auction_price orders (issue #11) sort by the current bid and push
    # non-auction items (no bid) to the bottom.
    ITEM_SORTS = (
        "newest_first",
        "oldest_first",
        "price_asc",
        "price_desc",
        "auction_asc",
        "auction_desc",
    )

    def list_items(
        self,
        watch_id: Optional[str] = None,
        status: str = "active",  # active(new+hidden) | new | hidden | expired | all
        include_hidden: bool = True,
        limit: int = 500,
        sort: str = "newest_first",
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        args: List[Any] = []
        if watch_id:
            clauses.append("i.watch_id=?")
            args.append(watch_id)
        if status == "active":
            clauses.append("i.status IN ('new','hidden')")
        elif status in ("new", "hidden", "expired", "excluded"):
            clauses.append("i.status=?")
            args.append(status)
        if not include_hidden and status in ("active", "new"):
            clauses.append("i.status != 'hidden'")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        order = self._items_order_by(sort)
        rows = self._conn().execute(
            f"""SELECT i.*, w.keyword AS watch_keyword, w.status AS watch_status
                FROM items i JOIN watches w ON w.id=i.watch_id
                {where}
                ORDER BY {order}
                LIMIT ?""",
            (*args, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _items_order_by(sort: str) -> str:
        """Build the ORDER BY for list_items. Unknown values fall back to the
        default (new items first, then newest). Price orders keep items with no
        price last (NULLS LAST); auction orders (issue #11) keep non-auctions
        (no current bid) last."""
        if sort == "oldest_first":
            return "CASE i.status WHEN 'new' THEN 0 ELSE 1 END, i.first_seen_at ASC"
        if sort == "price_asc":
            return (
                "CASE i.status WHEN 'new' THEN 0 ELSE 1 END, "
                "CASE WHEN i.price IS NULL THEN 1 ELSE 0 END, i.price ASC"
            )
        if sort == "price_desc":
            return (
                "CASE i.status WHEN 'new' THEN 0 ELSE 1 END, "
                "CASE WHEN i.price IS NULL THEN 1 ELSE 0 END, i.price DESC"
            )
        if sort == "auction_asc":
            return (
                "CASE i.status WHEN 'new' THEN 0 ELSE 1 END, "
                "CASE WHEN i.auction_price IS NULL THEN 1 ELSE 0 END, i.auction_price ASC"
            )
        if sort == "auction_desc":
            return (
                "CASE i.status WHEN 'new' THEN 0 ELSE 1 END, "
                "CASE WHEN i.auction_price IS NULL THEN 1 ELSE 0 END, i.auction_price DESC"
            )
        # default: newest_first (and the legacy behaviour)
        return "CASE i.status WHEN 'new' THEN 0 ELSE 1 END, i.first_seen_at DESC"

    def item_counts(self, watch_id: Optional[str] = None) -> Dict[str, int]:
        args: List[Any] = []
        where = ""
        if watch_id:
            where = " WHERE watch_id=?"
            args.append(watch_id)
        counts = {"new": 0, "hidden": 0, "expired": 0, "excluded": 0}
        for r in self._conn().execute(f"SELECT status, COUNT(*) c FROM items{where} GROUP BY status", args).fetchall():
            if r["status"] in counts:
                counts[r["status"]] = r["c"]
        return counts

    def set_item_status(
        self, item_id: str, status: str, reason: Optional[str] = None, when: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        when = when or self.now_iso()
        if status == "hidden":
            # Never downgrade an existing keyword filter to a plain user hide.
            cur = self._conn().execute("SELECT status, hidden_reason FROM items WHERE item_id=?", (item_id,)).fetchone()
            if cur and cur["status"] == "hidden" and cur["hidden_reason"] == "keyword" and not reason:
                reason = "keyword"
            else:
                reason = reason or "user"
        elif status == "new":
            reason = None
        with self._write() as conn:
            conn.execute(
                "UPDATE items SET status=?, hidden_reason=?, hidden_at=COALESCE(hidden_at, ?) WHERE item_id=?",
                (status, reason, when if status in ("hidden", "expired") else None, item_id),
            )
        return self.get_item(item_id)

    def exclude_item_forever(self, item_id: str, when: str) -> None:
        """'excluded': user excluded it forever; never shown again, even if the
        API returns it in later runs."""
        with self._write() as conn:
            conn.execute(
                "UPDATE items SET status='excluded', hidden_reason='user', "
                "hidden_at=COALESCE(hidden_at, ?) WHERE item_id=? AND status != 'excluded'",
                (when, item_id),
            )

    def expire_item(self, item_id: str, when: str) -> None:
        """'expired': the watch's duration ended (not a user exclusion)."""
        with self._write() as conn:
            conn.execute(
                "UPDATE items SET status='expired', hidden_reason='duration', "
                "hidden_at=COALESCE(hidden_at, ?) WHERE item_id=? AND status IN ('new','hidden')",
                (when, item_id),
            )

    @staticmethod
    def _kw_hidden(title: str, keywords: List[str]) -> bool:
        t = (title or "").lower()
        return any(k.lower() in t for k in keywords if k and k.strip())

    @staticmethod
    def _item_extra(data: Dict[str, Any]) -> Dict[str, Any]:
        """Derived columns stored per item (issue #10 market tag + #11 auction
        prices): the current bid (None for non-auctions), bid count, auction
        end date and the market the listing came from."""
        return {
            "is_auction": 1 if data.get("is_auction") else 0,
            "auction_price": data.get("auction_price"),
            "bid_count": int(data.get("bid_count") or 0),
            "item_end_date": data.get("item_end_date") or None,
            "item_market": data.get("item_market") or None,
        }

    def upsert_item(
        self, watch_id: str, data: Dict[str, Any], hidden_keywords: Optional[List[str]] = None,
        now: Optional[str] = None, desc_hidden: bool = False, ended: bool = False,
    ) -> str:
        """Insert or refresh an item.

        Returns one of: 'new' | 'resurfaced' | 'hidden' | 'updated'.
        Items matching the watch's hidden keywords (title, or description when
        `desc_hidden` is set) are stored hidden (reason=keyword) so they never
        appear in the user's results. Items that have sold/ended (price 0.00,
        `ended=True`, issue #9) are kept out of results too - stored/updated as
        hidden (reason=ended). User-hidden, excluded and expired items are left
        untouched so they stay out of the results.
        """
        now = now or self.now_iso()
        iid = data["item_id"]
        hidden_keywords = hidden_keywords or []
        kw_hidden = self._kw_hidden(data.get("title"), hidden_keywords) or desc_hidden
        ended = bool(ended or data.get("ended"))
        extra = self._item_extra(data)

        with self._write() as conn:
            existing = conn.execute(
                "SELECT status, hidden_reason, listings_count FROM items WHERE item_id=?", (iid,)
            ).fetchone()

            if existing is None:
                if kw_hidden or ended:
                    reason = "keyword" if kw_hidden else "ended"  # issue #9: sold/ended
                    conn.execute(
                        """INSERT INTO items
                           (item_id, browse_item_id, title, price, currency, image_url, item_url, condition,
                            shipping_cost, shipping_free, location, seller_name, seller_rating,
                            best_offer, is_auction, auction_price, bid_count, item_end_date, item_market,
                            listings_count, watch_id, first_seen_at, last_seen_at,
                            status, hidden_reason, hidden_at, created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            iid, data.get("browse_item_id"), data.get("title"), data.get("price"), data.get("currency"),
                            data.get("image_url"), data.get("item_url"), data.get("condition"),
                            data.get("shipping_cost"), 1 if data.get("shipping_free") else 0,
                            data.get("location"), data.get("seller_name"), data.get("seller_rating"),
                            1 if data.get("best_offer") else 0,
                            extra["is_auction"], extra["auction_price"], extra["bid_count"], extra["item_end_date"], extra["item_market"],
                            1, watch_id, now, now,
                            "hidden", reason, now, now,
                        ),
                    )
                    return "hidden"
                conn.execute(
                    """INSERT INTO items
                       (item_id, browse_item_id, title, price, currency, image_url, item_url, condition,
                        shipping_cost, shipping_free, location, seller_name, seller_rating,
                        best_offer, is_auction, auction_price, bid_count, item_end_date, item_market,
                        listings_count, watch_id, first_seen_at, last_seen_at,
                        status, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        iid, data.get("browse_item_id"), data.get("title"), data.get("price"), data.get("currency"),
                        data.get("image_url"), data.get("item_url"), data.get("condition"),
                        data.get("shipping_cost"), 1 if data.get("shipping_free") else 0,
                        data.get("location"), data.get("seller_name"), data.get("seller_rating"),
                        1 if data.get("best_offer") else 0,
                        extra["is_auction"], extra["auction_price"], extra["bid_count"], extra["item_end_date"], extra["item_market"],
                        1, watch_id, now, now, "new", now,
                    ),
                )
                return "new"

            status = existing["status"]
            reason = existing["hidden_reason"]

            # Permanently excluded / expired / user-hidden: stay put, only count.
            if status in ("expired", "excluded"):
                conn.execute(
                    "UPDATE items SET listings_count=? WHERE item_id=?",
                    ((existing["listings_count"] or 0) + 1, iid),
                )
                return "updated"
            if status == "hidden" and reason == "user":
                conn.execute(
                    "UPDATE items SET listings_count=? WHERE item_id=?",
                    ((existing["listings_count"] or 0) + 1, iid),
                )
                return "updated"

            # Refresh listing details for items that can appear in results.
            # auction_price/bid_count/item_end_date are refreshed unconditionally
            # so a live bid change is always visible (issue #11); item_market
            # keeps its stored value when a later response omits it.
            conn.execute(
                """UPDATE items SET browse_item_id=COALESCE(?, browse_item_id), title=?, price=?,
                   currency=?, image_url=?, item_url=?, condition=?, shipping_cost=?,
                   shipping_free=?, location=?, seller_name=?, seller_rating=?, best_offer=?,
                   is_auction=?, auction_price=?, bid_count=?, item_end_date=?, item_market=COALESCE(?, item_market),
                   listings_count=?, last_seen_at=?
                   WHERE item_id=?""",
                (
                    data.get("browse_item_id"), data.get("title"), data.get("price"), data.get("currency"),
                    data.get("image_url"), data.get("item_url"), data.get("condition"),
                    data.get("shipping_cost"), 1 if data.get("shipping_free") else 0,
                    data.get("location"), data.get("seller_name"), data.get("seller_rating"),
                    1 if data.get("best_offer") else 0,
                    extra["is_auction"], extra["auction_price"], extra["bid_count"], extra["item_end_date"], extra["item_market"],
                    (existing["listings_count"] or 0) + 1,
                    now, iid,
                ),
            )
            # Sold/ended takes priority (issue #9): an item that has just sold
            # (price dropped to 0.00) is kept out of the user's results; one
            # that is no longer 0.00 resurfaces.
            if ended:
                if status != "hidden" or reason != "ended":
                    conn.execute(
                        "UPDATE items SET status='hidden', hidden_reason='ended', hidden_at=? WHERE item_id=?",
                        (now, iid),
                    )
                    return "hidden"
                return "updated"
            if status == "hidden" and reason == "keyword":
                if kw_hidden:
                    return "updated"
                conn.execute("UPDATE items SET status='new', hidden_reason=NULL, hidden_at=NULL WHERE item_id=?", (iid,))
                return "resurfaced"
            if status == "hidden" and reason == "ended":
                conn.execute("UPDATE items SET status='new', hidden_reason=NULL, hidden_at=NULL WHERE item_id=?", (iid,))
                return "resurfaced"
            if status == "new" and kw_hidden:
                conn.execute(
                    "UPDATE items SET status='hidden', hidden_reason='keyword', hidden_at=? WHERE item_id=?",
                    (now, iid),
                )
                return "hidden"
            return "updated"

    # ------------------------------------------------------------------- runs
    def start_run(self, watch_id: str, started_at: str) -> int:
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO runs (watch_id, started_at, status) VALUES (?,?, 'running')",
                (watch_id, started_at),
            )
            return cur.lastrowid  # type: ignore[return-value]

    def finish_run(
        self, run_id: int, finished_at: str, status: str,
        new_items: int, resurfaced: int, total_seen: int, error: Optional[str] = None,
    ) -> None:
        with self._write() as conn:
            conn.execute(
                """UPDATE runs SET finished_at=?, status=?, new_items=?, resurfaced=?,
                   total_seen=?, error=? WHERE id=?""",
                (finished_at, status, new_items, resurfaced, total_seen, error, run_id),
            )
        row = self._conn().execute("SELECT watch_id FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return
        wid = row["watch_id"]
        with self._write() as conn:
            if status == "done":
                conn.execute(
                    "UPDATE watches SET last_run_at=?, run_count=run_count+1, "
                    "last_error=NULL, last_error_at=NULL WHERE id=?",
                    (finished_at, wid),
                )
            elif status == "error":
                conn.execute(
                    "UPDATE watches SET last_run_at=?, last_error=?, last_error_at=? WHERE id=?",
                    (finished_at, error, finished_at, wid),
                )

    def list_runs(self, watch_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        if watch_id:
            rows = self._conn().execute(
                "SELECT * FROM runs WHERE watch_id=? ORDER BY started_at DESC LIMIT ?",
                (watch_id, limit),
            ).fetchall()
        else:
            rows = self._conn().execute(
                "SELECT r.*, w.keyword FROM runs r JOIN watches w ON w.id=r.watch_id "
                "ORDER BY r.started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_run(self, run_id: int) -> Optional[Dict[str, Any]]:
        row = self._conn().execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def record_run_items(self, run_id: int, item_ids: List[str], kind: str) -> None:
        """Attach the items a run found ('new' or 'resurfaced') to that run."""
        if not item_ids:
            return
        with self._write() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO run_items (run_id, item_id, kind) VALUES (?,?,?)",
                [(run_id, iid, kind) for iid in item_ids],
            )

    def run_found_items(self, run_id: int) -> List[Dict[str, Any]]:
        """Items a run found, with full item + watch details.

        Prefers the run_items table; for runs that predate it, falls back to
        items first seen during the run's time window (so old runs can still
        be exported to CSV).
        """
        run = self.get_run(run_id)
        if run is None:
            return []
        conn = self._conn()
        recorded = conn.execute(
            "SELECT item_id, kind FROM run_items WHERE run_id=?", (run_id,)
        ).fetchall()
        if recorded:
            kinds = {r["item_id"]: r["kind"] for r in recorded}
            ids = list(kinds)
            marks = ",".join("?" * len(ids))
            rows = conn.execute(
                f"""SELECT i.*, w.keyword AS watch_keyword, w.status AS watch_status
                    FROM items i JOIN watches w ON w.id=i.watch_id
                    WHERE i.item_id IN ({marks})
                    ORDER BY i.first_seen_at ASC, i.price ASC""",
                ids,
            ).fetchall()
        else:
            kinds = {}
            rows = conn.execute(
                """SELECT i.*, w.keyword AS watch_keyword, w.status AS watch_status
                    FROM items i JOIN watches w ON w.id=i.watch_id
                    WHERE i.watch_id=? AND i.first_seen_at >= ? AND i.first_seen_at <= ?
                    ORDER BY i.first_seen_at ASC, i.price ASC""",
                (run["watch_id"], run["started_at"], run["finished_at"] or run["started_at"]),
            ).fetchall()
        out = [dict(r) for r in rows]
        for r in out:
            r["found_kind"] = kinds.get(r["item_id"], "new")
        return out

    # ---------------------------------------------------------------- settings
    def get_setting(self, key: str) -> Optional[str]:
        row = self._conn().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self._write() as conn:
            conn.execute(
                """INSERT INTO settings (key, value, updated_at) VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                   updated_at=excluded.updated_at""",
                (key, value, self.now_iso()),
            )

    def delete_setting(self, key: str) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM settings WHERE key=?", (key,))


_db: Optional[DB] = None
_db_lock = threading.Lock()


def get_db() -> DB:
    global _db
    with _db_lock:
        if _db is None:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            _db = DB(str(DATA_DIR / "watcher.db"))
    return _db
