#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backtest_engine_a_standalone.py
================================
獨立跑 Engine A (A_V1525_S3_EXT_FADE) 兩年 1 分鐘高精度回測
- 數據源: data/ibkr_cache/ES_1m.csv (2024-09-15 ~ 2026-12-08, 613,056 根 1m K棒)
- 撮合精度: 1分鐘 (1M) 逐分高低點碰撞 + 5分鐘 (5M) 在線指標聚合
- 交易邏輯: 100% 嚴格對齊 v14_autotrade/v16_0_dual_live.py 及 v16_0_dual_config.json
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

THIS_DIR = Path(__file__).resolve().parent
PROJECT_DIR = THIS_DIR.parent
sys.path.insert(0, str(PROJECT_DIR))
sys.path.insert(0, str(PROJECT_DIR / "v14_autotrade"))

from v16_0_dual_live import OnlineBarIndicators, snap_tick, calc_comm

def run_engine_a_backtest(
    csv_path: str = "data/ibkr_cache/ES_1m.csv",
    config_path: str = "new_strategy_staging/VM 運行版/v16_0_dual_config.json",
    initial_equity: float = 30000.0,
    slippage_pts: float = 0.25,
) -> Dict[str, Any]:
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    ea_cfg = cfg["engine_a_v1525"]
    pr_cfg = cfg["portfolio_risk"]
    ib_cfg = cfg["ibkr"]
    tz = ZoneInfo(ib_cfg["timezone"])

    ind_5m = OnlineBarIndicators(16, ea_cfg["atr_len"], ea_cfg["adx_len"], ea_cfg["ac_win"])

    active_hours = set(ea_cfg["active_hours_et"])
    tp_r = ea_cfg["tp_r_levels"] # [1.2, 2.2, 3.2]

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
    equity_curve: List[Tuple[str, float]] = []

    # Read 1M CSV
    print(f"Loading 1M data from {csv_path}...")
    b5 = None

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
        # CME Globex session rollover at 18:00 ET
        # Session date is calendar date of next day if hour >= 18
        if dt.hour >= 18:
            s_date = (dt + timedelta(days=1)).date()
        else:
            s_date = dt.date()

        if current_session_date != s_date:
            current_session_date = s_date
            session_start_equity = eq
            session_halted = False

    bar_count = 0
    start_time = datetime.now()

    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader)
        # datetime,open,high,low,close,volume
        for row in reader:
            bar_count += 1
            if not row or len(row) < 5:
                continue
            
            # parse timestamp
            # format: 2024-09-15 18:00:00
            ts_naive = datetime.fromisoformat(row[0])
            ts = ts_naive.replace(tzinfo=tz)
            o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])

            update_session(ts, equity)

            # Check daily breaker
            if not session_halted and session_start_equity > 0:
                cur_drawdown_daily = (session_start_equity - equity) / session_start_equity
                if cur_drawdown_daily >= pr_cfg["daily_loss_breaker_pct"]:
                    session_halted = True
                    # If position open, flatten immediately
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
            # 1. Position Management on 1M bar (High Precision)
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
                    # Time Stop Check (6.0 hours)
                    et = datetime.fromisoformat(pos_a["et"])
                    if (ts - et).total_seconds() >= ea_cfg["time_stop_hours"] * 3600.0:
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
                            "reason": "TIME_STOP_6H",
                            "holding_mins": int((ts - et).total_seconds() / 60),
                        })
                        pos_a = None

            # -------------------------------------------------------------
            # 2. Pending Limit Entry Fill Check
            # -------------------------------------------------------------
            if pending_entry is not None:
                # Expire after 300 seconds (5 minutes)
                if (ts - pending_entry["placed_ts"]).total_seconds() > 300:
                    pending_entry = None
                else:
                    d = pending_entry["side"]
                    lmt = pending_entry["lmt_px"]
                    # Passive limit fill condition:
                    # Buy filled if low <= lmt; Sell filled if high >= lmt
                    is_filled = (l <= lmt) if d == 1 else (h >= lmt)
                    if is_filled:
                        # Filled!
                        lots = pending_entry["lots"]
                        es_q, mes_q = split_es_mes(lots)
                        r_dist = pending_entry["r_dist"]
                        sl_px = snap_tick(lmt - d * r_dist)
                        tp1_px = snap_tick(lmt + d * tp_r[0] * r_dist)
                        tp2_px = snap_tick(lmt + d * tp_r[1] * r_dist)
                        tp3_px = snap_tick(lmt + d * tp_r[2] * r_dist)
                        pos_a = {
                            "rule": "S3_EXT_FADE",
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
            # 3. 5M Bar Aggregation & Entry Signal Evaluation
            # -------------------------------------------------------------
            b5_ts = ts.replace(minute=(ts.minute // 5) * 5, second=0, microsecond=0)
            if b5 is None:
                b5 = {"ts": b5_ts, "o": o, "h": h, "l": l, "c": c}
            elif b5_ts != b5["ts"]:
                # 5M bar has closed!
                c5 = b5
                f5 = ind_5m.update(c5["ts"], c5["o"], c5["h"], c5["l"], c5["c"])
                
                # Check entry conditions if no open position and not halted
                if (
                    not session_halted
                    and pos_a is None
                    and pending_entry is None
                    and f5 is not None
                    and f5["hr"] in active_hours
                ):
                    if (
                        f5["atr"] >= ea_cfg["min_sl_pts"]
                        and f5["bar_atr"] <= ea_cfg["max_bar_atr"]
                        and ea_cfg["adx_min"] < f5["adx"] <= ea_cfg["adx_max"]
                        and f5["ac"] <= ea_cfg["ac_max"]
                    ):
                        short_ok = not ((f5["c"] > f5["ema200"]) and (f5["ema50"] > f5["ema200"]))
                        dist = f5["c"] - f5["ema20"]
                        side = 1 if dist <= -ea_cfg["ema20_ext_atr"] * f5["atr"] else (
                            -1 if (short_ok and dist >= ea_cfg["ema20_ext_atr"] * f5["atr"]) else 0
                        )
                        if side != 0:
                            s_key = str(side)
                            is_cooling = False
                            if cool_until[s_key] and c5["ts"] < cool_until[s_key]:
                                is_cooling = True
                            if not is_cooling:
                                r_dist = snap_tick(f5["atr"])
                                lots = calc_lots(equity, ea_cfg["risk_pct"], r_dist)
                                if lots > 0:
                                    lmt_px = snap_tick(c5["c"] + side * 0.25)
                                    pending_entry = {
                                        "side": side,
                                        "lmt_px": lmt_px,
                                        "r_dist": r_dist,
                                        "lots": lots,
                                        "placed_ts": c5["ts"] + timedelta(minutes=5),
                                    }

                # Start new 5M bar
                b5 = {"ts": b5_ts, "o": o, "h": h, "l": l, "c": c}
            else:
                b5["h"] = max(b5["h"], h)
                b5["l"] = min(b5["l"], l)
                b5["c"] = c

            if bar_count % 100000 == 0:
                print(f"Processed {bar_count:,} 1M bars... Current Equity: ${equity:,.2f}")

    elapsed = (datetime.now() - start_time).total_seconds()
    print(f"Finished processing {bar_count:,} bars in {elapsed:.1f}s.")
    return {
        "initial_equity": initial_equity,
        "final_equity": equity,
        "trades": trades,
        "bar_count": bar_count,
    }

if __name__ == "__main__":
    res = run_engine_a_backtest()
    trades = res["trades"]
    print(f"Total trades executed: {len(trades)}")
    print(f"Final equity: ${res['final_equity']:,.2f}")
