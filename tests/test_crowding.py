#!/usr/bin/env python3
"""Offline checks for crowding.py: COT index math and the point-in-time rule.
Run: python tests/test_crowding.py"""
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import crowding as C  # noqa: E402

pd, np = C.pd, C.np


def main():
    # COT index: 100 at the window max, 0 at the window min, 3-year window.
    n = 200
    net = np.concatenate([np.linspace(0, 1000, 100), np.linspace(1000, 500, 100)])
    weekly = pd.date_range("2022-01-04", periods=n, freq="7D")
    df = pd.DataFrame({"report_date": weekly.strftime("%Y-%m-%d"),
                       "L": net + 5000, "S": np.full(n, 5000.0), "open_interest_all": 20000.0})
    m = C.group_metrics(df, "L", "S")
    assert m["cot_index"].iloc[99] == 100.0
    assert np.isnan(m["cot_index"].iloc[10])            # under 52 reports of history
    assert m["net_pct_oi"].iloc[99] == 5.0
    # Weekly reports: the day window is the last 156 reports. It spans 1000 down to 500 and part of the climb.
    w = net[-156:]
    exp = round((net[-1] - w.min()) / (w.max() - w.min()) * 100, 1)
    assert m["cot_index"].iloc[-1] == exp, (m["cot_index"].iloc[-1], exp)

    assert m["n_history"].iloc[-1] == 156
    assert abs(m["wow_change"].iloc[-1] - (net[-1] - net[-2])) < 1e-9
    # A report date a day early or late (holidays) still sees 156 reports.
    for shift in (-1, 1):
        d2 = df.copy()
        d2.loc[n - 1, "report_date"] = (weekly[-1] + pd.Timedelta(days=shift)).strftime("%Y-%m-%d")
        assert C.group_metrics(d2, "L", "S")["n_history"].iloc[-1] == 156, shift

    # Twice-weekly reports (from Dec 14, 2026) still look back 3 years, not 156 reports.
    twice = weekly[:-1].append(weekly[-60:] - pd.Timedelta(days=5)).unique().sort_values()   # last 60 weeks doubled up
    path = pd.Series(net, index=weekly).reindex(weekly.union(twice)).interpolate("time").loc[twice]
    d3 = pd.DataFrame({"report_date": twice.strftime("%Y-%m-%d"), "L": path.to_numpy() + 5000, "S": 5000.0,
                       "open_interest_all": 20000.0})
    m3 = C.group_metrics(d3, "L", "S")
    assert m3["n_history"].iloc[-1] > 200                                        # more reports, same 3 years
    at = {r: i for i, r in enumerate(d3["report_date"])}[df["report_date"].iloc[-2]]
    assert abs(m3["cot_index"].iloc[at] - m["cot_index"].iloc[-2]) <= 0.5        # same reading as weekly data
    assert abs(m3["wow_change"].iloc[at] - (net[-2] - net[-3])) < 1e-6           # still a week's change

    # A year of history is still a year when reports come twice a week.
    d4 = pd.DataFrame({"report_date": pd.date_range("2026-01-05", periods=60, freq="84h").strftime("%Y-%m-%d"),
                       "L": np.arange(60.0), "S": 0.0, "open_interest_all": 1.0})
    assert C.group_metrics(d4, "L", "S")["cot_index"].isna().all()

    # Bitcoin and Ether are judged by large speculators; other financials by leveraged funds.
    assert C.PRIMARY_OVERRIDE == {"BTC": "spec", "ETH": "spec"}
    row = pd.Series({"symbol": "BTC", "name": "Bitcoin", "primary": "spec", "primary_index": 22.1, "spec_z": -1.0,
                     "spec_wow_change": -849.0, "spec_cot_index": 22.1, "levfund_cot_index": 90.7, "crowded": ""})
    assert "large specs index 22" in C.fmt_row(row) and "lev funds 91" in C.fmt_row(row)

    # Point-in-time: Tuesday's positions are usable only once released.
    tmp = Path(tempfile.mkdtemp())
    C.COT = tmp
    pd.DataFrame({
        "report_date": ["2026-10-13", "2026-10-20", "2026-10-27"],
        "release_nominal_et": ["2026-10-16 15:30", "2026-10-23 15:30", "2026-10-30 15:30"],
        "first_seen_utc": ["2026-10-28T18:47:09+00:00", "2026-10-28T18:47:09+00:00",
                           "2026-10-31T01:57:00+00:00"],
        "backfilled": ["True", "True", "False"],
    }).to_csv(tmp / "releases.csv", index=False)
    rel = C.release_times()
    assert rel["2026-10-20"] == pd.Timestamp("2026-10-23 19:30", tz="UTC")       # nominal
    assert rel["2026-10-27"] == pd.Timestamp("2026-10-31 01:57", tz="UTC")       # first seen live

    hist = pd.DataFrame({"symbol": "ES", "report_date": rel.index,
                         "available_at": rel.values, "x": [1, 2, 3]})
    def at(s):
        return C.as_of(hist, datetime.fromisoformat(s))["report_date"].item()
    assert at("2026-10-22T20:00:00+00:00") == "2026-10-13"   # Thu: Tue's report not out
    assert at("2026-10-23T19:29:00+00:00") == "2026-10-13"   # one minute before release
    assert at("2026-10-23T20:00:00+00:00") == "2026-10-20"   # Fri after 3:30 PM ET
    assert at("2026-10-30T21:00:00+00:00") == "2026-10-20"   # live report not yet seen
    assert at("2026-10-31T02:00:00+00:00") == "2026-10-27"
    print("all checks passed")


if __name__ == "__main__":
    main()
