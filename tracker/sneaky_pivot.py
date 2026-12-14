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
import lzma
import struct
import time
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
    raw = b""
    for attempt in range(4):
        try:
            r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 404:
                break
            r.raise_for_status()
            raw = r.content
            break
        except requests.RequestException:
            time.sleep(1 + 2 * attempt)
    df = pd.DataFrame(columns=["open", "high", "low", "close"])
    if raw:
        data = lzma.decompress(raw)
        n = len(data) // 24
        rows = struct.iter_unpack(">IIIIIf", data[: n * 24])
        arr = np.array([r[:5] for r in rows], dtype=float)
        if len(arr):
            secs, o, c, lo, hi = arr.T
            # pick the power-of-ten divisor that puts prices in the plausible range
            med = np.median(c)
            div = next((10.0 ** k for k in range(7) if scale_range[0] <= med / 10.0 ** k <= scale_range[1]), 1e5)
            idx = pd.to_datetime(day.value // 10**9 + secs.astype("int64"), unit="s", utc=True)
            df = pd.DataFrame({"open": o / div, "high": hi / div, "low": lo / div, "close": c / div}, index=idx)
            df = df[(df.high >= df.low) & (df.close > 0)]
            df = df[~((df.open == df.close) & (df.high == df.low) & (df.close.diff() == 0))]  # flat filler minutes
    f.parent.mkdir(parents=True, exist_ok=True)
    df.to_pickle(f)
    return df


def load_1m(symbol: str, start: str, end: str, cache: str | Path = "state/duka", workers: int = 12) -> pd.DataFrame:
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


def to_15m(df1: pd.DataFrame) -> pd.DataFrame:
    return df1.resample("15min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()


# ---------------------------------------------------------------- rules ---------------
@dataclass(frozen=True)
class Variant:
    name: str
    pd_def: str = "day"          # day = 17:00 New York trading day; rth = previous regular session only
    swing_pick: str = "left"     # left = first swing met moving left; near = nearest in price
    swing_k: int = 2             # bars each side for a confirmed swing
    c1_rule: str = "strong"      # strong = opposite-colour candle that sweeps into the zone; any = just sweeps
    c2_rule: str = "colour"      # colour = sneaky candle closes the trade's way; reclaim = closes back past PD line;
    #                              any = no sneaky-candle filter (baseline: is candle 2 doing anything?)
    entry_window: int = 1        # candles allowed for the break of candle 2's extreme (1 = only candle 3)
    first_n: int = 1             # which candles may be candle 1 (1 = only the opening candle)
    target: str = "pd"           # pd = PDH/PDL line; outer = next high above / low below; r2 = 2 x risk
    stop_buf: float = 0.0        # extra stop distance as a fraction of the zone width
    c1_from_above: bool = False  # candle 1 must OPEN on the far side of the line ("drove price down into")


VARIANTS = [
    Variant("faithful"),
    Variant("target outer line", target="outer"),
    Variant("target 2R", target="r2"),
    Variant("sneaky must reclaim PD line", c2_rule="reclaim"),
    Variant("no sneaky filter (baseline)", c2_rule="any"),
    Variant("candle1 any colour", c1_rule="any"),
    Variant("entry within 4 candles", entry_window=4),
    Variant("sweep in first hour", first_n=4, entry_window=4),
    Variant("PD = regular session", pd_def="rth"),
    Variant("candle1 opens above the line", c1_from_above=True),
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


def outer_line(prices, flags, end_idx, k, beyond, side, pick, lookback):
    """Swing extreme beyond ``beyond`` that was confirmed before bar ``end_idx``."""
    lo = max(0, end_idx - lookback)
    cand = [j for j in range(end_idx - k - 1, lo - 1, -1) if flags[j]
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
    o, h, l, c = (m15[x].to_numpy() for x in ("open", "high", "low", "close"))
    idx = m15.index
    sh, sl = swings(h, l, v.swing_k)
    ny = idx.tz_convert("America/New_York")
    tday = np.asarray((ny + pd.Timedelta(hours=7)).date)            # 17:00 NY rollover
    local = idx.tz_convert(tz)
    hhmm = local.strftime("%H:%M")
    ldate = np.asarray(local.date)
    open_pos = np.flatnonzero(hhmm == t_open)
    rth_open, rth_close = SESSIONS["ny"][1], SESSIONS["ny"][2]
    ny_hhmm = ny.strftime("%H:%M")
    in_rth = (ny_hhmm >= rth_open) & (ny_hhmm < rth_close)
    ny_date = np.asarray(ny.date)
    i1 = df1.index
    o1, h1, l1, c1m = (df1[x].to_numpy() for x in ("open", "high", "low", "close"))
    trades = []
    days_sorted = np.unique(tday)
    day_rank = {d: i for i, d in enumerate(days_sorted)}
    for p in open_pos:
        d = tday[p]
        r = day_rank.get(d, 0)
        if r == 0:
            continue
        if v.pd_def == "rth":
            prev_ny = ny_date[(ny_date < ny_date[p]) & in_rth]
            if not len(prev_ny):
                continue
            mask = (ny_date == prev_ny.max()) & in_rth
        else:
            mask = tday == days_sorted[r - 1]
        if mask.sum() < 20:
            continue
        pdh, pdl = h[mask].max(), l[mask].min()
        up_out = outer_line(h, sh, p, v.swing_k, pdh, +1, v.swing_pick, 96 * 20)
        dn_out = outer_line(l, sl, p, v.swing_k, pdl, -1, v.swing_pick, 96 * 20)
        close_t = pd.Timestamp(f"{ldate[p]} {t_close}", tz=tz)
        for side, line, outer, tgt_pd, tgt_out in ((1, pdl, dn_out, pdh, up_out), (-1, pdh, up_out, pdl, dn_out)):
            if np.isnan(outer):
                continue
            for q in range(p, p + v.first_n):
                if q + 2 >= len(m15) or idx[q + 2] >= close_t:
                    break
                swept = (l[q] < line and l[q] > outer) if side > 0 else (h[q] > line and h[q] < outer)
                if not swept:
                    continue
                if v.c1_rule == "strong" and not ((c[q] < o[q]) if side > 0 else (c[q] > o[q])):
                    continue
                if v.c1_from_above and not ((o[q] > line) if side > 0 else (o[q] < line)):
                    continue
                j = q + 1
                ok_outer = (l[j] > outer) if side > 0 else (h[j] < outer)
                colour = (c[j] > o[j]) if side > 0 else (c[j] < o[j])
                reclaim = colour and ((c[j] > line) if side > 0 else (c[j] < line))
                if not ok_outer or (v.c2_rule == "colour" and not colour) or (v.c2_rule == "reclaim" and not reclaim):
                    continue                    # no confirmation; with first_n > 1 a later candle may still qualify
                entry_lvl = h[j] if side > 0 else l[j]
                zone = abs(line - outer)
                stop = outer - side * v.stop_buf * zone
                t = _simulate(i1, o1, h1, l1, c1m, idx[j + 1], idx[j + 1] + pd.Timedelta(minutes=15 * v.entry_window),
                              close_t, side, entry_lvl, stop, tgt_pd, tgt_out, v.target)
                if t:
                    risk = abs(t["entry"] - stop)
                    if risk <= 0:
                        break
                    t.update(symbol=sym, group=group, day=str(d), side=side, risk=risk,
                             r=t["gross"] / risk - spread / risk, cost_r=spread / risk,
                             planned_rr=abs(t["target"] - t["entry"]) / risk if t["target"] else np.nan)
                    trades.append(t)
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
    return {"trades": len(t), "win_%": round(100 * (t.r > 0).mean(), 1), "avg_R": round(t.r.mean(), 3),
            "total_R": round(t.r.sum(), 1), "t": rep.get("t_stat"), "max_dd_R": rep.get("max_drawdown_pips"),
            "first_2/3_R": round(t.r.iloc[:cut].mean(), 3) if cut else np.nan,
            "last_1/3_R": round(t.r.iloc[cut:].mean(), 3) if cut < len(t) else np.nan,
            "target_%": round(100 * (t.exit == "target").mean(), 1),
            "planned_RR": round(t.planned_rr.median(), 2), "cost_R": round(t.cost_r.mean(), 3)}


def main(symbols: list[str] | None = None, start: str = "2023-12-01", end: str | None = None,
         cache: str = "state/duka", dump: bool = False) -> pd.DataFrame:
    end = end or (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    symbols = symbols or list(INSTRUMENTS)
    data = {}
    for s in symbols:
        t0 = time.time()
        df1 = load_1m(s, start, end, cache)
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
                if v.pd_def == "rth" and INSTRUMENTS[s][3] != "index":
                    continue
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
