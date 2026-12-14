#!/usr/bin/env python3
"""Fetch upcoming economic event dates (CPI, NFP, FOMC) from public sources.

Sources:
  - CPI and Employment Situation (NFP): the BLS schedule pages. BLS answers 403
    to scripts (Akamai bot detection), so the same dates are also read from the
    St. Louis Fed's FRED release calendar. FRED loads a new year's dates late, so
    months the live sources lack are filled from the official dates below.
  - FOMC: the Federal Reserve's FOMC calendar page.

If any event type ends up with no upcoming date, nothing is written and the
script exits 1: the page reads a missing date as "no event", so a thinner file
is worse than last week's file.

Outputs:
    data/calendar.json  -  list of upcoming events with dates and types

Usage:
    python3 fetch_calendar.py
"""

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

DATA_DIR = Path(__file__).parent / "data"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}

# ── Official release dates, for months the live sources don't list ────
# Source: OMB "Schedule of Release Dates for Principal Federal Economic
# Indicators" (the PDF for year N+1 comes out each autumn), which carries the
# BLS dates also shown on https://www.bls.gov/schedule/
#   2027: https://www.whitehouse.gov/wp-content/uploads/2026/10/FY2027-PFEI.pdf
# Add the next year every autumn.
STATIC_DATES = {
    "CPI": [
        "2026-01-13", "2026-02-13", "2026-03-11", "2026-04-10",
        "2026-05-12", "2026-06-10", "2026-07-14", "2026-08-12",
        "2026-09-11", "2026-10-14", "2026-11-10", "2026-12-10",
        "2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13",
        "2027-05-12", "2027-06-10", "2027-07-14", "2027-08-11",
        "2027-09-14", "2027-10-14", "2027-11-10", "2027-12-10",
    ],
    "NFP": [
        "2026-01-09", "2026-02-11", "2026-03-06", "2026-04-03",
        "2026-05-08", "2026-06-05", "2026-07-02", "2026-08-07",
        "2026-09-04", "2026-10-02", "2026-11-06", "2026-12-04",
        "2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02",
        "2027-05-07", "2027-06-04", "2027-07-02", "2027-08-06",
        "2027-09-03", "2027-10-08", "2027-11-05", "2027-12-03",
    ],
}

EVENT_TYPES = ("CPI", "NFP", "FOMC")

BLS_URLS = {
    "CPI": "https://www.bls.gov/schedule/news_release/cpi.htm",
    "NFP": "https://www.bls.gov/schedule/news_release/empsit.htm",
}
# FRED release id and the name FRED gives that release
FRED_RELEASES = {
    "CPI": (10, "Consumer Price Index"),
    "NFP": (50, "Employment Situation"),
}

# Release times in New York. The UTC time depends on US daylight saving at that date.
NEW_YORK = ZoneInfo("America/New_York")
RELEASE_TIMES_ET = {"CPI": (8, 30), "NFP": (8, 30), "FOMC": (14, 0)}


def release_time_utc(event_type: str, date: datetime) -> str:
    """'HH:MM' in UTC for a release on `date`, e.g. 13:30 in winter and 12:30 in summer."""
    hour, minute = RELEASE_TIMES_ET[event_type]
    local = datetime(date.year, date.month, date.day, hour, minute, tzinfo=NEW_YORK)
    return local.astimezone(timezone.utc).strftime("%H:%M")


def fetch_url(url: str, headers: dict | None = HEADERS) -> str:
    """Fetch a URL and return the response text."""
    print(f"  Fetching {url}")
    r = requests.get(url, headers=headers, timeout=30)
    r.raise_for_status()
    return r.text


# ── BLS HTML scraping ────────────────────────────────────────────────

def parse_bls_schedule(html: str, event_type: str) -> list[dict]:
    """Parse BLS schedule HTML page to extract release dates."""
    soup = BeautifulSoup(html, "html.parser")
    events = []
    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) >= 2:
                date_text = cells[1].get_text(strip=True)
                parsed = _parse_bls_date(date_text)
                if parsed:
                    ref = cells[0].get_text(strip=True)
                    events.append({
                        "date": parsed.strftime("%Y-%m-%d"),
                        "type": event_type,
                        "label": f"{event_type} ({ref})",
                        "time_utc": release_time_utc(event_type, parsed),
                    })
    return events


