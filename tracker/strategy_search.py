"""Search for a strategy that holds up out of sample — for Telegram alerts traded by hand.

Families (all classic, few parameters, signals on CLOSED daily or 4-hour bars, entry at the
next bar's open so a person has time to act on an alert):

  donchian      Turtle-style trend following: close beyond the N-day high/low, 2 ATR stop,
                exit on the opposite N/2-day extreme.
  rsi2          Connors short-term mean reversion: RSI(2) very low while above the 200-day
                average; exit when the close is back above the 5-day average (long only).
  ibs           Internal bar strength: close near the day's low -> buy, exit on strength.
  tom           Turn of the month: long over the last/first trading days of the month.
  pullback      Trend pullback: 200-day trend, dip to the 20 EMA, resume -> 2R/3R target.
  outside3      Three Outside Up/Down with trend + level (the best candle pattern we found).
  fade          Fade a very large daily candle the next day.

Honesty rules:
  * parameters are chosen ONLY on 2012-2019 ("in sample"); 2020 onwards is judged untouched
  * the SHORTLIST of what to trade is decided before 2020 too (fit 2012-2017, validate 2018-2019);
    its 2020+ results are then printed for every shortlisted row, unfiltered
  * every trade pays the spread and overnight financing (swap) for each night held
  * R = result / risk (stop distance; 2 x ATR where a rule has no stop, 3 x ATR for rsi2).
    For rules without a stop, 1R is a sizing unit, NOT a maximum loss (gaps can lose more).
  * luck is judged on MONTHLY portfolio results (trades on the same days are not independent)
  * India is long only (an Indian resident cannot hold a cheap overnight index short)
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

OOS_START = pd.Timestamp("2020-01-01", tz="UTC")
VAL_START = pd.Timestamp("2018-01-01", tz="UTC")     # 2018-2019: validation for the pre-2020 shortlist
MIN_RISK_ATR = 0.2          # a stop closer than 0.2 ATR to the fill (e.g. after a gap) -> trade skipped
# families whose rules were picked with data that overlaps the 2020+ test (not an untouched test)
CONTAMINATED = {"outside3": "pattern chosen in an earlier candle test that used 2018-2026 data"}

# name: (source, ticker, group, spread (price units, or fraction of price for crypto), financing per year)
MARKETS = {
    "US500": ("hd", "SPXUSD", "index", 0.5, 0.07), "NAS100": ("hd", "NSXUSD", "index", 1.5, 0.07),
    "GER40": ("hd", "GRXEUR", "index", 1.5, 0.06), "UK100": ("hd", "UKXGBP", "index", 1.5, 0.06),
    "JPN225": ("hd", "JPXJPY", "index", 10.0, 0.05),
    "EURUSD": ("hd", "EURUSD", "forex", 0.00012, 0.02), "GBPUSD": ("hd", "GBPUSD", "forex", 0.00016, 0.02),
    "USDJPY": ("hd", "USDJPY", "forex", 0.015, 0.02), "AUDUSD": ("hd", "AUDUSD", "forex", 0.00015, 0.02),
    "USDCAD": ("hd", "USDCAD", "forex", 0.00018, 0.02), "USDCHF": ("hd", "USDCHF", "forex", 0.00018, 0.02),
    "NZDUSD": ("hd", "NZDUSD", "forex", 0.0002, 0.02), "EURJPY": ("hd", "EURJPY", "forex", 0.02, 0.02),
    "GBPJPY": ("hd", "GBPJPY", "forex", 0.03, 0.02), "EURGBP": ("hd", "EURGBP", "forex", 0.00015, 0.02),
    "XAUUSD": ("hd", "XAUUSD", "metal", 0.35, 0.04), "XAGUSD": ("hd", "XAGUSD", "metal", 0.03, 0.04),
    "WTI": ("hd", "WTIUSD", "energy", 0.04, 0.06),
    "BTCUSD": ("bn", "BTCUSDT", "crypto", 0.0006, 0.15), "ETHUSD": ("bn", "ETHUSDT", "crypto", 0.0008, 0.15),
    "BNBUSD": ("bn", "BNBUSDT", "crypto", 0.001, 0.15), "XRPUSD": ("bn", "XRPUSDT", "crypto", 0.001, 0.15),
    "ADAUSD": ("bn", "ADAUSDT", "crypto", 0.001, 0.15), "LTCUSD": ("bn", "LTCUSDT", "crypto", 0.001, 0.15),
    # NEVER used in the search: a fresh, out-of-market confirmation set (group "index_new")
    "FRA40": ("hd", "FRXEUR", "index_new", 1.0, 0.06), "EU50": ("hd", "ETXEUR", "index_new", 1.5, 0.06),
    "AUS200": ("hd", "AUXAUD", "index_new", 1.5, 0.06), "HK50": ("hd", "HKXHKD", "index_new", 8.0, 0.06),
    # The cash indices the live alerts read (official closes, no futures rolls; history from 1985).
    # Cost modelled as a CFD: ~1 point spread on the S&P, ~2 on the Nasdaq, 7%/yr financing.
    "SPX": ("yf", "^GSPC", "us_cash", 0.00015, 0.07), "NDX": ("yf", "^NDX", "us_cash", 0.0001, 0.07),
    # Indian indices (legal for Indian residents via NSE: index ETFs, futures/options). Daily only.
    # Cost: ~0.05% per round trip (brokerage, STT, slippage), no overnight financing on an ETF.
    "NIFTY50": ("yf", "^NSEI", "india", 0.0005, 0.0), "BANKNIFTY": ("yf", "^NSEBANK", "india", 0.0005, 0.0),
}
PCT_SPREAD = ("crypto", "india", "us_cash", "confirm")   # groups whose spread is a fraction of price


# ------------------------------------------------------------------------ data ---------------
def _hd_hourly(pair: str, year: int, month: int | None, cache: Path) -> pd.DataFrame:
    from .data.histdata import fetch_period

    tag = f"{year}" if month is None else f"{year}{month:02d}"
    f = cache / "hd1h" / pair / f"{tag}.pkl"
    if f.exists():
        return pd.read_pickle(f)
    m1 = fetch_period(pair, year, month)
    h1 = m1.resample("1h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    now = pd.Timestamp.now(tz="UTC")
    fresh = month is not None and (year, month) >= ((now - pd.DateOffset(months=1)).year,
                                                    (now - pd.DateOffset(months=1)).month)
    if month is None and year >= now.year - 1 and (h1.empty or h1.index.max() < pd.Timestamp(year, 12, 20, tz="UTC")):
        fresh = True                                   # last year's file before it is complete
    if not fresh:                                         # a recent month may still be incomplete: don't cache it
        f.parent.mkdir(parents=True, exist_ok=True)
        h1.to_pickle(f)
    return h1


def load_hourly(name: str, start_year: int, cache: Path) -> pd.DataFrame:
    pair = MARKETS[name][1]
    now = pd.Timestamp.now(tz="UTC")
    parts = []
    for y in range(start_year, now.year + 1):
        periods = [None] if y < now.year else list(range(1, now.month + 1))
        for m in periods:
            for attempt in (1, 2):                   # one retry for a network blip
                try:
                    parts.append(_hd_hourly(pair, y, m, cache))
                    break
                except Exception as err:  # noqa: BLE001 — a period not published (yet) or a failed download
                    print(f"  {name} {y}{'' if m is None else f'-{m:02d}'}: {err}", flush=True)
                    if attempt == 1:
                        time.sleep(5)
            time.sleep(0.5)
    # A period that failed leaves a hole; collect() keeps only the longest stretch without holes,
    # so no trade is ever booked across missing data.
    if not parts:
        return pd.DataFrame(columns=["open", "high", "low", "close"])
    df = pd.concat(parts).sort_index()
    return df[~df.index.duplicated()]


def daily_from_hourly(h1: pd.DataFrame) -> pd.DataFrame:
    """Daily bars on the 17:00 New York rollover (as MT5 brokers do); weekend stubs dropped."""
    ny = h1.index.tz_convert("America/New_York")
    day = (ny + pd.Timedelta(hours=7)).normalize().tz_localize(None)
    g = h1.groupby(day)
    d = pd.DataFrame({"open": g.open.first(), "high": g.high.max(), "low": g.low.min(), "close": g.close.last(),
                      "n": g.close.size()})
    d = d[(d.n >= 6) & (d.index.dayofweek < 5)].drop(columns="n")
    d.index = pd.DatetimeIndex(d.index).tz_localize("UTC") + pd.Timedelta(hours=21)   # stamp ~ the close
    return d


def four_hour(h1: pd.DataFrame) -> pd.DataFrame:
    """4-hour bars on the broker clock (New York 17:00 = 00:00), like the MT5 chart; stubs (< 3 hours) dropped."""
    if h1.empty:
        return h1
    srv = (h1.index.tz_convert("America/New_York") + pd.Timedelta(hours=7)).tz_localize(None)
    g = h1.set_axis(srv).resample("4h")
    d = g.agg({"open": "first", "high": "max", "low": "min", "close": "last"})
    d["n"] = g.close.count()
    d = d[d.n >= 3].drop(columns="n").dropna()
    lab = (d.index - pd.Timedelta(hours=7)).tz_localize("America/New_York", ambiguous="NaT",
                                                          nonexistent="shift_forward")
    d.index = lab.tz_convert("UTC")
    return d[d.index.notna()]


def load_yahoo_daily(ticker: str) -> pd.DataFrame:
    import requests

    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
                     params={"interval": "1d", "period1": 473385600,                   # 1985-01-01; range=max
                             "period2": int(time.time())},                              # silently goes monthly
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    df = pd.DataFrame({k: q[k] for k in ("open", "high", "low", "close")},
                      index=pd.to_datetime(res["timestamp"], unit="s", utc=True)).dropna()
    df = df[(df.high >= df.low) & (df.close > 0) & (df.high > df.low)]       # drop no-trade/holiday stubs
    bad = ~((df.open > 0) & (df.open >= df.low) & (df.open <= df.high))
    if bad.any():                     # a broken open would book an absurd fill: use the previous close
        prev = df.close.shift(1).fillna(df.close)
        df.loc[bad, "open"] = prev[bad].clip(lower=df.low[bad], upper=df.high[bad])
    df.index = df.index.normalize() + pd.Timedelta(hours=10)                   # ~ the NSE close (15:30 IST)
    return df[~df.index.duplicated()]


def load_crypto(ticker: str, tf: str) -> pd.DataFrame:
    from .data.crypto import BinanceFeed

    df = BinanceFeed(timeout=30).fetch(ticker, tf, 20000 if tf == "4h" else 4000)
    if tf == "1d":
        df.index = df.index + pd.Timedelta(hours=23, minutes=59)                       # stamp at the close
    return df[["open", "high", "low", "close"]]


# ------------------------------------------------------------------------ indicators ---------
def sma(x, n):
    return pd.Series(x).rolling(n).mean().to_numpy()


def ema(x, n):
    return pd.Series(x).ewm(span=n, adjust=False).mean().to_numpy()


def atr(h, l, c, n=20):
    pc = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    return pd.Series(tr).rolling(n).mean().to_numpy()


def rsi(c, n=2):
    d = np.diff(c, prepend=c[0])
    up = pd.Series(np.clip(d, 0, None)).ewm(alpha=1 / n, adjust=False).mean()
    dn = pd.Series(np.clip(-d, 0, None)).ewm(alpha=1 / n, adjust=False).mean()
    return (100 - 100 / (1 + up / dn.replace(0, np.nan))).fillna(50).to_numpy()


# ------------------------------------------------------------------------ simulation ---------
_LONG_ONLY = [False]


@contextmanager
def long_only(on: bool = True):
    """Inside this block every short signal is ignored (e.g. Indian residents: no cheap overnight shorts)."""
    old, _LONG_ONLY[0] = _LONG_ONLY[0], on
    try:
        yield
    finally:
        _LONG_ONLY[0] = old


@dataclass
class Pos:
    side: int
    i_entry: int
    entry: float
    stop: float | None
    target: float | None
    risk: float
    max_bars: int
    meta: dict = field(default_factory=dict)


class Book:
    """Walks bars; positions enter at the NEXT open after a signal, exit on stop/target intrabar
    (stop first when both are touched), or at the next open after an exit signal / time limit."""

    def __init__(self, df: pd.DataFrame):
        self.df = df
        self.o, self.h, self.l, self.c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))
        self.t = df.index
        self.trades: list[dict] = []

    def close_pos(self, p: Pos, i: int, price: float, why: str):
        self.trades.append({"entry_time": self.t[p.i_entry], "exit_time": self.t[i], "side": p.side,
                            "entry": p.entry, "exit": price, "risk": p.risk, "why": why, "bars": i - p.i_entry})

    def intrabar(self, p: Pos, i: int) -> bool:
        """Stop/target on bar i; True if the position was closed."""
        o, h, l = self.o[i], self.h[i], self.l[i]
        if p.stop is not None and ((l <= p.stop) if p.side > 0 else (h >= p.stop)):
            fill = min(o, p.stop) if p.side > 0 else max(o, p.stop)
            self.close_pos(p, i, fill, "stop")
            return True
        if p.target is not None and ((h >= p.target) if p.side > 0 else (l <= p.target)):
            fill = max(o, p.target) if p.side > 0 else min(o, p.target)
            self.close_pos(p, i, fill, "target")
            return True
        return False


def run(df: pd.DataFrame, signal_fn, exit_fn=None, state: dict | None = None) -> list[dict]:
    """Generic loop. signal_fn(i) -> None or dict(side, stop, target, risk, max_bars) using data <= i.
    exit_fn(pos, i) -> True to exit at the next open (uses data <= i).
    With ``state`` (live alerts), the situation after the LAST bar is reported: an open position,
    whether it must be closed at the next open, a new entry signal for the next open, and trades
    that closed on the last bar."""
    b = Book(df)
    n = len(df)
    pos: Pos | None = None
    pending = None
    if _LONG_ONLY[0]:
        raw_fn = signal_fn

        def signal_fn(i):
            s = raw_fn(i)
            return s if s and s["side"] > 0 else None
    for i in range(n):
        if pos is None and pending is not None:                 # fill the entry at this bar's open
            sig, pending = pending, None
            entry = b.o[i]
            stop = sig.get("stop")
            if sig.get("stop_dist"):                     # stop measured from the actual fill
                stop = entry - sig["side"] * sig["stop_dist"]
            risk = abs(entry - stop) if stop is not None else sig["risk"]
            if stop is not None and (stop - entry) * sig["side"] >= 0:
                stop = None if sig.get("drop_bad_stop") else stop
            too_close = stop is not None and sig.get("atr") and risk < MIN_RISK_ATR * sig["atr"]
            if risk > 0 and not too_close and (stop is None or (entry - stop) * sig["side"] > 0):
                tgt = sig.get("target_r")
                target = entry + sig["side"] * tgt * risk if tgt else sig.get("target")
                pos = Pos(sig["side"], i, entry, stop, target, risk, sig.get("max_bars", 10 ** 9))
        if pos is not None:
            if b.intrabar(pos, i):
                pos = None
            elif i + 1 < n and (i - pos.i_entry + 1 >= pos.max_bars or (exit_fn and exit_fn(pos, i))):
                b.close_pos(pos, i + 1, b.o[i + 1], "exit")
                pos = None
                continue                                         # no re-entry on the exit bar
        if pos is None and pending is None and i + 1 < n:
            sig = signal_fn(i)
            if sig:
                pending = sig
    if state is not None and n:
        last = n - 1
        state["open"] = pos
        state["exit_next_open"] = bool(pos is not None and (last - pos.i_entry + 1 >= pos.max_bars
                                                             or (exit_fn and exit_fn(pos, last))))
        state["signal"] = signal_fn(last) if pos is None and pending is None else None
        state["closed_today"] = [t for t in b.trades if t["exit_time"] == b.t[last]]
    return b.trades


# ------------------------------------------------------------------------ strategies ---------
def s_donchian(df, n=20, sides="both"):
    o, h, l, c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))  # noqa: RUF059
    a = atr(h, l, c)
    hi = pd.Series(h).rolling(n).max().shift(1).to_numpy()
    lo = pd.Series(l).rolling(n).min().shift(1).to_numpy()
    m = max(2, n // 2)
    xhi = pd.Series(h).rolling(m).max().shift(1).to_numpy()
    xlo = pd.Series(l).rolling(m).min().shift(1).to_numpy()

    def sig(i):
        if np.isnan(hi[i]) or np.isnan(a[i]):
            return None
        if c[i] > hi[i]:
            return {"side": 1, "stop": c[i] - 2 * a[i], "atr": a[i]}
        if sides == "both" and c[i] < lo[i]:
            return {"side": -1, "stop": c[i] + 2 * a[i], "atr": a[i]}
        return None

    def ex(p, i):
        return c[i] < xlo[i] if p.side > 0 else c[i] > xhi[i]
    return run(df, sig, ex)


def s_rsi2(df, thr=10, stop_atr=None, state=None, lo=None):
    """``lo`` (control only): require RSI(2) >= lo too, e.g. 40-60 = an ordinary day, no dip."""
    o, h, l, c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))  # noqa: RUF059
    a, s200, s5, r = atr(h, l, c), sma(c, 200), sma(c, 5), rsi(c, 2)

    def sig(i):
        if np.isnan(s200[i]) or np.isnan(a[i]):
            return None
        if c[i] > s200[i] and r[i] < thr and (lo is None or r[i] >= lo):
            # The stop is stop_atr x ATR below the FILL (what the alert tells the trader to do), so
            # 1R = 3 ATR in every variant and a gapping open never voids or distorts the trade.
            return {"side": 1, "stop": None, "stop_dist": stop_atr * a[i] if stop_atr else None,
                    "risk": 3 * a[i], "max_bars": 10, "atr": a[i]}
        return None
    if state is not None:
        state.update(rsi2=r, sma5=s5, sma200=s200, atr=a)
    return run(df, sig, lambda p, i: c[i] > s5[i], state)


def s_ibs(df, thr=0.2, trend=True):
    o, h, l, c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))  # noqa: RUF059
    a, s200 = atr(h, l, c), sma(c, 200)
    rng = np.where(h - l > 0, h - l, np.nan)
    ibs = (c - l) / rng

    def sig(i):
        if np.isnan(a[i]) or np.isnan(ibs[i]) or (trend and (np.isnan(s200[i]) or c[i] < s200[i])):
            return None
        if ibs[i] < thr:
            return {"side": 1, "stop": None, "risk": 2 * a[i], "max_bars": 5}
        return None
    return run(df, sig, lambda p, i: i > p.i_entry and c[i] > h[i - 1])


def s_tom(df, enter=-1, hold=3):
    """Long from the open of trading day `enter` of the month's end (-1 = last day) to the open after
    the `hold`-th trading day of the new month. Uses only the calendar."""
    o, h, l, c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))  # noqa: RUF059
    a = atr(h, l, c)
    ym = df.index.year * 12 + df.index.month
    grp = pd.Series(np.asarray(ym)).groupby(np.asarray(ym))
    pos_in_month = (grp.cumcount() + 1).to_numpy()
    from_end = (grp.transform("size") - grp.cumcount()).to_numpy()          # 1 = last trading day

    def sig(i):
        # signal on bar i so that the entry (bar i+1) is the `enter`-th day from the month end
        if i + 1 >= len(df) or np.isnan(a[i]):
            return None
        if from_end[i + 1] == -enter:
            return {"side": 1, "stop": None, "risk": 2 * a[i], "max_bars": 10}
        return None

    def ex(p, i):
        return ym[i] != ym[p.i_entry] and pos_in_month[i] >= hold
    return run(df, sig, ex)


def s_midmonth(df, start=8, days=7):
    """CONTROL for turn of the month: same long holding length, but in the middle of the month.
    If this makes as much as `tom`, the 'effect' is just the market's general upward drift."""
    o, h, l, c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))  # noqa: RUF059
    a = atr(h, l, c)
    ym = df.index.year * 12 + df.index.month
    grp = pd.Series(np.asarray(ym)).groupby(np.asarray(ym))
    pos_in_month = (grp.cumcount() + 1).to_numpy()

    def sig(i):
        if i + 1 >= len(df) or np.isnan(a[i]):
            return None
        if pos_in_month[i + 1] == start and ym[i + 1] == ym[i]:
            return {"side": 1, "stop": None, "risk": 2 * a[i], "max_bars": days}
        return None
    return run(df, sig)


