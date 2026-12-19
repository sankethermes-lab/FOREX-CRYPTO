"""Fresh-data check of the LIVE dip-buyer rule — nothing is chosen or tuned here.

The rule is frozen exactly as the Telegram alerts use it (tracker/dip_buyer.py): buy at the next
open when the close is above the 200-day average and RSI(2) < 5; stop 3 x ATR(20) below the fill;
sell at the next open once the close is above the 5-day average, or after 10 days.
(It is L. Connors' published RSI(2) rule, from his 2008 book, plus a protective stop.)

Why this exists: the rule was picked after looking at 2012-2026 (strategy search) and at the
S&P 500 / Nasdaq 100 back to 1985, so none of that can also prove it. Sets:
  * seen_us          S&P 500 and Nasdaq 100 before 2012 — SEEN before the rule was deployed,
                     shown for reference only, NOT part of the fresh pools
  * searched_pre2012 DAX, FTSE 100, Nikkei before 2012 (the search used them only from 2012)
  * world            18 other stock indices, whole history. Caveat: CAC 40, Euro Stoxx 50, ASX 200
                     and Hang Seng 2012+ were run once as a confirmation (after the choice, not to
                     make it), and the Sensex moves with the Nifty, also run as a confirmation.
The dip is compared with a CONTROL: the same trade on an ordinary day (RSI(2) 40-60, same trend
filter, stop and exit). Control trades are held fewer nights, so the comparison is made per night
held and BEFORE costs (both pay the same costs): excess_% = the dip's average price move minus
the control's price move per night times the dip's average nights. If it is not above zero, the
"edge" is just the market's upward drift.

Costs: CFD-like, 0.04% of price per round trip (0.015%/0.01% for the S&P/Nasdaq) plus 6%/yr
financing per night held. Results in R (1R = the 3 x ATR stop) and in % of position value.
"""
from __future__ import annotations

from statistics import NormalDist

import numpy as np
import pandas as pd

from .strategy_search import (
    MARKETS,
    load_yahoo_daily,
    longest_stretch,
    s_rsi2,
    stats,
    with_costs,
)

FROZEN = {"thr": 5, "stop_atr": 3}            # = dip_buyer DEFAULTS (rsi_below 5, stop_atr 3)
CONTROL = {"thr": 60, "lo": 40, "stop_atr": 3}
PUBLISHED = pd.Timestamp("2009-01-01", tz="UTC")   # Connors' book: 2008
SPREAD, FINANCING = 0.0004, 0.06

# ticker: (label, set, fresh until (entry date), cost key or None = generic CFD cost)
PANEL = {
    "^GSPC": ("S&P 500", "seen_us", "2012-01-01", "SPX"),
    "^NDX": ("Nasdaq 100", "seen_us", "2012-01-01", "NDX"),
    "^GDAXI": ("DAX 40", "searched_pre2012", "2012-01-01", None),
    "^FTSE": ("FTSE 100", "searched_pre2012", "2012-01-01", None),
    "^N225": ("Nikkei 225", "searched_pre2012", "2012-01-01", None),
    "^RUT": ("Russell 2000 (US small caps)", "world", None, None),
    "^GSPTSE": ("Canada TSX", "world", None, None),
    "^BVSP": ("Brazil Bovespa", "world", None, None),
    "^MXX": ("Mexico IPC", "world", None, None),
    "^STOXX50E": ("Euro Stoxx 50", "world", None, None),
    "^FCHI": ("France CAC 40", "world", None, None),
    "^SSMI": ("Swiss SMI", "world", None, None),
    "^AEX": ("Netherlands AEX", "world", None, None),
    "^IBEX": ("Spain IBEX 35", "world", None, None),
    "FTSEMIB.MI": ("Italy FTSE MIB", "world", None, None),
    "^KS11": ("Korea KOSPI", "world", None, None),
    "^TWII": ("Taiwan TAIEX", "world", None, None),
    "^AXJO": ("Australia ASX 200", "world", None, None),
    "^HSI": ("Hang Seng", "world", None, None),
    "^STI": ("Singapore STI", "world", None, None),
    "^BSESN": ("India Sensex", "world", None, None),
    "^JKSE": ("Indonesia JCI", "world", None, None),
    "^NZ50": ("New Zealand NZX 50", "world", None, None),
}


