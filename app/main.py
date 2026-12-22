"""FastAPI application: REST API + static frontend."""
from __future__ import annotations

import base64
import csv
import io
import logging
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import config
from . import db as dbmod
from . import ebay_client
from . import scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("api")

app = FastAPI(title="StalkIt", version="1.0")
STATIC_DIR = Path(__file__).parent / "static"


@app.exception_handler(sqlite3.OperationalError)
def _sqlite_busy_handler(request: Request, exc: sqlite3.OperationalError) -> Response:
    """Turn SQLite busy/locked errors into a clean 503 ("retry") instead of a
    bare 500, so the UI can surface a friendly message. Other SQLite
    OperationalErrors still propagate as 500s."""
    code = getattr(exc, "sqlite_errorcode", None)  # 5=SQLITE_BUSY, 6=SQLITE_LOCKED
    msg = str(exc).lower()
    if code in (5, 6) or "locked" in msg or "busy" in msg:
        log.warning("SQLite busy/locked on %s: %s", request.url.path, exc)
        return JSONResponse(
            status_code=503,
            content={"detail": "Database busy - please retry in a moment."},
        )
    raise exc


# =================================================================== models
class ScheduleModel(BaseModel):
    frequency: str = "hourly"  # hourly | custom | daily | weekly
    interval_minutes: int = 60
    hour: int = 9
    minute: int = 0
    day_of_week: str = "mon"

    @field_validator("frequency")
    @classmethod
    def _check_freq(cls, v: str) -> str:
        if v not in ("hourly", "custom", "daily", "weekly"):
            raise ValueError("frequency must be hourly, custom, daily or weekly")
        return v

    @field_validator("interval_minutes")
    @classmethod
    def _check_interval(cls, v: int) -> int:
        if v < 5:
            raise ValueError("interval_minutes must be at least 5")
        return v


def _normalize_markets(value: Optional[List[str]], region: Optional[str] = None) -> Optional[List[str]]:
    """Uppercase + de-dupe a watch's market list (issue #10).

    When a list is given it must contain at least one market; otherwise the
    watch's `region` is used as a one-element list. Returns None when neither
    is available (e.g. a PATCH that sets neither), so the caller can skip it.
    """
    if value is None:
        return None
    seen: set = set()
    out: List[str] = []
    for m in value:
        m = str(m).strip().upper()
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    if not out and region:
        out = [str(region).strip().upper()]
    if not out:
        raise ValueError("at least one market is required")
    return out


