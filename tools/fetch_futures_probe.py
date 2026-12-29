"""Development helper: Yahoo daily and hourly futures bars, printed as gzip+base64 CSV between markers."""
import base64, gzip, io, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pandas as pd
import yfinance as yf
import feeds_more as M

tickers = [t for t in M.BARS if t.endswith("=F")] + ["DX-Y.NYB"]
for name, kw in {"daily": dict(period="6mo", interval="1d"), "hourly": dict(period="6mo", interval="60m")}.items():
    parts = []
    for i in range(0, len(tickers), 10):
        raw = yf.download(tickers[i:i + 10], group_by="ticker", auto_adjust=False, progress=False, threads=False, **kw)
        for t in tickers[i:i + 10]:
            if t in raw.columns.get_level_values(0):
                d = raw[t].dropna(subset=["Close"]).drop(columns=["Adj Close"], errors="ignore")
                d.index = d.index.map(lambda x: x.isoformat())
                d.index.name = "ts"
                parts.append(d.reset_index().assign(t=t))
    df = pd.concat(parts)
    print(name, len(df), df.groupby("t").size().to_dict())
    b = base64.b64encode(gzip.compress(df.to_csv(index=False).encode(), 9)).decode()
    print(f"BEGIN {name}")
    for i in range(0, len(b), 4000):
        print("@" + b[i:i + 4000])
    print(f"END {name}")