def s_pullback(df, target_r=2.0):
    o, h, l, c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))  # noqa: RUF059
    a, s200, e50, e20 = atr(h, l, c), sma(c, 200), ema(c, 50), ema(c, 20)

    def sig(i):
        if i < 205 or np.isnan(a[i]):
            return None
        up = c[i] > s200[i] and e50[i] > s200[i]
        dn = c[i] < s200[i] and e50[i] < s200[i]
        if up and l[i - 3:i + 1].min() <= e20[i] and c[i] > h[i - 1]:
            return {"side": 1, "stop": l[i - 4:i + 1].min() - 0.25 * a[i], "target_r": target_r, "max_bars": 20,
                    "atr": a[i]}
        if dn and h[i - 3:i + 1].max() >= e20[i] and c[i] < l[i - 1]:
            return {"side": -1, "stop": h[i - 4:i + 1].max() + 0.25 * a[i], "target_r": target_r, "max_bars": 20,
                    "atr": a[i]}
        return None
    return run(df, sig)


def s_outside3(df, target_r=2.0):
    o, h, l, c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))
    a, e21, e50 = atr(h, l, c), ema(c, 21), ema(c, 50)
    lo20 = pd.Series(l).rolling(20).min().to_numpy()
    hi20 = pd.Series(h).rolling(20).max().to_numpy()

    def sig(i):
        if i < 60 or np.isnan(a[i]):
            return None
        b1, b2 = i - 2, i - 1
        bull = (c[b1] < o[b1] and c[b2] > o[b2] and c[b2] >= o[b1] and o[b2] <= c[b1] and c[i] > o[i] and c[i] > c[b2])
        bear = (c[b1] > o[b1] and c[b2] < o[b2] and c[b2] <= o[b1] and o[b2] >= c[b1] and c[i] < o[i] and c[i] < c[b2])
        lo, hi = l[b1:i + 1].min(), h[b1:i + 1].max()
        if bull and e21[i] > e50[i] and (lo <= lo20[i] or lo <= e21[i] + 0.25 * a[i]):
            return {"side": 1, "stop": lo - 0.1 * a[i], "target_r": target_r, "max_bars": 20, "atr": a[i]}
        if bear and e21[i] < e50[i] and (hi >= hi20[i] or hi >= e21[i] - 0.25 * a[i]):
            return {"side": -1, "stop": hi + 0.1 * a[i], "target_r": target_r, "max_bars": 20, "atr": a[i]}
        return None
    return run(df, sig)


