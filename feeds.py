#!/usr/bin/env python3
"""
External data feeds for the fund (cloud collector).

Deterministic, idempotent fetchers from primary sources. No LLM, no API keys.
Runs from GitHub Actions and commits CSVs under data/external/:

  vol/<INDEX>.csv            Cboe volatility indices, full daily history
  fred/<SERIES>.csv          FRED series (credit, rates, liquidity, NASDAQ-100)
  cot/<report>/<YEAR>.csv    CFTC Commitments of Traders, futures only, by year
  cot/markets.csv            contract code -> market name and group
  cot/releases.csv           when each report date became public

Rules
- Never drops a row: if a source truncates its history (FRED's ICE spreads did
  in 2023), the rows we already hold are kept and the run reports a warning.
- Refuses an update that changes more than 2% of already-held values, unless the
  series is known to revise its history (NFCI). That catches a source returning
  garbage instead of silently overwriting good data.
- Point-in-time: git history is the vintage record. Any file as of any commit is
  exactly what we knew then, so revised series can be replayed without lookahead.

Usage:
  python feeds.py                 # everything
  python feeds.py --only vol fred # a subset
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
EXT = ROOT / "data" / "external"
NY = ZoneInfo("America/New_York")
UA = "Mozilla/5.0 (personal research; daily market data collector)"
REVISION_LIMIT = 0.02

# ── sources ────────────────────────────────────────────────────────────────
CBOE_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/{sym}_History.csv"
VOL_INDICES = [
    "VIX", "VIX9D", "VIX3M", "VIX6M", "VVIX", "VXN", "RVX", "SKEW",
    "GVZ", "OVX", "VXEEM",
]

FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"
# The public CSV link times out from GitHub's runners (seen 2026-10-28), so the
# official API is used whenever the repo has a FRED_API_KEY secret.
FRED_API = "https://api.stlouisfed.org/fred/series/observations"
# series id -> revises its own history (skip the 2% revision guard)
FRED_SERIES = {
    # credit (Moody's back to the 1980s; ICE OAS only ~3 years since 2023)
    "BAA10Y": False, "AAA10Y": False, "BAMLH0A0HYM2": False, "BAMLC0A0CM": False,
    # equities with long history; VXN from 2001 (Cboe's own file starts in 2009)
    "NASDAQ100": False, "NASDAQCOM": False, "VXNCLS": False,
    # rates and inflation expectations
    "DGS3MO": False, "DGS2": False, "DGS10": False, "T10Y2Y": False,
    "T10Y3M": False, "DFII10": False, "T10YIE": False,
    # financial conditions and liquidity
    "NFCI": True, "ANFCI": True, "WALCL": False, "RRPONTSYD": False, "WTREGEN": False,
    # dollar, oil, labor
    "DTWEXBGS": False, "DCOILWTICO": False, "ICSA": True,
}

COT_API = "https://publicreporting.cftc.gov/resource/{ds}.json"
COT_FIRST_YEAR = 2006  # TFF and disaggregated reports start in 2006
COT_META = ["market_and_exchange_names", "commodity_name", "commodity_group_name",
            "commodity_subgroup_name", "contract_units"]
COT_REPORTS = {
    "legacy": ("6dca-aqww", [
        "open_interest_all",
        "noncomm_positions_long_all", "noncomm_positions_short_all", "noncomm_postions_spread_all",
        "comm_positions_long_all", "comm_positions_short_all",
        "nonrept_positions_long_all", "nonrept_positions_short_all",
        "traders_noncomm_long_all", "traders_noncomm_short_all",
    ]),
    "tff": ("gpe5-46if", [
        "open_interest_all",
        "dealer_positions_long_all", "dealer_positions_short_all",
        "asset_mgr_positions_long", "asset_mgr_positions_short",
        "lev_money_positions_long", "lev_money_positions_short", "lev_money_positions_spread",
        "other_rept_positions_long", "other_rept_positions_short",
        "nonrept_positions_long_all", "nonrept_positions_short_all",
    ]),
    "disagg": ("72hh-3qpy", [
        "open_interest_all",
        "prod_merc_positions_long", "prod_merc_positions_short",
        "swap_positions_long_all", "swap__positions_short_all",
        "m_money_positions_long_all", "m_money_positions_short_all", "m_money_positions_spread",
        "other_rept_positions_long", "other_rept_positions_short",
        "nonrept_positions_long_all", "nonrept_positions_short_all",
    ]),
}
COT_REFRESH_DAYS = 63  # re-pull the last 9 weeks every run to catch corrections
# The first backfill (2006 on) is slow through CFTC's API, so each run spends at
# most this long on missing years, newest first, commits, and the next run
# continues. The current year is always refreshed.
BACKFILL_BUDGET_S = 600
RUN_BUDGET_S = 1200  # stop starting new fetches after 20 minutes
RUN_STARTED = time.monotonic()


# ── http ───────────────────────────────────────────────────────────────────
def http_get(url: str, tries: int = 3, timeout: int = 60) -> bytes:
    # Errors never include the URL, which can carry an API key.
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last = type(e).__name__ + (f" {e.code}" if hasattr(e, "code") else "") + \
                (": timed out" if "timed out" in str(e) else "")
            if i < tries - 1:
                time.sleep(5 * 2 ** i)
    raise RuntimeError(f"GET failed after {tries} tries ({last})")


# ── safe merge ─────────────────────────────────────────────────────────────
class Refused(Exception):
    pass


def merge_store(path: Path, new: pd.DataFrame, keys: list[str], revises: bool = False,
                partial: bool = False) -> tuple[str, str]:
    """Union new rows into the CSV at path. Returns (status, message).
    status: saved | same | warn (saved, but the source dropped rows we keep).
    partial=True means `new` is only a recent window, so missing older rows
    are expected rather than a sign the source truncated its history."""
    if new.empty:
        raise Refused("source returned no rows")
    new = new.drop_duplicates(keys, keep="last")
    if path.exists():
        old = pd.read_csv(path, dtype={k: str for k in keys})
    else:
        old = pd.DataFrame(columns=new.columns)

    for k in keys:
        new[k] = new[k].astype(str)
    vals = [c for c in new.columns if c not in keys]
    note = ""
    if not old.empty:
        o = old.set_index(keys)
        n = new.set_index(keys)
        common = o.index.intersection(n.index)
        dropped = 0 if partial else len(o.index.difference(n.index))
        shared_cols = [c for c in vals if c in o.columns]
        if len(common) and shared_cols:
            a = o.loc[common, shared_cols].apply(pd.to_numeric, errors="coerce")
            b = n.loc[common, shared_cols].apply(pd.to_numeric, errors="coerce")
            changed = ~np.isclose(a.to_numpy(float), b.to_numpy(float),
                                  rtol=1e-6, atol=1e-9, equal_nan=True)
            share = float(changed.mean())
            if share > REVISION_LIMIT and not revises:
                raise Refused(f"{share:.1%} of held values would change; kept old data")
            if changed.any():
                note += f"{int(changed.sum())} values revised. "
        if dropped:
            note += f"source no longer has {dropped} rows we hold; kept them. "
        merged = pd.concat([o.loc[o.index.difference(n.index)], n]).reset_index()
    else:
        merged = new

    merged = merged.sort_values(keys).reset_index(drop=True)
    cols = keys + [c for c in merged.columns if c not in keys]
    merged = merged[cols]

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    merged.to_csv(tmp, index=False, float_format="%.10g")
    truncated = "no longer has" in note
    before = path.read_bytes() if path.exists() else b""
    if before == tmp.read_bytes():
        tmp.unlink()
        return ("warn" if truncated else "same"), f"{len(merged)} rows, unchanged. {note}".strip()
    tmp.replace(path)
    added = len(merged) - len(old)
    return ("warn" if truncated else "saved"), f"{len(merged)} rows (+{added}). {note}".strip()


# ── Cboe volatility indices ────────────────────────────────────────────────
def fetch_vol(sym: str) -> pd.DataFrame:
    raw = http_get(CBOE_URL.format(sym=sym))
    df = pd.read_csv(io.BytesIO(raw))
    df.columns = [c.strip().lower() for c in df.columns]
    if "date" not in df.columns:
        raise ValueError(f"unexpected columns {list(df.columns)}")
    df["date"] = pd.to_datetime(df["date"], format="%m/%d/%Y").dt.strftime("%Y-%m-%d")
    for c in df.columns:
        if c != "date":
            df[c] = pd.to_numeric(df[c], errors="coerce")
    if sym.lower() in df.columns and "close" not in df.columns:
        df = df.rename(columns={sym.lower(): "close"})
    return df.dropna(subset=[c for c in df.columns if c != "date"], how="all")


# ── FRED ───────────────────────────────────────────────────────────────────
def fetch_fred(sid: str) -> pd.DataFrame:
    key = os.environ.get("FRED_API_KEY", "").strip()
    if key:
        q = urllib.parse.urlencode({"series_id": sid, "api_key": key, "file_type": "json"})
        obs = json.loads(http_get(f"{FRED_API}?{q}", tries=3, timeout=60))["observations"]
        df = pd.DataFrame(obs)[["date", "value"]]
    else:
        raw = http_get(FRED_URL.format(sid=sid), tries=1, timeout=30)
        df = pd.read_csv(io.BytesIO(raw))
        if df.shape[1] < 2:
            raise ValueError("unexpected FRED csv")
        df = df.iloc[:, :2]
        df.columns = ["date", "value"]
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna(subset=["value"])
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    return df


# ── CFTC Commitments of Traders ────────────────────────────────────────────
def cot_release_nominal(report_date: date) -> datetime:
    """Positions as of Tuesday are published Friday 3:30 PM ET. Federal
    holidays push it later; first_seen_utc in releases.csv records the truth
    for reports collected live."""
    return datetime.combine(report_date + timedelta(days=3), dtime(15, 30), tzinfo=NY)


def fetch_cot(ds: str, cols: list[str], start: date, end: date) -> pd.DataFrame:
    select = ["report_date_as_yyyy_mm_dd", "cftc_contract_market_code"] + COT_META + cols
    rows, off, limit = [], 0, 50000
    while True:
        q = {
            "$select": ",".join(select),
            "$where": (f"report_date_as_yyyy_mm_dd >= '{start.isoformat()}T00:00:00' AND "
                       f"report_date_as_yyyy_mm_dd < '{end.isoformat()}T00:00:00'"),
            "$order": "report_date_as_yyyy_mm_dd,cftc_contract_market_code",
            "$limit": str(limit),
            "$offset": str(off),
        }
        page = json.loads(http_get(COT_API.format(ds=ds) + "?" + urllib.parse.urlencode(q)))
        rows.extend(page)
        if len(page) < limit:
            break
        off += limit
    df = pd.DataFrame(rows, columns=select)
    if df.empty:
        return df
    df = df.rename(columns={"report_date_as_yyyy_mm_dd": "report_date",
                            "cftc_contract_market_code": "code"})
    df["report_date"] = df["report_date"].str[:10]
    df["code"] = df["code"].str.strip()
    for c in cols:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def update_cot_markets(meta: pd.DataFrame, report: str) -> None:
    path = EXT / "cot" / "markets.csv"
    m = meta.sort_values("report_date").drop_duplicates("code", keep="last")
    m = m[["code"] + COT_META].assign(report=report, last_seen=m["report_date"])
    old = pd.read_csv(path, dtype=str) if path.exists() else pd.DataFrame(columns=m.columns)
    out = pd.concat([old, m.astype(str)], ignore_index=True)
    out = (out.sort_values("last_seen")
              .drop_duplicates(["code", "report"], keep="last")  # newest name wins
              .sort_values(["report", "code"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(path, index=False)


def update_cot_releases(report_dates: set[str], now: datetime) -> None:
    path = EXT / "cot" / "releases.csv"
    old = pd.read_csv(path, dtype=str) if path.exists() else pd.DataFrame(
        columns=["report_date", "release_nominal_et", "first_seen_utc", "backfilled"])
    have = set(old["report_date"])
    add = []
    for d in sorted(report_dates - have):
        nominal = cot_release_nominal(date.fromisoformat(d))
        late = now - nominal.astimezone(timezone.utc) > timedelta(days=4)
        add.append({"report_date": d,
                    "release_nominal_et": nominal.strftime("%Y-%m-%d %H:%M"),
                    "first_seen_utc": now.isoformat(timespec="seconds"),
                    "backfilled": str(bool(late))})
    if add:
        out = pd.concat([old, pd.DataFrame(add)], ignore_index=True).sort_values("report_date")
        path.parent.mkdir(parents=True, exist_ok=True)
        out.to_csv(path, index=False)


class Recorder:
    """Collects per-feed results and rewrites _last_run.csv after every feed,
    so a run cut off by the step timeout still leaves a readable status."""

    def __init__(self):
        self.rows: list[tuple[str, str, str, float]] = []

    def add(self, name: str, status: str, msg: str, secs: float) -> None:
        self.rows.append((name, status, msg, round(secs, 1)))
        print(f"{name:22s} {status:5s} {secs:6.1f}s  {msg}", flush=True)
        EXT.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(self.rows, columns=["feed", "status", "detail", "seconds"]).to_csv(
            EXT / "_last_run.csv", index=False)

    @property
    def failed(self) -> bool:
        return any(r[1] == "FAIL" for r in self.rows)


def out_of_time() -> bool:
    return time.monotonic() - RUN_STARTED > RUN_BUDGET_S


def run_cot(report: str, now: datetime, rec: Recorder) -> None:
    ds, cols = COT_REPORTS[report]
    today = now.date()
    refresh_from = today - timedelta(days=COT_REFRESH_DAYS)
    seen_dates: set[str] = set()
    for y in range(today.year, COT_FIRST_YEAR - 1, -1):
        path = EXT / "cot" / report / f"{y}.csv"
        if path.exists() and date(y, 12, 31) < refresh_from:
            continue  # closed year already held
        start = date(y, 1, 1) if not path.exists() else max(date(y, 1, 1), refresh_from)
        name = f"cot/{report}/{y}"
        t0 = time.monotonic()
        if out_of_time() or (not path.exists() and y != today.year and
                             t0 - RUN_STARTED > BACKFILL_BUDGET_S):
            rec.add(name, "todo", "deferred to the next run", 0)
            continue
        try:
            df = fetch_cot(ds, cols, start, date(y + 1, 1, 1))
            if df.empty:
                rec.add(name, "same", "no rows in window", time.monotonic() - t0)
                continue
            update_cot_markets(df[["report_date", "code"] + COT_META], report)
            seen_dates |= set(df["report_date"])
            status, msg = merge_store(path, df[["report_date", "code"] + cols],
                                      ["report_date", "code"], partial=path.exists())
        except Refused as e:
            status, msg = "FAIL", str(e)[:300]
        except Exception as e:
            rec.add(name, "FAIL", str(e)[:300], time.monotonic() - t0)
            break  # API trouble: don't spend the run retrying every year
        rec.add(name, status, msg, time.monotonic() - t0)
    if seen_dates:
        update_cot_releases(seen_dates, now)


def check_bar_history(path: Path, new: pd.DataFrame, settle_days: int = 5) -> None:
    """Yahoo finalizes the last few bars after the fact, so those may change.
    Older closes must match what we hold to 0.5%, or the update is refused."""
    if not path.exists():
        return
    old = pd.read_csv(path, dtype={"date": str}).set_index("date")["close"]
    nw = new.set_index("date")["close"]
    common = old.index.intersection(nw.index).sort_values()[:-settle_days]
    if len(common):
        diff = ((nw[common] - old[common]).abs() / old[common].abs()).max()
        if diff > 0.005:
            raise Refused(f"held closes would change by up to {diff:.1%}; kept old data")


def run_bars(rec: Recorder) -> None:
    import feeds_more as M
    bdir = EXT / "bars"
    t0 = time.monotonic()
    if out_of_time():
        rec.add("bars", "todo", "deferred to the next run", 0)
        return
    new = [t for t in M.BARS if not (bdir / M.bar_file(t)).exists()]
    held = [t for t in M.BARS if t not in new]
    got: dict = {}
    try:
        if new:
            got.update(M.fetch_bars(new, "max"))
        if held:
            got.update(M.fetch_bars(held, "1mo"))
        # A split rewrites the whole split-adjusted history: reload it in full.
        split = [t for t in held if t in got and "splits" in got[t]
                 and (got[t]["splits"].fillna(0) != 0).any()]
        if split:
            got.update(M.fetch_bars(split, "max"))
    except Exception as e:
        rec.add("bars", "FAIL", f"Yahoo download failed: {type(e).__name__}: {str(e)[:150]}",
                time.monotonic() - t0)
        return
    # A futures row dated today isn't finished until midnight in New York.
    got = {t: M.finished_only(t, f) for t, f in got.items()}
    # CME crypto futures: sessions rebuilt from hourly bars from the cutover on.
    # The first rebuild replaces Yahoo's daily rows for those dates, so the
    # held-close check is skipped once; a marker file records that it ran.
    crypto: dict = {}
    try:
        crypto = M.fetch_crypto_sessions(M.CRYPTO_SESSIONS)
    except Exception as e:
        rec.add("bars/crypto-sessions", "FAIL", f"hourly download failed: {type(e).__name__}", 0)
    for t in M.CRYPTO_SESSIONS:
        if t not in crypto:
            rec.add(f"bars/{t} sessions", "FAIL", "no hourly data from Yahoo; kept old rows", 0)
    marker = bdir / "_crypto_sessions.json"
    rebuilt = set(json.loads(marker.read_text())) if marker.exists() else set()
    for t, f in crypto.items():
        path = bdir / M.bar_file(t)
        try:
            if t in rebuilt:
                check_bar_history(path, f)
            status, msg = merge_store(path, f, ["date"], revises=True, partial=True)
            if t not in rebuilt:
                msg = "rebuilt from hourly bars from " + M.CRYPTO_CUTOVER + ". " + msg
                rebuilt.add(t)
                marker.write_text(json.dumps(sorted(rebuilt)) + "\n")
        except Refused as e:
            status, msg = "FAIL", str(e)[:300]
        rec.add(f"bars/{t} sessions", status, msg, 0)
    for t in M.BARS:
        name, path = f"bars/{t}", bdir / M.bar_file(t)
        if t in M.CRYPTO_SESSIONS and t in held:
            continue   # held crypto futures take the hourly sessions only, never the daily rows
        if t not in got:
            rec.add(name, "FAIL", "no data from Yahoo", 0)
            continue
        if got[t].empty:       # Yahoo answered, but only with today's unfinished row
            rec.add(name, "same", "today's row isn't finished yet; kept old rows", 0)
            continue
        try:
            if t not in split:
                check_bar_history(path, got[t])
            status, msg = merge_store(path, got[t], ["date"], revises=True,
                                      partial=t in held and t not in split)
            if t in split:
                msg = "split: history reloaded. " + msg
        except Refused as e:
            status, msg = "FAIL", str(e)[:300]
        rec.add(name, status, msg, 0)


def run_events(rec: Recorder, now: datetime) -> None:
    import feeds_more as M
    ev = EXT / "events"
    today = now.astimezone(NY).date().isoformat()
    jobs = [("events/fomc", M.fetch_fomc, "fomc.csv", ["date"]),
            ("events/earnings", lambda: M.fetch_earnings(M.EARNINGS), "earnings.csv", ["symbol", "date"]),
            ("events/auctions", M.fetch_auctions, "auctions.csv", ["date", "term"])]
    if os.environ.get("FRED_API_KEY", "").strip():
        jobs.insert(0, ("events/macro", M.fetch_macro, "macro.csv", ["date", "event"]))
    else:
        rec.add("events/macro", "todo", "waiting for the FRED_API_KEY repo secret", 0)
    for name, fn, fname, keys in jobs:
        t0 = time.monotonic()
        if out_of_time():
            rec.add(name, "todo", "deferred to the next run", 0)
            continue
        try:
            df = fn()
            status, msg = M.merge_calendar(ev / fname, df, keys, today)
            errs = getattr(df, "attrs", {}).get("errors")
            if errs:
                status, msg = "warn", msg + f". No data for: {', '.join(errs)[:150]}"
        except Exception as e:
            status, msg = "FAIL", f"{type(e).__name__}: {str(e)[:250]}"
        rec.add(name, status, msg, time.monotonic() - t0)
    import calendars as K
    for cname, fn in K.SOURCES.items():
        t0 = time.monotonic()
        path = ev / f"{cname}.csv"
        if cname == "fomc_history" and path.exists():
            continue                                    # 2000-2020 is fixed history
        if out_of_time():
            rec.add(f"events/{cname}", "todo", "deferred to the next run", 0)
            continue
        try:
            if cname == "central_banks" and path.exists():
                have = pd.read_csv(path, dtype=str).groupby("event").size().to_dict()
                df = fn(today, False, have)             # backfills any bank still short of history
            else:
                df = fn(today, not path.exists())       # full history only on the first run
            status, msg = M.merge_calendar(path, df, ["date", "event"], today)
            errs = getattr(df, "attrs", {}).get("errors")
            if errs:
                status, msg = "warn", msg + ". Missing: " + "; ".join(errs)[:200]
        except Exception as e:
            status, msg = "FAIL", f"{type(e).__name__}: {str(e)[:250]}"
        rec.add(f"events/{cname}", status, msg, time.monotonic() - t0)
    rec.add("events/opec", "warn", "not collected: opec.org refuses automated requests (403); "
            "CL/RB/HO use the EIA petroleum report only", 0)
    allev = M.combine_events(ev, today)
    if not allev.empty:
        allev.to_csv(ev / "events.csv", index=False)


# ── main ───────────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", choices=["vol", "fred", "cot", "bars", "events"])
    args = ap.parse_args(argv)
    which = set(args.only or ["vol", "fred", "cot", "bars", "events"])
    now = datetime.now(timezone.utc)
    rec = Recorder()

    fails = {}  # consecutive fetch failures per source

    def run(source, name, fn, path, keys, revises=False):
        t0 = time.monotonic()
        if out_of_time():
            rec.add(name, "todo", "deferred to the next run", 0)
            return
        if fails.get(source, 0) >= 2:
            rec.add(name, "FAIL", f"skipped: {source} unreachable this run", 0)
            return
        try:
            status, msg = merge_store(path, fn(), keys, revises)
            fails[source] = 0
        except Refused as e:
            status, msg = "FAIL", str(e)[:300]
        except Exception as e:
            status, msg = "FAIL", str(e)[:300]
            fails[source] = fails.get(source, 0) + 1
        rec.add(name, status, msg, time.monotonic() - t0)

    if "vol" in which:
        for sym in VOL_INDICES:
            run("cboe", f"vol/{sym}", lambda s=sym: fetch_vol(s), EXT / "vol" / f"{sym}.csv", ["date"])
    if "cot" in which:
        for report in COT_REPORTS:
            run_cot(report, now, rec)
    if "fred" in which and not os.environ.get("FRED_API_KEY", "").strip():
        # FRED's public CSV link times out from GitHub's runners, so without a
        # key there's nothing to try. Not a failure: it's waiting on setup.
        for sid in FRED_SERIES:
            rec.add(f"fred/{sid}", "todo", "waiting for the FRED_API_KEY repo secret", 0)
    elif "fred" in which:
        for sid, revises in FRED_SERIES.items():
            run("fred", f"fred/{sid}", lambda s=sid: fetch_fred(s), EXT / "fred" / f"{sid}.csv",
                ["date"], revises)

    if "bars" in which:
        run_bars(rec)
    if "events" in which:
        run_events(rec, now)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a") as f:
            f.write("| Feed | Status | Seconds | Detail |\n|---|---|---|---|\n")
            for name, status, msg, secs in rec.rows:
                f.write(f"| {name} | {status} | {secs} | {msg} |\n")

    return 1 if rec.failed else 0


if __name__ == "__main__":
    sys.exit(main())
