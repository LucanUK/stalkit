"""eBay Browse API client (real) and a deterministic mock for dev without tokens.

Finding API is deprecated; search now goes through the Browse API:
    GET {base}/buy/browse/v1/item_summary/search

Auth: client_credentials grant with scope
    https://api.ebay.com/oauth/api_scope
(required - a token without the scope gets 403 "Insufficient permissions").
Marketplace is set via the X-EBAY-C-MARKETPLACE-ID header, e.g. EBAY_GB
(bare "GB" is invalid and silently falls back to EBAY_US).

Both clients expose: search_watch(watch, hidden_keywords) -> normalized items,
and is_ready()/auth_info() for the UI.

Auction prices (issue #11): the Browse `item_summary/search` response
*already* carries both prices in one call (verified live) - the top-level
`price` is the buy-it-now price and `currentBidPrice` is the current auction
bid (plus `bidCount` and `itemEndDate`). So auctions are now included in the
search (the filter is FIXED_PRICE|BEST_OFFER|AUCTION) and each normalized item
carries `price` (buy-it-now), `auction_price` (current bid), `bid_count`,
`is_auction` and `item_end_date`. No per-item detail call is needed.

Multi-market watches (issue #10): a watch stores a list of markets (the
`markets` field; a legacy watch's single `region` is treated as a one-element
list). `search_watch` queries each market in turn (its own
X-EBAY-C-MARKETPLACE-ID header + priceCurrency), merges the results and tags
each item with the `item_market` it came from, so one watch can cover several
countries at once.

Sold/ended detection (issue #9): the Browse `item_summary/search` response has
NO per-item status field (verified live - neither the summary nor the item
detail endpoint returns one). A *live* fixed-price listing always carries a
positive buy-it-now price, so a fixed-price listing whose price has dropped to
0.00 is an ended/sold one (the classic "0.00" symptom). Auctions are handled
differently (issue #11): a *pure* auction carries no buy-it-now price at all
(verified live: `price` is absent, only `currentBidPrice` is set), so the
0.00-price signal cannot apply to it - whether it is live or sold. For a pure
auction the reliable signal is `itemEndDate`: it is ended/sold once that date
has passed. A buy-it-now + auction listing keeps a positive buy-it-now price
while the fixed price is still available, so it is judged by that price. Ended
items are flagged in the normalized item and kept out of the user's results by
db.upsert_item (status 'hidden', reason 'ended').
"""
from __future__ import annotations

import base64
import hashlib
import html as _html_mod
import json
import logging
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

from .config import (
    EBAY_AUTH_URL,
    EBAY_BASE_URL,
    EBAY_CLIENT_ID,
    EBAY_CLIENT_SECRET,
    EBAY_MARKETPLACE,
    EBAY_REFRESH_TOKEN,
    MAX_PAGE_SIZE,
    MAX_PAGES,
    MOCK_API,
)
from . import db as dbmod

log = logging.getLogger("ebay")

# OAuth
TOKEN_PATH = "/identity/v1/oauth2/token"            # verified against live eBay
API_SCOPE = "https://api.ebay.com/oauth/api_scope"  # required for Browse API

# Marketplace short code -> X-EBAY-C-MARKETPLACE-ID value (verified live)
MARKET_TO_SITEID = {
    "US": "EBAY_US", "AU": "EBAY_AU", "CA": "EBAY_CA", "DE": "EBAY_DE",
    "ES": "EBAY_ES", "FR": "EBAY_FR", "GB": "EBAY_GB", "IT": "EBAY_IT",
    "NL": "EBAY_NL", "IE": "EBAY_IE", "IN": "EBAY_IN", "MX": "EBAY_MX",
    "PH": "EBAY_PH", "SG": "EBAY_SG", "HK": "EBAY_HK", "AT": "EBAY_AT",
    "BE": "EBAY_BE", "CH": "EBAY_CH", "PL": "EBAY_PL",
}