def s_fade(df, k=2.0, hold=1):
    o, h, l, c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))
    a = atr(h, l, c)

    def sig(i):
        if i < 25 or np.isnan(a[i - 1]):
            return None
        body = c[i] - o[i]
        if abs(body) > k * a[i - 1]:
            s = -1 if body > 0 else 1
            stop = (h[i] + 0.25 * a[i]) if s < 0 else (l[i] - 0.25 * a[i])
            return {"side": s, "stop": stop, "max_bars": hold, "atr": a[i]}
        return None
    return run(df, sig)


FAMILIES = {
    "donchian": (s_donchian, "1d", [{"n": 20, "sides": "both"}, {"n": 55, "sides": "both"},
                                    {"n": 20, "sides": "long"}, {"n": 55, "sides": "long"}]),
    "rsi2": (s_rsi2, "1d", [{"thr": 5}, {"thr": 10}, {"thr": 5, "stop_atr": 3}, {"thr": 10, "stop_atr": 3}]),
    "ibs": (s_ibs, "1d", [{"thr": 0.1, "trend": True}, {"thr": 0.2, "trend": True}, {"thr": 0.1, "trend": False},
                          {"thr": 0.2, "trend": False}]),
    "tom": (s_tom, "1d", [{"enter": -1, "hold": 3}, {"enter": -4, "hold": 3}, {"enter": -1, "hold": 5}]),
    "midmonth_control": (s_midmonth, "1d", [{"start": 8, "days": 7}, {"start": 10, "days": 4},
                                            {"start": 9, "days": 6}]),
    "pullback": (s_pullback, "1d", [{"target_r": 2.0}, {"target_r": 3.0}]),
    "pullback_4h": (s_pullback, "4h", [{"target_r": 2.0}, {"target_r": 3.0}]),
    "outside3": (s_outside3, "1d", [{"target_r": 2.0}, {"target_r": 3.0}]),
    "fade": (s_fade, "1d", [{"k": 1.5, "hold": 1}, {"k": 2.0, "hold": 1}, {"k": 2.0, "hold": 3}]),
}


