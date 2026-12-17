#!/usr/bin/env python3
"""Compute SPX gamma exposure (GEX) from IBKR data and write it to the live data (`gex`).

GEX needs open interest and IV for the whole near-term SPX chain (~10k+ contracts),
while IBKR allows 100 simultaneous market-data lines. Open interest only changes once a
day, so we don't need them all at once:

    1. Sweep  — before the open, when the live feed isn't using its lines, rotate through
                every contract within GEX_BAND_PCT and GEX_DAYS, reading each one's OI and
                IV once. Results are cached on disk, so a restart resumes where it stopped.
    2. Live   — during market hours, recompute gamma for all of them against the live SPX
                level every GEX_INTERVAL seconds and write one small document.

This is a separate service from ibkr_to_firebase.py on purpose: it uses its own API
client id, so nothing here can cancel or block the live option feed's subscriptions.
If a sweep is incomplete at the open it carries on slowly, on GEX_SPARE_LINES lines.

Configuration (environment variables; the IB_* ones are shared with the live feed):
    IB_HOST / IB_PORT  Gateway (default 127.0.0.1:4001)
    GEX_CLIENT_ID      TWS API client id, must differ from the live feed's (default 8)
    GEX_DAYS           Include expirations up to this many days out (default 45)
    GEX_BAND_PCT       Include strikes within this % of spot (default 15)
    GEX_SWEEP_START    Earliest sweep start, HH:MM New York time (default 08:00)
    GEX_SWEEP_LINES    Market-data lines to use before the open (default 80)
    GEX_SPARE_LINES    Lines to use otherwise; the live feed holds 90 of 100 (default 6)
    GEX_INTERVAL       Seconds between writes in market hours (default 60)
    GEX_CACHE          Cache file (default gex_cache.json next to this script)

Usage:
    python3 gex_service.py             # run forever (service mode)
    python3 gex_service.py --dry-run   # sweep and print the levels, write nothing
"""

import argparse
import asyncio
import json
import math
import os
import time
from collections import deque
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

import gex
from ibkr_to_firebase import IB_HOST, IB_PORT, NY, RECONNECT_BACKOFF, market_open
from store import init_store, now_iso, safe_float, write_gex

try:
    from ib_async import IB, Index, Option
except ImportError:  # pragma: no cover — pure helpers stay importable for the tests
    IB = Index = Option = None

CLIENT_ID = int(os.environ.get("GEX_CLIENT_ID", "8"))
DAYS = int(os.environ.get("GEX_DAYS", "45"))
BAND_PCT = float(os.environ.get("GEX_BAND_PCT", "15"))
SWEEP_START = os.environ.get("GEX_SWEEP_START", "08:00")
SWEEP_LINES = int(os.environ.get("GEX_SWEEP_LINES", "80"))
SPARE_LINES = int(os.environ.get("GEX_SPARE_LINES", "6"))
INTERVAL = int(os.environ.get("GEX_INTERVAL", "60"))
CACHE = Path(os.environ.get("GEX_CACHE", Path(__file__).with_name("gex_cache.json")))

GREEKS_WAIT = 4      # seconds to wait for IV once OI has arrived
READ_TIMEOUT = 10    # seconds before giving up on a contract for this attempt
MAX_ATTEMPTS = 3
OPEN_SETTLE = 60     # seconds after the open before the index price can set the day's walls
CACHE_MAX_AGE = 5 * 86400   # seconds after a finished sweep that its data may be shown
MIN_COVERAGE = 0.95  # publish levels only when this share of the chain has OI


# ── Pure helpers ─────────────────────────────────────────────────────────────
def sweep_session(now_ny: datetime, trading_days: set[str]) -> str | None:
    """The session (YYYY-MM-DD) whose open interest we should be reading now, or None.

    `trading_days` are SPX expirations (YYYYMMDD): SPXW expires every trading day, so a
    weekday without one is a holiday. Before SWEEP_START the new OI may not be out yet.
    """
    if now_ny.strftime("%Y%m%d") not in trading_days or now_ny.strftime("%H:%M") < SWEEP_START:
        return None
    return now_ny.strftime("%Y-%m-%d")


def line_budget(now_ny: datetime) -> int:
    """Market-data lines we may hold: many before the open, few when the live feed runs.

    Drops ten minutes before the open so our lines are back before the feed needs them.
    """
    hhmm = now_ny.strftime("%H:%M")
    return SWEEP_LINES if SWEEP_START <= hhmm < "09:20" else SPARE_LINES


