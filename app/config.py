"""App configuration (env-var driven)."""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """Load BASE_DIR/.env into os.environ (existing vars win, so Docker's
    env_file / explicit exports always take precedence). Minimal parser,
    no external dependency. """
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, val)


_load_dotenv()

DATA_DIR = Path(os.environ.get("WATCHER_DATA_DIR", BASE_DIR / "data"))

# Server
HOST = os.environ.get("WATCHER_HOST", "0.0.0.0")
PORT = int(os.environ.get("WATCHER_PORT", "8080"))

# eBay
EBAY_ENV = os.environ.get("EBAY_ENV", "production").lower()  # production | sandbox
EBAY_BASE_URLS = {
    "production": "https://api.ebay.com",
    "sandbox": "https://api.sandbox.ebay.com",
}
EBAY_AUTH_URLS = {
    "production": "https://auth.ebay.com",
    "sandbox": "https://auth.sandbox.ebay.com",
}
EBAY_BASE_URL = os.environ.get("EBAY_BASE_URL", EBAY_BASE_URLS.get(EBAY_ENV, EBAY_BASE_URLS["production"]))
EBAY_AUTH_URL = os.environ.get("EBAY_AUTH_URL", EBAY_AUTH_URLS.get(EBAY_ENV, EBAY_AUTH_URLS["production"]))

# OAuth redirect_uri. By default it's built from the host the request comes
# in on (e.g. http://localhost:8080). Override EBAY_REDIRECT_URI to use a fixed
# value, or PUBLIC_BASE when behind a reverse proxy with a public host.
EBAY_REDIRECT_URI = os.environ.get("EBAY_REDIRECT_URI", "").rstrip("/")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "").rstrip("/")
EBAY_CLIENT_ID = os.environ.get("EBAY_CLIENT_ID", "").strip()
EBAY_CLIENT_SECRET = os.environ.get("EBAY_CLIENT_SECRET", "").strip()
EBAY_REFRESH_TOKEN = os.environ.get("EBAY_REFRESH_TOKEN", "").strip()
EBAY_MARKETPLACE = os.environ.get("EBAY_MARKETPLACE", "US").strip().upper()

# Fallback used when no OAuth credentials are configured, so the app is usable
# in dev. A refresh token is NOT required: the Finding API also supports the
# client_credentials grant (Client ID + Secret only).
MOCK_API = os.environ.get("MOCK_API", "").strip().lower()
if not MOCK_API:
    MOCK_API = "1" if not (EBAY_CLIENT_ID and EBAY_CLIENT_SECRET) else "0"

# Behavior
MAX_PAGE_SIZE = int(os.environ.get("MAX_PAGE_SIZE", "100"))   # per-request eBay page size
MAX_PAGES = int(os.environ.get("MAX_PAGES", "20"))            # per watch run
# Opt-in "match description too" (issue #5): the Browse *search* response has no
# description, so matching it needs a per-item detail call. This caps how many
# items per run get that extra call (rate-limit safety); beyond it we skip the
# description check for the rest and the run reports that it was capped.
DESC_CHECK_MAX = int(os.environ.get("DESC_CHECK_MAX", "100"))
# Polite delay (seconds) between per-item detail calls.
DESC_CHECK_DELAY = float(os.environ.get("DESC_CHECK_DELAY", "0.05"))
DEFAULT_INTERVAL_MINUTES = int(os.environ.get("DEFAULT_INTERVAL_MINUTES", "60"))

# Which eBay sites to query (defaults to the marketplace in env).
EBAY_MARKETS: tuple[str, ...] = tuple(
    m.strip().upper() for m in os.environ.get("EBAY_MARKETS", EBAY_MARKETPLACE).split(",") if m.strip()
)

# Refresh token is optional (it raises rate limits); client_id + secret suffice.
API_EBAY_READY = bool(EBAY_CLIENT_ID and EBAY_CLIENT_SECRET)