# ------------------------------------------------------------------------ evaluation ---------
def with_costs(tr: list[dict], name: str) -> pd.DataFrame:
    t = pd.DataFrame(tr)
    if t.empty:
        return t
    _, _, group, spread, fin = MARKETS[name]
    sp = spread * t.entry if group in PCT_SPREAD else spread
    nights = ((t.exit_time - t.entry_time).dt.total_seconds() / 86400).round().clip(lower=0)
    cost = sp + fin / 365 * nights * t.entry
    t["gross_r"] = (t.exit - t.entry) * t.side / t.risk
    t["r"] = t.gross_r - cost / t.risk
    t["pct"] = ((t.exit - t.entry) * t.side - cost) / t.entry * 100        # % of position value, scale-free
    t["gross_pct"] = (t.exit - t.entry) * t.side / t.entry * 100           # the same before costs
    t["nights"] = nights
    t["symbol"], t["group"] = name, group
    return t


def _naive(ts):
    ts = pd.Timestamp(ts)
    return ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo else ts


def monthly_t(t: pd.DataFrame, start=None, end=None) -> tuple[float, float]:
    """Portfolio view: sum of R per calendar month (empty months = 0) over the evaluation window
    (start..end, else the span of the trades); t-stat and yearly Sharpe."""
    if t.empty:
        return np.nan, np.nan
    m = t.groupby(t.exit_time.dt.tz_convert("UTC").dt.tz_localize(None).dt.to_period("M")).r.sum()
    a = _naive(start).to_period("M") if start is not None else m.index.min()
    b = (_naive(end) - pd.Timedelta(1, "ns")).to_period("M") if end is not None else m.index.max()
    full = pd.period_range(min(a, m.index.min()), max(b, m.index.max()), freq="M")
    m = m.reindex(full, fill_value=0.0)
    if len(m) < 6 or m.std() == 0:
        return np.nan, np.nan
    return round(m.mean() / m.std() * np.sqrt(len(m)), 2), round(m.mean() / m.std() * np.sqrt(12), 2)