def in_scope(strike: float, settle: float, spot: float, now: float) -> bool:
    return (abs(strike / spot - 1) * 100 <= BAND_PCT
            and now < settle <= now + (DAYS + 1) * 86400)


def priority(c: gex.Contract, spot: float, now: float) -> float:
    """Distance from the money in rough standard deviations: most gamma first, so an
    interrupted sweep is missing the contracts that matter least."""
    return abs(math.log(c.strike / spot)) / math.sqrt(max(c.settle - now, 86400) / 86400)


def read_ticker(ticker, right: str) -> tuple[float | None, float | None]:
    """(open interest, IV) from a live ticker; None for what hasn't arrived."""
    oi = safe_float(ticker.callOpenInterest if right == "C" else ticker.putOpenInterest)
    greeks = ticker.modelGreeks
    iv = safe_float(greeks.impliedVol) if greeks else None
    return (oi if oi is not None and oi >= 0 else None), (iv or None)


def open_price_known(now_ny: datetime, priced_at: float) -> bool:
    """True once the index shows today's opening level; `priced_at` is when it last changed.

    Right at the open the ticker still holds yesterday's close, and the first index values
    count stocks that haven't traded yet at yesterday's price. A wall picked from either can
    be on the wrong side of the real opening level.
    """
    opened = now_ny.replace(hour=9, minute=30, second=0, microsecond=0).timestamp()
    return (market_open(now_ny) and priced_at >= opened
            and now_ny.timestamp() >= opened + OPEN_SETTLE)


def hold_walls(doc: dict, held: dict | None, today: str, can_lock: bool) -> dict | None:
    """Keep the walls where they were at the open, and return what to hold on to.

    A wall is always on its own side of spot when computed, so a live one would step aside
    the moment price reached it and "below the put wall" could never be seen. The walls
    of the day's first update with `can_lock` therefore stand until the next session.
    """
    if not doc["ready"]:
        return held
    if held and held["day"] == today:
        doc.update(call_wall=held["call_wall"], put_wall=held["put_wall"])
    elif can_lock:
        held = {"day": today, "call_wall": doc["call_wall"], "put_wall": doc["put_wall"]}
    doc["walls_held"] = bool(held and held["day"] == today)
    return held


def load_cache(path: Path, now: float) -> tuple[dict[int, gex.Contract], float | None, dict | None]:
    """(contracts by id, when a sweep last covered the whole chain, the day's held walls).

    Data covers the chain once a sweep has finished, and for a few days after: each new day only adds
    one far-dated expiry. An older cache is missing too many expirations to rely on.
    """
    try:
        data = json.loads(path.read_text())
        contracts = {r["con_id"]: gex.Contract(**r) for r in data["contracts"]}
        completed = data["completed"]
        if completed and now - completed > CACHE_MAX_AGE:
            completed = None
        return contracts, completed, data.get("walls")
    except FileNotFoundError:
        return {}, None, None
    except (ValueError, TypeError, KeyError) as e:
        print(f"  ignoring unreadable cache {path}: {e}", flush=True)
        return {}, None, None


def save_cache(path: Path, contracts: dict[int, gex.Contract], completed: float | None,
               walls: dict | None, now: float):
    rows = [asdict(c) for c in contracts.values() if c.settle > now]
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"completed": completed, "walls": walls, "contracts": rows}))
    tmp.replace(path)


def build_doc(contracts, whole_chain: bool, spot: float, now: float,
              session: str | None) -> dict:
    """The `gex` document. Without enough data it carries progress but no levels."""
    scope = [c for c in contracts if in_scope(c.strike, c.settle, spot, now)]
    known = [c for c in scope if c.oi is not None]
    doc = {
        "fetched_at": now_iso(),
        "spot": spot,
        "days": DAYS,
        "contracts": len(scope),
        "coverage": round(len(known) / len(scope), 3) if scope else 0,
        # Share of the chain already updated with the newest session's open interest.
        "oi_session": session,
        "oi_fresh": round(sum(c.session == session for c in known) / len(scope), 3) if scope else 0,
        "ready": False,
    }
    if whole_chain and doc["coverage"] >= MIN_COVERAGE:
        levels = gex.compute(known, spot, now)
        if levels:
            doc.update(levels, ready=True)
    return doc