def _parse_bls_date(text: str) -> datetime | None:
    """Parse BLS date formats like 'Jun. 10, 2026'."""
    text = text.strip().replace(".", "").replace("Sept ", "Sep ")
    for fmt in ("%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


# ── FRED release calendar (mirrors the BLS dates) ────────────────────

def parse_fred_calendar(html: str, event_type: str) -> list[dict]:
    """Parse FRED's release calendar: a date row, then the releases on that date."""
    release = FRED_RELEASES[event_type][1]
    events = []
    current = None
    for row in BeautifulSoup(html, "html.parser").find_all("tr"):
        text = row.get_text(" ", strip=True)
        m = re.match(r"(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day (\w+ \d{1,2}, \d{4})", text)
        if m:
            current = datetime.strptime(m.group(1), "%B %d, %Y")
        elif current and any(a.get_text(strip=True) == release for a in row.find_all("a")):
            events.append(_release_event(event_type, current))
            current = None
    return events


def _release_event(event_type: str, dt: datetime) -> dict:
    return {
        "date": dt.strftime("%Y-%m-%d"),
        "type": event_type,
        "label": f"{event_type} ({dt.strftime('%b %Y')})",
        "time_utc": release_time_utc(event_type, dt),
    }


def static_events(event_type: str) -> list[dict]:
    """Return events from the hardcoded official dates."""
    return [_release_event(event_type, datetime.strptime(d, "%Y-%m-%d"))
            for d in STATIC_DATES[event_type]]


def fill_missing_months(live: list[dict], static: list[dict]) -> list[dict]:
    """Live dates win (they carry reschedules); static covers months they lack."""
    months = {e["date"][:7] for e in live}
    return live + [e for e in static if e["date"][:7] not in months]


def fetch_release_events(event_type: str) -> list[dict]:
    """CPI or NFP dates: BLS, else FRED, plus static dates for uncovered months."""
    today = datetime.now(timezone.utc).date()
    rid = FRED_RELEASES[event_type][0]
    fred_url = (
        f"https://fred.stlouisfed.org/releases/calendar?rid={rid}"
        f"&vs={today - timedelta(days=31)}&ve={today + timedelta(days=365)}"
    )
    live: list[dict] = []
    for name, url, headers, parse in (
        ("BLS", BLS_URLS[event_type], HEADERS, parse_bls_schedule),
        # FRED hangs on the browser User-Agent but answers requests' own
        ("FRED", fred_url, None, parse_fred_calendar),
    ):
        try:
            live = parse(fetch_url(url, headers), event_type)
            print(f"  Found {len(live)} {event_type} dates from {name}")
        except Exception as e:
            print(f"  {name} scrape failed for {event_type}: {e}")
        if live:
            break
    return fill_missing_months(live, static_events(event_type))


# ── FOMC scraping ────────────────────────────────────────────────────

def parse_fomc_calendar(html: str) -> list[dict]:
    """Parse the FOMC calendar page. Each event is dated on the meeting's last
    day, when the decision is announced."""
    soup = BeautifulSoup(html, "html.parser")
    events = []
    year = None
    # Walk headings and meeting rows in document order. The page's divs are not
    # balanced, so a year's panel can't be trusted to contain only its own rows.
    for el in soup.select(".panel-heading, .fomc-meeting"):
        if "panel-heading" in el["class"]:
            m = re.search(r"(\d{4}) FOMC Meetings", el.get_text())
            year = int(m.group(1)) if m else None
            continue
        month_el = el.select_one(".fomc-meeting__month")
        date_el = el.select_one(".fomc-meeting__date")
        if not (year and month_el and date_el):
            continue
        # "27-28", "16-17*"; anything else ("22 (notation vote)") is not a meeting
        days = re.fullmatch(r"(\d{1,2})(?:-(\d{1,2}))?\*?", date_el.get_text(strip=True))
        if not days:
            continue
        first, last = int(days.group(1)), int(days.group(2) or days.group(1))
        # "January", or "Apr/May" for a meeting that crosses into the next month
        months = month_el.get_text(strip=True).split("/")
        try:
            month = datetime.strptime(months[-1][:3], "%b").month
            if last < first and len(months) == 1:
                month += 1
            dt = datetime(year, month, last)
        except ValueError:
            continue
        events.append({
            "date": dt.strftime("%Y-%m-%d"),
            "type": "FOMC",
            "label": f"FOMC Meeting ({dt.strftime('%B')})",
            "time_utc": release_time_utc("FOMC", dt),
        })
    return events


def fetch_fomc_events() -> list[dict]:
    """Scrape FOMC meeting dates from the Fed website."""
    try:
        html = fetch_url("https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm")
        events = parse_fomc_calendar(html)
        print(f"  Found {len(events)} FOMC dates")
        return events
    except Exception as e:
        print(f"  FOMC scrape failed: {e}")
        return []


# ── Main ─────────────────────────────────────────────────────────────

def filter_upcoming(events: list[dict], days_ahead: int = 120, days_back: int = 7) -> list[dict]:
    """Keep events from N days back to N days ahead."""
    start = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%d")
    cutoff = (datetime.now(timezone.utc) + timedelta(days=days_ahead)).strftime("%Y-%m-%d")
    return [e for e in events if start <= e["date"] <= cutoff]


def types_without_upcoming(events: list[dict]) -> list[str]:
    """Event types with no date from today on."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    have = {e["type"] for e in events if e["date"] >= today}
    return [t for t in EVENT_TYPES if t not in have]


def main():
    DATA_DIR.mkdir(exist_ok=True)
    all_events: list[dict] = []
    for event_type in ("CPI", "NFP"):
        all_events.extend(fetch_release_events(event_type))
    all_events.extend(fetch_fomc_events())

    # Filter, sort, deduplicate
    upcoming = filter_upcoming(all_events, days_ahead=120)
    upcoming.sort(key=lambda e: e["date"])
    seen: set[tuple[str, str]] = set()
    unique: list[dict] = []
    for e in upcoming:
        key = (e["date"], e["type"])
        if key not in seen:
            seen.add(key)
            unique.append(e)

    missing = types_without_upcoming(unique)
    if missing:
        sys.exit(f"ERROR: no upcoming dates for {', '.join(missing)}; "
                 f"keeping the existing calendar.json")

    calendar_data = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "events": unique,
    }

    out_path = DATA_DIR / "calendar.json"
    with open(out_path, "w") as f:
        json.dump(calendar_data, f, indent=2)
    print(f"Wrote {out_path} ({len(unique)} upcoming events)")
    for e in unique:
        print(f"  {e['date']}  {e['type']:4s}  {e['label']}")


if __name__ == "__main__":
    main()
