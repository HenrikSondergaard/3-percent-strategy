"""Gamma exposure (GEX) maths — pure functions, no IBKR or Firestore.

GEX estimates how much market makers must trade to stay hedged when SPX moves. For
each strike, in USD per 1% move of the index:

    GEX = (call OI − put OI) × gamma × 100 (multiplier) × spot² × 1%

The sign rests on the usual convention that dealers are long calls and short puts.
Open interest doesn't reveal who sold what, so this is an assumption, not a measurement.

From that we derive the levels the strategy uses:
    net GEX     sum over all strikes. > 0: dealers dampen moves, < 0: they amplify them
    gamma flip  the index level where net GEX changes sign
    call wall   the strike at or above spot with the most call GEX (resistance)
    put wall    the strike at or below spot with the most put GEX (support)

The walls look at calls and puts separately rather than at the net. That is how Barchart,
the reference in the strategy's textbook, places them: on 2026-12-14 both gave 6900/7000.

Gamma is recomputed with Black-Scholes from each contract's IV instead of using IBKR's
own value, because the flip needs gamma at index levels other than today's spot.
"""

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

NY = ZoneInfo("America/New_York")
YEAR_SECONDS = 365 * 86400
MULTIPLIER = 100
# Gamma explodes at the money in the last minutes before expiry. Floor the remaining
# time so a single expiring strike can't swamp every other level near the close.
MIN_SECONDS = 30 * 60
USD_M = 1e6


@dataclass
class Contract:
    """One option contract with the two inputs GEX needs: open interest and IV."""
    con_id: int
    strike: float
    right: str            # "C" / "P"
    trading_class: str    # "SPX" (AM-settled monthly) / "SPXW" / "SPXO"
    settle: float         # expiry as epoch seconds
    oi: float | None = None
    iv: float | None = None          # fraction, e.g. 0.14
    session: str | None = None       # YYYY-MM-DD of the sweep that read `oi`


def settle_time(last_trade: str, real_expiration: str, last_time: str, tz: str) -> float:
    """Epoch seconds when a contract settles, from IBKR's ContractDetails fields.

    AM-settled options (the SPX monthlies) stop trading the day BEFORE they expire and
    settle on the opening prices: IBKR reports realExpirationDate > last trade date.
    PM-settled ones settle at `last_time` on their last trading day, which also gets
    early-close days right.
    """
    if real_expiration and real_expiration > last_trade:
        day = datetime.strptime(real_expiration, "%Y%m%d")
        return day.replace(hour=9, minute=30, tzinfo=NY).timestamp()
    day = datetime.strptime(last_trade, "%Y%m%d")
    try:
        clock = datetime.strptime(last_time, "%H:%M:%S")
        zone = ZoneInfo(tz)
    except (ValueError, TypeError, KeyError, OSError):
        clock, zone = datetime(1900, 1, 1, 16, 0), NY
    return day.replace(hour=clock.hour, minute=clock.minute, tzinfo=zone).timestamp()


def bs_gamma(spot, strike, iv, years):
    """Black-Scholes gamma (zero rates/dividends). Works element-wise on arrays."""
    sd = iv * np.sqrt(years)
    d1 = np.log(spot / strike) / sd + sd / 2
    return np.exp(-d1 * d1 / 2) / (np.sqrt(2 * np.pi) * spot * sd)


def _row_iv(ivs: dict, strike: float, spot: float) -> float:
    otm, itm = ("C", "P") if strike >= spot else ("P", "C")
    return ivs.get(otm) or ivs.get(itm) or np.nan


def _strike_table(contracts, spot: float, now: float):
    """Merge contracts to one row per (expiry, strike): K, years, iv, call OI, put OI.

    A call and a put at the same strike and expiry share one IV (put-call parity). We take
    the out-of-the-money leg's, the better quoted one, and fall back to the other leg.
    Strikes without any IV are interpolated from their neighbours.
    """
    groups: dict = {}
    for c in contracts:
        if c.settle <= now or c.oi is None:
            continue
        row = groups.setdefault((c.settle, c.trading_class), {}).setdefault(
            c.strike, {"C": 0.0, "P": 0.0, "iv": {}})
        row[c.right] += c.oi
        if c.iv and 0.01 < c.iv < 5:
            row["iv"][c.right] = c.iv

    ks, ts, ivs, calls, puts = [], [], [], [], []
    for (settle, _cls), rows in groups.items():
        strikes = np.array(sorted(rows))
        iv = np.array([_row_iv(rows[k]["iv"], k, spot) for k in strikes])
        known = ~np.isnan(iv)
        if not known.any():
            continue                       # no IV anywhere in this expiry: can't price it
        ks.append(strikes)
        ivs.append(np.interp(strikes, strikes[known], iv[known]))
        ts.append(np.full(len(strikes), max(settle - now, MIN_SECONDS) / YEAR_SECONDS))
        calls.append(np.array([rows[k]["C"] for k in strikes]))
        puts.append(np.array([rows[k]["P"] for k in strikes]))
    if not ks:
        return None
    return tuple(np.concatenate(x) for x in (ks, ts, ivs, calls, puts))


def _dollar_gamma(spot, strike, iv, years):
    """USD dealers trade per 1% index move, per contract."""
    return bs_gamma(spot, strike, iv, years) * MULTIPLIER * spot * spot * 0.01


def find_flip(levels, values, spot: float) -> float | None:
    """Index level where net GEX goes from negative to positive, nearest to spot."""
    crossings = []
    for x0, x1, y0, y1 in zip(levels, levels[1:], values, values[1:]):
        if y0 < 0 <= y1:
            crossings.append(x0 + (x1 - x0) * (-y0) / (y1 - y0))
    return round(float(min(crossings, key=lambda x: abs(x - spot))), 2) if crossings else None


def compute(contracts, spot: float, now: float, span: float = 0.10, steps: int = 201,
            bars: float = 0.06):
    """All GEX levels at `spot`. Returns None when there is nothing to compute.

    `span` is how far from spot (as a fraction) to look for the flip, and `bars` how far
    the per-strike figures reach. Every dollar figure is in USD millions per 1% move.
    """
    table = _strike_table(contracts, spot, now)
    if table is None:
        return None
    k, t, iv, call_oi, put_oi = table

    unit = _dollar_gamma(spot, k, iv, t)
    by_strike: dict = {}
    for strike, c, p in zip(k, unit * call_oi, -unit * put_oi):
        cur = by_strike.setdefault(float(strike), [0.0, 0.0])
        cur[0] += c
        cur[1] += p

    levels = np.linspace(spot * (1 - span), spot * (1 + span), steps)
    net_oi = call_oi - put_oi
    profile = [float(np.sum(_dollar_gamma(s, k, iv, t) * net_oi)) for s in levels]

    calls = {s: c for s, (c, _) in by_strike.items() if s >= spot and c > 0}
    puts = {s: p for s, (_, p) in by_strike.items() if s <= spot and p < 0}
    lo, hi = spot * (1 - bars), spot * (1 + bars)
    return {
        "net_gex": round(sum(c + p for c, p in by_strike.values()) / USD_M, 1),
        "flip": find_flip(levels, profile, spot),
        "call_wall": max(calls, key=calls.get, default=None),
        "put_wall": min(puts, key=puts.get, default=None),
        "strikes": [{"k": s, "call": round(c / USD_M, 2), "put": round(p / USD_M, 2)}
                    for s, (c, p) in sorted(by_strike.items()) if lo <= s <= hi],
        "profile": [{"s": round(float(s), 1), "g": round(g / USD_M, 1)}
                    for s, g in zip(levels, profile)],
    }

