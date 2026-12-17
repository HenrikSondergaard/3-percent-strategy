#!/usr/bin/env python3
"""Tests for the GEX maths (gex.py) and the sweep logic (gex_service.py).

Run standalone (no pytest needed):   python3 test_gex.py
"""

import tempfile
from collections import namedtuple
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import gex
import gex_service as svc

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 14, 15, 15, tzinfo=NY).timestamp()
FRI = datetime(2026, 12, 18, 16, 0, tzinfo=NY).timestamp()


def contract(strike, right, oi, iv=0.15, settle=FRI, cls="SPXW", session="2026-12-14"):
    contract.n += 1
    return gex.Contract(contract.n, strike, right, cls, settle, oi, iv, session)


contract.n = 0


def close(a, b, rel=0.01):
    return abs(a - b) <= abs(b) * rel


# ── Expiry times ─────────────────────────────────────────────────────────────
def test_settle_time_pm():
    t = gex.settle_time("20261218", "20261218", "15:00:00", "US/Central")
    assert t == FRI


def test_settle_time_am_monthly_is_next_morning():
    # IBKR lists the Dec 18 monthly under its last trading day, Thursday Dec 17.
    t = gex.settle_time("20261217", "20261218", "16:00:00", "US/Central")
    assert t == datetime(2026, 12, 18, 9, 30, tzinfo=NY).timestamp()


def test_settle_time_early_close_and_missing_fields():
    early = gex.settle_time("20261224", "20261224", "12:00:00", "US/Central")
    assert early == datetime(2026, 12, 24, 13, 0, tzinfo=NY).timestamp()
    assert gex.settle_time("20261218", "", "", "") == FRI


# ── Maths ────────────────────────────────────────────────────────────────────
def test_gamma_matches_ibkr_model():
    # Live IBKR model value for the SPX Dec 18 AM 7000 strike, read 2026-12-14 15:15 ET.
    settle = datetime(2026, 12, 18, 9, 30, tzinfo=NY).timestamp()
    g = gex.bs_gamma(7016.07, 7000, 0.2461626, (settle - NOW) / gex.YEAR_SECONDS)
    assert close(g, 0.0022617, 0.005)


def test_net_gex_is_dollars_per_one_percent():
    out = gex.compute([contract(7000, "C", 1000)], 7000, NOW)
    g = gex.bs_gamma(7000, 7000, 0.15, (FRI - NOW) / gex.YEAR_SECONDS)
    assert close(out["net_gex"], 1000 * g * 100 * 7000 * 7000 * 0.01 / 1e6)


def test_signs_and_walls():
    out = gex.compute([contract(7100, "C", 5000), contract(7050, "C", 500),
                       contract(6900, "P", 5000), contract(6950, "P", 500)], 7000, NOW)
    assert out["call_wall"] == 7100 and out["put_wall"] == 6900
    by_k = {r["k"]: r for r in out["strikes"]}
    assert by_k[7100]["call"] > 0 and by_k[6900]["put"] < 0


def test_walls_stay_on_their_own_side_of_spot():
    # As on 2026-12-14: 7000 dominates both calls and puts, with spot just below it.
    cs = [contract(7000, "C", 400_000), contract(7000, "P", 440_000),
          contract(7200, "C", 5000), contract(6900, "P", 5000)]
    below, above = gex.compute(cs, 6985, NOW), gex.compute(cs, 7010, NOW)
    assert (below["put_wall"], below["call_wall"]) == (6900, 7000)
    assert (above["put_wall"], above["call_wall"]) == (7000, 7200)


def test_walls_are_held_from_the_open():
    def doc(put, call, ready=True):
        return {"ready": ready, "put_wall": put, "call_wall": call}
    day = "2026-12-15"
    pre = doc(6900, 7000)
    assert svc.hold_walls(pre, None, day, False) is None and pre["walls_held"] is False
    assert svc.hold_walls(doc(None, None, ready=False), None, day, True) is None
    held = svc.hold_walls(doc(6900, 7000), None, day, True)
    later = doc(6800, 6900)                         # price fell through the put wall
    assert svc.hold_walls(later, held, day, True) == held
    assert (later["put_wall"], later["call_wall"], later["walls_held"]) == (6900, 7000, True)
    tomorrow = doc(6800, 6900)
    assert svc.hold_walls(tomorrow, held, "2026-12-16", True)["put_wall"] == 6800