# Listing currency per market (used by the mock client and the priceCurrency
# filter, which is REQUIRED when the price filter is used)
MARKET_CURRENCY = {
    "US": "USD", "GB": "GBP", "DE": "EUR", "FR": "EUR", "ES": "EUR",
    "IT": "EUR", "NL": "EUR", "IE": "EUR", "AT": "EUR", "BE": "EUR",
    "CH": "CHF", "PL": "PLN", "AU": "AUD", "CA": "CAD",
}

# Markets a watch may be created for (the UI's multi-market picker, issue
# #10). These are the common eBay storefronts; the full MARKET_TO_SITEID map
# above is used to resolve the X-EBAY-C-MARKETPLACE-ID header.
SUPPORTED_MARKETS = ("US", "GB", "DE", "FR", "ES", "IT", "AU", "CA")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_ts() -> float:
    import time

    return time.time()


def _basic_auth() -> str:
    return base64.b64encode(f"{EBAY_CLIENT_ID}:{EBAY_CLIENT_SECRET}".encode()).decode()


# ===================================================================== real
class EbayClient:
    """Browse API client using OAuth2.

    Uses the refresh_token grant when a refresh token is available (from the
    "settings" table captured via the in-app Connect flow, or EBAY_REFRESH_TOKEN
    in .env). Otherwise it uses the client_credentials grant, which is all the
    Browse search needs (Client ID + Secret only, no user sign-in).
    """

    def __init__(self) -> None:
        self._token: Optional[str] = None
        self._token_exp: float = 0.0
        self._client: Optional[httpx.Client] = None

    # ----------------------------------------------------------------- auth
    def _http(self) -> httpx.Client:
        if self._client is None or self._client.is_closed:
            self._client = httpx.Client(timeout=30.0, follow_redirects=True)
        return self._client

    def _token_url(self) -> str:
        return f"{EBAY_BASE_URL}{TOKEN_PATH}"

    def _refresh_token_value(self) -> str:
        """Runtime refresh token: DB (Connect flow) wins, then .env."""
        try:
            val = dbmod.get_db().get_setting("ebay_refresh_token") or ""
        except Exception:
            val = ""
        return val.strip() or EBAY_REFRESH_TOKEN

    def auth_mode(self) -> str:
        return "refresh_token" if self._refresh_token_value() else "client_credentials"

    def _fetch_token(self) -> str:
        mode = self.auth_mode()
        if mode == "refresh_token":
            payload = {
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token_value(),
                "scope": "openid profile email",
            }
        else:
            # The api_scope is required for the Browse API; without it the
            # token is accepted but searches fail with 403.
            payload = {
                "grant_type": "client_credentials",
                "scope": API_SCOPE,
            }
        resp = self._http().post(
            self._token_url(),
            data=payload,
            headers={
                "Authorization": f"Basic {_basic_auth()}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"eBay OAuth token fetch failed ({mode}): HTTP {resp.status_code} "
                f"{resp.text[:300]}"
            )
        data = resp.json()
        self._token = data["access_token"]
        self._token_exp = _now_ts() + float(data.get("expires_in", 3600)) - 60
        log.info("eBay access token fetched (%s)", mode)
        return self._token

    def _ensure_token(self) -> str:
        if not self._token or _now_ts() >= self._token_exp:
            self._fetch_token()
        return self._token  # type: ignore[return-value]

    def exchange_auth_code(self, code: str, redirect_uri: str) -> Dict[str, Any]:
        """Exchange an OAuth authorization code for tokens; persist the
        refresh token in the settings table if one is returned."""
        resp = self._http().post(
            self._token_url(),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
            },
            headers={
                "Authorization": f"Basic {_basic_auth()}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"eBay OAuth code exchange failed: HTTP {resp.status_code} {resp.text[:300]}"
            )
        data = resp.json()
        if data.get("refresh_token"):
            dbmod.get_db().set_setting("ebay_refresh_token", data["refresh_token"])
        self._token = data.get("access_token")
        self._token_exp = _now_ts() + float(data.get("expires_in", 3600)) - 60
        log.info("eBay OAuth code exchanged, refresh_token stored: %s", bool(data.get("refresh_token")))
        return data

    # --------------------------------------------------------------- search
    def search_watch(
        self,
        watch: Dict[str, Any],
        hidden_keywords: List[str],
        dry_run: bool = False,
    ) -> List[Dict[str, Any]]:
        """Search every market the watch covers and merge the results.

        Multi-market (issue #10): `watch["markets"]` is the list of market
        codes (a legacy watch has just its single `region`). Each market is
        queried with its own X-EBAY-C-MARKETPLACE-ID header + priceCurrency
        and its items are tagged with `item_market`, so one watch can cover
        several countries at once. A per-market failure is logged and skipped
        so one bad market doesn't sink the whole run; if every market fails
        the last error is re-raised.
        """
        from .db import watch_markets

        keyword = watch["keyword"].strip()
        markets = watch_markets(watch)
        items: List[Dict[str, Any]] = []
        seen: set[str] = set()
        last_error: Optional[Exception] = None

        for market in markets:
            try:
                page_items = self._search_market(watch, market, keyword, hidden_keywords, dry_run)
            except Exception as e:  # noqa: BLE001
                last_error = e
                log.warning("watch %s: market %s search failed: %s", watch["id"], market, e)
                continue
            for norm in page_items:
                if norm["item_id"] in seen:
                    continue
                seen.add(norm["item_id"])
                norm["item_market"] = market
                items.append(norm)

        if not markets:
            return []
        if not items and last_error is not None:
            raise last_error

        if len(items) > 400:  # keep best-match ordering, cap what we store
            items = items[:400]
        return items

    def _search_market(
        self,
        watch: Dict[str, Any],
        market: str,
        keyword: str,
        hidden_keywords: List[str],
        dry_run: bool,
    ) -> List[Dict[str, Any]]:
        """Run the Browse search for a single market and return normalized
        items (title/price filtered). `market` is a short code such as 'GB'.
        """
        region = (market or watch.get("region") or EBAY_MARKETPLACE).upper()
        site = MARKET_TO_SITEID.get(region, "EBAY_US")
        currency = MARKET_CURRENCY.get(region, "USD")

        params: Dict[str, Any] = {"q": keyword, "limit": MAX_PAGE_SIZE}
        flt = _browse_filters(watch, currency)
        if flt:
            params["filter"] = flt

        items: List[Dict[str, Any]] = []
        seen: set[str] = set()
        offset = 0
        for page in range(MAX_PAGES):
            params["offset"] = offset
            resp = self._http().get(
                f"{EBAY_BASE_URL}/buy/browse/v1/item_summary/search",
                params=params,
                headers={
                    "Authorization": f"Bearer {self._ensure_token()}",
                    "Accept": "application/json",
                    "X-EBAY-C-MARKETPLACE-ID": site,
                },
            )
            if resp.status_code != 200:
                raise RuntimeError(f"eBay Browse API ({region}) {resp.status_code}: {resp.text[:300]}")
            data = resp.json()

            page_items = data.get("itemSummaries", [])
            for raw in page_items:
                norm = _normalize_item(raw, watch["id"])
                if not norm or norm["item_id"] in seen:
                    continue
                if _kw_hidden(norm["title"], hidden_keywords):
                    continue
                if not _in_price_range(norm["price"], watch):
                    continue
                seen.add(norm["item_id"])
                items.append(norm)

            total = int(data.get("total", 0))
            offset += len(page_items)
            if offset >= total or not page_items or offset >= MAX_PAGES * MAX_PAGE_SIZE:
                break
            if dry_run:
                # Only fetch the first page for "test now"
                break

        return items

    def get_description(
        self, watch: Dict[str, Any], browse_item_id: Optional[str],
        dry_run: bool = False, market: Optional[str] = None,
    ) -> Optional[str]:
        """Item description via the per-item detail endpoint (the search
        response has none). Only works with the opaque Browse itemId
        (v1|...). Returns None on any failure or when not yet implemented.

        `market` is the market the item was found in (issue #10); it falls
        back to the watch's region for single-market watches.
        """
        if not browse_item_id:
            return None
        region = (market or watch.get("region") or EBAY_MARKETPLACE).upper()
        site = MARKET_TO_SITEID.get(region, "EBAY_US")
        resp = self._http().get(
            f"{EBAY_BASE_URL}/buy/browse/v1/item/{browse_item_id}",
            headers={
                "Authorization": f"Bearer {self._ensure_token()}",
                "Accept": "application/json",
                "X-EBAY-C-MARKETPLACE-ID": site,
            },
        )
        if resp.status_code != 200:
            log.warning("item detail %s -> HTTP %s", browse_item_id, resp.status_code)
            return None
        try:
            d = resp.json()
            text = (d.get("description") or d.get("shortDescription") or "").strip()
            return _visible_text(text) or None
        except (ValueError, AttributeError) as e:  # noqa: BLE001
            log.warning("item detail %s unparsable: %s", browse_item_id, e)
            return None


# ===================================================================== mock
class MockEbayClient:
    """Deterministic fake catalog so the app works end-to-end without tokens.

    A pseudo-random set of "listings" is generated from the keyword seed, and a
    few new ones appear over time, so the scheduler has something to discover.
    """

    def __init__(self) -> None:
        self._counter = 0

    def _seeded(self, seed: str) -> random.Random:
        return random.Random(hashlib.md5(seed.strip().lower().encode()).hexdigest())

    @staticmethod
    def _item_id(keyword: str, region: str, i: int) -> str:
        # Per-market id: the same product listed on GB and US is two different
        # listings (two item ids), like the real API.
        return f"MOCK-{hashlib.md5(f'{keyword}|{region}|{i}'.encode()).hexdigest()[:10]}"

    def _catalog(self, keyword: str, region: str = "US") -> List[Dict[str, Any]]:
        # Seeded by keyword + market so each market has its own (deterministic)
        # catalog, mirroring multi-market watches (issue #10).
        region = (region or "US").upper()
        rng = self._seeded(f"{keyword}|{region}")
        n = rng.randint(12, 30)
        currency = MARKET_CURRENCY.get((region or "US").upper(), "USD")
        places = {
            "GB": ["Manchester, UK", "Leeds, UK", "Bristol, UK", "Glasgow, UK", "Nottingham, UK"],
            "US": ["San Jose, CA, USA", "Austin, TX, USA", "Denver, CO, USA", "Portland, OR, USA", "Chicago, IL, USA"],
        }.get((region or "US").upper(), ["Berlin, DE", "Munich, DE", "Hamburg, DE", "Cologne, DE", "Frankfurt, DE"])
        adjectives = ["Vintage", "New", "Refurbished", "Rare", "Pro", "OEM", "Limited", "Authentic", "Gaming", "Classic"]
        nouns = ["Edition", "Model", "Series", "Pro", "X", "Max", "Lite", "Ultra", "Bundle", "Kit"]
        brands = ["Acme", "Volt", "Nimbus", "Orbit", "Pulse", "Zenith", "Atlas", "Nova"]
        conds = ["New", "Open box", "Refurbished", "Pre-owned - Excellent", "Pre-owned - Good"]
        sels = ["techdeals_hub", "gadget_guru", "mega_seller_2000", "bay_bargains", "quality_used_shop"]

        items = []
        for i in range(n):
            brand = rng.choice(brands)
            adj = rng.choice(adjectives)
            noun = rng.choice(nouns)
            # ~30% of titles include words a user might want to exclude
            junk = " (NO BOX / NOT WORKING / FOR PARTS)" if rng.random() < 0.3 else ""
            price = round(rng.uniform(8, 400), 2)
            # ~25% of the catalog is auction listings (issue #11). As with the
            # real Browse API, some are *pure* auctions with no buy-it-now
            # price at all (verified live: `price` absent, only
            # `currentBidPrice` set); the rest are buy-it-now + auction with a
            # positive buy-it-now price and a lower current bid.
            is_auction = rng.random() < 0.25
            if is_auction:
                pure_auction = rng.random() < 0.5
                bid = round(price * rng.uniform(0.3, 0.85), 2)
                bid_count = rng.randint(0, 12)
                item_end_date = (
                    datetime.now(timezone.utc) + timedelta(days=rng.randint(1, 7))
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
                # A pure auction carries no buy-it-now price (None), mirroring
                # the live API so the ended-detection path (issue #9/#11) is
                # exercised rather than always seeing a positive price.
                auction_price = bid
                if pure_auction:
                    price = None
            else:
                auction_price, bid_count, item_end_date = None, 0, None
            items.append(
                {
                    "item_id": self._item_id(keyword, region, i),
                    # Opaque Browse API itemId form (v1|<numeric>|<revision>), as
                    # returned by the real API and needed for detail lookups.
                    "browse_item_id": f"v1|{10**11 + i * 7 + rng.randint(0, 6)}|{i}",
                    "title": f"{brand} {adj} {keyword.title()} {noun}{junk}",
                    # Mirrors the real API: the *search* response carries no
                    # description - it only exists via the per-item detail call
                    # (get_description), so description matching is opt-in there.
                    "description": f"{brand} {adj} {keyword.title()} {noun}. Ships in 1-2 days. {junk.strip(' ()') if junk else 'Genuine article.'}",
                    "price": price,
                    # issue #11: the search response carries BOTH prices - the
                    # buy-it-now price above and, for auctions, the current bid.
                    "is_auction": is_auction,
                    "auction_price": auction_price,
                    "bid_count": bid_count,
                    "item_end_date": item_end_date,
                    "ended": False,
                    "currency": currency,
                    # Local placeholder (served by the app) so images show even
                    # without internet access or valid eBay tokens.
                    "image_url": "/static/placeholder.svg",
                    "item_url": f"https://www.ebay.com/itm/{10**11 + i * 7 + rng.randint(0, 6)}",
                    "condition": rng.choice(conds),
                    "shipping_cost": 0.0 if rng.random() < 0.4 else round(rng.uniform(3, 15), 2),
                    "shipping_free": rng.random() < 0.4,
                    "location": rng.choice(places),
                    "seller_name": rng.choice(sels),
                    "seller_rating": round(rng.uniform(95, 99.9), 1),
                    "best_offer": rng.random() < 0.25,
                    "listings_count": 1,
                    "watch_id": "",
                    "first_seen_at": "",
                    "last_seen_at": "",
                }
            )
        return items

    def _appearances(self, keyword: str) -> set:
        """Which catalog indices are currently 'listed' (changes over time)."""
        day = datetime.now(timezone.utc).day
        hour = datetime.now(timezone.utc).hour
        rng = random.Random(f"{keyword}|{day}|{hour}")
        return set(range(0)) | {i for i in range(60) if rng.random() < 0.55}

    def search_watch(
        self,
        watch: Dict[str, Any],
        hidden_keywords: List[str],
        dry_run: bool = False,
    ) -> List[Dict[str, Any]]:
        """Mock multi-market search (issue #10): queries each market the watch
        covers (its own seeded catalog) and tags each item with item_market,
        exactly like the real client."""
        from .db import watch_markets

        lo, hi = watch.get("min_price"), watch.get("max_price")
        items: List[Dict[str, Any]] = []
        seen: set = set()
        for market in watch_markets(watch):
            catalog = self._catalog(watch["keyword"], market)
            visible = self._appearances(watch["keyword"])
            for i, it in enumerate(catalog):
                if i not in visible:
                    continue
                if _kw_hidden(it["title"], hidden_keywords):
                    continue
                # A pure auction has no buy-it-now price (None); judge its
                # price filter by the current bid instead (issue #11).
                p = it["price"] if it["price"] is not None else it.get("auction_price")
                if (lo is not None and p is not None and p < lo) or (hi is not None and p is not None and p > hi):
                    continue  # honour the price filter, like the real API would
                if it["item_id"] in seen:
                    continue
                seen.add(it["item_id"])
                it = dict(it)
                it["first_seen_at"] = _now_iso()
                it["last_seen_at"] = _now_iso()
                it["item_market"] = market
                items.append(it)
            if dry_run and len(items) >= 15:
                break
        return items

    def get_description(
        self, watch: Dict[str, Any], browse_item_id: Optional[str],
        dry_run: bool = False, market: Optional[str] = None,
    ) -> Optional[str]:
        """Mock stand-in for the per-item detail call: returns the description
        generated alongside the catalog item (the search response itself has
        none, mirroring the real API). `market` (issue #10) restricts the
        lookup to the market the item was found in; without it, all of the
        watch's markets are tried."""
        if not browse_item_id:
            return None
        m = re.fullmatch(r"v1\|(\d+)\|(\d+)", browse_item_id)
        if not m:
            return None
        from .db import watch_markets

        keyword = watch["keyword"].strip()
        markets = [market] if market else watch_markets(watch)
        for mk in markets:
            for it in self._catalog(keyword, mk):
                if it.get("browse_item_id") == browse_item_id:
                    return _visible_text(it.get("description")) or None
        return None


# ==================================================================== shared
def _kw_hidden(title: str, keywords: List[str]) -> bool:
    t = (title or "").lower()
    return any(k.lower() in t for k in keywords if k and k.strip())


def _desc_hidden(text: Optional[str], keywords: List[str]) -> bool:
    """Hidden-keyword check against free text (e.g. an item description)."""
    return _kw_hidden(text, keywords)


def _visible_text(text: Optional[str]) -> str:
    """Strip HTML markup so hidden keywords match the *visible* description
    text, not tag/attribute soup (eBay descriptions are HTML)."""
    if not text:
        return ""
    return _html_mod.unescape(re.sub(r"<[^>]+>", " ", text))


def _is_ended(price: Optional[float]) -> bool:
    """True when a *fixed-price* listing has sold and its price hit 0.00.

    The Browse search response carries no per-item status field (verified
    live - neither the summary nor the item detail returns one), so for
    fixed-price listings the price is the reliable signal: a *live* listing
    always carries a positive price, whereas one that has already been sold is
    returned with a 0.00 price (the 'sold items still showing' bug, issue #9).
    A missing price is not treated as ended so a partial response can't nuke a
    watch's results. The one accepted trade-off is a genuinely free (0.00)
    buy-it-now listing, which is rare and is flagged as sold - a small price
    for keeping sold items out of results.

    Note (issue #11): do NOT use this for auctions. A pure auction has no
    buy-it-now price at all (verified live: `price` is absent, only
    `currentBidPrice` is set), so a missing price would be misread as 'sold'
    and every live pure auction hidden. Use `_ended_from_summary` instead,
    which routes auctions to `_is_auction_ended` (itemEndDate-based).
    """
    return price is not None and float(price) <= 0.0


def _parse_end_date(value: Any) -> Optional[datetime]:
    """Parse an eBay ISO-8601 date (e.g. '2026-12-29T19:00:00.000Z') into an
    aware UTC datetime, or None when missing/unparseable."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _is_auction_ended(item_end_date: Any) -> bool:
    """Ended/sold signal for a *pure* auction (no buy-it-now price).

    A pure auction carries no buy-it-now price at all - verified live: the
    Browse summary has `price` absent and only `currentBidPrice` - so the
    0.00-price test cannot tell a live one from a sold one (both look
    'free'). `itemEndDate` is the reliable signal instead: once it has passed
    the auction is over. An unknown/missing end date is NOT treated as ended,
    so a partial response can't hide a live auction.
    """
    end = _parse_end_date(item_end_date)
    return end is not None and end < datetime.now(timezone.utc)


def _ended_from_summary(is_auction: bool, price: Optional[float], item_end_date: Any) -> bool:
    """Ended/sold verdict for a normalized listing (issue #9, auction-aware #11).

    * Fixed-price (incl. buy-it-now + auction while its price is still
      available): sold when the buy-it-now price dropped to 0.00.
    * Pure auction (no buy-it-now price): the 0.00 signal is meaningless, so
      the verdict comes from `itemEndDate` having passed.
    """
    if is_auction and price is None:
        return _is_auction_ended(item_end_date)
    return _is_ended(price)


def _in_price_range(price: Optional[float], watch: Dict[str, Any]) -> bool:
    """Client-side price check (safety net on top of the API filter)."""
    if price is None:
        return True
    lo, hi = watch.get("min_price"), watch.get("max_price")
    if lo is not None and price < float(lo):
        return False
    if hi is not None and price > float(hi):
        return False
    return True


def _browse_filters(watch: Dict[str, Any], currency: str) -> str:
    """Build the Browse API `filter` query value (string syntax).

    Verified against live eBay:
      price:[10..100],priceCurrency:GBP   (priceCurrency is REQUIRED with price)
      conditions:{NEW|USED}
      buyingOptions:{FIXED_PRICE|BEST_OFFER|AUCTION}
    Filters are comma-separated in one string.
    """
    parts: List[str] = []
    lo, hi = watch.get("min_price"), watch.get("max_price")
    lo = _num(lo)
    hi = _num(hi)
    if lo is not None and hi is not None:
        parts.append(f"price:[{lo}..{hi}],priceCurrency:{currency}")
    elif lo is not None:
        parts.append(f"price:[{lo}],priceCurrency:{currency}")
    elif hi is not None:
        parts.append(f"price:[..{hi}],priceCurrency:{currency}")
    # Include Buy-It-Now, Best-Offer and Auction listings (the Browse default
    # is FIXED_PRICE only). Auctions are included (issue #11) so their current
    # bid can be shown alongside the buy-it-now price.
    parts.append("buyingOptions:{FIXED_PRICE|BEST_OFFER|AUCTION}")
    return ",".join(parts)


def _num(v: Any) -> Optional[str]:
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return str(int(f)) if f == int(f) else str(f)


def _normalize_item(raw: Dict[str, Any], watch_id: str) -> Optional[Dict[str, Any]]:
    """Browse API itemSummary -> app item shape.

    Carries both prices when the listing is an auction (issue #11): `price`
    is the buy-it-now price and `auction_price` is the current bid from
    `currentBidPrice` (both verified present in the live search response).
    """
    iid = raw.get("legacyItemId") or raw.get("itemId")
    if not iid:
        return None

    buying = raw.get("buyingOptions") or []
    is_auction = "AUCTION" in buying

    price = raw.get("price", {}) or {}
    # Keep the RAW buy-it-now value: None when the summary carries no price
    # (a pure auction, issue #11 - verified live `price` is absent), 0.0 only
    # when it explicitly says 0.00 (a sold fixed-price listing).
    raw_price: Optional[float] = None
    pv = price.get("value")
    if pv not in (None, ""):
        try:
            raw_price = float(pv)
        except (TypeError, ValueError):
            raw_price = None
    # Stored/displayed buy-it-now price. A *pure* auction has no buy-it-now
    # price at all (verified live), so keep it None (the UI shows "—" and CSV
    # leaves the cell empty) instead of a misleading £0.00; a fixed-price
    # listing that sold shows 0.00, which is its real (sold) price.
    if is_auction and raw_price is None:
        price_val = None
    else:
        price_val = raw_price if raw_price is not None else 0.0
    # Current auction bid (issue #11): only present on auction listings.
    bid = raw.get("currentBidPrice") or {}
    try:
        auction_price: Optional[float] = float(bid.get("value")) if is_auction and bid.get("value") not in (None, "") else None
    except (TypeError, ValueError):
        auction_price = None
    try:
        bid_count = int(raw.get("bidCount") or 0) if is_auction else 0
    except (TypeError, ValueError):
        bid_count = 0
    item_end_date = raw.get("itemEndDate") or None

    # Prefer the larger image when available
    img = (raw.get("image") or {}).get("imageUrl", "")
    thumbs = raw.get("thumbnailImages") or []
    if thumbs and thumbs[0].get("imageUrl"):
        img = thumbs[0]["imageUrl"]

    ship_cost = 0.0
    options = raw.get("shippingOptions") or []
    if options:
        try:
            ship_cost = float((options[0].get("shippingCost") or {}).get("value") or 0)
        except (TypeError, ValueError):
            ship_cost = 0.0

    loc = raw.get("itemLocation") or {}
    country = loc.get("country", "")
    postal = loc.get("postalCode", "")
    location = f"{country} ({postal})" if postal else country

    seller = raw.get("seller") or {}
    rating = seller.get("feedbackPercentage")
    try:
        rating = float(rating) if rating not in (None, "") else None
    except (TypeError, ValueError):
        rating = None

    return {
        "item_id": str(iid),
        # The Browse API detail endpoint (/item/{itemId}) only accepts this
        # opaque itemId form, not the legacy numeric id.
        "browse_item_id": raw.get("itemId") or None,
        "title": raw.get("title", ""),
        # Buy-it-now price (issue #11: kept separate from the auction bid so
        # both can be displayed and sorted independently).
        "price": price_val,
        # issue #11: current auction bid (None for non-auction listings).
        "is_auction": is_auction,
        "auction_price": auction_price,
        "bid_count": bid_count,
        "item_end_date": item_end_date,
        "currency": price.get("currency", ""),
        "image_url": img,
        "item_url": raw.get("itemWebUrl", ""),
        "condition": raw.get("condition", ""),
        "shipping_cost": ship_cost,
        "shipping_free": ship_cost == 0.0,
        "location": location,
        "seller_name": seller.get("username", ""),
        "seller_rating": rating,
        "best_offer": "BEST_OFFER" in buying,
        # Sold/ended flag (issue #9, auction-aware #11): the Browse response
        # has no per-item status. A fixed-price listing that sold shows a
        # 0.00 buy-it-now price; a *pure* auction never has one (live or
        # sold), so for those the itemEndDate decides (see
        # _ended_from_summary). db.upsert_item keeps ended items out of the
        # user's results.
        "ended": _ended_from_summary(is_auction, raw_price, item_end_date),
        "listings_count": 1,
        "watch_id": watch_id,
        "first_seen_at": _now_iso(),
        "last_seen_at": _now_iso(),
    }


# ==================================================================== pick
_client: Optional[Any] = None


def _refresh_token_runtime() -> str:
    """Refresh token available right now: settings table, then .env."""
    try:
        val = dbmod.get_db().get_setting("ebay_refresh_token") or ""
    except Exception:
        val = ""
    return (val.strip() or EBAY_REFRESH_TOKEN)


def get_client():
    """Returns the real client when credentials are configured, else the mock."""
    global _client
    if _client is None:
        if MOCK_API == "1" or not (EBAY_CLIENT_ID and EBAY_CLIENT_SECRET):
            _client = MockEbayClient()
            log.warning("eBay credentials not configured - using MOCK data source")
        else:
            _client = EbayClient()
            log.info("eBay Browse API client ready (auth: %s, env: %s)", _client.auth_mode(), EBAY_BASE_URL)
    return _client


def reset_client() -> None:
    """Drop the cached client so a newly-added token is picked up."""
    global _client
    _client = None


def auth_info() -> Dict[str, Any]:
    real = not isinstance(get_client(), MockEbayClient)
    token = _refresh_token_runtime()
    return {
        "mode": "ebay" if real else "mock",
        "env": EBAY_BASE_URL,
        "marketplace": EBAY_MARKETPLACE,
        "auth_mode": "refresh_token" if token else (f"client_credentials ({API_SCOPE})" if real else "none"),
        "client_id_set": bool(EBAY_CLIENT_ID),
        "client_secret_set": bool(EBAY_CLIENT_SECRET),
        "refresh_token_set": bool(token),
        "auth_url": EBAY_AUTH_URL,
    }