# ── Sweep ────────────────────────────────────────────────────────────────────
class Sweeper:
    """Rotates market-data lines through the chain. `step()` never blocks."""

    def __init__(self, ib, cache: Path):
        self.ib = ib
        self.cache = cache
        self.contracts, self.completed, self.walls = load_cache(cache, time.time())
        # Newest session in the cache; `started` is the one this process is sweeping. They
        # differ after a restart, which is what makes an interrupted sweep resume.
        self.session = max((c.session for c in self.contracts.values() if c.session), default=None)
        self.started = None
        self.listing = deque()     # (expiry, trading class) still to look up
        self.lookup = None         # running reqContractDetails task
        self.queue = deque()       # (Contract, attempt)
        self.active = {}           # con_id -> (Contract, attempt, ticker, started)
        self.done = 0
        self.saved = time.time()
        self.max_lines = 100
        ib.errorEvent += self._on_error

    @property
    def busy(self) -> bool:
        return bool(self.listing or self.lookup or self.queue or self.active)

    def start(self, session: str, params, spot: float):
        """Begin reading `session`'s OI. Contracts already read this session are skipped,
        and older values stay in use until they are replaced."""
        last = (datetime.now(NY) + timedelta(days=DAYS)).strftime("%Y%m%d")
        today = datetime.now(NY).strftime("%Y%m%d")
        listing = sorted({(e, p.tradingClass) for p in params if p.exchange == "CBOE"
                          for e in p.expirations if today <= e <= last})
        self._release_all()
        self.session = self.started = session
        self.listing, self.lookup = deque(listing), None
        self.queue.clear()
        self.done = 0
        print(f"  sweep {session}: {len(listing)} expirations", flush=True)

    def step(self, lines: int, spot: float):
        was_busy = self.busy
        self._lookup_step(spot)
        self._harvest()
        self._fill(min(lines, self.max_lines))
        if was_busy and not self.busy and self.done:
            self.completed = time.time()
        if was_busy and (not self.busy or time.time() - self.saved > 60):
            self.save()
            state = "running" if self.busy else "finished"
            print(f"  sweep {self.session} {state}: {self.done} read, {len(self.queue)} queued, "
                  f"{len(self.listing)} expirations to look up", flush=True)

    def save(self):
        self.saved = time.time()
        save_cache(self.cache, self.contracts, self.completed, self.walls, self.saved)

    def _lookup_step(self, spot: float):
        """Look up listed contracts one expiry at a time (IBKR paces these requests)."""
        if self.lookup and self.lookup[1].done():
            (exp, cls), task = self.lookup
            self.lookup = None
            now = time.time()
            for d in (task.result() if not task.exception() else []):
                self._enqueue(d, cls, spot, now)
            self.queue = deque(sorted(self.queue, key=lambda q: priority(q[0], spot, now)))
        if not self.lookup and self.listing:
            exp, cls = key = self.listing.popleft()
            request = Option("SPX", exp, 0, "", "CBOE", tradingClass=cls, currency="USD")
            self.lookup = key, asyncio.ensure_future(self.ib.reqContractDetailsAsync(request))

    def _enqueue(self, d, cls: str, spot: float, now: float):
        c = d.contract
        settle = gex.settle_time(c.lastTradeDateOrContractMonth, d.realExpirationDate,
                                 d.lastTradeTime, d.timeZoneId)
        if not in_scope(c.strike, settle, spot, now):
            return
        rec = self.contracts.setdefault(
            c.conId, gex.Contract(c.conId, c.strike, c.right, cls, settle))
        if rec.session != self.session:
            self.queue.append((rec, 1))

    def _harvest(self):
        now = time.time()
        for con_id, (rec, attempt, ticker, started) in list(self.active.items()):
            oi, iv = read_ticker(ticker, rec.right)
            age = now - started
            if not (oi is not None and (iv or age > GREEKS_WAIT)) and age < READ_TIMEOUT:
                continue
            self._release(con_id)
            if oi is not None:
                rec.oi, rec.session = oi, self.session
                rec.iv = iv or rec.iv          # keep the last known IV if none arrived
                self.done += 1
            elif attempt < MAX_ATTEMPTS:
                self.queue.append((rec, attempt + 1))

    def _fill(self, lines: int):
        while self.queue and len(self.active) < lines:
            rec, attempt = self.queue.popleft()
            contract = Option(conId=rec.con_id, exchange="CBOE")
            ticker = self.ib.reqMktData(contract, "101", False, False)
            # ib_async hands back the same Ticker for a contract it has seen before, still
            # holding the last session's values. Clear them or we'd read those as new.
            ticker.callOpenInterest = ticker.putOpenInterest = math.nan
            ticker.modelGreeks = None
            self.active[rec.con_id] = rec, attempt, ticker, time.time()

    def _release(self, con_id: int):
        ticker = self.active.pop(con_id)[2]
        self.ib.cancelMktData(ticker.contract)

    def _release_all(self):
        for con_id in list(self.active):
            self._release(con_id)

    def _on_error(self, _req_id, code, _msg, *_):
        # 101 = out of market-data lines: somebody else needs them, so use fewer.
        if code == 101 and self.max_lines > 2:
            self.max_lines = max(2, min(self.max_lines, len(self.active)) // 2)
            print(f"  out of market-data lines; now using {self.max_lines}", flush=True)


# ── Service ──────────────────────────────────────────────────────────────────
def connect(ib):
    attempt = 0
    while True:
        try:
            ib.connect(IB_HOST, IB_PORT, clientId=CLIENT_ID, timeout=15, readonly=True)
            ib.reqMarketDataType(1)
            print(f"Connected to {IB_HOST}:{IB_PORT} (clientId={CLIENT_ID})", flush=True)
            return
        except Exception as e:
            wait = RECONNECT_BACKOFF[min(attempt, len(RECONNECT_BACKOFF) - 1)]
            print(f"  connect failed ({e}); retrying in {wait}s", flush=True)
            ib.sleep(wait)
            attempt += 1


def describe(doc: dict) -> str:
    if not doc["ready"]:
        return f"not ready: {doc['coverage']:.0%} of {doc['contracts']} contracts"
    return (f"net {doc['net_gex']:+,.0f}M, flip {doc['flip']}, put wall {doc['put_wall']}, "
            f"call wall {doc['call_wall']}, spot {doc['spot']}, OI {doc['oi_session']} "
            f"({doc['oi_fresh']:.0%} fresh)")


def run(db, dry_run: bool = False):
    """Runs until the gateway drops the connection; systemd then restarts us and the
    cache picks up where we were (same approach as the live feed)."""
    ib = IB()
    connect(ib)
    index = Index("SPX", "CBOE", "USD")
    ib.qualifyContracts(index)
    spx = ib.reqMktData(index, "", False, False)
    params = ib.reqSecDefOptParams("SPX", "", "IND", index.conId)
    trading_days = {e for p in params for e in p.expirations}
    sweeper = Sweeper(ib, CACHE)
    published = 0.0
    last_spot, priced_at = None, 0.0
    try:
        while True:
            ib.sleep(1)
            now_ny = datetime.now(NY)
            spot = safe_float(spx.last) or safe_float(spx.close)
            if not spot:
                continue
            if spot != last_spot:
                last_spot, priced_at = spot, time.time()
            session = sweep_session(now_ny, trading_days)
            if not session and not sweeper.contracts and not sweeper.busy:
                session = now_ny.strftime("%Y-%m-%d")     # first run ever: don't wait
            if session and session != sweeper.started:
                sweeper.start(session, params, spot)
            was_busy = sweeper.busy
            sweeper.step(line_budget(now_ny), spot)

            due = market_open(now_ny) and time.time() - published >= INTERVAL
            finished = was_busy and not sweeper.busy
            if due or finished:
                published = time.time()
                doc = build_doc(sweeper.contracts.values(), bool(sweeper.completed), spot,
                                published, sweeper.session)
                walls = hold_walls(doc, sweeper.walls, now_ny.strftime("%Y-%m-%d"),
                                   open_price_known(now_ny, priced_at))
                if walls != sweeper.walls:
                    sweeper.walls = walls
                    sweeper.save()              # a restart must not move today's walls
                print(f"  GEX {describe(doc)}", flush=True)
                if not dry_run:
                    write_gex(db, doc)
            if dry_run and finished:
                return
    finally:
        sweeper.save()
        if ib.isConnected():
            ib.disconnect()


def main():
    ap = argparse.ArgumentParser(description="SPX gamma exposure -> live data")
    ap.add_argument("--dry-run", action="store_true",
                    help="one sweep, print the levels, write nothing")
    args = ap.parse_args()
    run(None if args.dry_run else init_store(), dry_run=args.dry_run)


if __name__ == "__main__":
    main()
