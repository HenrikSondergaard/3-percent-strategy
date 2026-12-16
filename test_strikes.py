#!/usr/bin/env python3
"""Strike-choice tests: do the market-data lines go to the $10-wide spreads we sell?

Runs the real Fetcher.ensure_subscriptions cycle after cycle against a fake IBKR (no
gateway, no market data). The fake prices options with Black-Scholes and a put skew fitted
to the SPX chain seen live on 2026-12-16: spot 6893, 6755 put at -0.22, 7175 call at 0.04.

Run standalone (no pytest needed):   python3 test_strikes.py
"""

from datetime import date, timedelta
from math import floor, log, sqrt
from statistics import NormalDist
from types import SimpleNamespace

import ibkr_to_firebase as ibkr

N = NormalDist()
LISTED = [float(k) for k in range(5000, 9001, 5)]
SHORT = 0.15            # delta of the short strikes the page builds WEM from


class FakeIB:
    """Holds market-data lines like IBKR does, and counts them."""

    def __init__(self, spot, iv=0.302, skew=0.000088, days=2.48):
        self.spot, self.iv, self.skew, self.days = spot, iv, skew, days
        self.lines, self.peak, self.changes = set(), 0, 0

    def _sd(self, k):
        iv = max(self.iv - self.skew * (k - self.spot), 0.05)
        return iv * sqrt(self.days / 365)

    def call_delta(self, k):
        sd = self._sd(k)
        return N.cdf(log(self.spot / k) / sd + sd / 2)

    def price(self, k, right):
        sd = self._sd(k)
        call = self.spot * self.call_delta(k) - k * N.cdf(log(self.spot / k) / sd - sd / 2)
        return call if right == "C" else call - self.spot + k

    def credit(self, k):
        """Mid credit of the $10-wide OTM spread that sells strike k."""
        right, buy = ("P", k - 10) if k < self.spot else ("C", k + 10)
        return self.price(k, right) - self.price(buy, right)

    def otm_delta(self, k):
        c = self.call_delta(k)
        return 1 - c if k < self.spot else c

    def qualifyContracts(self, *contracts):
        for c in contracts:
            c.conId = 1

    def reqMktData(self, contract, *_):
        self.lines.add((contract.strike, contract.right))
        self.peak = max(self.peak, len(self.lines))
        self.changes += 1
        return FakeTicker(self, contract)

    def cancelMktData(self, contract):
        self.lines.remove((contract.strike, contract.right))
        self.changes += 1

    def sleep(self, _):
        pass


class FakeTicker:
    def __init__(self, ib, contract):
        self.ib, self.contract = ib, contract

    @property
    def modelGreeks(self):          # live: follows the market after subscribing
        c = self.ib.call_delta(self.contract.strike)
        return SimpleNamespace(delta=c if self.contract.right == "C" else c - 1)

    # Quoted like SPX: whole ticks of $0.05, a tick or two wide.
    @property
    def bid(self):
        return floor(self.ib.price(self.contract.strike, self.contract.right) / 0.05) * 0.05

    @property
    def ask(self):
        return self.bid + (0.05 if self.bid < 3 else 0.10)


def start(delta_floor=0.02, band=600, **market):
    """A freshly restarted fetcher with the live settings (90 lines, one expiration)."""
    ibkr.MAX_LINES, ibkr.WEEKS = 90, 1
    ibkr.DELTA_FLOOR, ibkr.BAND_POINTS = delta_floor, band
    ibkr.Option = lambda sym, exp, k, right, exch, **kw: SimpleNamespace(
        strike=k, right=right, conId=0)
    f = ibkr.Fetcher.__new__(ibkr.Fetcher)
    f.ib = FakeIB(**market)
    f.idx = SimpleNamespace(symbol="SPX")
    f.subs = {}
    exp = (date.today() + timedelta(days=7)).strftime("%Y%m%d")
    chain = SimpleNamespace(expirations={exp}, tradingClass="SPXW", exchange="SMART")
    f.params = [chain]
    f._strikes_cache = {(exp, "SPXW"): LISTED}
    return f


def cycle(f, times=1, spot=None):
    if spot is not None:
        f.ib.spot = spot
    for _ in range(times):
        f.ensure_subscriptions(f.ib.spot)


def held(f, right):
    return {k for k, r in f.ib.lines if r == right}


def spreads(f, right):
    """{short strike: credit} of every $10-wide OTM spread the page can build."""
    legs, step = held(f, right), -10 if right == "P" else 10
    return {k: f.ib.credit(k) for k in legs
            if k + step in legs and ibkr.otm_right(k, f.ib.spot) == right}


def on_offer(f, right, lo=0.40, hi=0.80):
    """Short strikes of every listed $10-wide spread with a credit we look for."""
    return {k for k in LISTED if ibkr.otm_right(k, f.ib.spot) == right
            and lo <= f.ib.credit(k) <= hi}