def test_walls_wait_for_todays_index_price():
    # 2026-12-16: at 09:30:00 the index still showed the previous close, 6893.46. It opened
    # above 6900, but the put wall had already been picked below the old price.
    def at(h, m, s=0, day=16):
        return datetime(2026, 12, day, h, m, s, tzinfo=NY)
    yesterday = at(16, 0, day=15).timestamp()
    assert not svc.open_price_known(at(9, 30), yesterday)
    assert not svc.open_price_known(at(9, 30, 5), at(9, 30, 4).timestamp())  # stocks still opening
    assert svc.open_price_known(at(9, 31, 1), at(9, 31).timestamp())
    assert not svc.open_price_known(at(9, 31, 1), yesterday)                 # no new price yet
    assert svc.open_price_known(at(11, 0), at(10, 59, 58).timestamp())       # restarted mid-session
    assert not svc.open_price_known(at(8, 30), at(8, 29).timestamp())


def test_no_wall_without_gex_on_that_side():
    assert gex.compute([contract(7100, "C", 10)], 7000, NOW)["put_wall"] is None


def test_flip_sits_between_put_and_call_gamma():
    cs = [contract(6900, "P", 5000), contract(7100, "C", 5000)]
    above, below = gex.compute(cs, 7080, NOW), gex.compute(cs, 6920, NOW)
    assert 6950 < above["flip"] < 7050 and close(above["flip"], below["flip"], 0.001)
    assert above["net_gex"] > 0 > below["net_gex"]    # regime agrees with side of flip


def test_flip_none_when_one_sided():
    assert gex.compute([contract(7100, "C", 10)], 7000, NOW)["flip"] is None


def test_find_flip_picks_upward_crossing_nearest_spot():
    levels, values = [0, 10, 20, 30, 40], [-1, 1, -1, 1, 1]
    assert gex.find_flip(levels, values, 26) == 25
    assert gex.find_flip(levels, values, 3) == 5
    assert gex.find_flip([0, 10], [1, -1], 5) is None      # downward only


def test_expired_and_missing_oi_are_skipped():
    expired = contract(7000, "C", 1000, settle=NOW - 1)
    assert gex.compute([expired, contract(7000, "C", None)], 7000, NOW) is None


def test_missing_iv_is_interpolated_per_expiry():
    full = [contract(k, "C", 100, iv) for k, iv in ((6990, 0.2), (7000, 0.18), (7010, 0.16))]
    gap = [contract(k, "C", 100, iv) for k, iv in ((6990, 0.2), (7000, None), (7010, 0.16))]
    assert gex.compute(full, 7000, NOW)["net_gex"] == gex.compute(gap, 7000, NOW)["net_gex"]
    assert gex.compute([contract(7000, "C", 100, None)], 7000, NOW) is None


# ── Sweep helpers ────────────────────────────────────────────────────────────
DAYS = {"20261214", "20261215"}


def ny(hour, minute=0, day=14):
    return datetime(2026, 12, day, hour, minute, tzinfo=NY)


def test_sweep_session_waits_for_start_and_skips_holidays():
    assert svc.sweep_session(ny(7, 59), DAYS) is None
    assert svc.sweep_session(ny(8, 0), DAYS) == "2026-12-14"
    assert svc.sweep_session(ny(10, 0, day=16), DAYS) is None      # nothing expires: holiday


def test_line_budget_yields_to_the_live_feed():
    assert svc.line_budget(ny(8, 30)) == svc.SWEEP_LINES
    for t in (ny(7, 0), ny(9, 20), ny(12, 0), ny(17, 0)):
        assert svc.line_budget(t) == svc.SPARE_LINES


Greeks = namedtuple("Greeks", "impliedVol")
Ticker = namedtuple("Ticker", "callOpenInterest putOpenInterest modelGreeks")
NAN = float("nan")


def test_read_ticker():
    assert svc.read_ticker(Ticker(0.0, 500.0, Greeks(0.2)), "P") == (500.0, 0.2)
    assert svc.read_ticker(Ticker(0.0, NAN, None), "C") == (0.0, None)   # zero OI is real
    assert svc.read_ticker(Ticker(NAN, NAN, Greeks(NAN)), "C") == (None, None)


def test_doc_hides_levels_until_coverage_is_good():
    cs = [contract(6900 + i, "C", 10 if i < 90 else None) for i in range(100)]
    doc = svc.build_doc(cs, True, 7000, NOW, "2026-12-14")
    assert doc["coverage"] == 0.9 and doc["ready"] is False and "net_gex" not in doc
    for c in cs:
        c.oi = 10
    doc = svc.build_doc(cs, True, 7000, NOW, "2026-12-14")
    assert doc["ready"] is True and doc["net_gex"] > 0
    # Full coverage of what we know means nothing until every expiry has been listed.
    assert svc.build_doc(cs, False, 7000, NOW, "2026-12-14")["ready"] is False


