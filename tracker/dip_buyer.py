"""Daily dip-buyer alerts: RSI(2) mean reversion on the S&P 500 and Nasdaq 100.

The best candidate from the strategy search (see strategy_search.py and rsi2_confirm.py):
  * BUY when the index closes ABOVE its 200-day average (uptrend) and RSI(2) < 5 (a sharp dip)
  * enter at the next open; protective stop 3 x ATR(20) below your fill
  * SELL at the next open once the index closes above its 5-day average, or after 10 days
What the evidence says (spread + overnight financing included; R = the 3 x ATR stop distance):
  * US500/NAS100 CFD data 2020-2026: +0.14R per trade, 78% winners (2012-2019: +0.08R). NOT an
    untouched test: these years were seen when the rule was picked.
  * Fresh data never used to pick it (rsi2_confirm.py, 21 stock indices back to 1985): +0.02R
    per trade (+0.04R where real opening prices exist), monthly t = 1.0 — not significant alone.
    The dip beat simply holding the market for as long in 16 of 21 markets.
  * S&P 500 1985-2011: +0.18R (t 3.8), but that was seen before deploying, and the old data mostly
    lacks real opening prices.
  A real but small edge, strongest on the S&P 500; expect years that lose.

Runs once a day after the US close (GitHub Actions, no PC needed). The same engine as the
backtest replays the rules over the index history, so it always knows whether a trade is open,
must be closed, or should be entered. The only thing remembered between runs is the last
trading day whose alerts were delivered (state/dip_buyer.json, kept in the Actions cache):
if a run was missed, failed or started late, the next run sends the alerts that were missed.
Signals come from the official index closes (^GSPC, ^NDX); you trade your broker's US500 /
NAS100 CFD, which follows the same index.
"""
from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path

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
    "state_file": "state/dip_buyer.json",
}
CATCH_UP_BARS = 15                   # at most this many missed trading days are caught up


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
        dist = sig["stop_dist"]
        stop = res["close"] - dist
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


def _ny_day(ts: pd.Timestamp):
    return ts.tz_convert("America/New_York").date() if ts.tzinfo else ts.date()


def missed_alerts(res: dict, idx: pd.DatetimeIndex, last_sent) -> list[str]:
    """Alerts that were due after ``last_sent`` (the last New York trading day whose alerts were
    delivered) but before the latest bar, and so never went out: CLOSE and stop alerts, and BUYs."""
    name = res["name"]
    px = lambda x: f"{x:,.2f}"
    days = [_ny_day(t) for t in idx]
    k_sent = max(i for i, d in enumerate(days) if d <= last_sent) if days[0] <= last_sent else -1
    k_sent = max(k_sent, len(idx) - 1 - CATCH_UP_BARS)
    if k_sent >= len(idx) - 2:
        return []                                     # only the latest bar is new: nothing missed
    first_due = idx[k_sent + 2]                       # fills at this open or later came from missed alerts
    out = []
    h = res["history"]
    if not h.empty:
        for t in h.itertuples():
            if t.why == "stop" and idx[k_sent + 1] <= t.exit_time < idx[-1]:
                out.append(f"🛑 {name} dip-buy (bought {t.entry_time:%d %b}) hit its stop on {t.exit_time:%d %b} "
                           f"({px(t.exit)}, {t.r:+.2f}R) — missed alert. If your stop has not closed it, close it now.")
            elif t.why != "stop" and t.exit_time >= first_due:
                out.append(f"⚪ CLOSE {name} BUY (bought {t.entry_time:%d %b} at ~{px(t.entry)}) — MISSED ALERT: "
                           f"the rules closed it at the open on {t.exit_time:%d %b} (~{px(t.exit)}, {t.r:+.2f}R). "
                           f"If you still hold it, close it now.")
    p = res["open"]
    if p is not None and p.i_entry >= k_sent + 2:
        out.append(f"⚠️ {name}: MISSED BUY alert — the rules bought at the open on {idx[p.i_entry]:%d %b} "
                   f"(~{px(p.entry)}), now {res['open_r']:+.2f}R. If you are not in it, skip this one "
                   f"(don't chase). If you are, keep your stop; I'll send the CLOSE when it is due.")
    return out


def _load(loader, ticker: str, tries: int = 3, pause: float = 5.0) -> pd.DataFrame:
    for k in range(tries):
        try:
            return loader(ticker)
        except Exception:
            if k == tries - 1:
                raise
            time.sleep(pause)
    raise RuntimeError("unreachable")


