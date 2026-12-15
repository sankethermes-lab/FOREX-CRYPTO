"""Daily dip-buyer alerts: RSI(2) mean reversion on the S&P 500 and Nasdaq 100.

The one strategy that survived every test (see strategy_search.py):
  * BUY when the index closes ABOVE its 200-day average (uptrend) and RSI(2) < 5 (a sharp dip)
  * enter at the next open; protective stop 3 x ATR(20) below the signal close
  * SELL at the next open once the index closes above its 5-day average, or after 10 days
Tested 1985-2019 (35 years, positive) and 2020-2026 untouched (+0.23R per trade, 78% winners,
every year positive), spread and overnight financing included.

Runs once a day after the US close (GitHub Actions, no PC needed). It is stateless: the same
engine as the backtest replays the rules over the index history, so it always knows whether
a trade is open, must be closed, or should be entered — even if a run was missed.
Signals come from the official index closes (^GSPC, ^NDX); you trade your broker's US500 /
NAS100 CFD, which follows the same index.
"""
from __future__ import annotations

import logging
import math

import pandas as pd

from .strategy_search import load_yahoo_daily, s_rsi2, with_costs

log = logging.getLogger(__name__)

DEFAULTS = {
    "markets": {
        # broker symbol: data ticker, cost model, value of a 1-point move for 1.0 lot (check MT5 > Specification)
        "US500": {"ticker": "^GSPC", "cost_as": "SPX", "value_per_point": 1.0},
        "NAS100": {"ticker": "^NDX", "cost_as": "NDX", "value_per_point": 1.0},
    },
    "rsi_below": 5,
    "stop_atr": 3,
    "balance": 1100.0,
    "risk_pct": 1.0,
    "heartbeat_weekday": 0,          # Monday: "running, nothing to do" message (None = never)
}


def settings(cfg: dict | None) -> dict:
    s = {**DEFAULTS, **((cfg or {}).get("dip_buyer") or {})}
    s["markets"] = {k: {**DEFAULTS["markets"].get(k, {}), **v} for k, v in (s.get("markets") or {}).items()}
    return s


def drop_unfinished(df: pd.DataFrame, now: pd.Timestamp) -> pd.DataFrame:
    """Drop today's bar if the US cash session has not closed yet (16:15 New York)."""
    if df.empty:
        return df
    ny_now = now.tz_convert("America/New_York")
    last_day = df.index[-1].tz_convert("America/New_York").date() if df.index[-1].tzinfo else df.index[-1].date()
    if last_day == ny_now.date() and (ny_now.hour, ny_now.minute) < (16, 15):
        return df.iloc[:-1]
    return df


def lot_size(balance: float, risk_pct: float, stop_distance: float, value_per_point: float) -> tuple[float, float]:
    """Lots (0.01 steps, rounded down) for the risk budget, and the money at risk at that size."""
    if stop_distance <= 0 or value_per_point <= 0:
        return 0.0, 0.0
    budget = balance * risk_pct / 100
    lots = math.floor(budget / (stop_distance * value_per_point) / 0.01 + 1e-9) * 0.01
    return round(lots, 2), round(max(lots, 0.01) * stop_distance * value_per_point, 2)


def analyse(name: str, df: pd.DataFrame, s: dict) -> dict:
    """Replay the rules over the history; report today's actions and the track record."""
    st: dict = {}
    trades = s_rsi2(df, thr=s["rsi_below"], stop_atr=s["stop_atr"], state=st)
    mk = s["markets"][name]
    t = with_costs(trades, mk["cost_as"])
    i = len(df) - 1
    out = {"name": name, "date": df.index[i], "close": float(df.close.iloc[i]), "rsi2": float(st["rsi2"][i]),
           "sma5": float(st["sma5"][i]), "sma200": float(st["sma200"][i]), "atr": float(st["atr"][i]),
           "signal": st["signal"], "open": st["open"], "exit_next_open": st["exit_next_open"],
           "closed_today": with_costs(st["closed_today"], mk["cost_as"]) if st["closed_today"] else pd.DataFrame(),
           "history": t}
    if st["open"] is not None:
        p = st["open"]
        out["open_since"] = df.index[p.i_entry]
        out["open_r"] = (out["close"] - p.entry) * p.side / p.risk
    return out


def track_record(t: pd.DataFrame, since: str = "2020-01-01") -> str:
    r = t[t.entry_time >= pd.Timestamp(since, tz="UTC")] if not t.empty else t
    if r.empty:
        return ""
    yrs = max(1.0, (r.exit_time.max() - r.entry_time.min()).days / 365.25)
    return (f"Since 2020: {len(r)} trades (~{len(r) / yrs:.0f}/yr), {100 * (r.r > 0).mean():.0f}% winners, "
            f"avg {r.r.mean():+.2f}R after costs")