def stats(t: pd.DataFrame, start=None, end=None) -> dict:
    """Trade statistics. Rates (per_yr, R_per_yr, yrs_pos, t_month) use the evaluation window
    start..end when given (years without a trade count as not positive), else the trades' span."""
    if t.empty:
        return {"n": 0}
    if start is not None and end is not None:
        years = max(0.5, (pd.Timestamp(end) - pd.Timestamp(start)).days / 365.25)
        yr_range = range(pd.Timestamp(start).year, (pd.Timestamp(end) - pd.Timedelta(1, "ns")).year + 1)
    else:
        years = max(1.0, (t.exit_time.max() - t.entry_time.min()).days / 365.25)
        yr_range = None
    mt, sharpe = monthly_t(t, start, end)
    by_sym = t.groupby("symbol").r.sum()
    by_year = t.groupby(t.exit_time.dt.year).r.sum()
    if yr_range is not None:
        by_year = by_year.reindex(sorted(set(yr_range) | set(by_year.index)), fill_value=0.0)
    eq = pd.Series(np.r_[0.0, t.sort_values("exit_time").r.cumsum().to_numpy()])
    out = {"n": len(t), "per_yr": round(len(t) / years, 1), "win_%": round(100 * (t.r > 0).mean(), 1),
           "avg_R": round(t.r.mean(), 3), "gross_R": round(t.gross_r.mean(), 3), "t_month": mt, "sharpe": sharpe,
           "R_per_yr": round(t.r.sum() / years, 1), "max_dd_R": round((eq.cummax() - eq).max(), 1),
           "mkts_pos_%": round(100 * (by_sym > 0).mean()), "yrs_pos": f"{(by_year > 0).sum()}/{len(by_year)}",
           "avg_nights": round(t.nights.mean(), 1)}
    if "pct" in t:
        out["avg_%"] = round(t.pct.mean(), 3)
    if "group" in t and (t.group == "crypto").all():
        # Indian resident: 30% on every winning trade, losses cannot be set off (Sec. 115BBH)
        out["avg_R_tax30"] = round((t.r - 0.30 * t.r.clip(lower=0)).mean(), 3)
    return out


