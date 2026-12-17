# 3% Strategy — SPX Options Chain Viewer

A live SPX options chain viewer with a weekly credit-spread strategy panel. One server
runs all of it: the data feed, the database, the team login and the page.

## Architecture

```
┌──────────────────────────── Ubuntu server ─────────────────────────────┐
│ Docker: IB Gateway      systemd: ibkr_to_firebase.py    Docker: PocketBase │
│   (gnzsnz/ib-gateway) ──▶ (ib_async streaming,     ──▶  database, login,   │
│    socket :4001            flush ~5 s)                  live updates, page │
└────────────────────────────────────────────────────────────┬───────────┘
                                                  Cloudflare tunnel │
                                                                    ▼
                                                        index.html in the browser
```

[PocketBase](https://pocketbase.io) is one container with an SQLite database. It replaced
Firebase (Firestore + Authentication); see [Moving off Firebase](#moving-off-firebase) for
what is left of that. The economic calendar is a file in the repo, updated weekly:
`fetch_calendar.py -> data/calendar.json` (CPI/FOMC/NFP).

**Why IBKR?** The strategy needs **real-time** SPX option quotes and
**Greeks (delta, IV)**. Tradier delays SPX *index* data ~15 minutes unless you hold
the right entitlement, so the feed was migrated to **Interactive Brokers**, which
delivers real-time data over the TWS API given a funded account, the OPRA option
subscription and a signed Market Data API Acknowledgement.

The document schema and write layer live in [`store.py`](store.py); both the IBKR
fetcher and the (kept-as-fallback) Tradier script import it, so the documents are
identical whichever feed produced them — the frontend never changes.

## WEM (Weekly Expected Move)

Computed per expiration, **asymmetric** to capture skew:

- **High side** uses the IV of the **call** whose delta is closest to **+0.15**.
- **Low side** uses the IV of the **put** whose delta is closest to **−0.15**.

```
WEM High = Spot × (IV_call@Δ0.15 / 100) × √(DTE/252)   → Upper = Spot + WEM High
WEM Low  = Spot × (IV_put@Δ0.15  / 100) × √(DTE/252)   → Lower = Spot − WEM Low
```

IV is the option's model implied volatility (IBKR `modelGreeks.impliedVol`, stored
as a percentage in the `iv` field).

## GEX (Gamma Exposure)

`gex_service.py` estimates how market makers' hedging will push SPX around, and
writes the result as the live document `gex`. For each strike, in USD per 1% index move:

```
GEX = (call OI − put OI) × gamma × 100 × Spot² × 1%
```

| Level | Definition |
|---|---|
| **Net GEX** | Sum over all strikes. Positive: hedging dampens moves. Negative: it amplifies them |
| **Gamma Flip** | The index level where net GEX turns from negative to positive |
| **Call Wall** | Strike at or above spot with the most call GEX (resistance) |
| **Put Wall** | Strike at or below spot with the most put GEX (support) |

It covers every SPX/SPXW expiration within 45 days and every strike within ±15% of spot,
not just the weekly chain shown on the page: GEX comes from the whole market's positions,
and the monthly expirations hold much of the open interest.

- **Open interest** updates once a day, so it's read once per session: from 08:00 ET the
  service rotates ~80 market-data lines through the 10k+ contracts. If that's interrupted
  it resumes from `gex_cache.json`, using only the ~6 lines the live feed leaves free.
- **Gamma** is recomputed from each contract's IV every minute against the live index.
  IV is the value read during the sweep, so a large volatility move later in the day makes
  the levels less exact until the next morning.
- **Walls** are set about a minute after the open, once the index shows today's price rather
  than yesterday's close. They then stand for the day, so you can see when price breaks
  through one. They are placed the way Barchart does it.
- **Compared with Barchart** (2026-12-14, after the close): same open interest, same walls
  and the same negative regime. Its gamma flip was 8438 against about 7400 here; theirs
  uses four expirations and an unpublished method, so expect the flip to differ.
- **Sign convention:** dealers are assumed long calls and short puts. Open interest
  doesn't show who sold, so treat GEX as an estimate.

On the page:

- **GEX card:** the regime, the flip and the walls with their distance from spot, call and
  put gamma per strike (bars) and net GEX as if SPX traded at each price (line).
- **Go/No-Go:** green when spot is at least 0.25% above the flip, yellow at or below it,
  red when it is below both the flip and the Put Wall.
- **Scanner:** the spread whose short strike sits on a wall is marked in purple.
- **Trade Setup Summary:** shows the GEX levels and warns when a short strike is inside a
  wall, that is between the wall and spot.

All clock times on the page are Swedish time (CET/CEST), 24-hour.

## File structure

```
index.html                  Frontend (single file, live data from PocketBase)
vendor/                     PocketBase's browser client (pinned copy from npm)
pocketbase/                 Container: pinned release, schema + access rules, web server rules
pb_admin.py                 Set up PocketBase, manage team accounts
store.py                    Shared: canonical options schema + storage (PocketBase, Firestore)
ibkr_to_firebase.py         PRIMARY server script: IBKR streaming -> Firestore
gex_service.py              GEX server script: daily OI sweep + live levels
gex.py                      GEX maths (pure functions)
gex-fetcher.service         systemd unit for the GEX service
test_gex.py                 GEX maths + sweep tests
ibkr_probe.py               Pre-flight: confirm real-time data before deploying
requirements-ibkr.txt       Deps for the IBKR scripts (ib_async, firebase-admin)
docker-compose.yml          IB Gateway (headless) via gnzsnz/ib-gateway
.env.example                Gateway secrets template -> copy to .env
ibkr-fetcher.service        systemd unit for the fetcher
ibkr-fetcher.env.example    Fetcher env template -> copy to ibkr-fetcher.env
test_store.py               Storage tests
test_schema.py              Schema/transform tests (IBKR output == Tradier output)
test_strikes.py             Strike-choice tests (lines go to the $10-wide spreads we sell)
tradier_to_firebase.py      FALLBACK server script: Tradier chains+Greeks -> Firestore
requirements-tradier.txt    Deps for the Tradier fallback (requests, firebase-admin)
fetch_calendar.py           Economic calendar -> data/calendar.json (GitHub Actions)
requirements.txt            Deps for fetch_calendar.py (beautifulsoup4, requests)
data/calendar.json          CPI/FOMC/NFP events
.github/workflows/update-calendar.yml   Updates the calendar weekly
```

## Team access

The page shows nothing until you sign in, and PocketBase refuses to send data without a
valid sign-in. Nobody can register; accounts are managed on the server:

```bash
./venv/bin/python pb_admin.py list
./venv/bin/python pb_admin.py add someone@example.com        # asks for a password
./venv/bin/python pb_admin.py password someone@example.com   # change it
./venv/bin/python pb_admin.py remove someone@example.com
```

Ten sign-in attempts per minute are allowed from one address. PocketBase's admin page
works only from the server itself: forward the port with
`ssh -L 8090:127.0.0.1:8090 <server>` (use `PB_PORT` if you changed it), open
<http://127.0.0.1:8090/_/> and sign in with the admin account in `pocketbase.env`.

## Setup

### 1. PocketBase

```bash
./venv/bin/pip install -r requirements-ibkr.txt
./venv/bin/python pb_admin.py setup
```

This writes `pocketbase.env` (generated secrets, git-ignored), starts the container and
creates the account the data services write with. Then set in `.env`:

- `SITE_DIR` — the folder with the page. Only the files the page needs are served from it.
- `PB_PORT` — the local port the Cloudflare tunnel points at (default 8090).

The database is the `pb_data/` folder. Live data refills itself within seconds; the
accounts are what's worth backing up.

To upgrade, change `PB_VERSION` and `PB_SHA256` in `pocketbase/Dockerfile` and run
`docker compose up -d --build pocketbase`. Releases are published at
[ganigeorgiev.com/pocketbase](https://ganigeorgiev.com/pocketbase/pocketbase), no longer
on GitHub. PocketBase is pre-1.0, so read its changelog first.

### 2. IBKR market-data prerequisites

On your IBKR **live** account (real-time entitlements don't apply to paper):

- Fund the account (IBKR requires ≈ $500 of equity to enable market-data subs).
- Subscribe to **OPRA** (US options) under User Settings → Market Data Subscriptions.
- Sign the **Market Data API Acknowledgement** (without it, API data requests error).
- SPX is an *index*: the real-time **index value** (spot) may need a separate index
  subscription (e.g. Cboe/S&P indices). If you skip it, the fetcher derives spot from
  option mids via put-call parity. The pre-flight probe (next step) tells you which.

### 3. Pre-flight probe (do this first)

Before wiring everything up, confirm the data is actually real-time. With the gateway
running (step 4) and the venv installed:

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements-ibkr.txt
./venv/bin/python ibkr_probe.py            # live gateway on :4001
```

It prints each instrument's `marketDataType` — **1 = real-time**, **3 = delayed**.
The verdict lines tell you whether SPX options and the SPX index are live. If the
index is delayed, either add the index subscription or rely on parity (the fetcher
handles both). Delete `ibkr_probe.py` once you're satisfied.

### 4. IB Gateway (Docker, headless)

The TWS API needs a logged-in gateway to connect to. `gnzsnz/ib-gateway` bundles
IB Gateway + IBC + Xvfb and manages the daily auto-restart and 2FA timeout flow.

```bash
cp .env.example .env          # fill in TWS_USERID / TWS_PASSWORD (live), TIME_ZONE
docker compose up -d
docker compose logs -f        # watch the login; approve the IBKR Mobile 2FA push
```

- API is bound to `127.0.0.1:4001` (live) — only reachable from this box.
- With 2FA, the nightly `AUTO_RESTART_TIME` reuses the session; you re-approve the
  push roughly **weekly**. For the first login or troubleshooting, connect a VNC
  viewer to `127.0.0.1:5900`.
- `READ_ONLY_API=yes` blocks order placement over the API — we only read data.

### 5. The fetcher (systemd, always on)

```bash
cp ibkr-fetcher.env.example ibkr-fetcher.env   # set GOOGLE_APPLICATION_CREDENTIALS, scope
# edit ibkr-fetcher.service: User=, WorkingDirectory=, ExecStart=, EnvironmentFile= paths
sudo cp ibkr-fetcher.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ibkr-fetcher
journalctl -u ibkr-fetcher -f
```

The service connects once, holds a small set of streaming subscriptions (kept under
the free 100 market-data-line limit via `IBKR_WEEKS` / `IBKR_BAND_POINTS` /
`IBKR_MAX_LINES`). Lines go to the strikes that form the **$10-wide spreads** we
sell: first every spread with a mid credit of about $0.35-0.90 on both sides, then the
Δ0.15 strikes WEM is built from and the way in to a credit of $2.00 (so a chosen spread
stays priced until its 3x stop), then further OTM to ~`IBKR_DELTA_FLOOR` |delta|. Strikes
nearer the money get what is left, so the chain table has a gap around spot. Strikes that
have no line yet are placed by estimating their delta and credit from the ones that do.
The page remembers the last price of every spread and shows its age, counting up. A spread
missing from an update stays in the scanner for 2 minutes, greyed, and a selected one stays
in the summary with the time of its last price.
Data streams in continuously; it flushes a Firestore
snapshot every `PUBLISH_INTERVAL` seconds (default 5 — the frontend gets it live via
`onSnapshot`). Writing only during US index-options hours (09:30–16:15 ET) keeps this
within the free Firestore tier (~14.6k writes/day < 20k); below ~3s enable Blaze. It
skips writes outside market hours unless `IGNORE_MARKET_HOURS=1`. **Remove the old
Tradier cron line** when you cut over.

Debug a single cycle without the loop:

```bash
IGNORE_MARKET_HOURS=1 ./venv/bin/python ibkr_to_firebase.py --once
```

#### The GEX service

Runs next to the fetcher, with its own systemd unit and API client id but the same env
file and gateway:

```bash
./venv/bin/pip install -r requirements-ibkr.txt
# edit gex-fetcher.service: User= and the paths
sudo cp gex-fetcher.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now gex-fetcher
```

To sweep once and print the levels without writing anything (stop the service first,
or give the dry run its own client id and cache):

```bash
GEX_CLIENT_ID=23 GEX_CACHE=/tmp/gex_cache.json ./venv/bin/python gex_service.py --dry-run
```

#### Weekly Sunday re-authentication

IBKR invalidates the gateway's session token every **Sunday ~01:00 ET** (≈07:00
Europe/Stockholm). After that a fresh 2FA login is required once before the feed
works again; the rest of the week the nightly `AUTO_RESTART_TIME` reuses the token
silently (no 2FA). Left alone, that weekly 2FA first surfaces on the Sunday-night
auto-restart and, if unapproved overnight, leaves the feed down Monday morning.

`sunday_reauth.sh` forces the login attempt (and the IBKR Mobile push) at a civil
Sunday hour and re-sends it every 15 min until you approve — then it goes quiet for
the rest of the day. On any other day it only acts on a clear "connect failed"
signal, so a manual run against a live feed is a harmless no-op:

```bash
crontab -e
# add:
CRON_TZ=Europe/Stockholm
*/15 9-23 * * 0  cd /home/you/3-percent-strategy && bash sunday_reauth.sh >> /home/you/sunday_reauth.log 2>&1
```

Invoking it via `bash` (rather than the script path directly) means no execute bit
is needed, so a `git pull` never trips over a local `chmod +x`. The health check
reads the fetcher's journal: a live gateway prints "market closed"
every few seconds on a (closed) Sunday, a dead one only "connect failed". Pair it
with a feed-health alert so you're reminded to open the app.

### 6. Tradier fallback (optional)

`tradier_to_firebase.py` still works and writes the identical schema. Keep it as a
backstop if the gateway is down. See `requirements-tradier.txt`; it needs
`TRADIER_TOKEN` and the live endpoint (note: SPX index data is 15-min delayed without
a Tradier real-time subscription — the reason for the IBKR migration).

## Moving off Firebase

`store.py` writes to both Firestore and PocketBase while both exist, so either page
version has live data and the switch can be undone. `STORE_BACKENDS` overrides that.

1. Stop the old static web server, set `SITE_DIR` and `PB_PORT` to take over its folder and
   port, and run `pb_admin.py setup`. The old page keeps working, now served by PocketBase.
2. Restart the fetcher: it now writes to both.
3. `pb_admin.py import` copies the accounts, `pb_admin.py passwords` asks for their
   passwords and checks each one against Firebase.
4. Deploy the new `index.html`.
5. After a few days without trouble: set `STORE_BACKENDS=pocketbase` and delete the
   Firebase leftovers (`config.js`, `firebase.json`, `firestore.rules`, the `Firestore`
   class, the import command and the Firebase project itself).

## Tests

```bash
python3 test_schema.py        # or: pytest test_schema.py
python3 test_strikes.py
./venv/bin/python test_gex.py # needs numpy (requirements-ibkr.txt)
python3 test_store.py
```

Pins the Firestore schema and proves the IBKR transform produces byte-for-byte the
same option dict as the Tradier transform on equal inputs.

## Local development

Run a throwaway PocketBase that serves your working copy:

```bash
PB_PORT=18090 SITE_DIR=$PWD python3 pb_admin.py setup
PB_PORT=18090 python3 pb_admin.py add me@example.com
```

## License

[MIT](LICENSE)
