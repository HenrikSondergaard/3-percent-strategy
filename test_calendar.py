#!/usr/bin/env python3
"""Calendar tests: a missing CPI/NFP/FOMC date must never read as "no event".

Run standalone (no pytest needed):   python3 test_calendar.py
Or with pytest:                       pytest test_calendar.py

The page test runs renderGoNoGo() from index.html in node; it is skipped if
node is not installed.
"""

import json
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import fetch_calendar as fc

# Same shape as the Fed page: unbalanced divs, a minutes release date inside a
# meeting row, a notation vote, a month-crossing meeting, years out of order.
FOMC_HTML = """
<div class="panel"><div class="panel-heading"><h5>FOMC Search</h5></div>
<div class="panel"><div class="panel-heading"><h4><a>2026 FOMC Meetings</a></h4></div>
  <div class="row fomc-meeting" ">
    <div class="fomc-meeting__month"><strong>October</strong></div>
    <div class="fomc-meeting__date">27-28</div>
    <div class="fomc-meeting__minutes">Minutes (Released November 18, 2026)</div>
  </div>
  <div class="row fomc-meeting" ">
    <div class="fomc-meeting__month"><strong>December</strong></div>
    <div class="fomc-meeting__date">8-9*</div>
  </div>
<div class="panel"><div class="panel-heading"><h4><a>2024 FOMC Meetings</a></h4></div>
  <div class="row fomc-meeting" ">
    <div class="fomc-meeting__month"><strong>Apr/May</strong></div>
    <div class="fomc-meeting__date">30-1</div>
  </div>
  <div class="row fomc-meeting" ">
    <div class="fomc-meeting__month"><strong>August</strong></div>
    <div class="fomc-meeting__date">22 (notation vote)</div>
  </div>
</div>
<div class="panel"><div class="panel-heading"><h4><a>2027 FOMC Meetings</a></h4></div>
  <div class="row fomc-meeting" ">
    <div class="fomc-meeting__month"><strong>January</strong></div>
    <div class="fomc-meeting__date">26-27</div>
  </div>
</div>
"""

FRED_HTML = """
<table>
<tr><td colspan="2"><span>Thursday December 10, 2026</span> <span>Updated</span></td></tr>
<tr><td>7:30 am</td><td><a href="/release?rid=10">Consumer Price Index</a></td></tr>
<tr><td colspan="2"><span>Friday January 08, 2027</span></td></tr>
<tr><td>7:30 am</td><td><a href="/release?rid=50">Employment Situation</a></td></tr>
<tr><td colspan="2"><span>Wednesday January 13, 2027</span></td></tr>
<tr><td>7:30 am</td><td><a href="/release?rid=10">Consumer Price Index</a></td></tr>
</table>
"""

BLS_HTML = """
<table><tr><th>Reference Month</th><th>Release Date</th><th>Release Time</th></tr>
<tr><td>December 2026</td><td>Jan. 13, 2027</td><td>08:30 AM</td></tr>
<tr><td>April 2027</td><td>May 12, 2027</td><td>08:30 AM</td></tr></table>
"""


def dates(events):
    return [e["date"] for e in events]


def test_fomc_uses_decision_day_and_right_year():
    assert dates(fc.parse_fomc_calendar(FOMC_HTML)) == [
        "2026-10-28", "2026-12-09", "2024-05-01", "2027-01-27"]


def test_fred_keeps_only_the_asked_release():
    assert dates(fc.parse_fred_calendar(FRED_HTML, "CPI")) == ["2026-12-10", "2027-01-13"]
    assert dates(fc.parse_fred_calendar(FRED_HTML, "NFP")) == ["2027-01-08"]


def test_bls_schedule():
    assert dates(fc.parse_bls_schedule(BLS_HTML, "CPI")) == ["2027-01-13", "2027-05-12"]


def test_static_fills_only_months_live_lacks():
    live = [{"date": "2027-01-15", "type": "CPI"}]  # rescheduled from the 13th
    static = [{"date": "2027-01-13", "type": "CPI"}, {"date": "2027-02-11", "type": "CPI"}]
    assert dates(fc.fill_missing_months(live, static)) == ["2027-01-15", "2027-02-11"]


