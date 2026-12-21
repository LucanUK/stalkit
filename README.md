[![Build & publish image](https://github.com/LucanUK/stalkit/actions/workflows/build-image.yml/badge.svg)](https://github.com/LucanUK/stalkit/actions/workflows/build-image.yml)
# StalkIt

A small self-hosted web app that watches eBay for your keywords on a
configurable schedule, records newly found listings, and lets you hide /
exclude items so they never clutter your results again.

Built with FastAPI + SQLite + APScheduler, a single-file HTML/JS frontend,
and packaged with Docker + GitHub Actions.

## Features

- **Watches** — each watch has a keyword, optional min/max price, market
  (US, GB, DE, …), and hidden-keyword filters.
- **Configurable schedule** — hourly, custom interval (≥5 min), daily at a
  time, or weekly on a weekday (all UTC).
- **Duration** — a watch runs for **1 day, 1 week, 1 month, or always**. When
  the duration elapses the watch auto-expires and stops running.
- **New items feed** — every listing the API returns is normalized and stored.
  Items you have not seen before show as `new`.
- **Hide / exclude** — per item:
  - *Hide* — removes it from results (reversible via *Show again*),
  - *Exclude forever* — the item is marked `excluded` and will never be shown
    again, even if eBay returns it in a later search. (A separate `expired`
    status is used for items whose watch's duration has ended.)
- **Hidden keywords** — per watch, add terms like `refurbished` or
  `for parts`; any returned title containing them is filtered automatically
  (and existing items are reclassified immediately). Optionally enable
  **"match description too"** on a watch (issue #5): the Browse *search*
  response contains no description, so this costs one extra per-item detail
  call per run (capped by `DESC_CHECK_MAX`, default 100, to stay within
  rate limits) — off by default.
- **Run history** — every scheduled/manual run is logged with counts and
  errors.
- **eBay Developer API** — uses the [Browse API](https://developer.ebay.com/develop/api/buy/browse_api)
  (`item_summary/search`, the successor to the deprecated Finding API) with the
  OAuth2 **client-credentials grant** — Client ID + Secret are all it takes, no
  eBay sign-in needed. Without credentials the app runs in **mock mode** with
  deterministic demo data so everything can be tried end-to-end.

## Quick start (dev, on this machine)

```bash
cd StalkIt
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # optional; edit to add eBay tokens
uvicorn app.main:app --host 0.0.0.0 --port 8080 --app-dir .
# open http://localhost:8080
```

> The app directory layout is `app/main.py` etc., so run uvicorn from the
> project root (it imports the `app` package).

## Quick start (Docker)

Two ways to get an image:

- **Prebuilt (what everyone else uses):** the GitHub Actions workflow builds
  and pushes the image to **GitHub Container Registry** (GHCR) on every push to
  `main`. You just pull it.
- **Build it yourself:** `docker build -t stalkit .` — no registry needed.

```bash
cd StalkIt
cp .env.example .env        # add your eBay tokens + GHCR_USER here
docker compose up -d
# open http://localhost:8080
```

Data (SQLite DB) lives in the `stalkit-data` volume (container path `/data`),
so it survives updates.

## Deploy on a TrueNAS (or any other) server

StalkIt runs anywhere Docker runs — no build step on the server.

1. **Create a repo** (if you haven't yet) and push the code. GitHub Actions
   then builds the image and pushes it to
   `ghcr.io/<your-username>/stalkit:latest` automatically.
   (Image names are always lowercase — the username part is lowercased
   automatically, e.g. `LucanUK` → `ghcr.io/lucanuk/stalkit`.)

2. On the server, copy the compose file + `.env` to a share path, e.g.
   `/mnt/tank/apps/stalkit/`. In `.env`, set your eBay credentials and:
   `GHCR_USER=<your-github-username>`.

3. **Registry login — only if your repo is private.**
   - **Public repo (default, simplest):** the image is publicly pullable —
     skip this step entirely, no token, nothing to expire.
   - **Private repo:** one-time login with a token that can read the repo's
     packages (fine-grained PAT: Repository access = *this repo*, permission
     **Contents: Read and write** — `Read-only` is often rejected by GHCR):
     ```bash
     echo '<token>' | docker login ghcr.io -u <your-github-username> --password-stdin
     ```
     Stored in `~/.docker/config.json` on the server; re-issue if it expires.

   Either way: `GHCR_USER` in `.env` (used in the image reference) must be the
   **lowercase** form, e.g. `GHCR_USER=lucanuk` for the `LucanUK` account.

4. **Run it:**
   ```bash
   cd /mnt/tank/apps/stalkit
   docker compose up -d
   ```
   Open `http://<server-ip>:8080` (TrueNAS: adjust the firewall/ACL so the
   share is readable, and make sure port 8080 isn't used by another app).

5. **Updates — zero work.** Push a commit → GitHub Actions builds & pushes a
   new image → see "Auto-updates" below for the server to pick it up on its
   own.

### Auto-updates (optional, recommended)

By default the server keeps the image it already has. To make it self-updating,
enable the bundled **Watchtower** container:

```bash
docker compose --profile auto-update up -d
```

Watchtower checks GHCR every 5 minutes; when a new `:latest` appears it pulls
it, recreates the `stalkit` container, and deletes the old image. Data in the
volume is untouched. To stop auto-updating: `docker compose stop watchtower`.

If you'd rather update manually:

```bash
docker compose pull && docker compose up -d
```

### How the CI pipeline works

`.github/workflows/build-image.yml` (runs on every push to `main`):

1. Logs in to GHCR with the workflow's built-in `GITHUB_TOKEN` — **no secrets
   to configure**; the token can only write packages for *this* repo.
2. Builds the Docker image and pushes it as `:latest` **and** a `:sha-<commit>`
   tag (so you can pin to a known-good build if you ever want to).
3. Smoke-tests the image: runs it with `MOCK_API=1` and hits
   `/api/health` before the build counts as green.

## Using the real eBay API

Browse search only needs **client credentials** (no refresh token, no eBay
sign-in). Setup takes one step:

1. Go to [developer.ebay.com](https://developer.ebay.com) → **My Apps** →
   **Create App**.
2. Under **API Access**, enable **Browse API** (the "Buy" API group).
3. Put `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET` in `.env` and restart.

That's it — the app fetches an access token itself via the
`client_credentials` grant with scope `https://api.ebay.com/oauth/api_scope`
(the Browse API 403s without that scope) and refreshes it automatically
before it expires. Search runs on the marketplace from `EBAY_MARKETPLACE`
(per watch it's `X-EBAY-C-MARKETPLACE-ID`, e.g. `EBAY_GB`) and paginates up to
`MAX_PAGES × MAX_PAGE_SIZE` results per run (100 × 20 = up to 2,000, capped at
400 stored; the API allows up to 10,000).

**Optional:** the Settings tab also supports a one-time eBay sign-in that
stores a refresh token. This is *not* required for search — only for other,
user-scoped eBay APIs. If you use it: add your callback URL under **OAuth
Redirect URLs** (e.g. `http://localhost:8080/api/ebay/callback` — it must
match the host/port you browse to), then **Connect eBay** in Settings or paste
a refresh token manually.

The header badge switches from `MOCK DATA` to `eBay API` once credentials are
set.

## API (REST)

| Method | Path | Description |
|---|---|---|
| GET | `/api/health` | liveness + data mode |
| GET | `/api/auth` | token/mode info |
| GET/POST | `/api/watches` | list / create watches |
| GET/PUT/DELETE | `/api/watches/{id}` | read / update / delete |
| POST | `/api/watches/{id}/run` | run a search now (`?dry=true` = preview first page only) |
| GET | `/api/items?watch_id=&status=&q=` | items (`status`: new, hidden, excluded, expired, active, all) |
| GET | `/api/ebay/connect` | start the one-time eBay sign-in (302 to auth.ebay.com) |
| GET | `/api/ebay/callback` | OAuth callback — stores the refresh token |
| POST | `/api/ebay/refresh-token` | `{"token": "..."}` manually store a refresh token |
| POST | `/api/ebay/refresh-token/clear` | remove the stored refresh token |
| POST | `/api/items/{item_id}` | `{"action": "hide" \| "show" \| "exclude"}` |
| POST | `/api/items/bulk` | same actions on many ids |
| GET | `/api/runs?watch_id=` | run history |
| GET | `/api/stats` | counters |

## Notes & limitations

- Schedules and daily/weekly times are interpreted in **UTC**.
- "Exclude forever" and "hide" are enforced by the app's own database —
  hidden items are simply never re-surfaced when eBay returns them again.
- Mock mode generates a deterministic catalog per keyword with a few listings
  appearing/disappearing over time, so the scheduler has new items to find.
- Watchtower (auto-update) needs access to the Docker socket — only enable it
  on a machine you trust with Docker admin rights.
