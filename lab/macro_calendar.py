from __future__ import annotations

import html as html_lib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple
from zoneinfo import ZoneInfo

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
CALENDAR_PATH = REPO_ROOT / "lab" / "results" / "us_macro_calendar_2022_2026.json"
NY_TZ = ZoneInfo("America/New_York")
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"

FED_FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
BLS_SCHEDULE_URL = "https://www.bls.gov/schedule/{year}/home.htm"
YEARS = (2022, 2023, 2024, 2025, 2026)


def _strip_tags(text: str) -> str:
    cleaned = re.sub(r"<[^>]+>", " ", text)
    return " ".join(html_lib.unescape(cleaned).split())


def _parse_fomc_events(fomc_html: str) -> List[Dict[str, Any]]:
    # Keep only official FOMC rate-decision statement links (excludes notation-vote framework notes
    # like the 2025-08-22 Statement on Longer-Run Goals). Regular statements drop at 14:00 America/New_York.
    blocks = fomc_html.split('fomc-meeting__month')
    dates_set = set()
    for blk in blocks[1:]:
        blk_chunk = blk.split("fomc-meeting__minutes")[0]
        if "(notation vote)" in blk_chunk.lower():
            continue
        if "Implementation Note" not in blk_chunk and "Press Conference" not in blk_chunk:
            continue
        for ds in re.findall(r"monetary(202[2-6]\d{4})a\.htm", blk_chunk):
            dates_set.add(ds)
    dates = sorted(dates_set)
    events: List[Dict[str, Any]] = []
    for ds in dates:
        dt_ny = datetime(
            int(ds[0:4]),
            int(ds[4:6]),
            int(ds[6:8]),
            14,
            0,
            tzinfo=NY_TZ,
        )
        dt_utc = dt_ny.astimezone(timezone.utc)
        events.append(
            {
                "event_type": "FOMC",
                "title": "FOMC Statement & Rate Decision",
                "source": FED_FOMC_URL,
                "local_ny": dt_ny.strftime("%Y-%m-%d %H:%M %Z"),
                "utc_iso": dt_utc.isoformat(),
                "timestamp_ms": int(dt_utc.timestamp() * 1000),
                "year": int(ds[0:4]),
            }
        )
    return events


def _parse_bls_year_events(year: int, bls_html: str) -> List[Dict[str, Any]]:
    rows = re.findall(r'<tr class="release-list-(?:odd|even)-row">(.*?)</tr>', bls_html, flags=re.S)
    events: List[Dict[str, Any]] = []
    for row in rows:
        m_date = re.search(r'<td class="date-cell">(.*?)</td>', row, flags=re.S)
        m_time = re.search(r'<td class="time-cell">(.*?)</td>', row, flags=re.S)
        m_desc = re.search(r'<td class="desc-cell">(.*?)</td>', row, flags=re.S)
        if not (m_date and m_time and m_desc):
            continue
        m_strong = re.search(r"<strong>(.*?)</strong>", m_desc.group(1), flags=re.S)
        if not m_strong:
            continue
        title = _strip_tags(m_strong.group(1))
        if title == "Consumer Price Index":
            ev_type = "CPI"
        elif title == "Employment Situation":
            ev_type = "NFP"
        else:
            continue

        date_str = _strip_tags(m_date.group(1))
        time_str = _strip_tags(m_time.group(1))
        if not time_str:
            time_str = "08:30 AM"
        dt_naive = datetime.strptime(f"{date_str} {time_str}", "%A, %B %d, %Y %I:%M %p")
        dt_ny = dt_naive.replace(tzinfo=NY_TZ)
        dt_utc = dt_ny.astimezone(timezone.utc)
        desc_full = _strip_tags(m_desc.group(1))
        events.append(
            {
                "event_type": ev_type,
                "title": desc_full,
                "source": BLS_SCHEDULE_URL.format(year=year),
                "local_ny": dt_ny.strftime("%Y-%m-%d %H:%M %Z"),
                "utc_iso": dt_utc.isoformat(),
                "timestamp_ms": int(dt_utc.timestamp() * 1000),
                "year": dt_ny.year,
            }
        )
    return events