def longest_stretch(d: pd.DataFrame, name: str = "", max_gap_days: int = 10) -> pd.DataFrame:
    """Keep the longest stretch of data without a hole longer than ``max_gap_days`` (a missing
    download): a trade must never be booked across missing weeks."""
    if len(d) < 2:
        return d
    gaps = np.flatnonzero((d.index[1:] - d.index[:-1]) > pd.Timedelta(days=max_gap_days))
    if not len(gaps):
        return d
    edges = np.r_[0, gaps + 1, len(d)]
    k = int(np.argmax(np.diff(edges)))
    a, b = edges[k], edges[k + 1]
    print(f"  {name}: {len(gaps)} data hole(s); using {d.index[a]:%Y-%m-%d}..{d.index[b - 1]:%Y-%m-%d} only",
          flush=True)
    return d.iloc[a:b]


def collect(names: list[str], start_year: int, cache: Path) -> dict:
    data = {}
    for name in names:
        src, ticker, *_ = MARKETS[name]
        t0 = time.time()
        try:
            if src == "hd":
                h1 = load_hourly(name, start_year, cache)
                if len(h1) < 1000:
                    continue
                data[name] = {"1d": daily_from_hourly(h1), "4h": four_hour(h1)}
            elif src == "yf":
                data[name] = {"1d": load_yahoo_daily(ticker), "4h": None}
            else:
                data[name] = {"1d": load_crypto(ticker, "1d"), "4h": load_crypto(ticker, "4h")}
        except Exception as err:  # noqa: BLE001
            print(f"{name}: no data ({err})", flush=True)
            continue
        d = data[name]["1d"]
        if len(d) > 1 and (d.index[1:] - d.index[:-1]).median() > pd.Timedelta(days=5):
            raise RuntimeError(f"{name}: data is not daily")
        d = longest_stretch(d, name)
        data[name]["1d"] = d
        if data[name]["4h"] is not None:
            h4 = data[name]["4h"]
            data[name]["4h"] = h4[(h4.index >= d.index[0] - pd.Timedelta(days=1)) & (h4.index <= d.index[-1])]
        print(f"{name}: {len(d)} days {d.index.min():%Y-%m-%d} .. {d.index.max():%Y-%m-%d} ({time.time() - t0:.0f}s)",
              flush=True)
    return data