def scan(cfg: dict | None = None, now: pd.Timestamp | None = None, loader=load_yahoo_daily,
         any_day: bool = False, status: bool = False, state: dict | None = None,
         pause: float = 5.0) -> tuple[list[str], list[dict], dict]:
    """Alerts for the latest closed bar, plus any that a missed or late run failed to deliver.

    ``state`` maps market -> last New York trading day whose alerts were delivered. With it, a bar
    is reported once (a re-run or a holiday sends nothing new) and a late run still reports it.
    Without it, only a bar that closed TODAY is reported. ``any_day`` = report the latest bar anyway
    (testing). Returns (messages, results, new_state)."""
    s = settings(cfg)
    now = now or pd.Timestamp.now(tz="UTC")
    today = now.tz_convert("America/New_York").date()
    state = state or {}
    msgs, results, new_state = [], [], {}
    for name, mk in s["markets"].items():
        try:
            df = drop_unfinished(_load(loader, mk["ticker"], pause=pause), now)
        except Exception as err:  # noqa: BLE001 — one market's data failing must not stop the others
            msgs.append(f"⚠️ Dip-buyer: no data for {name} ({err}). The next run will catch up.")
            continue
        if len(df) < 260:
            msgs.append(f"⚠️ Dip-buyer: not enough history for {name}.")
            continue
        if (now - df.index[-1]) > pd.Timedelta(days=6):
            msgs.append(f"⚠️ Dip-buyer: {name} data is stale (last bar {df.index[-1]:%d %b}).")
            continue
        res = analyse(name, df, s)
        results.append(res)
        bar_day = _ny_day(df.index[-1])
        last_sent = state.get(name)
        if isinstance(last_sent, str):
            last_sent = pd.Timestamp(last_sent).date()
        if any_day:
            msgs += messages(res, s)
        elif last_sent is not None:
            if bar_day > last_sent:                      # a new bar: report it, and anything missed before it
                msgs += missed_alerts(res, df.index, last_sent) + messages(res, s)
                new_state[name] = bar_day.isoformat()
        elif bar_day == today:
            msgs += messages(res, s)
            new_state[name] = bar_day.isoformat()
    hb = s.get("heartbeat_weekday")
    if status or (not msgs and hb is not None and now.tz_convert("America/New_York").weekday() == hb):
        lines = ["✅ Dip-buyer running." + ("" if msgs else " No setups today.")]
        for r in results:
            state = (f"open since {r['open_since']:%d %b} ({r['open_r']:+.2f}R)" if r["open"] is not None
                     else "no position")
            lines.append(f"• {r['name']}: close {r['close']:,.0f}, RSI(2) {r['rsi2']:.0f}, "
                         f"{'above' if r['close'] > r['sma200'] else 'BELOW'} 200-day average, {state}")
        msgs.append("\n".join(lines))
    return msgs, results, new_state


def load_state(path: str | Path) -> dict:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def main(cfg: dict | None = None, send: bool = False, any_day: bool = False, status: bool = False,
         loader=None, now: pd.Timestamp | None = None) -> list[str]:
    """Print today's alerts; with ``send``, deliver them to Telegram. A failed delivery (or missing
    Telegram secrets) exits non-zero so GitHub marks the run failed and e-mails the owner — and the
    delivered-day state is NOT advanced, so the next run sends the alerts again."""
    s = settings(cfg)
    path = Path(s["state_file"])
    state = load_state(path)
    msgs, _, new_state = scan(cfg, now=now, loader=loader or load_yahoo_daily, any_day=any_day,
                              status=status, state=state)
    if not msgs:
        print("Dip-buyer: nothing to report today.")
    for m in msgs:
        print(m + "\n")
    if send and msgs:
        from .notify import Notifier
        n = Notifier({**(cfg or {}).get("notify", {}), "console": False,
                      "telegram": {"enabled": True}})
        if not (n.tg_token and n.tg_chat):
            raise SystemExit("Telegram is not configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID): alerts not sent")
        failed = sum(1 for m in msgs if not n.send(m))
        if failed:
            raise SystemExit(f"{failed} of {len(msgs)} Telegram message(s) failed: alerts not delivered")
    if send and new_state:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**state, **new_state}, indent=1))
    return msgs