def test_release_times_follow_us_daylight_saving():
    utc = lambda t, d: fc.release_time_utc(t, datetime.strptime(d, "%Y-%m-%d"))
    assert utc("NFP", "2027-01-08") == "13:30"       # 8:30 in New York, winter
    assert utc("CPI", "2026-07-14") == "12:30"       # and summer
    assert utc("FOMC", "2027-01-27") == "19:00"
    assert utc("FOMC", "2027-03-17") == "18:00"      # US has switched, Europe has not


def _run_main(releases, fomc):
    """Run main() on fake sources against an existing file; return (exit, text)."""
    saved = fc.DATA_DIR, fc.fetch_release_events, fc.fetch_fomc_events
    with tempfile.TemporaryDirectory() as tmp:
        fc.DATA_DIR = Path(tmp)
        fc.fetch_release_events = lambda t: releases[t]
        fc.fetch_fomc_events = lambda: fomc
        out = Path(tmp) / "calendar.json"
        out.write_text("previous")
        code = None
        try:
            fc.main()
        except SystemExit as e:
            code = e.code
        finally:
            fc.DATA_DIR, fc.fetch_release_events, fc.fetch_fomc_events = saved
        return code, out.read_text()


def _ev(event_type, days):
    d = datetime.now(timezone.utc) + timedelta(days=days)
    return {"date": d.strftime("%Y-%m-%d"), "type": event_type, "label": event_type}


def test_main_keeps_old_file_when_a_type_has_no_upcoming_date():
    # The December 2026 failure: CPI only in the past, NFP gone entirely
    code, text = _run_main({"CPI": [_ev("CPI", -4)], "NFP": []}, [_ev("FOMC", 40)])
    assert "CPI, NFP" in code and "FOMC" not in code
    assert text == "previous"


def test_main_writes_when_every_type_has_an_upcoming_date():
    code, text = _run_main({"CPI": [_ev("CPI", 20)], "NFP": [_ev("NFP", 10)]}, [_ev("FOMC", 40)])
    assert code is None
    assert [e["type"] for e in json.loads(text)["events"]] == ["NFP", "CPI", "FOMC"]


def _go_no_go(calendar, expiration, today):
    """Render the real renderGoNoGo() and return {event type: row colour}."""
    html = (Path(__file__).parent / "index.html").read_text()
    funcs = "".join(
        re.search(r"^function " + name + r"\(.*?^}\n", html, re.S | re.M).group(0)
        for name in ("getWeekEvents", "fmtEventTime", "renderGoNoGo"))
    script = f"""
const RealDate = Date;
Date = class extends RealDate {{
  constructor(...a) {{ a.length ? super(...a) : super('{today}T12:00:00Z'); }}
}};
const els = {{}}, $ = id => els[id] = els[id] || {{ style: {{}} }};
const vixData = {{ vix: 18 }}, fmtNum = String, dteInclusive = () => 5;
const currentChainData = {{ expiration: '{expiration}' }};
const calendarData = {json.dumps(calendar)};
{funcs}
renderGoNoGo();
console.log(els.goNoGoContent.innerHTML);
"""
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, check=True).stdout
    rows = re.findall(r'check-row (\w+)">.*?class="label">(.*?)</span>', out)
    return {t: cls for cls, label in rows for t in fc.EVENT_TYPES if t in label}


def test_page_is_green_only_when_dates_reach_past_the_week():
    if not shutil.which("node"):
        print("SKIP  node not installed")
        return

    def cal(*evs):
        return {"events": [{"date": d, "type": t, "time_utc": "12:30"} for d, t in sorted(evs)]}

    thin = cal(("2026-12-09", "FOMC"), ("2026-12-10", "CPI"), ("2027-01-27", "FOMC"))
    assert _go_no_go(thin, "2026-12-18", "2026-12-14") == {
        "CPI": "yellow", "FOMC": "green", "NFP": "yellow"}

    full = cal(("2027-01-08", "NFP"), ("2027-01-13", "CPI"), ("2027-01-27", "FOMC"))
    assert _go_no_go(full, "2026-12-18", "2026-12-14") == dict.fromkeys(fc.EVENT_TYPES, "green")
    # CPI's own week is red; NFP's only date is upcoming but before that week
    assert _go_no_go(full, "2027-01-15", "2026-12-14") == {
        "CPI": "red", "FOMC": "green", "NFP": "yellow"}

    # calendar.json failed to load
    assert _go_no_go(None, "2026-12-18", "2026-12-14") == dict.fromkeys(fc.EVENT_TYPES, "yellow")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"ok    {t.__name__}")
    print(f"\n{len(tests)} passed")
