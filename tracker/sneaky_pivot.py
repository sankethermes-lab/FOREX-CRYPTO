"""Backtest "The Sneaky Pivot" (The Rumers): previous-day high/low sweep at the open.

The video's rules, made mechanical (long side; the short side is the mirror image):

  lines   PDH / PDL = previous day's high and low. Looking left from today's open,
          "next high above" = the first confirmed 15-minute swing high above PDH,
          "next low below"  = the first confirmed 15-minute swing low below PDL.
          Bottom zone = [next low below, PDL]  -> only buy there ("big buyers").
          Top zone    = [PDH, next high above] -> only sell there ("big sellers").
  candle1 the OPENING 15-minute candle: a strong (bearish) candle that breaks PDL
          and drives into the bottom zone without breaking the next low below.
  candle2 the "sneaky" candle: bullish, does not break the next low below
          ("tells me the first candle was a fake").
  candle3 entry: buy the moment price trades above candle 2's high.
  stop    just below the next low below ("below the big buyer").
  target  back to the upper lines (PDH by default).
  exit    stop, target, or the session close, whichever comes first.

Every ambiguity in the video is a parameter (see VARIANTS); the faithful reading is
the first variant. Setups are found on 15-minute candles; entries and exits are
simulated on 1-minute bars, the spread is paid on every trade, results are in R.

Data: Dukascopy's free 1-minute history (index CFDs and forex, ~3 years), with a
local cache. Times are UTC; sessions follow New York / London clocks (summer time ok).
"""
from __future__ import annotations

import concurrent.futures as cf
import io
import lzma
import re
import struct
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from .stats import report

DUKA_URL = "https://datafeed.dukascopy.com/datafeed/{sym}/{y}/{m:02d}/{d:02d}/BID_candles_min_1.bi5"

# symbol -> (dukascopy name, plausible price range to pick the price scale, spread in price units, group)
INSTRUMENTS = {
    "US500": ("USA500IDXUSD", (1000, 20000), 0.5, "index"),
    "NAS100": ("USATECHIDXUSD", (5000, 60000), 1.5, "index"),
    "US30": ("USA30IDXUSD", (15000, 90000), 2.5, "index"),
    "GER40": ("DEUIDXEUR", (8000, 40000), 1.5, "index"),
    "EURUSD": ("EURUSD", (0.7, 1.8), 0.00012, "forex"),
    "GBPUSD": ("GBPUSD", (0.9, 2.2), 0.00016, "forex"),
    "USDJPY": ("USDJPY", (70, 250), 0.015, "forex"),
    "AUDUSD": ("AUDUSD", (0.4, 1.2), 0.00015, "forex"),
    "USDCAD": ("USDCAD", (0.9, 1.8), 0.00018, "forex"),
    "GBPJPY": ("GBPJPY", (100, 300), 0.03, "forex"),
    "EURJPY": ("EURJPY", (90, 250), 0.02, "forex"),
    "XAUUSD": ("XAUUSD", (1000, 8000), 0.35, "metal"),
}

# HistData.com names (free 1-minute history since ~2010; times are EST without daylight saving, i.e. UTC-5)
HISTDATA = {"US500": "SPXUSD", "NAS100": "NSXUSD", "GER40": "GRXEUR", "EURUSD": "EURUSD", "GBPUSD": "GBPUSD",
            "USDJPY": "USDJPY", "AUDUSD": "AUDUSD", "USDCAD": "USDCAD", "GBPJPY": "GBPJPY", "EURJPY": "EURJPY",
            "XAUUSD": "XAUUSD"}
HD_PAGE = "https://www.histdata.com/download-free-forex-historical-data/?/ascii/1-minute-bar-quotes/{pair}/{period}"
HD_GET = "https://www.histdata.com/get.php"

# session opens: (timezone, open "HH:MM", close "HH:MM")
SESSIONS = {"ny": ("America/New_York", "09:30", "16:00"),
            "london": ("Europe/London", "08:00", "16:30"),
            "frankfurt": ("Europe/Berlin", "09:00", "17:30")}
DEFAULT_SESSION = {"index": "ny", "forex": "london", "metal": "ny"}
SESSION_OVERRIDE = {"GER40": "frankfurt"}