class WatchIn(BaseModel):
    keyword: str = Field(min_length=1, max_length=120)
    region: str = "US"
    # Multi-market (issue #10): the markets this watch searches. When omitted
    # it falls back to [region]; when given, region is kept for legacy display
    # but the search uses every market in the list.
    markets: Optional[List[str]] = None
    category_id: Optional[str] = None
    min_price: Optional[float] = Field(default=None, ge=0)
    max_price: Optional[float] = Field(default=None, ge=0)
    hidden_keywords: List[str] = []
    match_description: bool = False  # also match hidden keywords against descriptions (per-item detail calls)
    schedule: ScheduleModel = ScheduleModel()
    duration: str = "always"  # day | week | month | always

    @field_validator("duration")
    @classmethod
    def _check_duration(cls, v: str) -> str:
        if v not in ("day", "week", "month", "always"):
            raise ValueError("duration must be day, week, month or always")
        return v

    @field_validator("keyword")
    @classmethod
    def _clean(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("keyword required")
        return v

    @field_validator("markets")
    @classmethod
    def _check_markets(cls, v: Optional[List[str]], info) -> Optional[List[str]]:
        region = info.data.get("region")
        return _normalize_markets(v, region)


class WatchPatch(BaseModel):
    keyword: Optional[str] = Field(default=None, min_length=1, max_length=120)
    region: Optional[str] = None
    markets: Optional[List[str]] = None
    category_id: Optional[str] = None
    min_price: Optional[float] = Field(default=None, ge=0)
    max_price: Optional[float] = Field(default=None, ge=0)
    hidden_keywords: Optional[List[str]] = None
    match_description: Optional[bool] = None
    schedule: Optional[ScheduleModel] = None
    duration: Optional[str] = None
    status: Optional[str] = None

    @field_validator("markets")
    @classmethod
    def _check_markets(cls, v: Optional[List[str]], info) -> Optional[List[str]]:
        region = info.data.get("region")
        if v is None:
            return None
        return _normalize_markets(v, region)


class ItemAction(BaseModel):
    action: str = Field(pattern="^(hide|show|exclude)$")
    item_ids: List[str] = []  # required for /items/bulk, ignored for /items/{id}


# ================================================================== helpers
def _get_watch_or_404(wid: str) -> Dict[str, Any]:
    w = dbmod.get_db().get_watch(wid)
    if w is None:
        raise HTTPException(404, "watch not found")
    return w


def _watch_conflict(
    db, keyword: str, markets: List[str], exclude_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Find an existing watch (other than `exclude_id`) that would duplicate
    this one: same keyword AND at least one shared market (issue #10).

    The same keyword is allowed on *different* markets, so a conflict only
    exists when the market sets overlap. `markets` is the effective (already
    upper-cased) market list for the watch being created/updated.
    """
    kw = (keyword or "").strip().lower()
    wanted = {m.strip().upper() for m in (markets or []) if m}
    for w in db.list_watches():
        if exclude_id and w["id"] == exclude_id:
            continue
        if (w.get("keyword") or "").strip().lower() != kw:
            continue
        other = {m.strip().upper() for m in (w.get("markets") or [(w.get("region") or "US").upper()]) if m}
        if wanted & other:
            return w
    return None


def _run_in_thread(wid: str, dry_run: bool = False) -> None:
    threading.Thread(target=scheduler.run_watch, args=(wid, False, dry_run), daemon=True).start()


# ================================================================== routes
@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "mode": ebay_client.auth_info()["mode"],
        "time": datetime.now(timezone.utc).isoformat(),
    }


def _git_version() -> Dict[str, str]:
    """Best-effort commit info from a local checkout (dev runs without Docker)."""
    try:
        import subprocess

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=config.BASE_DIR, capture_output=True, text=True, timeout=5
            ).stdout.strip()

        commit = git("rev-parse", "--short", "HEAD")
        if not commit:
            return {"commit": "", "built_at": ""}
        date = git("show", "-s", "--format=%cI", "HEAD") or ""
        return {"commit": commit, "built_at": date}
    except Exception:  # noqa: BLE001
        return {"commit": "", "built_at": ""}


def _version_info() -> Dict[str, str]:
    """Commit + build time: Docker build args first, git checkout as fallback."""
    commit = os.environ.get("STALKIT_COMMIT", "").strip()
    built_at = os.environ.get("STALKIT_BUILT_AT", "").strip()
    if not commit or not built_at:
        g = _git_version()
        commit = commit or g["commit"]
        built_at = built_at or g["built_at"]
    return {"commit": commit, "built_at": built_at, "app": "StalkIt"}


@app.get("/api/version")
def version() -> Dict[str, str]:
    return _version_info()


@app.get("/api/auth")
def auth() -> Dict[str, Any]:
    info = ebay_client.auth_info()
    if info["mode"] == "mock":
        info["mock_hint"] = (
            "Set EBAY_CLIENT_ID / EBAY_CLIENT_SECRET in .env (restart to load). "
            "Browse search only needs the client credentials - no refresh token required."
        )
    return info


# =========================================================== eBay OAuth connect
def _redirect_uri(request: Request) -> str:
    """OAuth redirect_uri: fixed override > request host > public base."""
    if config.EBAY_REDIRECT_URI:
        return f"{config.EBAY_REDIRECT_URI}/api/ebay/callback"
    if config.PUBLIC_BASE:
        return f"{config.PUBLIC_BASE}/api/ebay/callback"
    return f"{str(request.base_url).rstrip('/')}/api/ebay/callback"


@app.get("/api/ebay/connect")
def ebay_connect(request: Request) -> RedirectResponse:
    """Send the user to eBay's authorization page (one-time sign-in)."""
    if not (config.EBAY_CLIENT_ID and config.EBAY_CLIENT_SECRET):
        raise HTTPException(400, "Client ID / Secret not set in .env")
    state = base64.urlsafe_b64encode(uuid.uuid4().bytes).decode().rstrip("=")
    dbmod.get_db().set_setting("ebay_oauth_state", state)
    redirect_uri = _redirect_uri(request)
    url = (
        f"{config.EBAY_AUTH_URL}/oauth2/authorize"
        f"?client_id={quote(config.EBAY_CLIENT_ID)}"
        f"&redirect_uri={quote(redirect_uri, safe='')}"
        f"&response_type=code"
        f"&scope=openid%20profile%20email"
        f"&state={state}"
    )
    return RedirectResponse(url, status_code=302)


@app.get("/api/ebay/callback")
def ebay_callback(request: Request) -> RedirectResponse:
    """eBay redirects here with ?code=...&state=... (or ?error=...)."""
    q = request.query_params
    redirect_uri = _redirect_uri(request)
    err = q.get("error")
    if not err and q.get("state") != dbmod.get_db().get_setting("ebay_oauth_state"):
        err = "state_mismatch"
    if err:
        return RedirectResponse(f"/?tab=settings&msg={quote('Connect failed: ' + err, safe='')}")
    try:
        ebay_client.get_client().exchange_auth_code(q["code"], redirect_uri)
    except Exception as e:  # noqa: BLE001
        return RedirectResponse(f"/?tab=settings#connect&msg={quote(str(e), safe='')}")
    finally:
        dbmod.get_db().delete_setting("ebay_oauth_state")
    ebay_client.reset_client()
    return RedirectResponse(f"/?tab=settings&msg={quote('eBay connected - refresh token saved.', safe='')}")


class RefreshTokenModel(BaseModel):
    token: str = ""


@app.post("/api/ebay/refresh-token")
def ebay_set_refresh_token(m: RefreshTokenModel) -> Dict[str, Any]:
    """Manually store a refresh token (e.g. copied from developer.ebay.com)."""
    token = m.token.strip()
    if not token:
        raise HTTPException(400, "Token is empty")
    dbmod.get_db().set_setting("ebay_refresh_token", token)
    ebay_client.reset_client()
    return ebay_client.auth_info()


@app.post("/api/ebay/refresh-token/clear")
def ebay_clear_refresh_token() -> Dict[str, Any]:
    dbmod.get_db().delete_setting("ebay_refresh_token")
    ebay_client.reset_client()
    return ebay_client.auth_info()


@app.get("/api/watches")
def list_watches() -> List[Dict[str, Any]]:
    return dbmod.get_db().list_watches()


@app.post("/api/watches", status_code=201)
def create_watch(body: WatchIn) -> Dict[str, Any]:
    db = dbmod.get_db()
    # Market list (issue #10): use the supplied markets, else fall back to the
    # single region. The same keyword is fine on disjoint markets, so the
    # duplicate check only conflicts when a market overlaps.
    markets = body.markets or [body.region.upper()]
    conflict = _watch_conflict(db, body.keyword, markets)
    if conflict:
        shared = sorted(set(m.strip().upper() for m in markets) &
                        {m.strip().upper() for m in conflict.get("markets") or []})
        raise HTTPException(
            409,
            f"a watch for '{body.keyword}' already searches {', '.join(shared)}. "
            "Pick a different market or edit the existing watch to add these markets.",
        )
    now = db.now_iso()
    data = body.model_dump()
    data["markets"] = markets
    data["id"] = uuid.uuid4().hex[:12]
    data["duration_ends"] = scheduler.parse_duration_ends(body.duration, now)
    w = db.create_watch(data)
    scheduler.schedule_watch(w)
    _run_in_thread(w["id"])  # immediate first pass
    return w


@app.get("/api/watches/{wid}")
def get_watch(wid: str) -> Dict[str, Any]:
    return _get_watch_or_404(wid)


@app.put("/api/watches/{wid}")
def update_watch(wid: str, body: WatchPatch) -> Dict[str, Any]:
    db = dbmod.get_db()
    w = _get_watch_or_404(wid)
    fields = body.model_dump(exclude_none=True)
    if not fields:
        return w

    # Market-aware duplicate check (issue #10): recompute the effective
    # keyword + market set after applying the patch and reject it if it
    # overlaps a *different* watch. A watch may keep its own markets.
    new_kw = fields.get("keyword", w["keyword"])
    new_markets = fields.get("markets") if "markets" in fields else (w.get("markets") or [w["region"]])
    new_markets = [m.strip().upper() for m in new_markets]
    conflict = _watch_conflict(db, new_kw, new_markets, exclude_id=wid)
    if conflict:
        shared = sorted(set(new_markets) &
                        {m.strip().upper() for m in conflict.get("markets") or []})
        raise HTTPException(
            409,
            f"'{conflict['keyword']}' already searches {', '.join(shared)}. "
            "Remove the shared market(s) or use a different keyword.",
        )

    if "duration" in fields and fields.get("duration") != w["duration"]:
        fields["duration_ends"] = scheduler.parse_duration_ends(
            fields["duration"], w.get("duration_ends") or w["created_at"]
        )
    if fields.get("status") and fields["status"] not in ("active", "paused", "expired"):
        raise HTTPException(422, "status must be active, paused or expired")

    w = db.update_watch(wid, fields) or _get_watch_or_404(wid)

    if "hidden_keywords" in fields:
        # Never let a re-evaluation failure lose the user's keyword change:
        # the save succeeds either way (see issue #3).
        try:
            scheduler.reevaluate_keyword_hidden(w)
        except Exception:  # noqa: BLE001
            log.exception("keyword re-evaluation failed for watch %s", wid)
    if w["status"] == "active" and (
        "schedule" in fields or "duration" in fields or "status" in fields
    ):
        scheduler.schedule_watch(w)
    elif w["status"] != "active":
        scheduler.unschedule_watch(wid)
    return w


@app.delete("/api/watches/{wid}")
def delete_watch(wid: str) -> Dict[str, Any]:
    db = dbmod.get_db()
    if not db.delete_watch(wid):
        raise HTTPException(404, "watch not found")
    scheduler.unschedule_watch(wid)
    return {"deleted": wid}


@app.post("/api/watches/{wid}/run")
def run_watch_now(wid: str, dry: bool = False) -> Dict[str, Any]:
    w = _get_watch_or_404(wid)
    if w["status"] == "expired" and not dry:
        raise HTTPException(409, "watch has expired")
    return scheduler.run_watch(wid, manual=True, dry_run=dry)


@app.get("/api/items")
def list_items(
    watch_id: Optional[str] = None,
    status: str = "active",
    q: Optional[str] = None,
    sort: str = "newest_first",  # newest_first | oldest_first | price_asc | price_desc | auction_asc | auction_desc
) -> List[Dict[str, Any]]:
    db = dbmod.get_db()
    if watch_id:
        _get_watch_or_404(watch_id)
    items = db.list_items(watch_id=watch_id, status=status, sort=sort)
    if q:
        ql = q.lower()
        items = [i for i in items if ql in (i.get("title") or "").lower() or ql in (i.get("watch_keyword") or "").lower()]
    return items


def _item_or_404(item_id: str) -> Dict[str, Any]:
    it = dbmod.get_db().get_item(item_id)
    if it is None:
        raise HTTPException(404, "item not found")
    return it


@app.post("/api/items/bulk")
def item_bulk(body: ItemAction) -> Dict[str, Any]:
    # NOTE: must be declared before /api/items/{item_id} so "bulk" isn't captured as an id
    if not body.item_ids:
        raise HTTPException(422, "item_ids required")
    db = dbmod.get_db()
    now = db.now_iso()
    done = 0
    for iid in body.item_ids:
        if db.get_item(iid) is None:
            continue
        if body.action == "hide":
            db.set_item_status(iid, "hidden", when=now)
        elif body.action == "show":
            db.set_item_status(iid, "new", when=now)
        else:
            db.exclude_item_forever(iid, now)
        done += 1
    return {"updated": done, "action": body.action}


@app.post("/api/items/{item_id}")
def item_action(item_id: str, body: ItemAction) -> Dict[str, Any]:
    db = dbmod.get_db()
    now = db.now_iso()
    it = _item_or_404(item_id)
    if body.action == "hide":
        # reason=None lets the DB keep 'keyword' when the item is already keyword-filtered
        it = db.set_item_status(item_id, "hidden", when=now) or it
    elif body.action == "show":
        it = db.set_item_status(item_id, "new", when=now) or it
    else:  # exclude
        db.exclude_item_forever(item_id, now)
        it = db.get_item(item_id) or it
    return it


@app.get("/api/runs")
def list_runs(watch_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    return dbmod.get_db().list_runs(watch_id=watch_id, limit=min(limit, 500))


CSV_COLUMNS = [
    ("watch", "watch_keyword"),
    ("found_in_run", "found_kind"),
    ("title", "title"),
    ("item_id", "item_id"),
    ("price", "price"),
    ("currency", "currency"),
    ("price_inc_shipping", None),
    ("shipping", None),
    ("auction_bid", "auction_price"),          # issue #11: current auction bid
    ("bid_count", "bid_count"),
    ("auction_ends_utc", "item_end_date"),
    ("market", "item_market"),                  # issue #10: market this listing came from
    ("condition", "condition"),
    ("best_offer", "best_offer"),
    ("seller", "seller_name"),
    ("seller_rating_pct", "seller_rating"),
    ("location", "location"),
    ("times_seen", "listings_count"),
    ("item_status", "status"),
    ("first_seen_utc", "first_seen_at"),
    ("last_seen_utc", "last_seen_at"),
    ("run_started_utc", None),
    ("url", "item_url"),
    ("image_url", "image_url"),
]


@app.get("/api/runs/{run_id}/items.csv")
def run_items_csv(run_id: int) -> Response:
    """Download the items a run found (new + resurfaced) as a CSV."""
    db = dbmod.get_db()
    run = db.get_run(run_id)
    if run is None:
        raise HTTPException(404, "run not found")
    items = db.run_found_items(run_id)

    def fmt(v: Any) -> Any:
        if v is None or v == "":
            return ""
        if isinstance(v, float):
            return f"{v:g}"
        return v

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c[0] for c in CSV_COLUMNS])
    for it in items:
        price = it.get("price")
        ship = it.get("shipping_cost") or 0.0
        total = (price + ship) if isinstance(price, (int, float)) else None
        row = []
        for name, key in CSV_COLUMNS:
            if name == "price_inc_shipping":
                row.append(fmt(total))
            elif name == "shipping":
                row.append("free" if it.get("shipping_free") else fmt(ship))
            elif name == "run_started_utc":
                row.append(run.get("started_at") or "")
            elif name == "found_in_run":
                row.append(f"run {run_id}: {fmt(it.get('found_kind'))}")
            elif name == "best_offer":
                row.append("yes" if it.get("best_offer") else "no")
            else:
                row.append(fmt(it.get(key)))
        w.writerow(row)

    watch = db.get_watch(run["watch_id"])
    safe_kw = (watch.get("keyword") if watch else "watch") or "watch"
    safe_kw = str(safe_kw).replace(" ", "_")[:40]
    fname = f"stalkit-run-{run_id}-{safe_kw}-{(run.get('started_at') or 'unknown').replace('T', '-').rstrip('Z')}.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.get("/api/stats")
def stats() -> Dict[str, Any]:
    db = dbmod.get_db()
    return {
        "watches": len(db.list_watches()),
        "watches_active": sum(1 for w in db.list_watches() if w["status"] == "active"),
        "items": db.item_counts(),
        "runs": len(db.list_runs(limit=500)),
        "mode": ebay_client.auth_info()["mode"],
    }


# ------------------------------------------------------------------ static
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


# ------------------------------------------------------------------- start
@app.on_event("startup")
def _startup() -> None:
    scheduler.start()


@app.on_event("shutdown")
def _shutdown() -> None:
    scheduler.stop()
