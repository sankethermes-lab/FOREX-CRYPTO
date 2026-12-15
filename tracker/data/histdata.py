"""HistData.com free 1-minute history (forex, metals, oil and stock-index CFDs, ~2010 onwards).

Files: a whole year for past years, one month for the current year. Times in the files are
EST without daylight saving (UTC-5 all year); they are returned in UTC.
"""
from __future__ import annotations

import io
import re
import zipfile

import pandas as pd
import requests

PAGE = "https://www.histdata.com/download-free-forex-historical-data/?/ascii/1-minute-bar-quotes/{pair}/{period}"
GET = "https://www.histdata.com/get.php"


def fetch_period(pair: str, year: int, month: int | None = None, timeout: float = 300) -> pd.DataFrame:
    """1-minute OHLC for ``pair`` (e.g. "SPXUSD", "EURUSD") for a year, or a month of the current year."""
    tag = f"{year}" if month is None else f"{year}{month:02d}"
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0"
    period = f"{year}" if month is None else f"{year}/{month}"
    page = s.get(PAGE.format(pair=pair.lower(), period=period), timeout=60)
    m = re.search(r'id="tk"\s+value="([^"]+)"', page.text) or re.search(r'name="tk"[^>]*value="([^"]+)"', page.text)
    if page.status_code != 200 or not m:
        raise RuntimeError(f"HistData page {pair} {period}: HTTP {page.status_code}, no download token")
    r = s.post(GET, timeout=timeout, headers={"Referer": page.url},
               data={"tk": m.group(1), "date": str(year), "datemonth": tag, "platform": "ASCII",
                     "timeframe": "M1", "fxpair": pair.upper()})
    if r.status_code != 200 or r.content[:2] != b"PK":
        raise RuntimeError(f"HistData download {pair} {tag}: HTTP {r.status_code}, {len(r.content)} bytes")
    z = zipfile.ZipFile(io.BytesIO(r.content))
    name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
    df = pd.read_csv(z.open(name), sep=";", header=None, names=["t", "open", "high", "low", "close", "v"])
    t = pd.to_datetime(df.t, format="%Y%m%d %H%M%S") + pd.Timedelta(hours=5)      # EST (fixed) -> UTC
    df = df[["open", "high", "low", "close"]].astype(float).set_index(t.dt.tz_localize("UTC"))
    df.index.name = None
    return df
