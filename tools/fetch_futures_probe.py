"""Development helper: sessions built from Yahoo 5-minute bars beside Yahoo's daily rows, printed as gzip+base64 CSV."""
import base64, gzip, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pandas as pd
import yfinance as yf
import feeds_more as M

SETTLE = {**{m: "15:00" for m in ("ES", "NQ", "RTY", "YM")},
          **{m: "14:00" for m in ("ZT", "ZF", "ZN", "TN", "ZB", "UB", "6E", "6J", "6B", "6A", "6C", "6S", "6M", "DX")},
          **{m: "13:30" for m in ("CL", "RB", "HO", "NG")}, **{m: "12:30" for m in ("GC", "SI", "HG", "PL", "KC", "CC")},
          **{m: "13:15" for m in ("ZC", "ZS", "ZW", "KE", "ZL", "ZM")}, "SB": "12:00", "CT": "13:20", "LE": "13:05", "HE": "13:05"}
tickers = [t for t in M.BARS if t.endswith("=F") and t[:3] not in ("BTC", "ETH")] + ["DX-Y.NYB"]
rows = []
for i in range(0, len(tickers), 10):
    ch = tickers[i:i + 10]
    kw = dict(group_by="ticker", auto_adjust=False, progress=False, threads=False)
    day, fine = yf.download(ch, period="3mo", interval="1d", **kw), yf.download(ch, period="60d", interval="5m", **kw)
    for t in ch:
        if t not in fine.columns.get_level_values(0):
            print("no 5m", t); continue
        f = fine[t].dropna(subset=["Close"])
        ct = f.index.tz_convert("America/Chicago").tz_localize(None)
        f = f.assign(ct=ct, date=(ct + pd.Timedelta(hours=7)).strftime("%Y-%m-%d"))
        s = f.groupby("date").agg(o=("Open", "first"), h=("High", "max"), l=("Low", "min"), last=("Close", "last"),
                                  v=("Volume", "sum"), n=("Close", "size"), t0=("ct", "first"), t1=("ct", "last"))
        hhmm = SETTLE[t.split("=")[0].split("-")[0]]
        for name, lag in {"settle": 0, "settle5": 5}.items():
            cut = pd.to_datetime(f["date"] + " " + hhmm) + pd.Timedelta(minutes=lag)
            s[name] = f[(f["ct"] + pd.Timedelta(minutes=5)).to_numpy() <= cut.to_numpy()].groupby("date")["Close"].last()
        d = day[t].dropna(subset=["Close"]) if t in day.columns.get_level_values(0) else pd.DataFrame(columns=["Open", "High", "Low", "Close"])
        d.index = pd.to_datetime(d.index).strftime("%Y-%m-%d")
        rows.append(s.join(d[["Open", "High", "Low", "Close"]], how="outer").rename_axis("date").reset_index().assign(t=t))
df = pd.concat(rows)
b = base64.b64encode(gzip.compress(df.to_csv(index=False).encode(), 9)).decode()
print("BEGIN fine")
for i in range(0, len(b), 4000):
    print("@" + b[i:i + 4000])
print("END fine")