def _validate_counts(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    counts: Dict[str, Dict[str, int]] = {"FOMC": {}, "CPI": {}, "NFP": {}}
    for ev in events:
        et = str(ev["event_type"])
        yr = str(ev["year"])
        counts.setdefault(et, {})
        counts[et][yr] = counts[et].get(yr, 0) + 1

    totals = {et: sum(v.values()) for et, v in counts.items()}
    for yr in YEARS:
        ys = str(yr)
        f_cnt = counts["FOMC"].get(ys, 0)
        c_cnt = counts["CPI"].get(ys, 0)
        n_cnt = counts["NFP"].get(ys, 0)
        if f_cnt < 7:
            raise ValueError(f"Unexpected FOMC count for {yr}: {f_cnt}")
        if c_cnt < 10:
            raise ValueError(f"Unexpected CPI count for {yr}: {c_cnt}")
        if n_cnt < 10:
            raise ValueError(f"Unexpected NFP count for {yr}: {n_cnt}")
    return {"totals": totals, "by_year": counts}


def fetch_and_save_macro_calendar(out_path: Path = CALENDAR_PATH) -> Dict[str, Any]:
    headers = {"User-Agent": USER_AGENT}
    raw_events: List[Dict[str, Any]] = []
    with httpx.Client(timeout=20.0, follow_redirects=True, headers=headers) as client:
        r_fed = client.get(FED_FOMC_URL)
        r_fed.raise_for_status()
        raw_events.extend(_parse_fomc_events(r_fed.text))

        for yr in YEARS:
            r_bls = client.get(BLS_SCHEDULE_URL.format(year=yr))
            r_bls.raise_for_status()
            raw_events.extend(_parse_bls_year_events(yr, r_bls.text))

    # Deduplicate by (event_type, timestamp_ms) and sort chronologically
    dedup: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for ev in raw_events:
        dedup[(str(ev["event_type"]), int(ev["timestamp_ms"]))] = ev
    ordered = [dedup[k] for k in sorted(dedup.keys(), key=lambda x: (x[1], x[0]))]

    stats = _validate_counts(ordered)
    payload: Dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "timezone_rule": "America/New_York -> UTC (auto EST/EDT); FOMC assumed 14:00 NY time; BLS exact row time",
        "years": list(YEARS),
        "sources": {
            "FOMC": FED_FOMC_URL,
            "CPI_NFP": "https://www.bls.gov/schedule/{year}/home.htm",
        },
        "counts": stats,
        "events": ordered,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return payload


def load_macro_calendar(path: Path = CALENDAR_PATH, refresh: bool = False) -> Dict[str, Any]:
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding="utf-8"))
    return fetch_and_save_macro_calendar(out_path=path)


if __name__ == "__main__":
    data = load_macro_calendar(refresh=True)
    print("Saved:", CALENDAR_PATH)
    print("Totals:", data["counts"]["totals"])
    print("By year:", json.dumps(data["counts"]["by_year"], indent=2))
    print("Sample FOMC:", [e["local_ny"] for e in data["events"] if e["event_type"] == "FOMC"][:5], "...", [e["local_ny"] for e in data["events"] if e["event_type"] == "FOMC"][-5:])
    # Flag any FOMC year with != 8 entries so we can inspect immediately
    for yr, cnt in sorted(data["counts"]["by_year"]["FOMC"].items()):
        if cnt != 8:
            print(f"FOMC {yr} ({cnt}):", [e["local_ny"] for e in data["events"] if e["event_type"] == "FOMC" and str(e["year"]) == yr])
    for et in ("CPI", "NFP"):
        for yr, cnt in sorted(data["counts"]["by_year"][et].items()):
            if cnt != 12:
                print(f"{et} {yr} ({cnt}):", [(e["local_ny"], e["title"]) for e in data["events"] if e["event_type"] == et and str(e["year"]) == yr])
