#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_timeframes.py
==================
Tests Engine A mean-reversion logic using different signal indicator timeframes:
- 5M (baseline)
- 15M
- 1H (60M)

Matches exact 1M tick execution:
- Limit entry at bar close + side * 0.25 (passive fill)
- Limit fill timeout: 1 bar duration (or custom)
- Exact 1M bar high/low SL and TP checks (TP1, TP2, TP3)
- Breakeven lock after TP1
- Real IBKR commissions ($0.62 MES, $2.25 ES)
- 0.25 pt slippage on SL & time stop / daily breaker
- Dynamic lot sizing with drawdown throttling
"""

import sys
import os
import math
import json
import csv
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from collections import deque
from typing import Dict, Any, List, Optional, Tuple
import pandas as pd

THIS_DIR = Path(__file__).resolve().parent
PROJECT_DIR = THIS_DIR.parent
sys.path.insert(0, str(PROJECT_DIR))
sys.path.insert(0, str(PROJECT_DIR / "v14_autotrade"))

from v16_0_dual_live import OnlineBarIndicators, snap_tick, calc_comm

def run_timeframe_backtest(
    timeframe_min: int = 5,
    active_hours_et: Optional[List[int]] = None,
    min_sl_pts: float = 3.5,
    ema20_ext_atr: float = 1.8,
    adx_min: float = 22.0,
    tp_r_levels: List[float] = [1.0, 2.0, 3.0],
    time_stop_hours: float = 6.0,
    limit_timeout_min: Optional[int] = None,
    csv_path: str = "data/ibkr_cache/ES_1m.csv",
    initial_equity: float = 30000.0,
    slippage_pts: float = 0.25,
) -> Dict[str, Any]:
    with open("new_strategy_staging/VM 運行版/v16_0_dual_config.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)

    ea_cfg = cfg["engine_a_v1525"]
    pr_cfg = cfg["portfolio_risk"]
    ib_cfg = cfg["ibkr"]
    tz = ZoneInfo(ib_cfg["timezone"])

    if active_hours_et is None:
        active_hours_et = [22, 23, 0, 1]
    active_hours = set(active_hours_et)

    if limit_timeout_min is None:
        limit_timeout_min = timeframe_min

    # Bar indicator tracker
    ind = OnlineBarIndicators(16, ea_cfg["atr_len"], ea_cfg["adx_len"], ea_cfg["ac_win"])

    equity = initial_equity
    peak_equity = initial_equity
    session_start_equity = initial_equity
    current_session_date = None
    session_halted = False

    pos_a: Optional[Dict[str, Any]] = None
    pending_entry: Optional[Dict[str, Any]] = None
    consec_loss: Dict[str, int] = {"1": 0, "-1": 0}
    cool_until: Dict[str, Optional[datetime]] = {"1": None, "-1": None}

    trades: List[Dict[str, Any]] = []

    def calc_lots(eq: float, risk_pct: float, r_dist: float) -> int:
        nonlocal peak_equity
        peak_equity = max(peak_equity, eq)
        dd = (peak_equity - eq) / peak_equity if peak_equity > 0 else 0.0
        dd_thr = (
            pr_cfg["dd_mult_2"] if dd >= pr_cfg["dd_throttle_2"]
            else (pr_cfg["dd_mult_1"] if dd >= pr_cfg["dd_throttle_1"] else 1.0)
        )
        raw = int((eq * risk_pct * dd_thr) / (r_dist * ib_cfg["point_value_mes"]))
        return min(pr_cfg["max_mes_equiv_lots_per_engine"], max(0, raw))

    def split_es_mes(lots: int) -> Tuple[int, int]:
        if ib_cfg.get("auto_route_10mes_to_1es", True) and lots >= 10:
            return lots // 10, lots % 10
        return 0, lots

    def update_session(dt: datetime, eq: float):
        nonlocal current_session_date, session_start_equity, session_halted
        if dt.hour >= 18:
            s_date = (dt + timedelta(days=1)).date()
        else:
            s_date = dt.date()

        if current_session_date != s_date:
            current_session_date = s_date
            session_start_equity = eq
            session_halted = False

    bar_count = 0
    curr_bar: Optional[Dict[str, Any]] = None

    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader)
        for row in reader:
            bar_count += 1
            if not row or len(row) < 5:
                continue

            ts_naive = datetime.fromisoformat(row[0])
            ts = ts_naive.replace(tzinfo=tz)
            o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])

            update_session(ts, equity)

            # Daily Loss Breaker
            if not session_halted and session_start_equity > 0:
                cur_drawdown_daily = (session_start_equity - equity) / session_start_equity
                if cur_drawdown_daily >= pr_cfg["daily_loss_breaker_pct"]:
                    session_halted = True
                    if pos_a is not None:
                        exit_px = c - pos_a["side"] * slippage_pts
                        rem_eqv = pos_a["rem_es"] * 10 + pos_a["rem_mes"]
                        pnl = round(
                            pos_a.get("realized_pnl", 0.0)
                            + (exit_px - pos_a["entry"]) * pos_a["side"] * rem_eqv * 5.0
                            - calc_comm(rem_eqv),
                            2,
                        )
                        trades.append({
                            "entry_ts": pos_a["et"],
                            "exit_ts": ts.isoformat(),
                            "side": pos_a["side"],
                            "entry_px": pos_a["entry"],
                            "exit_px": exit_px,
                            "r_dist": pos_a["r"],
                            "lots": pos_a["init_lots"],
                            "pnl": pnl,
                            "reason": "DAILY_BREAKER",
                            "holding_mins": int((ts - datetime.fromisoformat(pos_a["et"])).total_seconds() / 60),
                        })
                        equity += pnl
                        pos_a = None
                    if pending_entry is not None:
                        pending_entry = None

            # -------------------------------------------------------------
            # 1. 1M Position Management (SL, TP1, TP2, TP3, TimeStop)
            # -------------------------------------------------------------
            if pos_a is not None:
                side = pos_a["side"]
                init_eqv = pos_a["init_lots"]

                def close_part(eqv_qty: int, px_ref: float, tag: str):
                    nonlocal pos_a, equity
                    es_c = min(pos_a["rem_es"], eqv_qty // 10)
                    mes_c = min(pos_a["rem_mes"], eqv_qty - es_c * 10)
                    if es_c == 0 and mes_c == 0 and pos_a["rem_es"] > 0:
                        es_c = 1
                    closed_eqv = es_c * 10 + mes_c
                    pos_a["rem_es"] -= es_c
                    pos_a["rem_mes"] -= mes_c
                    part_pnl = (px_ref - pos_a["entry"]) * side * closed_eqv * 5.0 - calc_comm(closed_eqv)
                    pos_a["realized_pnl"] += part_pnl
                    equity += part_pnl

                # A. Stop Loss check (Worst-case collision: check SL before TP)
                is_sl_hit = (l <= pos_a["sl"]) if side == 1 else (h >= pos_a["sl"])
                if is_sl_hit:
                    # SL triggered with slippage
                    exit_px = snap_tick(pos_a["sl"] - side * slippage_pts)
                    rem_eqv = pos_a["rem_es"] * 10 + pos_a["rem_mes"]
                    final_part_pnl = (exit_px - pos_a["entry"]) * side * rem_eqv * 5.0 - calc_comm(rem_eqv)
                    tot_pnl = round(pos_a.get("realized_pnl", 0.0) + final_part_pnl, 2)
                    equity += final_part_pnl

                    # Cooldown logic
                    if not pos_a["tp1_hit"] and not pos_a["be_hit"]:
                        s_key = str(side)
                        consec_loss[s_key] = consec_loss.get(s_key, 0) + 1
                        if consec_loss[s_key] >= ea_cfg["consec_loss_cooldown_count"]:
                            cool_until[s_key] = ts + timedelta(hours=ea_cfg["consec_loss_cooldown_hours"])
                            consec_loss[s_key] = 0

                    trades.append({
                        "entry_ts": pos_a["et"],
                        "exit_ts": ts.isoformat(),
                        "side": side,
                        "entry_px": pos_a["entry"],
                        "exit_px": exit_px,
                        "r_dist": pos_a["r"],
                        "lots": init_eqv,
                        "pnl": tot_pnl,
                        "reason": "SL",
                        "holding_mins": int((ts - datetime.fromisoformat(pos_a["et"])).total_seconds() / 60),
                    })
                    pos_a = None

                # B. If not stopped out, check BE and TP ladder
                if pos_a is not None:
                    # BE Trigger
                    if not pos_a["be_hit"]:
                        be_triggered = (h >= pos_a["entry"] + ea_cfg["be_trigger_r"] * pos_a["r"]) if side == 1 else (l <= pos_a["entry"] - ea_cfg["be_trigger_r"] * pos_a["r"])
                        if be_triggered:
                            pos_a["be_hit"] = True
                            be_px = snap_tick(pos_a["entry"] + side * ea_cfg["be_offset_pts"])
                            if (side == 1 and be_px > pos_a["sl"]) or (side == -1 and be_px < pos_a["sl"]):
                                pos_a["sl"] = be_px

                    # TP1 Check
                    if not pos_a["tp1_hit"]:
                        tp1_triggered = (h >= pos_a["tp1"]) if side == 1 else (l <= pos_a["tp1"])
                        if tp1_triggered:
                            close_part(max(1, init_eqv // 3), pos_a["tp1"], "TP1")
                            pos_a["tp1_hit"] = True
                            new_sl = snap_tick(pos_a["entry"] + side * ea_cfg["tp1_sl_r_offset"] * pos_a["r"])
                            if (side == 1 and new_sl > pos_a["sl"]) or (side == -1 and new_sl < pos_a["sl"]):
                                pos_a["sl"] = new_sl
                            if (pos_a["rem_es"] + pos_a["rem_mes"]) <= 0:
                                trades.append({
                                    "entry_ts": pos_a["et"],
                                    "exit_ts": ts.isoformat(),
                                    "side": side,
                                    "entry_px": pos_a["entry"],
                                    "exit_px": pos_a["tp1"],
                                    "r_dist": pos_a["r"],
                                    "lots": init_eqv,
                                    "pnl": round(pos_a["realized_pnl"], 2),
                                    "reason": "TP1_COMPLETE",
                                    "holding_mins": int((ts - datetime.fromisoformat(pos_a["et"])).total_seconds() / 60),
                                })
                                pos_a = None

                if pos_a is not None:
                    # TP2 Check
                    if not pos_a["tp2_hit"]:
                        tp2_triggered = (h >= pos_a["tp2"]) if side == 1 else (l <= pos_a["tp2"])
                        if tp2_triggered:
                            close_part(max(1, init_eqv // 3), pos_a["tp2"], "TP2")
                            pos_a["tp2_hit"] = True
                            if (pos_a["rem_es"] + pos_a["rem_mes"]) <= 0:
                                trades.append({
                                    "entry_ts": pos_a["et"],
                                    "exit_ts": ts.isoformat(),
                                    "side": side,
                                    "entry_px": pos_a["entry"],
                                    "exit_px": pos_a["tp2"],
                                    "r_dist": pos_a["r"],
                                    "lots": init_eqv,
                                    "pnl": round(pos_a["realized_pnl"], 2),
                                    "reason": "TP2_COMPLETE",
                                    "holding_mins": int((ts - datetime.fromisoformat(pos_a["et"])).total_seconds() / 60),
                                })
                                pos_a = None

                if pos_a is not None:
                    # TP3 Check
                    tp3_triggered = (h >= pos_a["tp3"]) if side == 1 else (l <= pos_a["tp3"])
                    if tp3_triggered:
                        rem_eqv = pos_a["rem_es"] * 10 + pos_a["rem_mes"]
                        final_part_pnl = (pos_a["tp3"] - pos_a["entry"]) * side * rem_eqv * 5.0 - calc_comm(rem_eqv)
                        tot_pnl = round(pos_a["realized_pnl"] + final_part_pnl, 2)
                        equity += final_part_pnl
                        trades.append({
                            "entry_ts": pos_a["et"],
                            "exit_ts": ts.isoformat(),
                            "side": side,
                            "entry_px": pos_a["entry"],
                            "exit_px": pos_a["tp3"],
                            "r_dist": pos_a["r"],
                            "lots": init_eqv,
                            "pnl": tot_pnl,
                            "reason": "TP3_COMPLETE",
                            "holding_mins": int((ts - datetime.fromisoformat(pos_a["et"])).total_seconds() / 60),
                        })
                        pos_a = None

                if pos_a is not None:
                    # Time Stop Check
                    et = datetime.fromisoformat(pos_a["et"])
                    if (ts - et).total_seconds() >= time_stop_hours * 3600.0:
                        exit_px = c - side * slippage_pts
                        rem_eqv = pos_a["rem_es"] * 10 + pos_a["rem_mes"]
                        final_part_pnl = (exit_px - pos_a["entry"]) * side * rem_eqv * 5.0 - calc_comm(rem_eqv)
                        tot_pnl = round(pos_a["realized_pnl"] + final_part_pnl, 2)
                        equity += final_part_pnl
                        trades.append({
                            "entry_ts": pos_a["et"],
                            "exit_ts": ts.isoformat(),
                            "side": side,
                            "entry_px": pos_a["entry"],
                            "exit_px": exit_px,
                            "r_dist": pos_a["r"],
                            "lots": init_eqv,
                            "pnl": tot_pnl,
                            "reason": f"TIME_STOP_{int(time_stop_hours)}H",
                            "holding_mins": int((ts - et).total_seconds() / 60),
                        })
                        pos_a = None

            # -------------------------------------------------------------
            # 2. Pending Limit Fill Check
            # -------------------------------------------------------------
            if pending_entry is not None:
                if (ts - pending_entry["placed_ts"]).total_seconds() > (limit_timeout_min * 60):
                    pending_entry = None
                else:
                    d = pending_entry["side"]
                    lmt = pending_entry["lmt_px"]
                    is_filled = (l <= lmt) if d == 1 else (h >= lmt)
                    if is_filled:
                        lots = pending_entry["lots"]
                        es_q, mes_q = split_es_mes(lots)
                        r_dist = pending_entry["r_dist"]
                        sl_px = snap_tick(lmt - d * r_dist)
                        tp1_px = snap_tick(lmt + d * tp_r_levels[0] * r_dist)
                        tp2_px = snap_tick(lmt + d * tp_r_levels[1] * r_dist)
                        tp3_px = snap_tick(lmt + d * tp_r_levels[2] * r_dist)
                        pos_a = {
                            "rule": f"EXT_FADE_{timeframe_min}M",
                            "side": d,
                            "et": ts.isoformat(),
                            "entry": lmt,
                            "init_lots": lots,
                            "init_es": es_q,
                            "init_mes": mes_q,
                            "rem_es": es_q,
                            "rem_mes": mes_q,
                            "r": r_dist,
                            "sl": sl_px,
                            "realized_pnl": -calc_comm(lots),
                            "tp1": tp1_px,
                            "tp2": tp2_px,
                            "tp3": tp3_px,
                            "tp1_hit": False,
                            "tp2_hit": False,
                            "be_hit": False,
                        }
                        equity -= calc_comm(lots)
                        pending_entry = None

            # -------------------------------------------------------------
            # 3. Bar Aggregation & Entry Signal Evaluation
            # -------------------------------------------------------------
            if timeframe_min == 60:
                bar_bucket_ts = ts.replace(minute=0, second=0, microsecond=0)
            else:
                bar_bucket_ts = ts.replace(minute=(ts.minute // timeframe_min) * timeframe_min, second=0, microsecond=0)

            if curr_bar is None:
                curr_bar = {"ts": bar_bucket_ts, "o": o, "h": h, "l": l, "c": c}
            elif bar_bucket_ts != curr_bar["ts"]:
                # Closed previous bar!
                closed_bar = curr_bar
                f_ind = ind.update(closed_bar["ts"], closed_bar["o"], closed_bar["h"], closed_bar["l"], closed_bar["c"])

                # Check entry conditions
                if (
                    not session_halted
                    and pos_a is None
                    and pending_entry is None
                    and f_ind is not None
                    and f_ind["hr"] in active_hours
                ):
                    if (
                        f_ind["atr"] >= min_sl_pts
                        and f_ind["bar_atr"] <= ea_cfg["max_bar_atr"]
                        and adx_min < f_ind["adx"] <= ea_cfg["adx_max"]
                        and f_ind["ac"] <= ea_cfg["ac_max"]
                    ):
                        short_ok = not ((f_ind["c"] > f_ind["ema200"]) and (f_ind["ema50"] > f_ind["ema200"]))
                        dist = f_ind["c"] - f_ind["ema20"]
                        side = 1 if dist <= -ema20_ext_atr * f_ind["atr"] else (
                            -1 if (short_ok and dist >= ema20_ext_atr * f_ind["atr"]) else 0
                        )
                        if side != 0:
                            s_key = str(side)
                            is_cooling = False
                            if cool_until[s_key] and closed_bar["ts"] < cool_until[s_key]:
                                is_cooling = True
                            if not is_cooling:
                                r_dist = snap_tick(f_ind["atr"])
                                lots = calc_lots(equity, ea_cfg["risk_pct"], r_dist)
                                if lots > 0:
                                    lmt_px = snap_tick(closed_bar["c"] + side * 0.25)
                                    pending_entry = {
                                        "side": side,
                                        "lmt_px": lmt_px,
                                        "r_dist": r_dist,
                                        "lots": lots,
                                        "placed_ts": closed_bar["ts"] + timedelta(minutes=timeframe_min),
                                    }

                # Start new aggregated bar
                curr_bar = {"ts": bar_bucket_ts, "o": o, "h": h, "l": l, "c": c}
            else:
                curr_bar["h"] = max(curr_bar["h"], h)
                curr_bar["l"] = min(curr_bar["l"], l)
                curr_bar["c"] = c

    return {
        "initial_equity": initial_equity,
        "final_equity": equity,
        "trades": trades,
    }

def summarize_result(label: str, res: Dict[str, Any]) -> Dict[str, Any]:
    trades = pd.DataFrame(res["trades"])
    if len(trades) == 0:
        return {
            "Label": label, "Trades": 0, "Trades/Yr": 0.0, "WinRate": 0.0,
            "PF": 0.0, "NetPnL": 0.0, "CAGR%": 0.0, "MDD%": 0.0
        }

    wins = trades[trades["pnl"] > 0]
    losses = trades[trades["pnl"] < 0]
    win_rate = len(wins) / len(trades) * 100
    gp = wins["pnl"].sum()
    gl = abs(losses["pnl"].sum())
    pf = gp / gl if gl > 0 else 999.0
    net_pnl = trades["pnl"].sum()

    eq_curve = [res["initial_equity"]]
    for p in trades["pnl"]:
        eq_curve.append(eq_curve[-1] + p)
    eq_s = pd.Series(eq_curve)
    peak = eq_s.cummax()
    mdd = ((peak - eq_s) / peak).max() * 100

    years = 2.23
    final_eq = res["final_equity"]
    cagr = ((final_eq / 30000.0) ** (1.0 / years) - 1.0) * 100
    trades_per_year = round(len(trades) / years, 1)

    return {
        "Label": label,
        "Trades": len(trades),
        "Trades/Yr": trades_per_year,
        "WinRate": round(win_rate, 1),
        "PF": round(pf, 2),
        "NetPnL": round(net_pnl, 2),
        "CAGR%": round(cagr, 2),
        "MDD%": round(mdd, 2),
    }

if __name__ == "__main__":
    print("Testing 5M, 15M, and 1H configurations...")
