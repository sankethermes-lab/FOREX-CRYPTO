"""Fresh-data check of the LIVE dip-buyer rule — nothing is chosen or tuned here.

The rule is frozen exactly as the Telegram alerts use it (tracker/dip_buyer.py): buy at the next
open when the close is above the 200-day average and RSI(2) < 5; stop 3 x ATR(20) below the
signal close; sell at the next open once the close is above the 5-day average, or after 10 days.
(It is L. Connors' published RSI(2) rule, from his 2008 book, plus a protective stop.)

Why this exists: the strategy search looked at 2012-2026 data to pick the rule, so those years
cannot also prove it. This tests it only on data that played no part in choosing it:
  * us_pre2012       S&P 500 and Nasdaq 100 before 2012 (the search started in 2012)
  * searched_pre2012 DAX, FTSE 100, Nikkei before 2012 (these markets were in the search from 2012)
  * world            19 other stock indices, whole history (never used to choose anything)
and compares it with a CONTROL: the same trade on an ordinary day (RSI(2) between 40 and 60,
same trend filter, stop and exit). If the dip rule is no better than the control, the "edge" is
just the market's upward drift.

Costs: CFD-like, 0.04% of price per round trip (0.015%/0.01% for the S&P/Nasdaq) plus 6%/yr
financing per night held. Results in R (1R = the 3 x ATR stop distance) and in % of position value.
"""
from __future__ import annotations

from statistics import NormalDist

import numpy as np
import pandas as pd

from .strategy_search import (
    MARKETS,
    after_last_hole,
    load_yahoo_daily,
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
    "^GSPC": ("S&P 500", "us_pre2012", "2012-01-01", "SPX"),
    "^NDX": ("Nasdaq 100", "us_pre2012", "2012-01-01", "NDX"),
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
                t = t[t.entry_time < pd.Timestamp(until, tz="UTC")]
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
    row["control_n"] = len(c)
    row["control_avg_R"] = round(c.r.mean(), 3) if len(c) else np.nan
    row["dip_minus_control_R"] = round(row["avg_R"] - row["control_avg_R"], 3) if len(c) else np.nan
    return row


def main(tickers: list[str] | None = None, loader=load_yahoo_daily) -> dict:
    tickers = tickers or list(PANEL)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    dips, ctrls, rows, windows = [], [], [], {}
    for tk in tickers:
        label, group, until, _ = PANEL[tk]
        try:
            df = after_last_hole(loader(tk), label, max_gap_days=14)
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
    print("\nFROZEN LIVE RULE ON FRESH DATA, MARKET BY MARKET (control = same trade on an ordinary day)\n")
    print(per.to_string(index=False))

    T = pd.concat(dips, ignore_index=True) if dips else pd.DataFrame()
    C = pd.concat(ctrls, ignore_index=True) if ctrls else pd.DataFrame()
    pooled = []
    for name, sel, real_only in [("ALL FRESH DATA", None, False), ("us_pre2012", "us_pre2012", False),
                                 ("searched_pre2012", "searched_pre2012", False),
                                 ("world (never used)", "world", False),
                                 ("ALL FRESH, REAL OPENS ONLY", None, True),
                                 ("us_pre2012, real opens", "us_pre2012", True),
                                 ("world, real opens", "world", True)]:
        t = T if sel is None else T[T.set == sel]
        c = C if sel is None or C.empty else C[C.set == sel]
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
                               **_summary(te, ce, lo if lo is not None else a, hi if hi is not None else b)})
    pool = pd.DataFrame(pooled)
    print("\nPOOLED (monthly portfolio t-stat: all markets' R summed per month)\n")
    print(pool.to_string(index=False))

    pos = per[(per.n > 0)]
    k, n = int((pos.avg_R > 0).sum()), len(pos)
    beat = int((pos.dip_minus_control_R > 0).sum())
    # one-sided sign test: chance of >= k positive markets out of n if each were a coin flip
    p_sign = float(sum(_binom(n, j) for j in range(k, n + 1)) / 2 ** n) if n else np.nan
    p_beat = float(sum(_binom(n, j) for j in range(beat, n + 1)) / 2 ** n) if n else np.nan
    z = NormalDist()
    allrow = pool.iloc[0] if not pool.empty else None
    print(f"\nMarkets positive: {k}/{n} (sign test p = {p_sign:.3f}); dip beat the control in {beat}/{n} "
          f"(p = {p_beat:.3f})")
    if allrow is not None and pd.notna(allrow.get("t_month")):
        print(f"All fresh data: avg {allrow['avg_R']:+.3f}R per trade, monthly t = {allrow['t_month']:.2f} "
              f"(one-sided p = {1 - z.cdf(allrow['t_month']):.4f})")
    return {"per_market": per, "pooled": pool, "trades": T, "control": C}


def _binom(n: int, k: int) -> int:
    from math import comb

    return comb(n, k)