def test_doc_reports_how_much_oi_is_from_this_session():
    cs = [contract(7000, "C", 10, session="2026-12-11"), contract(7010, "C", 10)]
    assert svc.build_doc(cs, True, 7000, NOW, "2026-12-14")["oi_fresh"] == 0.5


def test_cache_roundtrip_drops_expired():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "c.json"
        live, dead = contract(7000, "C", 5), contract(7000, "P", 5, settle=NOW - 1)
        svc.save_cache(path, {live.con_id: live, dead.con_id: dead}, NOW, {"day": "x"}, NOW)
        assert svc.load_cache(path, NOW + 60) == ({live.con_id: live}, NOW, {"day": "x"})
        # A cache nobody has completed for days no longer counts as the whole chain.
        assert svc.load_cache(path, NOW + svc.CACHE_MAX_AGE + 1)[1] is None
        path.write_text("{broken")
        assert svc.load_cache(path, NOW) == ({}, None, None)
        assert svc.load_cache(Path(d) / "missing.json", NOW) == ({}, None, None)


# ── Sweeper against a fake gateway ───────────────────────────────────────────
class FakeEvent:
    def __iadd__(self, _fn):
        return self


class FakeTicker:
    def __init__(self, contract):
        self.contract = contract
        self.callOpenInterest = self.putOpenInterest = NAN
        self.modelGreeks = None


class FakeIB:
    def __init__(self):
        self.errorEvent, self.tickers, self.cancelled = FakeEvent(), {}, []

    def reqMktData(self, contract, *_):
        # Like ib_async: one Ticker per contract, reused across subscriptions.
        return self.tickers.setdefault(contract.conId, FakeTicker(contract))

    def cancelMktData(self, contract):
        self.cancelled.append(contract.conId)


def test_sweeper_rotates_lines_and_keeps_old_iv():
    if svc.Option is None:
        return                                  # needs ib_async's contract class
    with tempfile.TemporaryDirectory() as d:
        ib = FakeIB()
        sw = svc.Sweeper(ib, Path(d) / "c.json")
        recs = [contract(7000 + i, "C", None, iv=0.3, session=None) for i in range(5)]
        sw.contracts = {c.con_id: c for c in recs}
        sw.session = "2026-12-14"
        sw.queue.extend((c, 1) for c in recs)
        sw.step(2, 7000)
        assert len(sw.active) == 2              # never more than the budget
        for con_id, (rec, n, t, _) in list(sw.active.items()):
            t.callOpenInterest = 42.0           # OI but no greeks; pretend we waited
            sw.active[con_id] = rec, n, t, 0
        sw.step(2, 7000)
        assert sw.done == 2 and len(sw.active) == 2 and len(ib.cancelled) == 2
        assert recs[0].oi == 42 and recs[0].iv == 0.3 and recs[0].session == "2026-12-14"


def test_sweeper_does_not_mistake_yesterdays_oi_for_todays():
    if svc.Option is None:
        return
    with tempfile.TemporaryDirectory() as d:
        ib = FakeIB()
        sw = svc.Sweeper(ib, Path(d) / "c.json")
        rec = contract(7000, "C", 10, session="2026-12-11")
        old = ib.reqMktData(svc.Option(conId=rec.con_id))
        old.callOpenInterest, old.modelGreeks = 10.0, Greeks(0.2)
        sw.session = "2026-12-14"
        sw.queue.append((rec, 1))
        sw.step(1, 7000)
        sw.step(1, 7000)
        assert rec.session == "2026-12-11" and sw.done == 0     # nothing new arrived yet
        old.callOpenInterest, old.modelGreeks = 99.0, Greeks(0.2)
        sw.step(1, 7000)
        assert rec.oi == 99 and rec.session == "2026-12-14" and sw.completed


def test_sweeper_gives_up_after_max_attempts():
    if svc.Option is None:
        return
    with tempfile.TemporaryDirectory() as d:
        sw = svc.Sweeper(FakeIB(), Path(d) / "c.json")
        rec = contract(7000, "C", None)
        sw.queue.append((rec, 1))
        for _ in range(svc.MAX_ATTEMPTS + 1):
            sw.step(1, 7000)
            for con_id, (r, n, t, _) in list(sw.active.items()):
                sw.active[con_id] = r, n, t, 0  # silent contract: time it out
        assert not sw.busy and rec.oi is None


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"  ok  {fn.__name__}")
    print(f"\nAll {len(fns)} GEX tests passed.")