def _cost_key(ticker: str, cost_as: str | None) -> str:
    if cost_as:
        return cost_as
    key = f"CONFIRM:{ticker}"
    MARKETS.setdefault(key, ("yf", ticker, "confirm", SPREAD, FINANCING))
    return key


def market_trades(ticker: str, df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Dip-rule and control trades on the fresh part of this market's history (after costs)."""
    label, group, until, cost_as = PANEL[ticker]
    key = _cost_key(ticker, cost_as)
    out = []
    for params in (FROZEN, CONTROL):
        t = with_costs(s_rsi2(df, **params), key)
        if not t.empty:
            if until:
                t = t[t.exit_time < pd.Timestamp(until, tz="UTC")]
            t = t.assign(symbol=label, set=group)
        out.append(t)
    return out[0], out[1]


def fake_open_pct(df: pd.DataFrame) -> float:
    """Share of days whose open equals the previous close exactly (old index data often has no real open)."""
    if len(df) < 2:
        return 0.0
    return round(100 * float(np.mean(np.isclose(df.open.to_numpy()[1:], df.close.to_numpy()[:-1], rtol=0, atol=1e-9))), 1)


def real_open_from(df: pd.DataFrame, window: int = 250, max_fake: float = 0.2) -> pd.Timestamp:
    """First date after which the index has REAL opening prices: in old Yahoo data the open is often
    just the previous close, which turns 'buy at the next open' into 'buy at the signal close'."""
    o, c = df.open.to_numpy(), df.close.to_numpy()
    fake = pd.Series(np.r_[False, np.isclose(o[1:], c[:-1], rtol=0, atol=1e-9)], index=df.index)
    share = fake.rolling(window, min_periods=50).mean()
    bad = share[share > max_fake]
    return df.index[0] if bad.empty else bad.index[-1]


def _summary(t: pd.DataFrame, c: pd.DataFrame, start, end) -> dict:
    if t.empty:
        return {"n": 0}
    s = stats(t, start, end)
    row = {k: s[k] for k in ("n", "per_yr", "win_%", "avg_R", "avg_%", "t_month", "yrs_pos", "max_dd_R")}
    row["nights"] = round(t.nights.mean(), 1)
    row["control_n"] = len(c)
    if len(c) and c.nights.sum() > 0:
        per_night = c.gross_pct.sum() / c.nights.sum()           # the control's price move per night held
        row["control_nights"] = round(c.nights.mean(), 1)
        row["excess_%"] = round(t.gross_pct.mean() - per_night * t.nights.mean(), 3)
    else:
        row["control_nights"], row["excess_%"] = np.nan, np.nan
    return row


def main(tickers: list[str] | None = None, loader=load_yahoo_daily) -> dict:
    tickers = tickers or list(PANEL)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    dips, ctrls, rows, windows = [], [], [], {}
    for tk in tickers:
        if tk not in PANEL:
            print(f"{tk}: not in the panel ({', '.join(PANEL)}), skipped", flush=True)
            continue
        label, group, until, _ = PANEL[tk]
        try:
            df = longest_stretch(loader(tk), label, max_gap_days=14)
        except Exception as err:  # noqa: BLE001 — one index failing must not stop the others
            print(f"{label}: no data ({err})", flush=True)
            continue
        if len(df) < 400:
            print(f"{label}: only {len(df)} days, skipped", flush=True)
            continue
        t, c = market_trades(tk, df)
        start = df.index[200]                                     # first day the 200-day average exists
        end = min(df.index[-1], pd.Timestamp(until, tz="UTC")) if until else df.index[-1]
        real = max(start, real_open_from(df))
        windows[label] = (start, end, real)
        if not t.empty:
            t = t.assign(real_open=t.entry_time >= real)
        if not c.empty:
            c = c.assign(real_open=c.entry_time >= real)
        tr = t[t.real_open] if not t.empty else t
        row = {"market": label, "set": group, "from": f"{start:%Y}", "to": f"{end:%Y}",
               "fake_open_%": fake_open_pct(df), **_summary(t, c, start, end),
               "real_opens_from": f"{real:%Y}" if real < end else "-", "n_real": len(tr),
               "avg_R_real": round(tr.r.mean(), 3) if len(tr) else np.nan}
        rows.append(row)
        if not t.empty:
            dips.append(t)
        if not c.empty:
            ctrls.append(c)
        print(f"{label}: {len(df)} days {df.index[0]:%Y-%m-%d}..{df.index[-1]:%Y-%m-%d}, "
              f"{row.get('n', 0)} fresh trades", flush=True)
    if not rows:
        print("No data.")
        return {}
    per = pd.DataFrame(rows)
    print("\nFROZEN LIVE RULE, MARKET BY MARKET (control = same trade on an ordinary day; seen_us is NOT fresh)\n")
    print(per.to_string(index=False))
    if not dips:
        print("\nNo trades.")
        return {"per_market": per, "pooled": pd.DataFrame(), "trades": pd.DataFrame(), "control": pd.DataFrame()}

    T = pd.concat(dips, ignore_index=True)
    C = pd.concat(ctrls, ignore_index=True) if ctrls else pd.DataFrame(columns=T.columns)
    fresh = ("searched_pre2012", "world")
    pooled = []
    for name, sel, real_only in [("ALL FRESH DATA", fresh, False),
                                 ("searched_pre2012", ("searched_pre2012",), False),
                                 ("world", ("world",), False),
                                 ("ALL FRESH, REAL OPENS ONLY", fresh, True),
                                 ("world, real opens", ("world",), True),
                                 ("(not fresh) seen_us", ("seen_us",), False),
                                 ("(not fresh) seen_us, real opens", ("seen_us",), True)]:
        t = T[T.set.isin(sel)]
        c = C[C.set.isin(sel)] if len(C) else C
        if real_only:
            t = t[t.real_open] if not t.empty else t
            c = c[c.real_open] if not c.empty else c
        if t.empty:
            continue
        a = min(windows[m][2 if real_only else 0] for m in t.symbol.unique())
        b = max(windows[m][1] for m in t.symbol.unique())
        pooled.append({"pool": name, "markets": t.symbol.nunique(), **_summary(t, c, a, b)})
        for era, lo, hi in [("  before the 2008 book", None, PUBLISHED), ("  after it (2009+)", PUBLISHED, None)]:
            te = t[(t.entry_time >= lo) if lo is not None else (t.entry_time < hi)]
            ce = c[(c.entry_time >= lo) if lo is not None else (c.entry_time < hi)] if not c.empty else c
            if len(te) >= 10:
                pooled.append({"pool": era, "markets": te.symbol.nunique(),
                               **_summary(te, ce, max(lo, a) if lo is not None else a,
                                          hi if hi is not None else b)})
    pool = pd.DataFrame(pooled)
    print("\nPOOLED (monthly portfolio t-stat: all markets' R summed per month)\n")
    print(pool.to_string(index=False))

    pos = per[(per.n > 0) & per.set.isin(fresh)]
    k, n = int((pos.avg_R > 0).sum()), len(pos)
    beat = int((pos["excess_%"] > 0).sum())
    print(f"\nFresh markets positive after costs: {k}/{n}; dip beat the drift (excess_% > 0) in {beat}/{n}. "
          f"(Stock markets move together, so these counts are not independent coin flips.)")
    allrow = pool[pool["pool"] == "ALL FRESH DATA"]
    if len(allrow) and pd.notna(allrow.iloc[0].get("t_month")):
        r = allrow.iloc[0]
        print(f"All fresh data: avg {r['avg_R']:+.3f}R ({r['avg_%']:+.3f}%) per trade, excess over drift "
              f"{r['excess_%']:+.3f}% per trade, monthly t = {r['t_month']:.2f} "
              f"(one-sided p = {1 - NormalDist().cdf(r['t_month']):.4f})")
    return {"per_market": per, "pooled": pool, "trades": T, "control": C}