def main(names: list[str] | None = None, start_year: int = 2012, cache: str = "state/research",
         dump: bool = False, families: list[str] | None = None) -> pd.DataFrame:
    names = names or [n for n, m in MARKETS.items() if m[2] not in ("index_new", "us_cash")]
    data = collect(names, start_year, Path(cache))
    if not data:
        print("No data loaded.")
        return pd.DataFrame()
    first = {name: d["1d"].index[0] for name, d in data.items()}
    now = max(d["1d"].index[-1] for d in data.values())
    y0 = pd.Timestamp(f"{start_year}-01-01", tz="UTC")

    def win(g, a, b, part=None):
        """Evaluation window for the symbols in g: from the later of ``a`` and their earliest data
        (earlier still if ``part`` has trades before that, e.g. Yahoo history before --start-year)."""
        s0 = max(a, min(first[x] for x in g.symbol.unique()))
        if part is not None and len(part):
            s0 = min(s0, part.entry_time.min())
        return s0, b

    rows, best_rows, short_rows, keep = [], [], [], []
    for fam, (fn, tf, grid) in FAMILIES.items():
        if families and fam not in families:
            continue
        per_param = {}
        for k, params in enumerate(grid):
            parts = []
            for name, d in data.items():
                if fam in ("tom", "midmonth_control") and MARKETS[name][2] not in ("index", "metal", "crypto", "india"):
                    continue
                if d[tf] is None:
                    continue
                with long_only(MARKETS[name][2] == "india"):
                    parts.append(with_costs(fn(d[tf], **params), name))
            t = pd.concat([p for p in parts if not p.empty], ignore_index=True) if parts else pd.DataFrame()
            if t.empty:
                continue
            t["family"], t["params"] = fam, str(params)
            per_param[k] = t
            for grp, g in [("ALL", t)] + list(t.groupby("group")):
                ins, oos = g[g.entry_time < OOS_START], g[g.entry_time >= OOS_START]
                rows.append({"family": fam, "params": str(params), "group": grp,
                             **{f"IS_{a}": b for a, b in stats(ins, *win(g, y0, OOS_START, ins)).items()
                                if a in ("n", "avg_R", "t_month")},
                             **{f"OOS_{a}": b for a, b in stats(oos, *win(g, OOS_START, now)).items()}})
        # choose the parameters per group on IN-SAMPLE data only, then report out of sample
        groups = sorted({g for t in per_param.values() for g in t.group.unique()})
        for grp in groups + ["ALL"]:
            best_k, best_v = None, -np.inf
            for k, t in per_param.items():
                g = t if grp == "ALL" else t[t.group == grp]
                ins = g[g.entry_time < OOS_START]
                if len(ins) >= 30 and ins.r.mean() > best_v:
                    best_k, best_v = k, ins.r.mean()
            if best_k is None:
                continue
            t = per_param[best_k]
            g = t if grp == "ALL" else t[t.group == grp]
            ins, oos = g[g.entry_time < OOS_START], g[g.entry_time >= OOS_START]
            so = stats(oos, *win(g, OOS_START, now))
            best_rows.append({"family": fam, "group": grp, "chosen": str(grid[best_k]), "IS_n": len(ins),
                              "IS_avg_R": round(ins.r.mean(), 3), **{f"OOS_{a}": b for a, b in so.items()}})
            if grp != "ALL":
                keep.append(oos)
        # the SHORTLIST is decided before 2020 as well: parameters fitted on start..2017, the row
        # kept only if those parameters were also positive on 2018-2019 (validation)
        for grp in groups:
            fit_k, fit_v = None, -np.inf
            for k, t in per_param.items():
                g = t[t.group == grp]
                fit = g[g.exit_time < VAL_START]
                if len(fit) >= 20 and fit.r.mean() > fit_v:
                    fit_k, fit_v = k, fit.r.mean()
            if fit_k is None:
                continue
            g = per_param[fit_k][per_param[fit_k].group == grp]
            fit = g[g.exit_time < VAL_START]                        # closed before 2018
            val = g[(g.entry_time >= VAL_START) & (g.exit_time < OOS_START)]  # opened AND closed in 2018-2019
            oos = g[g.entry_time >= OOS_START]
            short_rows.append({"family": fam, "group": grp, "chosen": str(grid[fit_k]),
                               "FIT_n": len(fit), "FIT_avg_R": round(fit.r.mean(), 3),
                               "VAL_n": len(val), "VAL_avg_R": round(val.r.mean(), 3) if len(val) else np.nan,
                               "shortlisted": bool(fit.r.mean() > 0 and len(val) >= 5 and val.r.mean() > 0),
                               "note": CONTAMINATED.get(fam, ""),
                               **{f"OOS_{a}": b for a, b in stats(oos, *win(g, OOS_START, now)).items()}})
    res = pd.DataFrame(rows)
    best = pd.DataFrame(best_rows)
    if best.empty:
        print(res.to_string(index=False) if not res.empty else "No trades.")
        return best
    pd.set_option("display.width", 300)
    pd.set_option("display.max_rows", 500)
    pd.set_option("display.max_columns", 40)
    print("\nEVERY FAMILY x PARAMETERS x GROUP (IS = 2012-2019, OOS = 2020 onwards; R after spread + swap)\n")
    print(res.to_string(index=False))
    print("\nPARAMETERS CHOSEN ON 2012-2019 ONLY -> HOW THEY DID FROM 2020 (every row; R scales differ between\n"
          "families with different stops, so compare avg_% across families)\n")
    print(best.sort_values("OOS_avg_R", ascending=False).to_string(index=False))
    short = pd.DataFrame(short_rows)
    if not short.empty:
        from statistics import NormalDist

        picked = short[short.shortlisted]
        k_all, k_sel = len(short), max(1, len(picked))
        t_sel = NormalDist().inv_cdf(1 - 0.05 / (2 * k_sel))
        print(f"\nSHORTLIST DECIDED BEFORE 2020 (fit {start_year}-2017, validated 2018-2019; {len(picked)} of "
              f"{k_all} family x group rows kept).\nTheir 2020+ results, EVERY shortlisted row, no filtering on 2020+. "
              f"With {k_sel} rows tested, a monthly t above {t_sel:.2f} is needed for 5% family-wise confidence.\n")
        print(picked.drop(columns="shortlisted").sort_values("OOS_t_month", ascending=False).to_string(index=False)
              if not picked.empty else "  none")
        rest = short[~short.shortlisted]
        if not rest.empty:
            print("\nNot shortlisted before 2020 (for transparency; fit or validation not positive):\n")
            print(rest[["family", "group", "chosen", "FIT_n", "FIT_avg_R", "VAL_n", "VAL_avg_R", "OOS_n",
                        "OOS_avg_R", "OOS_t_month"]].to_string(index=False))
        passed = picked[picked.OOS_t_month >= t_sel]
        print(f"\nPASSED (2020+ monthly t >= {t_sel:.2f}): "
              + (", ".join(f"{r.family}/{r.group}" for r in passed.itertuples()) or "none"))
        if (picked.note != "").any():
            print("NOTE: rows with a note were chosen using data that overlaps 2020+ — not an untouched test.")
    keep = [k for k in keep if not k.empty]
    if dump and keep:
        allo = pd.concat(keep, ignore_index=True)
        print("\n----- BEGIN CSV -----")
        print(allo.to_csv(index=False, float_format="%.6g"))
        print("----- END CSV -----")
    return best
