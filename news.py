"""Daily news-volume counts per market from GDELT (worldwide online news,
2017 on), for the unscheduled news-failure test in omhf.

For each market three searches are counted per UTC day:
  all   the market's own name words (attention)
  up    name words AND words for news that should lift the price
  down  name words AND words for news that should push it down
Word lists are fixed here before any result is seen (omhf docs/decisions.md,
2026-12-12); changing one starts a new list version and a new column set.

Output: data/external/news/gdelt_daily.csv
  date, market, search, list_version, articles, all_articles
(articles = matching English articles that day; all_articles = every English
article GDELT monitored that day, for normalising.)

    python news.py                 recent days, then backfill within the time budget
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from feeds import UA, Recorder, Refused, merge_store  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

OUT = ROOT / "data" / "external" / "news" / "gdelt_daily.csv"
API = "https://api.gdeltproject.org/api/v2/doc/doc"
START = date(2017, 1, 1)
LIST_VERSION = 1
PAUSE_S = 30.0                # GDELT asks for one request per 5 s, but throttles GitHub's shared runners far harder
CHUNK_DAYS = 360              # split in two when GDELT answers a long span at coarser than daily
RUN_BUDGET_S = 35 * 60
RECENT_DAYS = 10

AG_UP = ['drought', 'frost', '"crop failure"', '"crop damage"', '"export ban"', 'flooding']
AG_DOWN = ['"record crop"', '"bumper crop"', '"record harvest"', 'glut', '"crop surplus"']
CRYPTO_UP = ['"ETF approval"', '"ETF approved"', '"strategic reserve"', 'adoption']
CRYPTO_DOWN = ['hack', 'hacked', 'ban', 'crackdown', 'quantum', 'collapse', 'bankruptcy', 'fraud']
MARKETS = {
    "ZC": (['corn'], AG_UP, AG_DOWN),
    "ZS": (['soybeans', 'soybean'], AG_UP, AG_DOWN),
    "ZW": (['wheat'], AG_UP + ['war'], AG_DOWN),
    "KC": (['coffee'], AG_UP, AG_DOWN),
    "CC": (['cocoa'], AG_UP + ['disease'], AG_DOWN),
    "SB": (['sugarcane', '"sugar prices"', '"sugar crop"'], AG_UP, AG_DOWN),
    "CT": (['cotton'], AG_UP, AG_DOWN),
    "CL": (['"crude oil"', '"oil prices"'],
           ['"supply disruption"', '"pipeline attack"', '"production cut"', 'sanctions', '"refinery outage"', '"tanker attack"'],
           ['"production increase"', '"supply glut"', '"output hike"', '"demand slump"', '"inventory build"']),
    "NG": (['"natural gas"'], ['"cold snap"', '"polar vortex"', '"freeze-off"', 'heatwave'],
           ['"mild weather"', '"warm winter"', '"storage surplus"', '"LNG outage"']),
    "HG": (['copper'], ['"mine strike"', '"mine closure"', '"mine accident"', '"supply disruption"'],
           ['"demand slump"', '"China slowdown"', 'glut']),
    "GC": (['"gold price"', '"gold prices"'], ['war', 'invasion', '"bank failure"', '"central bank buying"'],
           ['ceasefire', '"peace deal"']),
    "BTC": (['bitcoin'], CRYPTO_UP, CRYPTO_DOWN),
    "ETH": (['ethereum'], CRYPTO_UP, CRYPTO_DOWN),
    "NQ": (['Nasdaq', 'Nvidia', 'Apple', 'Microsoft', 'Amazon', 'Alphabet'],
           ['"blowout earnings"', '"record revenue"', '"raises guidance"', 'breakthrough'],
           ['scandal', 'antitrust', 'probe', '"export ban"', 'tariff', '"guidance cut"', 'resigns']),
}


def group(words: list[str]) -> str:
    return words[0] if len(words) == 1 else "(" + " OR ".join(words) + ")"


def query(market: str, search: str) -> str:
    names, up, down = MARKETS[market]
    q = group(names)
    if search == "up":
        q += " " + group(up)
    elif search == "down":
        q += " " + group(down)
    return q + " sourcelang:english"


def get(url: str) -> bytes:
    """GET with long waits on 429 (GDELT's throttle), short ones otherwise."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    last = None
    for i, wait in enumerate((60, 0)):
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = type(e).__name__ + (f" {e.code}" if hasattr(e, "code") else "")
            if wait:
                time.sleep(wait if getattr(e, "code", None) == 429 else 5)
    if last and last.endswith("429"):
        raise Throttled("GDELT throttled this runner (429)")
    raise RuntimeError(f"GET failed after 2 tries ({last})")


class Throttled(Exception):
    pass


class NotDaily(Exception):
    pass


def parse(raw: bytes) -> pd.DataFrame:
    """timelinevolraw JSON -> date, articles, all_articles (summed to UTC days)."""
    j = json.loads(raw.decode("utf-8", "replace") or "{}")
    rows = []
    for s in j.get("timeline", []):
        for p in s.get("data", []):
            rows.append({"date": datetime.strptime(p["date"][:8], "%Y%m%d").strftime("%Y-%m-%d"),
                         "articles": int(p.get("value", 0)), "all_articles": int(p.get("norm", 0))})
    if not rows:
        return pd.DataFrame(columns=["date", "articles", "all_articles"])
    return pd.DataFrame(rows).groupby("date", as_index=False).sum()


def fetch(market: str, search: str, a: date, b: date) -> pd.DataFrame:
    params = {"query": query(market, search), "mode": "timelinevolraw", "format": "json",
              "startdatetime": a.strftime("%Y%m%d000000"), "enddatetime": b.strftime("%Y%m%d235959"),
              "timelinesmooth": "0"}
    raw = get(API + "?" + urllib.parse.urlencode(params))
    if raw.lstrip()[:1] != b"{":
        raise RuntimeError("GDELT did not return JSON: " + raw[:120].decode("utf-8", "replace").strip())
    df = parse(raw)
    span = (b - a).days + 1
    if df.empty:          # valid answer, no matching articles: record zeros so the span counts as held
        df = pd.DataFrame({"date": pd.date_range(a, b).strftime("%Y-%m-%d"), "articles": 0, "all_articles": 0})
    elif span > 3 and len(df) < 0.8 * span:
        raise NotDaily(f"{len(df)} points for {span} days")
    df["market"], df["search"], df["list_version"] = market, search, LIST_VERSION
    return df[["date", "market", "search", "list_version", "articles", "all_articles"]]


def chunks(a: date, b: date, days: int = CHUNK_DAYS):
    while a <= b:
        e = min(b, a + timedelta(days=days - 1))
        yield a, e
        a = e + timedelta(days=1)


def crowded_now(hi: float = 90.0, lo: float = 10.0) -> list[str]:
    """Markets whose latest COT index is at an extreme: the only ones a live
    news failure can come from (Michael, Dec 13)."""
    p = ROOT / "data" / "derived" / "crowding" / "history.csv"
    if not p.exists():
        return list(MARKETS)
    h = pd.read_csv(p, usecols=["symbol", "report_date", "primary_index"], dtype={"report_date": str})
    last = h.sort_values("report_date").groupby("symbol").tail(1).set_index("symbol")["primary_index"]
    return [m for m in MARKETS if m in last and (last[m] >= hi or last[m] <= lo)]


def held() -> set[tuple]:
    if not OUT.exists():
        return set()
    d = pd.read_csv(OUT, dtype=str)
    return set(zip(d["market"], d["search"], d["date"].str[:7]))


def main(argv=None) -> int:
    t0 = time.monotonic()
    rec = Recorder()
    today = datetime.now(timezone.utc).date()
    have = held()
    jobs = []
    if os.environ.get("NEWS_RECENT", "1") != "0":      # the daily run refreshes the last 10 days, crowded markets only
        for m in crowded_now():
            for s in ("all", "up", "down"):
                jobs.append((m, s, today - timedelta(days=RECENT_DAYS), today, True))
    for a, b in chunks(START, today - timedelta(days=RECENT_DAYS + 1)):
        for m in MARKETS:
            for s in ("all", "up", "down"):
                if (m, s, a.strftime("%Y-%m")) not in have or (m, s, b.strftime("%Y-%m")) not in have:
                    jobs.append((m, s, a, b, False))
    print(f"{len(jobs)} searches to run", flush=True)
    throttled = 0
    for m, s, a, b, recent in jobs:
        if time.monotonic() - t0 > RUN_BUDGET_S:
            rec.add("gdelt budget", "ok", "time budget reached; the next run continues the backfill", 0)
            break
        t = time.monotonic()
        name = f"gdelt {m} {s} {a:%Y-%m}"
        try:
            try:
                parts = [fetch(m, s, a, b)]
            except NotDaily:
                mid = a + timedelta(days=(b - a).days // 2)
                time.sleep(PAUSE_S)
                parts = [fetch(m, s, a, mid)]
                time.sleep(PAUSE_S)
                parts.append(fetch(m, s, mid + timedelta(days=1), b))
            df = pd.concat(parts, ignore_index=True)
            st, msg = merge_store(OUT, df, ["date", "market", "search", "list_version"], revises=True, partial=True)
            rec.add(name, st, msg, time.monotonic() - t)
        except Throttled as e:
            rec.add(name, "warn", str(e), time.monotonic() - t)
            throttled += 1
        except Refused as e:
            rec.add(name, "warn", str(e), time.monotonic() - t)
        except Exception as e:  # noqa: BLE001
            rec.add(name, "FAIL", f"{type(e).__name__}: {e}"[:200], time.monotonic() - t)
        time.sleep(PAUSE_S)
    fails = sum(r[1] == "FAIL" for r in rec.rows)
    print(f"{throttled} searches throttled (429), {fails} failed otherwise", flush=True)
    # Throttling is GDELT's choice and the backfill simply resumes next run, so it
    # never alerts; other failures (bad answers, code errors) do when they dominate.
    return 1 if fails and fails * 2 >= len(rec.rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