def messages(res: dict, s: dict) -> list[str]:
    name, mk = res["name"], s["markets"][res["name"]]
    px = lambda x: f"{x:,.2f}"
    day = res["date"].strftime("%a %d %b")
    msgs = []
    for _, t in res["closed_today"].iterrows():
        if t.why == "stop":
            msgs.append(f"🛑 {name} dip-buy hit its stop today ({px(t.exit)}) — result {t.r:+.2f}R. "
                        f"If your stop has not closed it, close it now.")
    if res["open"] is not None and res["exit_next_open"]:
        p = res["open"]
        why = (f"the close {px(res['close'])} is back above the 5-day average {px(res['sma5'])}"
               if res["close"] > res["sma5"] else "it has been held for the maximum 10 days")
        msgs.append(f"⚪ CLOSE {name} BUY (opened {res['open_since']:%d %b} at ~{px(p.entry)}) — {why}.\n"
                    f"Close it when you see this, at the latest at the next US open (7-8 pm India time). "
                    f"Open result ≈ {res['open_r']:+.2f}R.")
    if res["signal"]:
        sig = res["signal"]
        stop = sig["stop"]
        dist = res["close"] - stop
        lots, risk_money = lot_size(s["balance"], s["risk_pct"], dist, mk["value_per_point"])
        size = (f"Size: {lots:.2f} lot = about ${risk_money:,.2f} at risk ({s['risk_pct']:g}% of ${s['balance']:,.0f})"
                if lots >= 0.01 else
                f"⚠️ Even 0.01 lot risks ${risk_money:,.2f} ({100 * risk_money / s['balance']:.1f}% of "
                f"${s['balance']:,.0f}) — above your {s['risk_pct']:g}% limit: skip or accept the bigger risk")
        msgs.append(
            f"🟢 BUY {name} — dip-buy setup ({day} close {px(res['close'])})\n"
            f"Uptrend: close above the 200-day average ({px(res['sma200'])}) ✅ · RSI(2) = {res['rsi2']:.1f} (< {s['rsi_below']:g})\n"
            f"Enter: BUY when you see this, at the latest at the next US open (7-8 pm India time)\n"
            f"Stop: {dist:,.0f} points below YOUR entry price (3×ATR; e.g. entry {px(res['close'])} → "
            f"stop {px(stop)}). Measure from your own fill — your broker's price can differ from the index.\n"
            f"Target: none fixed — I'll send a CLOSE alert when the index closes above its 5-day average "
            f"(usually 2-6 days), at most 10 days\n"
            f"{size} (1.0 lot = {mk['value_per_point']:g} per point — check MT5 Specification)\n"
            f"{track_record(res['history'])}")
    return msgs


def scan(cfg: dict | None = None, now: pd.Timestamp | None = None, loader=load_yahoo_daily,
         any_day: bool = False, status: bool = False) -> tuple[list[str], list[dict]]:
    """Today's alerts. Only acts on a bar that closed TODAY (New York date): a run on a holiday or a
    repeated run must not resend yesterday's alerts. ``any_day`` = report on the latest bar anyway."""
    s = settings(cfg)
    now = now or pd.Timestamp.now(tz="UTC")
    today = now.tz_convert("America/New_York").date()
    msgs, results = [], []
    for name, mk in s["markets"].items():
        try:
            df = drop_unfinished(loader(mk["ticker"]), now)
        except Exception as err:  # noqa: BLE001 — one market's data failing must not stop the others
            msgs.append(f"⚠️ Dip-buyer: no data for {name} ({err}). Check again tomorrow.")
            continue
        if len(df) < 260:
            msgs.append(f"⚠️ Dip-buyer: not enough history for {name}.")
            continue
        if (now - df.index[-1]) > pd.Timedelta(days=6):
            msgs.append(f"⚠️ Dip-buyer: {name} data is stale (last bar {df.index[-1]:%d %b}).")
            continue
        res = analyse(name, df, s)
        results.append(res)
        if any_day or df.index[-1].tz_convert("America/New_York").date() == today:
            msgs += messages(res, s)
    hb = s.get("heartbeat_weekday")
    if status or (not msgs and hb is not None and now.tz_convert("America/New_York").weekday() == hb):
        lines = ["✅ Dip-buyer running." + ("" if msgs else " No setups today.")]
        for r in results:
            state = (f"open since {r['open_since']:%d %b} ({r['open_r']:+.2f}R)" if r["open"] is not None
                     else "no position")
            lines.append(f"• {r['name']}: close {r['close']:,.0f}, RSI(2) {r['rsi2']:.0f}, "
                         f"{'above' if r['close'] > r['sma200'] else 'BELOW'} 200-day average, {state}")
        msgs.append("\n".join(lines))
    return msgs, results


def main(cfg: dict | None = None, send: bool = False, any_day: bool = False, status: bool = False) -> list[str]:
    msgs, _ = scan(cfg, any_day=any_day, status=status)
    if not msgs:
        print("Dip-buyer: nothing to report today.")
    for m in msgs:
        print(m + "\n")
    if send and msgs:
        from .notify import Notifier
        n = Notifier({**(cfg or {}).get("notify", {}), "console": False,
                      "telegram": {"enabled": True}})
        for m in msgs:
            n.send(m)
    return msgs