# ---------------------------------------------------------------- data ---------------
def _duka_day(name: str, day: pd.Timestamp, cache: Path, scale_range) -> pd.DataFrame:
    f = cache / name / f"{day:%Y%m%d}.pkl"
    if f.exists():
        return pd.read_pickle(f)
    url = DUKA_URL.format(sym=name, y=day.year, m=day.month - 1, d=day.day)
    raw, answered = b"", False
    for attempt in range(4):
        try:
            r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 404:
                answered = True
                break
            r.raise_for_status()
            raw, answered = r.content, True
            break
        except requests.RequestException:
            time.sleep(1 + 2 * attempt)
    df = pd.DataFrame(columns=["open", "high", "low", "close"])
    if raw:
        data = lzma.decompress(raw)
        n = len(data) // 24
        rows = struct.iter_unpack(">IIIIIf", data[: n * 24])
        arr = np.array([r[:6] for r in rows], dtype=float)
        if len(arr):
            secs, o, c, lo, hi, vol = arr.T
            # pick the power-of-ten divisor that puts prices in the plausible range
            med = np.median(c)
            div = next((10.0 ** k for k in range(7) if scale_range[0] <= med / 10.0 ** k <= scale_range[1]), 1e5)
            idx = pd.to_datetime(day.value // 10**9 + secs.astype("int64"), unit="s", utc=True)
            df = pd.DataFrame({"open": o / div, "high": hi / div, "low": lo / div, "close": c / div}, index=idx)
            # Dukascopy pads closed hours with flat zero-volume minutes: drop them (as dukascopy-node's ignoreFlats)
            df = df[(df.high >= df.low) & (df.close > 0) & (vol > 0)]
    recent = day >= pd.Timestamp.now(tz="UTC").normalize() - pd.Timedelta(days=2)
    if answered and not (recent and df.empty):          # never cache failures or not-yet-published days
        f.parent.mkdir(parents=True, exist_ok=True)
        df.to_pickle(f)
    return df


def load_1m(symbol: str, start: str, end: str, cache: str | Path = "state/duka-v2", workers: int = 12) -> pd.DataFrame:
    name, rng, _, _ = INSTRUMENTS[symbol]
    days = [d for d in pd.date_range(start, end, freq="D", tz="UTC") if d.weekday() != 5]
    cache = Path(cache)
    with cf.ThreadPoolExecutor(workers) as ex:
        parts = list(ex.map(lambda d: _duka_day(name, d, cache, rng), days))
    parts = [p for p in parts if len(p)]
    if not parts:
        return pd.DataFrame(columns=["open", "high", "low", "close"])
    df = pd.concat(parts).sort_index()
    return df[~df.index.duplicated()]


def _histdata_period(pair: str, year: int, month: int | None, cache: Path) -> pd.DataFrame:
    """One HistData file: a whole past year, or one month of the current year."""
    tag = f"{year}" if month is None else f"{year}{month:02d}"
    f = cache / "histdata" / pair / f"{tag}.pkl"
    if f.exists():
        return pd.read_pickle(f)
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0"
    period = f"{year}" if month is None else f"{year}/{month}"
    page = s.get(HD_PAGE.format(pair=pair.lower(), period=period), timeout=60)
    m = re.search(r'id="tk"\s+value="([^"]+)"', page.text) or re.search(r'name="tk"[^>]*value="([^"]+)"', page.text)
    if page.status_code != 200 or not m:
        raise RuntimeError(f"HistData page {pair} {period}: HTTP {page.status_code}, no download token")
    r = s.post(HD_GET, timeout=300, headers={"Referer": page.url},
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
    f.parent.mkdir(parents=True, exist_ok=True)
    df.to_pickle(f)
    return df


def load_histdata(symbol: str, start: str, end: str, cache: str | Path) -> pd.DataFrame:
    pair, cache = HISTDATA[symbol], Path(cache)
    s, e = pd.Timestamp(start), pd.Timestamp(end)
    this_year = pd.Timestamp.now(tz="UTC").year
    jobs = []
    for y in range(s.year, e.year + 1):
        if y < this_year:
            jobs.append((y, None))
        else:
            jobs += [(y, m) for m in range(1, 13) if pd.Timestamp(y, m, 1) <= e]
    parts = []
    for y, m in jobs:
        try:
            parts.append(_histdata_period(pair, y, m, cache))
        except Exception as err:  # noqa: BLE001 — e.g. the current month is not published yet
            print(f"  {symbol} {y}{'' if m is None else f'-{m:02d}'}: {err}", flush=True)
        time.sleep(1)
    if not parts:
        return pd.DataFrame(columns=["open", "high", "low", "close"])
    df = pd.concat(parts).sort_index()
    df = df[~df.index.duplicated()]
    return df[(df.index >= s.tz_localize("UTC")) & (df.index <= e.tz_localize("UTC") + pd.Timedelta(days=1))]


def probe(symbol: str = "EURUSD", day: str = "2025-06-03") -> None:
    """Show exactly what the data servers answer for one small request each."""
    for sym in ("US500", "EURUSD"):
        t0 = time.time()
        try:
            df = _histdata_period(HISTDATA[sym], 2026, 1, Path("state/probe"))
            print(f"HistData {sym} 2026-01: {len(df):,} bars {df.index.min()} .. {df.index.max()}, "
                  f"first close {df.close.iloc[0]}, {time.time() - t0:.1f}s", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"HistData {sym}: {type(e).__name__}: {e}", flush=True)
    d = pd.Timestamp(day, tz="UTC")
    for host in ("https://datafeed.dukascopy.com/datafeed", "http://datafeed.dukascopy.com/datafeed"):
        url = f"{host}/{INSTRUMENTS[symbol][0]}/{d.year}/{d.month - 1:02d}/{d.day:02d}/BID_candles_min_1.bi5"
        for ua in ("Mozilla/5.0", None):
            t0 = time.time()
            try:
                r = requests.get(url, timeout=30, headers={"User-Agent": ua} if ua else {})
                print(f"{url} UA={ua}: HTTP {r.status_code}, {len(r.content)} bytes, {time.time() - t0:.1f}s, "
                      f"type={r.headers.get('content-type')} body={r.content[:400]!r} "
                      f"retry-after={r.headers.get('retry-after')}", flush=True)
                time.sleep(5)
            except Exception as e:  # noqa: BLE001
                print(f"{url} UA={ua}: {type(e).__name__}: {e} after {time.time() - t0:.1f}s", flush=True)


def to_15m(df1: pd.DataFrame) -> pd.DataFrame:
    return df1.resample("15min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()


# ---------------------------------------------------------------- rules ---------------
@dataclass(frozen=True)
class Variant:
    name: str
    chart: str = "session"       # session = bars of the trading session only (indices: 09:30-16:00 New York, as the
    #                              video's bar counts imply); full = 24-hour chart, day = 17:00 New York rollover.
    #                              Forex/gold always use the full chart.
    swing_pick: str = "left"     # left = first swing met walking left; near = nearest in price
    swing_k: int = 2             # bars each side for a confirmed swing
    c1_rule: str = "strong"      # strong = bearish (bullish for shorts) opening candle; any = any colour
    c1_from_inside: bool = True  # candle 1 opens between the inner lines and drives through one of them
    c2_rule: str = "colour"      # colour = sneaky candle closes the trade's way; reclaim = and closes back past the
    #                              broken line; any = no sneaky-candle filter (baseline)
    entry_window: int = 1        # candles allowed for the break of candle 2's extreme (1 = only candle 3)
    first_n: int = 1             # which candles may be candle 1 (1 = only the opening candle)
    target: str = "pd"           # pd = PDH/PDL line; outer = next high above / low below; r2 = 2 x risk
    stop_mode: str = "below_all"  # below_all = beyond min(L1, L2, outer line) + buffer; line = just beyond the line
    buffer_pct: float = 0.00015  # stop buffer as a fraction of price (~1 ES point)
    c1_min_body: float = 0.0     # candle 1 body must be at least this fraction of its range ("very strong bold")
    min_rr: float = 0.0          # skip the trade if the target is less than this many R away


VARIANTS = [
    Variant("faithful"),
    Variant("sneaky must reclaim the line", c2_rule="reclaim"),
    Variant("no sneaky filter (baseline)", c2_rule="any"),
    Variant("target outer line", target="outer"),
    Variant("target 2R", target="r2"),
    Variant("stop at the outer line", stop_mode="line"),
    Variant("candle1 any colour/open", c1_rule="any", c1_from_inside=False),
    Variant("candle1 strong body (60%+)", c1_min_body=0.6),
    Variant("only with 2R+ room to target", min_rr=2.0),
    Variant("entry within 4 candles", entry_window=4),
    Variant("sweep in first hour", first_n=4, entry_window=4),
    Variant("24-hour chart (indices)", chart="full"),
    Variant("nearest swing line", swing_pick="near"),
    Variant("swing k=3", swing_k=3),
]


def swings(h, l, k):
    n = len(h)
    sh = np.zeros(n, bool)
    sl = np.zeros(n, bool)
    for j in range(k, n - k):
        if h[j] == h[j - k:j + k + 1].max() and h[j] > h[j - k:j].max():
            sh[j] = True
        if l[j] == l[j - k:j + k + 1].min() and l[j] < l[j - k:j].min():
            sl[j] = True
    return sh, sl


def outer_line(prices, flags, start_idx, k, beyond, side, pick, lookback):
    """Walk left from bar ``start_idx`` (exclusive): swing extremes beyond ``beyond``.
    A swing at bar j is only known once bar j + k has closed, so j + k < start_idx."""
    lo = max(0, start_idx - lookback)
    cand = [j for j in range(start_idx - k - 1, lo - 1, -1) if flags[j]
            and (prices[j] > beyond if side > 0 else prices[j] < beyond)]
    if not cand:
        return np.nan
    if pick == "left":
        return float(prices[cand[0]])
    vals = prices[cand]
    return float(vals.min() if side > 0 else vals.max())


def find_trades(sym: str, df1: pd.DataFrame, v: Variant, session: str | None = None) -> list[dict]:
    _, _, spread, group = INSTRUMENTS[sym]
    session = session or SESSION_OVERRIDE.get(sym) or DEFAULT_SESSION[group]
    tz, t_open, t_close = SESSIONS[session]
    m15 = to_15m(df1)
    if len(m15) < 150:
        return []
    local = m15.index.tz_convert(tz)
    hm = np.asarray(local.strftime("%H:%M"))
    session_chart = v.chart == "session" and group == "index"
    if session_chart:                       # an RTH-only chart: only the session's bars exist
        keep = (hm >= t_open) & (hm < t_close)
        m15, local, hm = m15[keep], local[keep], hm[keep]
        day = np.asarray(local.date)
    else:                                   # 24-hour chart, trading day rolls at 17:00 New York
        ny = m15.index.tz_convert("America/New_York")
        day = np.asarray((ny + pd.Timedelta(hours=7)).date)
    o, h, l, c = (m15[x].to_numpy() for x in ("open", "high", "low", "close"))
    idx = m15.index
    sh, sl = swings(h, l, v.swing_k)
    first_of_day, open_of_day = {}, {}
    for i, d in enumerate(day):
        first_of_day.setdefault(d, i)
        if hm[i] == t_open:
            open_of_day.setdefault(d, i)
    days = sorted(first_of_day)
    i1 = df1.index
    o1, h1, l1, c1m = (df1[x].to_numpy() for x in ("open", "high", "low", "close"))
    ldate = np.asarray(local.date)
    trades = []
    bars_per_day = 30 if session_chart else 96
    min_bars = 12 if session_chart else 40
    nxt = {days[i]: (first_of_day[days[i + 1]] if i + 1 < len(days) else len(day)) for i in range(len(days))}
    full_days = [x for x in days if nxt[x] - first_of_day[x] >= min_bars]
    for r in range(1, len(full_days)):
        d, prev = full_days[r], full_days[r - 1]           # previous FULL day (skips stubs and half days)
        if d not in open_of_day or (pd.Timestamp(d) - pd.Timestamp(prev)).days > 4:
            continue                                       # data gap: the "previous day" would be stale
        p = open_of_day[d]
        a, b = first_of_day[prev], nxt[prev]               # previous day's bars [a, b)
        pdh, pdl = h[a:b].max(), l[a:b].min()
        look = bars_per_day * 10
        up_out = outer_line(h, sh, a, v.swing_k, pdh, +1, v.swing_pick, look)
        dn_out = outer_line(l, sl, a, v.swing_k, pdl, -1, v.swing_pick, look)
        close_t = pd.Timestamp(f"{ldate[p]} {t_close}", tz=tz)
        done = False
        for side, line, outer, tgt_pd, tgt_out in ((1, pdl, dn_out, pdh, up_out), (-1, pdh, up_out, pdl, dn_out)):
            if np.isnan(outer) or done:
                continue
            for q in range(p, p + v.first_n):
                if q + 2 >= len(m15) or idx[q + 2] >= close_t or day[q + 2] != d:
                    break
                broke = (l[q] < line) if side > 0 else (h[q] > line)
                if not broke:
                    continue
                if v.c1_from_inside and not (pdl < o[q] < pdh):
                    continue
                if (h[q] > pdh) if side > 0 else (l[q] < pdl):
                    continue                               # broke both lines: no clear side
                if (c[q] < outer) if side > 0 else (c[q] > outer):
                    continue                               # closed beyond the strongest buyer/seller
                if v.c1_rule == "strong" and not ((c[q] < o[q]) if side > 0 else (c[q] > o[q])):
                    continue
                if v.c1_min_body and abs(c[q] - o[q]) < v.c1_min_body * (h[q] - l[q]):
                    continue
                j = q + 1
                colour = (c[j] > o[j]) if side > 0 else (c[j] < o[j])
                reclaim = colour and ((c[j] > line) if side > 0 else (c[j] < line))
                beyond = (c[j] < outer) if side > 0 else (c[j] > outer)
                if beyond or (v.c2_rule == "colour" and not colour) or (v.c2_rule == "reclaim" and not reclaim):
                    continue                               # no confirmation; with first_n > 1 a later candle may
                entry_lvl = h[j] if side > 0 else l[j]
                buf = v.buffer_pct * c[j]
                if v.stop_mode == "line":
                    stop = outer - side * buf
                else:
                    stop = (min(l[q], l[j], outer) - buf) if side > 0 else (max(h[q], h[j], outer) + buf)
                t = _simulate(i1, o1, h1, l1, c1m, idx[j] + pd.Timedelta(minutes=15),
                              idx[j] + pd.Timedelta(minutes=15 * (1 + v.entry_window)),
                              close_t, side, entry_lvl, stop, tgt_pd, tgt_out, v.target)
                if t and v.min_rr and abs(t["target"] - t["entry"]) < v.min_rr * abs(t["entry"] - stop):
                    t = None                               # not enough room left to the target
                if t:
                    risk = abs(t["entry"] - stop)
                    if risk > 0:
                        t.update(symbol=sym, group=group, day=str(d), side=side, risk=risk,
                                 r=t["gross"] / risk - spread / risk, cost_r=spread / risk,
                                 planned_rr=abs(t["target"] - t["entry"]) / risk)
                        trades.append(t)
                        done = True                        # one trade per day
                break
    return trades


def _simulate(i1, o1, h1, l1, c1, t_from, t_until, t_close, side, entry_lvl, stop, tgt_pd, tgt_out, target_mode):
    a = i1.searchsorted(t_from)
    b_entry = i1.searchsorted(t_until)
    b_close = i1.searchsorted(t_close)
    for k in range(a, min(b_entry, b_close)):
        triggered = (h1[k] > entry_lvl) if side > 0 else (l1[k] < entry_lvl)
        # setup is cancelled if the big buyer/seller breaks before the entry triggers
        if not triggered and ((l1[k] <= stop) if side > 0 else (h1[k] >= stop)):
            return None
        if triggered:
            entry = max(o1[k], entry_lvl) if side > 0 else min(o1[k], entry_lvl)
            risk = abs(entry - stop)
            if target_mode == "pd":
                target = tgt_pd
            elif target_mode == "outer":
                target = tgt_out if not np.isnan(tgt_out) else tgt_pd
            else:
                target = entry + side * 2 * risk
            if (target - entry) * side <= 0:
                return None                    # already past the target: no room left
            if (l1[k] <= stop) if side > 0 else (h1[k] >= stop):   # entry and stop in the same minute: a loss
                return {"time": str(i1[k]), "entry": entry, "target": target, "exit": "stop",
                        "gross": (stop - entry) * side}
            for m in range(k + 1, b_close):
                if (l1[m] <= stop) if side > 0 else (h1[m] >= stop):
                    fill = min(o1[m], stop) if side > 0 else max(o1[m], stop)
                    return {"time": str(i1[k]), "entry": entry, "target": target, "exit": "stop",
                            "gross": (fill - entry) * side}
                if (h1[m] >= target) if side > 0 else (l1[m] <= target):
                    return {"time": str(i1[k]), "entry": entry, "target": target, "exit": "target",
                            "gross": (target - entry) * side}
            last = max(k, b_close - 1)
            return {"time": str(i1[k]), "entry": entry, "target": target, "exit": "close",
                    "gross": (c1[last] - entry) * side}
    return None


# ---------------------------------------------------------------- report ---------------
def summarize(t: pd.DataFrame) -> dict:
    if t.empty:
        return {"trades": 0}
    t = t.sort_values("time")
    cut = int(len(t) * 2 / 3)
    rep = report(t.r)
    daily = report(t.groupby("day").r.mean())          # same-day trades are correlated: judge luck per day
    return {"trades": len(t), "days": t.day.nunique(), "win_%": round(100 * (t.r > 0).mean(), 1),
            "avg_R": round(t.r.mean(), 3), "total_R": round(t.r.sum(), 1), "t": rep.get("t_stat"),
            "t_daily": daily.get("t_stat"), "max_dd_R": rep.get("max_drawdown_pips"),
            "first_2/3_R": round(t.r.iloc[:cut].mean(), 3) if cut else np.nan,
            "last_1/3_R": round(t.r.iloc[cut:].mean(), 3) if cut < len(t) else np.nan,
            "target_%": round(100 * (t.exit == "target").mean(), 1),
            "planned_RR": round(t.planned_rr.median(), 2), "cost_R": round(t.cost_r.mean(), 3)}


def main(symbols: list[str] | None = None, start: str = "2023-12-01", end: str | None = None,
         cache: str = "state/duka-v2", dump: bool = False) -> pd.DataFrame:
    end = end or (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    symbols = symbols or list(HISTDATA)
    data = {}
    for s in symbols:
        t0 = time.time()
        df1 = load_histdata(s, start, end, cache) if s in HISTDATA else load_1m(s, start, end, cache)
        print(f"{s}: {len(df1):,} 1-minute bars {df1.index.min()} .. {df1.index.max()} ({time.time() - t0:.0f}s)",
              flush=True)
        if len(df1) > 10000:
            data[s] = df1
    rows, all_trades = [], []
    for v in VARIANTS:
        sessions = [None] if v.name != "faithful" else [None, "ny"]
        for sess in sessions:
            vt = []
            for s, df1 in data.items():
                if v.chart == "full" and INSTRUMENTS[s][3] != "index":
                    continue                       # forex is always on the full chart: same as faithful
                vt += find_trades(s, df1, v, sess)
            t = pd.DataFrame(vt)
            label = v.name + ("" if sess is None else " [New York open for every market]")
            if not t.empty:
                t["variant"] = label
                all_trades.append(t)
                for grp, g in [("ALL", t)] + list(t.groupby("group")):
                    rows.append({"variant": label, "market": grp, **summarize(g)})
            else:
                rows.append({"variant": label, "market": "ALL", "trades": 0})
    res = pd.DataFrame(rows)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_rows", 300)
    print("\nSNEAKY PIVOT — results in R per trade, spread paid, entries/exits on 1-minute bars\n")
    print(res.to_string(index=False))
    if all_trades:
        allt = pd.concat(all_trades, ignore_index=True)
        f = allt[allt.variant == "faithful"]
        if not f.empty:
            print("\nFaithful version by instrument:")
            print(f.groupby("symbol").apply(lambda g: pd.Series(summarize(g)), include_groups=False).to_string())
            f = f.assign(year=f.time.str[:4])
            print("\nFaithful version by year:")
            print(f.groupby("year").apply(lambda g: pd.Series(summarize(g)), include_groups=False).to_string())
            print("\nFaithful version by side (1 = buy at the lows, -1 = sell at the highs):")
            print(f.groupby("side").apply(lambda g: pd.Series(summarize(g)), include_groups=False).to_string())
            print("\nCost sensitivity (faithful): avg R with 0x / 1x / 2x / 3x the spread:")
            for mult in (0, 1, 2, 3):
                print(f"  {mult}x spread: {(f.r + f.cost_r - mult * f.cost_r).mean():+.3f} R")
        if dump:
            print("\n----- BEGIN CSV -----")
            print(allt.to_csv(index=False, float_format="%.6g"))
            print("----- END CSV -----")
    return res