def check(f, what):
    """Every spread we look for is there on both sides, WEM has its strikes, 90 lines."""
    for right in "PC":
        want = on_offer(f, right)
        assert want, f"{what}: the fake market has no such spread"
        missing = want - set(spreads(f, right))
        assert not missing, f"{what}: no {right} spread selling {sorted(missing)}"
        wem = min(abs(f.ib.otm_delta(k) - ibkr.WEM_DELTA) for k in held(f, right))
        assert wem < 0.01, f"{what}: nearest {right} is {wem:.3f} from the WEM delta"
    assert f.ib.peak + 2 <= ibkr.MAX_LINES, f"{what}: {f.ib.peak} option lines + SPX + VIX"


MARKETS = {
    "2 days": dict(spot=6893.46),
    "4 days": dict(spot=6984.58, iv=0.24, days=4.0),
    "a week, calm": dict(spot=6900.0, iv=0.12, days=7.0),
    "a week, normal": dict(spot=6900.0, iv=0.17, days=7.0),
    "a week, VIX 25": dict(spot=6900.0, iv=0.25, days=7.0),
    "1 day, calm": dict(spot=6900.0, iv=0.12, days=1.0),
}


def test_fake_market_matches_the_observed_chain():
    ib = FakeIB(6893.46)
    assert abs(ib.otm_delta(6755) - 0.218) < 0.01
    assert abs(ib.otm_delta(7175) - 0.04) < 0.005


def test_every_spread_we_look_for_is_there():
    for what, market in MARKETS.items():
        f = start(**market)
        cycle(f, 6)
        check(f, what)


def test_spread_stays_priced_until_the_stop():
    # A $0.55 spread is closed at 3x its credit, so the page needs its legs until $1.65.
    # With enough lines every strike is held; a week out at least every other one is.
    for what, market in MARKETS.items():
        f = start(**market)
        cycle(f, 6)
        for right in "PC":
            want = {k for k in on_offer(f, right, 0.80, 1.65) if k % 10 == 0}
            assert want <= set(spreads(f, right)), (what, right, want - set(spreads(f, right)))


def test_high_vol_shares_the_lines_between_both_sides():
    # VIX 35 a week out: more spreads than lines, so the ones nearest the target go first.
    f = start(spot=6900.0, iv=0.35, days=7.0)
    cycle(f, 8)
    for right in "PC":
        missing = on_offer(f, right, 0.50, 0.70) - set(spreads(f, right))
        assert not {k for k in missing if k % 10 == 0}, (right, missing)
    assert f.ib.peak + 2 <= ibkr.MAX_LINES


def test_follows_spot_after_restart():
    # The live case: restarted at 6964, then spot slid to 6893.
    f = start(spot=6964.0)
    cycle(f, 6)
    check(f, "before the slide")
    for spot in range(6963, 6892, -1):
        cycle(f, 1, float(spot))
        check(f, f"sliding, {spot}")


def test_recovers_from_gaps():
    for gap in (-250, -100, 100, 250):
        f = start(spot=6900.0)
        cycle(f, 6)
        cycle(f, 8, 6900.0 + gap)
        check(f, f"gap {gap:+d}")


def test_settled_choice_does_not_change_in_a_still_market():
    for market in (*MARKETS.values(),
                   dict(spot=6900.0, iv=0.35, days=7.0),
                   dict(spot=6900.0, iv=0.25, skew=0.0003),      # steep skew
                   dict(spot=6900.0, iv=0.25, skew=-0.0001)):    # calls richer than puts
        f = start(**market)
        cycle(f, 10)
        before = f.ib.changes
        cycle(f, 20)
        assert f.ib.changes == before, f"{market}: {f.ib.changes - before} line changes"


def test_small_spot_moves_do_not_churn_lines():
    f = start(spot=6893.0)
    cycle(f, 10)
    cycle(f, 4, 6891.0), cycle(f, 4, 6894.0)
    before = f.ib.changes
    for _ in range(20):                 # ticking back and forth over a strike midpoint
        cycle(f, 1, 6891.0)
        cycle(f, 1, 6894.0)
    assert f.ib.changes == before, f"{f.ib.changes - before} line changes in 40 cycles"


def test_spot_keeps_its_call_and_put_pairs():
    # Put-call parity prices spot when the index isn't ticking: three strikes, both legs.
    f = start(spot=6893.46)
    cycle(f, 6)
    pairs = held(f, "P") & held(f, "C")
    assert len(pairs) == 3 and all(abs(k - 6893.46) < 10 for k in pairs), pairs


def test_missing_quotes_fall_back_to_the_usual_ratio():
    # Before the open there can be greeks but no bids and asks.
    deltas = {6700.0: 0.08, 7100.0: 0.07}
    out = ibkr.estimate_credits(deltas, 6900.0, {})
    assert 0.5 < out[6700.0] < 0.6 and 0.6 < out[7100.0] < 0.7


def test_cold_start_uses_the_strikes_nearest_spot():
    assert (ibkr.select_strikes_by_credit(LISTED, 6900.0, {}, {}, 0.02, 85, 600)
            == ibkr.select_strikes(LISTED, 6900.0, 600, 85))


# ── standalone runner ────────────────────────────────────────────────────────
if __name__ == "__main__":
    failed = 0
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        try:
            fn()
            print(f"  ok    {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {fn.__name__}: {e}")
    if failed:
        raise SystemExit(f"\n{failed} of {len(fns)} strike tests failed.")
    print(f"\nAll {len(fns)} strike tests passed.")
