#!/usr/bin/env python3
"""Offline checks for the bars and events feeds. Run: python tests/test_feeds_more.py"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import feeds as F  # noqa: E402
import feeds_more as M  # noqa: E402

pd = M.pd

FOMC_HTML = """
<h4><a id="1">2027 FOMC Meetings</a></h4>
<div class="fomc-meeting__month"><strong>January</strong></div><div class="fomc-meeting__date">26-27</div>
<div class="fomc-meeting__month"><strong>March</strong></div><div class="fomc-meeting__date">16-17*</div>
<h4><a id="2">2026 FOMC Meetings</a></h4>
<div><strong>October</strong></div><div>27-28</div>
<p>Minutes: (Released November 18, 2026)</p>
<div><strong>December</strong></div><div>8-9*</div>
<h4><a id="3">2025 FOMC Meetings</a></h4>
<div><strong>Apr/May</strong></div><div>30-1</div>
<div><strong>August</strong></div><div>14 (unscheduled)</div>
"""


def main():
    f = M.parse_fomc(FOMC_HTML)
    assert f["date"].tolist() == ["2027-01-27", "2027-03-17", "2026-10-28", "2026-12-09",
                                  "2025-05-01", "2025-08-14"], f["date"].tolist()
    assert "projections" in f.set_index("date").loc["2026-12-09", "detail"]
    assert f.set_index("date").loc["2025-08-14", "detail"].startswith("unscheduled")

    # yfinance-shaped download -> tidy bars
    idx = pd.DatetimeIndex(["2026-10-28", "2026-10-29"], name="Date")
    cols = pd.MultiIndex.from_product([["QQQ"], ["Open", "High", "Low", "Close", "Adj Close",
                                                 "Volume", "Dividends", "Stock Splits"]])
    raw = pd.DataFrame([[1, 2, 0.5, 1.5, 1.4, 100, 0, 0], [1.5, 2, 1, 1.2, 1.1, 120, 0, 0]],
                       index=idx, columns=cols)
    b = M._frame(raw, "QQQ", True)
    assert list(b.columns) == ["date", "open", "high", "low", "close", "volume", "dividends", "splits"]
    assert b["date"].tolist() == ["2026-10-28", "2026-10-29"]

    tmp = Path(tempfile.mkdtemp())
    # Bar history guard: recent bars may settle, older closes may not change.
    p = tmp / "QQQ.csv"
    hist = pd.DataFrame({"date": [f"2026-10-{d:02d}" for d in range(1, 21)], "close": [float(x) for x in range(100, 120)]})
    hist.to_csv(p, index=False)
    ok = hist.copy()
    ok.loc[19, "close"] = 119.5           # last bar settles: fine
    F.check_bar_history(p, ok)
    bad = hist.copy()
    bad.loc[2, "close"] = 90              # old close rewritten: refused
    try:
        F.check_bar_history(p, bad)
        raise AssertionError("guard did not fire")
    except F.Refused:
        pass

    # Calendar merge: past rows kept, future rows follow the source.
    c = tmp / "macro.csv"
    first = pd.DataFrame({"date": ["2026-10-10", "2026-11-12"], "event": ["CPI", "CPI"], "time_et": "08:30"})
    M.merge_calendar(c, first, ["date", "event"], "2026-10-30")
    moved = pd.DataFrame({"date": ["2026-11-13"], "event": ["CPI"], "time_et": "08:30"})
    st, msg = M.merge_calendar(c, moved, ["date", "event"], "2026-10-30")
    got = pd.read_csv(c)["date"].tolist()
    assert got == ["2026-10-10", "2026-11-13"], got   # history kept, old future date gone

    # Combined calendar
    (tmp / "fomc.csv").write_text("date,time_et,event,detail\n2026-10-28,14:00,FOMC,scheduled\n")
    (tmp / "earnings.csv").write_text(
        "symbol,date,time_et,session,eps_estimate,eps_reported,surprise_pct\n"
        "MSFT,2026-10-28,16:05,after close,3.1,3.4,9.7\nNVDA,2026-11-19,16:20,after close,1.2,,\n")
    ev = M.combine_events(tmp, "2026-10-30")
    assert ev["event"].tolist()[:3] == ["CPI", "FOMC", "Earnings"], ev
    assert ev[ev.symbol == "MSFT"]["detail"].item() == "after close, surprise +9.7%"
    assert ev[ev.symbol == "NVDA"]["scheduled"].item()
    print("all checks passed")


if __name__ == "__main__":
    main()


def test_crypto_sessions_fold_weekend_into_monday_and_drop_open_session():
    import pandas as pd
    import feeds_more as M
    # Hourly bars from Thu 2026-12-10 15:00 CT through Mon 2026-12-14 15:00 CT.
    idx = pd.date_range("2026-12-10 15:00", "2026-12-14 15:00", freq="h",
                        tz="America/Chicago", inclusive="left")
    n = len(idx)
    h = pd.DataFrame({"Open": range(n), "High": [i + 0.5 for i in range(n)],
                      "Low": [i - 0.5 for i in range(n)], "Close": [i + 0.25 for i in range(n)],
                      "Volume": [1] * n}, index=idx.tz_convert("UTC"))
    now = pd.Timestamp("2026-12-14 16:00", tz="America/Chicago")
    out = M.session_bars(h, now=now).set_index("date")
    assert list(out.index) == ["2026-12-11", "2026-12-14"]
    fri, mon = out.loc["2026-12-11"], out.loc["2026-12-14"]
    assert fri.volume == 24 and fri.open == 0 and fri.close == 23.25
    assert mon.volume == 72 and mon.open == 24 and mon.close == n - 1 + 0.25
    assert (out.low <= out.close).all() and (out.close <= out.high).all()
    # Before Monday's 15:00 CT close, Monday's session is not kept.
    early = M.session_bars(h, now=pd.Timestamp("2026-12-14 14:00", tz="America/Chicago"))
    assert list(early.date) == ["2026-12-11"]


def test_crypto_sessions_start_at_cutover():
    import pandas as pd
    import feeds_more as M
    idx = pd.date_range("2026-05-27 15:00", "2026-06-02 15:00", freq="h", tz="America/Chicago",
                        inclusive="left")
    h = pd.DataFrame({"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 1}, index=idx)
    out = M.session_bars(h, now=pd.Timestamp("2026-06-03", tz="America/Chicago"))
    assert list(out.date) == ["2026-06-01", "2026-06-02"]


def test_futures_rows_wait_until_the_day_is_over_in_new_york():
    import pandas as pd
    import feeds_more as M
    f = pd.DataFrame({"date": ["2026-12-24", "2026-12-28"], "close": [7494.25, 7480.0]})

    def dates(ticker, now):
        return list(M.finished_only(ticker, f, pd.Timestamp(now, tz="UTC")).date)

    # 11:14 pm New York on Dec 28: the "Dec 28" row is really Dec 29's first hours.
    for t in ("ES=F", "ZN=F", "DX-Y.NYB"):
        assert dates(t, "2026-12-29 04:14") == ["2026-12-24"]
        assert dates(t, "2026-12-29 05:20") == ["2026-12-24", "2026-12-28"]   # past midnight
    # Stocks and indexes keep today's row.
    assert dates("SPY", "2026-12-29 04:14") == ["2026-12-24", "2026-12-28"]
    assert dates("^VIX", "2026-12-29 04:14") == ["2026-12-24", "2026-12-28"]
    # Summer time: midnight in New York is 04:00 UTC.
    g = pd.DataFrame({"date": ["2026-07-08"], "close": [1.0]})
    assert M.finished_only("CL=F", g, pd.Timestamp("2026-07-09 03:59", tz="UTC")).empty
    assert len(M.finished_only("CL=F", g, pd.Timestamp("2026-07-09 04:01", tz="UTC"))) == 1


def test_run_bars_does_not_store_an_unfinished_futures_row(tmp_path, monkeypatch):
    """Through run_bars itself: the evening leaves the held file alone, the night adds the right row."""
    import pandas as pd
    import feeds as F
    import feeds_more as M
    bars = tmp_path / "bars"
    bars.mkdir()
    cols = ["date", "open", "high", "low", "close", "volume"]
    row = lambda d, c: [d, c, c + 1, c - 1, c, 10]                              # noqa: E731
    for t in ("ES=F", "SPY"):
        pd.DataFrame([row("2026-12-23", 100.0), row("2026-12-24", 101.0)], columns=cols).to_csv(
            bars / f"{t}.csv", index=False)
    monkeypatch.setattr(F, "EXT", tmp_path)
    monkeypatch.setattr(M, "BARS", ["ES=F", "SPY"])
    monkeypatch.setattr(M, "CRYPTO_SESSIONS", [])
    monkeypatch.setattr(M, "fetch_crypto_sessions", lambda t: {})
    keep = M.finished_only

    def run(now, close):
        monkeypatch.setattr(M, "finished_only", lambda t, f: keep(t, f, pd.Timestamp(now, tz="UTC")))
        monkeypatch.setattr(M, "fetch_bars", lambda ts, period: {
            t: pd.DataFrame([row("2026-12-24", 101.0), row("2026-12-28", close)], columns=cols) for t in ts})
        F.run_bars(F.Recorder())
        return {t: pd.read_csv(bars / f"{t}.csv").set_index("date")["close"].to_dict() for t in ("ES=F", "SPY")}

    evening = run("2026-12-29 04:14", 999.0)
    assert list(evening["ES=F"]) == ["2026-12-23", "2026-12-24"]
    assert "2026-12-28" in evening["SPY"]
    assert run("2026-12-29 05:20", 102.0)["ES=F"]["2026-12-28"] == 102.0


def test_cocoa_keeps_its_only_row_once_its_day_is_over(tmp_path, monkeypatch):
    """Yahoo returns only cocoa's latest row: midday it waits without a failure, after 5 pm it's stored."""
    import pandas as pd
    import feeds as F
    import feeds_more as M
    bars = tmp_path / "bars"
    bars.mkdir()
    pd.DataFrame({"date": ["2026-12-24"], "close": [5692.0]}).to_csv(bars / "CC=F.csv", index=False)
    monkeypatch.setattr(F, "EXT", tmp_path)
    monkeypatch.setattr(M, "BARS", ["CC=F"])
    monkeypatch.setattr(M, "CRYPTO_SESSIONS", [])
    monkeypatch.setattr(M, "fetch_crypto_sessions", lambda t: {})
    monkeypatch.setattr(M, "fetch_bars", lambda ts, period: {
        "CC=F": pd.DataFrame({"date": ["2026-12-28"], "close": [5647.0]})})
    keep = M.finished_only
    for now, stored in (("2026-12-28 17:42", False), ("2026-12-28 22:15", True), ("2026-12-29 08:00", True)):
        monkeypatch.setattr(M, "finished_only", lambda t, f, n=now: keep(t, f, pd.Timestamp(n, tz="UTC")))
        rec = F.Recorder()
        F.run_bars(rec)
        assert not rec.failed, rec.rows
        assert ("2026-12-28" in set(pd.read_csv(bars / "CC=F.csv")["date"])) is stored
