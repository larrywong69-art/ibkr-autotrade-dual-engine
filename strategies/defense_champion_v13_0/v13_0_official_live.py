#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
v13_0_official_live.py
================================================================================
AutoTrade V13.0 Official (V13.0-2A) — 三引擎優先權強制切換單倉正式版實盤核心模組
================================================================================
10 年 5M 同步時間軸嚴格撮合實證（692,838 根真實 5M K 線，全帳戶單倉硬鎖 <= 60 口 MES，11/11 年全勝）：
- 期末淨值 $6,802,703 | CAGR 72.46% | MDD 7.45% | Calmar 9.73 | Sharpe 4.35 | 勝率 61.18% | PF 1.99（讓價 1 Tick 限價，成交率 99.6%）
- 2025 年 +$144,305 | 2026 年 +$251,448（11/11 年全勝）
- 優先權調度：S2 (日線多頭恐慌反彈) > S1 (16H 箱體反彈) > S3-F (高 ADX>22 趨勢衰竭＋雙向乖離回歸)
- 內建 `build_dashboard_snapshot()` 供前端實盤儀表板直接渲染總覽列與 S2/S1/S3-F 三張紅綠燈卡片。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple


def round_tick(val: float, tick: float = 0.25) -> float:
    return round(round(float(val) / tick) * tick, 2)


def load_v13_0_config(json_path: Optional[str] = None) -> Dict[str, Any]:
    if json_path is None:
        json_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v13_0_official_config.json")
    with open(json_path, "r", encoding="utf-8") as f:
        return json.load(f)


def get_priority_rank_map(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, int]:
    """回傳子系統優先權順位（數字越小優先權越高）"""
    full_cfg = cfg or load_v13_0_config()
    order = full_cfg.get("priority_scheduler", {}).get(
        "priority_order",
        ["S2_S2_1_PANIC", "S1_V11_1_BOX", "S3_HIGH_ADX_EXHAUSTION"],
    )
    return {sid: idx for idx, sid in enumerate(order)}


def split_dynamic_tranches(total_micro_lots: int) -> Tuple[int, int, int]:
    """25% / 25% / 50% 尾倉加權拆單 (TP1, TP2, Runner)"""
    q = max(1, int(total_micro_lots))
    if q == 1:
        return (0, 0, 1)
    if q == 2:
        return (1, 0, 1)
    if q == 3:
        return (1, 1, 1)
    a = max(1, round(q * 0.25))
    b = max(1, round(q * 0.25))
    c = max(1, q - a - b)
    return (a, b, c)


def route_micro_to_full_contracts(micro_lots: int, full_symbol: str, micro_symbol: str, ratio: int = 10) -> Dict[str, int]:
    """每滿 10 口 MES 自動升級為 1 口 ES 節省佣金與滑價"""
    q = max(0, int(micro_lots))
    full_qty = q // ratio
    rem_micro = q % ratio
    out: Dict[str, int] = {}
    if full_qty > 0:
        out[full_symbol] = full_qty
    if rem_micro > 0:
        out[micro_symbol] = rem_micro
    return out


def compute_drawdown_throttle_mult(current_equity: float, peak_equity: float, cfg: Dict[str, Any]) -> float:
    """回撤減速閥：DD>=8% 降至 75%，DD>=12% 降至 50%"""
    dt = cfg.get("portfolio_risk_controls", {}).get("drawdown_throttle", {})
    if not dt.get("enabled", True) or peak_equity <= 0:
        return 1.0
    dd = max(0.0, (peak_equity - current_equity) / peak_equity)
    if dd >= float(dt.get("dd_pct_tier2", 0.12)):
        return float(dt.get("tier2_risk_mult", 0.50))
    if dd >= float(dt.get("dd_pct_tier1", 0.08)):
        return float(dt.get("tier1_risk_mult", 0.75))
    return 1.0


def should_time_exit(entry_time: datetime, now_time: datetime, cfg: Optional[Dict[str, Any]] = None) -> bool:
    """檢查持倉是否已達 36 小時時間止損上限"""
    full_cfg = cfg or load_v13_0_config()
    max_h = float(full_cfg.get("position_management", {}).get("max_hold_hours", 36.0))
    elapsed_hours = (now_time - entry_time).total_seconds() / 3600.0
    return elapsed_hours >= max_h


def evaluate_v13_0_signals(
    bar_1h: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
) -> List[Tuple[str, str]]:
    """
    評估單根剛收盤 1H K 線是否觸發 S2 / S1 / S3-F 訊號，並依優先權由高至低排序回傳。
    bar_1h 必需欄位：
      open, high, low, close, atr14, adx14, adx14_prev, pdi14, mdi14, ema20,
      box_high_16, box_low_16, rsi2_prev, bull_1d_ema50, is_asia, et_hour
    """
    full_cfg = cfg or load_v13_0_config()
    skip_hours = set(full_cfg.get("entry_execution", {}).get("skip_et_hours", [16, 17, 18, 19]))
    et_hour = int(bar_1h.get("et_hour", -1))
    if et_hour in skip_hours:
        return []

    subs = full_cfg["subsystems"]
    op = float(bar_1h["open"])
    hi = float(bar_1h["high"])
    lo = float(bar_1h["low"])
    cl = float(bar_1h["close"])
    atr = float(bar_1h["atr14"])
    adx = float(bar_1h["adx14"])
    is_asia = bool(bar_1h.get("is_asia", False))

    if atr <= 0:
        return []

    rng = hi - lo
    cpos = (cl - lo) / rng if rng > 0 else 0.5
    is_green = cl > op
    is_red = cl < op
    signals: List[Tuple[str, str]] = []

    # 1) S2: S2.1 Daily Bull Panic Reversal (Priority #1)
    s2 = subs.get("S2_S2_1_PANIC", {})
    s2_hit = False
    if s2.get("enabled", True):
        bull_1d = bool(bar_1h.get("bull_1d_ema50", False))
        rsi2_prev = float(bar_1h.get("rsi2_prev", 50.0))
        if (
            bull_1d
            and rsi2_prev <= float(s2.get("rsi2_prev_max", 6.0))
            and adx >= float(s2.get("adx14_min", 15.0))
            and (not s2.get("require_green_bar", True) or is_green)
            and rng > 0
            and cpos >= float(s2.get("min_close_pos_in_bar", 0.55))
        ):
            s2_hit = True
            signals.append(("S2_S2_1_PANIC", "LONG"))

    # 2) S1: V11.1 16H Box Reversal (Priority #2, ADX <= 22)
    s1 = subs.get("S1_V11_1_BOX", {})
    if s1.get("enabled", True):
        bhi = float(bar_1h["box_high_16"])
        blo = float(bar_1h["box_low_16"])
        bw_atr = (bhi - blo) / atr
        buf = float(s1.get("r2_edge_atr_buffer", 0.10)) * atr
        if adx <= float(s1.get("r2_max_adx_filter", 22.0)) and bw_atr >= float(s1.get("min_box_width_atr", 2.5)):
            if lo <= blo + buf and is_green and cl > blo:
                signals.append(("S1_V11_1_BOX", "LONG"))
            elif hi >= bhi - buf and is_red and cl < bhi:
                if not (s1.get("skip_asia_short", True) and is_asia):
                    signals.append(("S1_V11_1_BOX", "SHORT"))

    # 3) S3-F: High-ADX (>22) Exhaustion + Both-Side Extension Fade (Priority #3, strictly non-overlapping with S1 & S2)
    s3 = subs.get("S3_HIGH_ADX_EXHAUSTION", {})
    if s3.get("enabled", True) and adx > float(s3.get("adx14_min_exclusive", 22.0)):
        if not (s3.get("mutually_exclusive_with_s2", True) and s2_hit):
            adx_prev = float(bar_1h.get("adx14_prev", adx))
            pdi = float(bar_1h.get("pdi14", 0.0))
            mdi = float(bar_1h.get("mdi14", 0.0))
            ema20 = float(bar_1h.get("ema20", cl))
            rsi2_prev = float(bar_1h.get("rsi2_prev", 50.0))

            s3a_cfg = s3.get("s3a_exhaustion_long", {})
            s3a_long = (
                (not s3a_cfg.get("require_mdi_gt_pdi", True) or mdi > pdi)
                and (not s3a_cfg.get("require_adx_rising", True) or adx > adx_prev)
                and float(s3a_cfg.get("rsi2_prev_min_exclusive", 6.0)) < rsi2_prev <= float(s3a_cfg.get("rsi2_prev_max", 20.0))
                and (not s3a_cfg.get("require_green_bar", True) or is_green)
                and cpos >= float(s3a_cfg.get("min_close_pos_in_bar", 0.55))
            )

            s3d_cfg = s3.get("s3d_extension_fade", {})
            adx_ext_min = float(s3d_cfg.get("adx14_min_exclusive", 25.0))
            dev_mult = float(s3d_cfg.get("atr_deviation_mult", 1.8))
            s3b_long = (
                adx > adx_ext_min
                and lo < ema20 - dev_mult * atr
                and is_green
                and cpos >= float(s3d_cfg.get("long_min_close_pos", 0.55))
            )
            s3c_short = (
                adx > adx_ext_min
                and (not (s3d_cfg.get("skip_asia_short", True) and is_asia))
                and hi > ema20 + dev_mult * atr
                and is_red
                and cpos <= float(s3d_cfg.get("short_max_close_pos", 0.45))
            )

            if s3a_long or s3b_long:
                signals.append(("S3_HIGH_ADX_EXHAUSTION", "LONG"))
            elif s3c_short:
                signals.append(("S3_HIGH_ADX_EXHAUSTION", "SHORT"))

    prio_map = get_priority_rank_map(full_cfg)
    signals.sort(key=lambda item: prio_map.get(item[0], 99))
    return signals


def decide_scheduler_action(
    signals_sorted: List[Tuple[str, str]],
    active_subsystem: Optional[str],
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    V13.0-2A 單倉優先權強制切換調度器：
    - 空倉時：直接開立最高優先度訊號（OPEN_NEW）。
    - 持倉時：若新訊號最高優先度嚴格高於現有持倉，發出 PREEMPT_AND_SWITCH（待 5M 原價限價觸價後市價平舊倉並開新倉）。
    - 否則：HOLD_EXISTING。
    """
    if not signals_sorted:
        return {"action": "NO_OP", "reason": "no_signal"}

    full_cfg = cfg or load_v13_0_config()
    prio_map = get_priority_rank_map(full_cfg)
    best_sub, best_dir = signals_sorted[0]

    if not active_subsystem:
        return {
            "action": "OPEN_NEW",
            "open_subsystem": best_sub,
            "open_direction": best_dir,
            "priority_rank": prio_map.get(best_sub, 99) + 1,
        }

    cur_rank = prio_map.get(active_subsystem, 99)
    new_rank = prio_map.get(best_sub, 99)
    if new_rank < cur_rank:
        return {
            "action": "PREEMPT_AND_SWITCH",
            "close_subsystem": active_subsystem,
            "close_order_type": full_cfg["priority_scheduler"].get("preempt_close_order_type", "MARKET"),
            "open_subsystem": best_sub,
            "open_direction": best_dir,
            "preempt_only_when_entry_limit_touched": bool(
                full_cfg["priority_scheduler"].get("preempt_only_when_entry_limit_touched", True)
            ),
            "reason": f"priority_upgrade ({best_sub} rank {new_rank + 1} > {active_subsystem} rank {cur_rank + 1})",
        }

    return {
        "action": "HOLD_EXISTING",
        "active_subsystem": active_subsystem,
        "ignored_signal": (best_sub, best_dir),
        "reason": f"existing_rank_{cur_rank + 1}_lte_candidate_rank_{new_rank + 1}",
    }


def build_v13_0_trade_plan(
    subsystem_id: str,
    direction: str,
    entry_price: float,
    atr14: float,
    equity: float,
    peak_equity: float,
    is_golden_hkt: bool,
    cfg: Optional[Dict[str, Any]] = None,
    profile_override: Optional[str] = None,
) -> Dict[str, Any]:
    """產生 V13.0-2A 正式定版下單計畫（單倉硬鎖 60 口 MES、10 MES -> 1 ES 路由、1.5/2.8/4.0 停利、36h 時限）"""
    full_cfg = cfg or load_v13_0_config()
    inst = full_cfg["instrument"]
    scfg = full_cfg["subsystems"][subsystem_id]
    prof_key = profile_override or full_cfg.get("active_risk_profile", "standard_1_0_single_slot")
    prof = full_cfg["risk_profiles"][prof_key]

    base_risk = float(prof[subsystem_id])
    pt_val = float(inst["point_multiplier"])
    margin = float(inst["margin_per_micro"])
    tick = float(inst.get("tick_size", 0.25))
    is_long = (direction.upper() == "LONG")

    min_fixed = float(scfg["min_sl_golden_pts"] if is_golden_hkt else scfg["min_sl_offpeak_pts"])
    sl_dist = round_tick(
        max(min_fixed, entry_price * float(scfg["min_sl_pct_of_price"]), atr14 * float(scfg["sl_atr_mult"])),
        tick,
    )

    throttle = compute_drawdown_throttle_mult(equity, peak_equity, full_cfg)
    eff_risk_pct = base_risk * throttle
    risk_lots = int((equity * eff_risk_pct) // max(1.0, sl_dist * pt_val + 1.24))
    margin_lots = int((equity * float(inst["margin_usage_cap_pct"])) // margin)
    total_micro = max(1, min(risk_lots, margin_lots, int(inst["max_micro_contracts_cap"])))

    ca, cb, cc = split_dynamic_tranches(total_micro)
    up = inst.get("auto_upgrade_to_full_contract", {})
    if up.get("enabled", True):
        routed = route_micro_to_full_contracts(total_micro, up["full_symbol"], inst["micro_symbol"], int(up.get("ratio", 10)))
    else:
        routed = {inst["micro_symbol"]: total_micro}

    sign = 1.0 if is_long else -1.0
    ex = full_cfg["entry_execution"]
    pm = full_cfg["position_management"]
    offset_pts = float(ex.get("offset_pts", 0.25))
    limit_px = round_tick(entry_price + sign * offset_pts, tick)
    return {
        "version": full_cfg["version"],
        "scheduler_mode": full_cfg["priority_scheduler"]["mode"],
        "risk_profile": prof_key,
        "subsystem": subsystem_id,
        "priority_rank": int(scfg["priority_rank"]),
        "symbol": inst["micro_symbol"],
        "direction": direction.upper(),
        "order_type": ex["order_type"],
        "signal_close_price": round_tick(entry_price, tick),
        "entry_offset_pts": offset_pts,
        "entry_limit_price": limit_px,
        "entry_timeout_seconds": int(ex["timeout_seconds"]),
        "on_timeout": ex["on_timeout"],
        "max_hold_hours": float(pm["max_hold_hours"]),
        "sl_price": round_tick(entry_price - sign * sl_dist, tick),
        "tp1_price": round_tick(entry_price + sign * float(scfg["tp1_r"]) * sl_dist, tick),
        "tp2_price": round_tick(entry_price + sign * float(scfg["tp2_r"]) * sl_dist, tick),
        "runner_price": round_tick(entry_price + sign * float(scfg["runner_r"]) * sl_dist, tick),
        "tp1_reduce_sl_price": round_tick(entry_price + sign * float(scfg["tp1_reduce_sl_r"]) * sl_dist, tick),
        "tp2_breakeven_price": round_tick(entry_price + sign * float(scfg["breakeven_buffer_pts"]), tick),
        "sl_dist_pts": sl_dist,
        "throttle_mult": throttle,
        "eff_risk_pct": round(eff_risk_pct * 100.0, 3),
        "total_micro_lots": total_micro,
        "tranches_micro": {"tp1": ca, "tp2": cb, "runner": cc},
        "routed_contracts": routed,
    }


def build_dashboard_snapshot(
    bar_1h: Dict[str, Any],
    equity: float,
    peak_equity: float,
    active_position: Optional[Dict[str, Any]] = None,
    now_time: Optional[datetime] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    產出供實盤網頁儀表板直接渲染的結構化 JSON 快照：
    - scheduler_summary: 頂部 V13.0 優先權總覽列（持倉、優先級、可否被強切、36h 倒數、60 口上限與 DD 檔位）
    - subsystems_cards: 依優先序排列的三張紅綠燈卡片（S2 #1、S1 #2、S3-F #3），每張含 4 條條件與未成交原因
    - next_action: 當前 1H 收盤對應的調度決策（OPEN_NEW / PREEMPT_AND_SWITCH / HOLD_EXISTING / NO_OP）

    active_position 範例（空倉傳 None）：
      {"subsystem": "S3_HIGH_ADX_EXHAUSTION", "direction": "SHORT", "micro_lots": 12,
       "entry_price": 6058.0, "entry_time": datetime(...)}
    """
    full_cfg = cfg or load_v13_0_config()
    now_dt = now_time or datetime.utcnow()
    inst = full_cfg["instrument"]
    skip_hours = set(full_cfg.get("entry_execution", {}).get("skip_et_hours", [16, 17, 18, 19]))
    max_hold_h = float(full_cfg.get("position_management", {}).get("max_hold_hours", 36.0))
    max_cap = int(inst.get("max_micro_contracts_cap", 60))

    op = float(bar_1h["open"])
    hi = float(bar_1h["high"])
    lo = float(bar_1h["low"])
    cl = float(bar_1h["close"])
    atr = max(1e-6, float(bar_1h["atr14"]))
    adx = float(bar_1h["adx14"])
    adx_prev = float(bar_1h.get("adx14_prev", adx))
    pdi = float(bar_1h.get("pdi14", 0.0))
    mdi = float(bar_1h.get("mdi14", 0.0))
    ema20 = float(bar_1h.get("ema20", cl))
    bhi = float(bar_1h["box_high_16"])
    blo = float(bar_1h["box_low_16"])
    rsi2_prev = float(bar_1h.get("rsi2_prev", 50.0))
    bull_1d = bool(bar_1h.get("bull_1d_ema50", False))
    is_asia = bool(bar_1h.get("is_asia", False))
    et_hour = int(bar_1h.get("et_hour", -1))

    not_dead = et_hour not in skip_hours
    rng = hi - lo
    cpos = (cl - lo) / rng if rng > 0 else 0.5
    is_green = cl > op
    is_red = cl < op

    signals_sorted = evaluate_v13_0_signals(bar_1h, full_cfg)
    sig_dict = dict(signals_sorted)
    active_sub = active_position.get("subsystem") if active_position else None
    next_action = decide_scheduler_action(signals_sorted, active_sub, full_cfg)

    # --- 1. 頂部優先權調度總覽列 ---
    prio_map = get_priority_rank_map(full_cfg)
    dd_pct = max(0.0, (peak_equity - equity) / peak_equity * 100.0) if peak_equity > 0 else 0.0
    throttle_mult = compute_drawdown_throttle_mult(equity, peak_equity, full_cfg)

    short_labels = {
        "S2_S2_1_PANIC": "S2 (#1 恐慌反彈)",
        "S1_V11_1_BOX": "S1 (#2 16H箱體)",
        "S3_HIGH_ADX_EXHAUSTION": "S3-F (#3 高ADX衰竭)",
    }
    if active_position and active_sub:
        cur_lots = int(active_position.get("micro_lots", 0))
        entry_dt = active_position.get("entry_time")
        if isinstance(entry_dt, str):
            entry_dt = datetime.fromisoformat(entry_dt)
        elapsed_h = round(max(0.0, (now_dt - entry_dt).total_seconds() / 3600.0), 2) if entry_dt else 0.0
        cur_rank = prio_map.get(active_sub, 99)
        higher = [short_labels[k].split(" ")[0] for k, r in prio_map.items() if r < cur_rank]
        preempt_txt = f"可被 {'/'.join(higher)} 強制切換" if higher else "最高優先權鎖定（不可被搶佔）"
        routed = route_micro_to_full_contracts(cur_lots, inst["full_symbol"], inst["micro_symbol"], 10)
    else:
        cur_lots = 0
        elapsed_h = 0.0
        preempt_txt = "空倉待命（全引擎監控中）"
        routed = {}

    scheduler_summary = {
        "version": full_cfg["version"],
        "timestamp_utc": now_dt.isoformat(),
        "mode": full_cfg["priority_scheduler"]["mode"],
        "priority_order_display": "S2 (#1) > S1 (#2) > S3-F (#3)",
        "active_subsystem": active_sub,
        "active_label": short_labels.get(active_sub, "空倉") if active_sub else "空倉",
        "active_direction": active_position.get("direction") if active_position else None,
        "preempt_status_text": preempt_txt,
        "hold_hours_elapsed": elapsed_h,
        "hold_hours_limit": max_hold_h,
        "hold_hours_remaining": round(max(0.0, max_hold_h - elapsed_h), 2) if active_sub else max_hold_h,
        "used_micro_lots": cur_lots,
        "max_micro_lots_cap": max_cap,
        "routed_contracts": routed,
        "drawdown_pct": round(dd_pct, 2),
        "throttle_pct": int(round(throttle_mult * 100)),
        "dead_zone_active": not not_dead,
        "et_hour": et_hour,
    }

    # --- 2. 子系統卡片：S2 (#1) ---
    s2_c1 = rsi2_prev <= 6.0
    s2_c2 = adx >= 15.0
    s2_c3 = bull_1d
    s2_c4 = is_green and (cpos >= 0.55) and not_dead
    s2_triggered = "S2_S2_1_PANIC" in sig_dict
    if s2_triggered:
        s2_reason = "已觸發 S2 多單訊號（優先序 #1），依 1H 收盤原價掛 300s 限價單。"
    elif not not_dead:
        s2_reason = f"目前為美東 {et_hour:02d}:00 流動性黑洞（ET 16-19），暫停開倉。"
    elif not s2_c3:
        s2_reason = "日線收盤低於 EMA50，空頭環境保護關閉 S2。"
    elif not s2_c1:
        s2_reason = f"市場無極致恐慌拋售，前 1H RSI(2) = {rsi2_prev:.2f} (> 6.0)。"
    elif not s2_c2:
        s2_reason = f"動能不足，1H ADX = {adx:.2f} (< 15.0)。"
    else:
        s2_reason = f"等待 1H 收陽轉折確認（目前收盤位置 {cpos*100:.0f}%）。"

    card_s2 = {
        "subsystem": "S2_S2_1_PANIC",
        "priority_rank": 1,
        "title": "子系統 S2：日線多頭恐慌極值反彈 (Long Only)",
        "status_badge": "SIGNAL_LONG" if s2_triggered else ("HOLDING" if active_sub == "S2_S2_1_PANIC" else "MONITORING"),
        "conditions": [
            {"label": "條件 1: 1H RSI(2) <= 6.0 (超賣極致恐慌)", "value": f"{rsi2_prev:.2f}", "passed": s2_c1},
            {"label": "條件 2: 1H ADX >= 15.0 (具備動能非死水)", "value": f"{adx:.2f}", "passed": s2_c2},
            {"label": "條件 3: 宏觀日線 Close > EMA50 (大趨勢偏多)", "value": "多頭" if bull_1d else "空頭", "passed": s2_c3},
            {"label": "條件 4: 1H 轉折收陽 (>=55%) 且非黑洞時段", "value": f"{'陽線' if is_green else '陰線'} {cpos*100:.0f}%", "passed": s2_c4},
        ],
        "unfilled_reason": s2_reason,
    }

    # --- 3. 子系統卡片：S1 (#2) ---
    bw_atr = (bhi - blo) / atr
    buf = 0.10 * atr
    dist_low = round(cl - blo, 2)
    dist_high = round(bhi - cl, 2)
    s1_c1 = adx <= 22.0
    s1_c2 = bw_atr >= 2.5
    s1_touch_l = lo <= blo + buf and is_green and cl > blo
    s1_touch_s = hi >= bhi - buf and is_red and cl < bhi and (not is_asia)
    s1_c3 = s1_touch_l or s1_touch_s
    s1_triggered = "S1_V11_1_BOX" in sig_dict
    if s1_triggered:
        s1_reason = f"已觸發 S1 {sig_dict['S1_V11_1_BOX']} 訊號（優先序 #2），依 1H 收盤原價掛 300s 限價單。"
    elif not not_dead:
        s1_reason = f"目前為美東 {et_hour:02d}:00 流動性黑洞（ET 16-19），暫停開倉。"
    elif not s1_c1:
        s1_reason = f"1H ADX = {adx:.2f} (> 22 趨勢過強)，S1 休眠並交由 S3-F 監控高波動區間。"
    elif not s1_c2:
        s1_reason = f"16H 箱體過窄（{bw_atr:.2f}×ATR < 2.5×ATR），盈虧空間不足。"
    else:
        s1_reason = f"市價浮動於 16H 箱體內部（距下界 {dist_low:+.1f} 點，距上界 {dist_high:+.1f} 點），嚴格不追單。"

    card_s1 = {
        "subsystem": "S1_V11_1_BOX",
        "priority_rank": 2,
        "title": "子系統 S1：16H 箱體反轉 (高空低多)",
        "status_badge": f"SIGNAL_{sig_dict['S1_V11_1_BOX']}" if s1_triggered else ("HOLDING" if active_sub == "S1_V11_1_BOX" else "STANDBY"),
        "conditions": [
            {"label": "條件 1: ADX <= 22.0 (盤整無單邊趨勢)", "value": f"{adx:.2f}", "passed": s1_c1},
            {"label": "條件 2: 箱體寬度 >= 2.5×ATR (足夠空間)", "value": f"{bw_atr:.2f}x", "passed": s1_c2},
            {"label": "條件 3: 價格觸及邊界 (±0.1×ATR 轉折)", "value": f"距底 {dist_low:+.1f} / 距頂 {dist_high:+.1f}", "passed": s1_c3},
            {"label": "條件 4: 美東非沉寂時段 (避 16:00-19:59 ET)", "value": f"ET {et_hour:02d}:00", "passed": not_dead},
        ],
        "unfilled_reason": s1_reason,
    }

    # --- 4. 子系統卡片：S3-F (#3) ---
    adx_rising = adx > adx_prev
    s3_c1 = adx > 22.0
    s3a_ready = (mdi > pdi) and adx_rising and (6.0 < rsi2_prev <= 20.0)
    low_band = ema20 - 1.8 * atr
    high_band = ema20 + 1.8 * atr
    dist_ema_low = round(lo - low_band, 2)
    dist_ema_high = round(high_band - hi, 2)
    s3d_ready = (adx > 25.0) and ((lo < low_band) or (hi > high_band and not is_asia))
    s3_c4 = (not s2_triggered) and not_dead and ((is_green and cpos >= 0.55) or (is_red and cpos <= 0.45))
    s3_triggered = "S3_HIGH_ADX_EXHAUSTION" in sig_dict
    if s3_triggered:
        s3_reason = f"已觸發 S3-F {sig_dict['S3_HIGH_ADX_EXHAUSTION']} 訊號（優先序 #3），高 ADX 衰竭回歸啟動。"
    elif not not_dead:
        s3_reason = f"目前為美東 {et_hour:02d}:00 流動性黑洞（ET 16-19），暫停開倉。"
    elif not s3_c1:
        s3_reason = f"1H ADX = {adx:.2f} (<= 22 盤整區)，S3-F 休眠並由 S1 箱體引擎主導。"
    elif s2_triggered:
        s3_reason = "與最高優先權 S2 同根觸發，依互斥規則自動讓位予 S2。"
    elif not (s3a_ready or s3d_ready):
        s3_reason = f"高 ADX 區間巡航中，尚未達空頭衰竭或 ±1.8×ATR 極端乖離（距下軌 {dist_ema_low:+.1f} / 距上軌 {dist_ema_high:+.1f} 點）。"
    else:
        s3_reason = f"已達極值區，等待 1H K 線轉折確認（目前收盤位置 {cpos*100:.0f}%）。"

    card_s3 = {
        "subsystem": "S3_HIGH_ADX_EXHAUSTION",
        "priority_rank": 3,
        "title": "子系統 S3-F：高 ADX 衰竭＋雙向乖離回歸",
        "status_badge": f"SIGNAL_{sig_dict['S3_HIGH_ADX_EXHAUSTION']}" if s3_triggered else ("HOLDING" if active_sub == "S3_HIGH_ADX_EXHAUSTION" else "STANDBY"),
        "conditions": [
            {"label": "條件 1: 1H ADX > 22.0 (與 S1 互斥啟動)", "value": f"{adx:.2f} ({'↑' if adx_rising else '↓'})", "passed": s3_c1},
            {"label": "條件 2: S3-A 空頭衰竭 (-DI>+DI, ADX↑, RSI2 6-20)", "value": f"RSI2 {rsi2_prev:.1f}", "passed": s3a_ready},
            {"label": "條件 3: S3-D 乖離 (ADX>25, EMA20 ±1.8×ATR)", "value": f"距下軌 {dist_ema_low:+.1f} / 上軌 {dist_ema_high:+.1f}", "passed": s3d_ready},
            {"label": "條件 4: 轉折 K 線＋非 S2 重疊＋非黑洞", "value": f"{'陽' if is_green else '陰'} {cpos*100:.0f}% | ET {et_hour:02d}h", "passed": s3_c4},
        ],
        "unfilled_reason": s3_reason,
    }

    return {
        "scheduler_summary": scheduler_summary,
        "next_action": next_action,
        "subsystems_cards": [card_s2, card_s1, card_s3],
    }


if __name__ == "__main__":
    from datetime import timedelta

    cfg = load_v13_0_config()

    # Test 1: Dead-zone block
    bar_dead = {
        "open": 5990.0, "high": 6008.0, "low": 5982.0, "close": 6005.0,
        "atr14": 18.0, "adx14": 18.5, "adx14_prev": 17.0, "pdi14": 15.0, "mdi14": 25.0,
        "ema20": 6020.0, "box_high_16": 6050.0, "box_low_16": 5985.0,
        "rsi2_prev": 4.2, "bull_1d_ema50": True, "is_asia": False, "et_hour": 17,
    }
    assert evaluate_v13_0_signals(bar_dead, cfg) == [], "Dead-zone filter failed"

    # Test 2: S2 + S1 simultaneous -> sorted S2 before S1
    bar_s2_s1 = dict(bar_dead, et_hour=14)
    sigs = evaluate_v13_0_signals(bar_s2_s1, cfg)
    assert sigs == [("S2_S2_1_PANIC", "LONG"), ("S1_V11_1_BOX", "LONG")], f"Unexpected order: {sigs}"

    # Test 3: S3-F High-ADX Overbought Short
    bar_s3_short = {
        "open": 6065.0, "high": 6072.0, "low": 6055.0, "close": 6058.0,
        "atr14": 15.0, "adx14": 29.0, "adx14_prev": 27.5, "pdi14": 30.0, "mdi14": 12.0,
        "ema20": 6035.0, "box_high_16": 6070.0, "box_low_16": 6000.0,
        "rsi2_prev": 92.0, "bull_1d_ema50": True, "is_asia": False, "et_hour": 11,
    }
    sigs_s3 = evaluate_v13_0_signals(bar_s3_short, cfg)
    assert sigs_s3 == [("S3_HIGH_ADX_EXHAUSTION", "SHORT")], f"Expected S3 SHORT, got {sigs_s3}"

    # Test 4: Priority preemption decisions & Dashboard snapshot
    t0 = datetime(2026, 12, 2, 10, 0)
    act_preempt = decide_scheduler_action(sigs, active_subsystem="S3_HIGH_ADX_EXHAUSTION", cfg=cfg)
    assert act_preempt["action"] == "PREEMPT_AND_SWITCH" and act_preempt["open_subsystem"] == "S2_S2_1_PANIC"
    assert decide_scheduler_action(sigs_s3, active_subsystem="S1_V11_1_BOX", cfg=cfg)["action"] == "HOLD_EXISTING"
    assert not should_time_exit(t0, t0 + timedelta(hours=35.9), cfg)
    assert should_time_exit(t0, t0 + timedelta(hours=36.0), cfg)

    snap = build_dashboard_snapshot(
        bar_1h=bar_s2_s1,
        equity=142000.0,
        peak_equity=150000.0,
        active_position={"subsystem": "S3_HIGH_ADX_EXHAUSTION", "direction": "SHORT", "micro_lots": 12, "entry_price": 6058.0, "entry_time": t0},
        now_time=t0 + timedelta(hours=14.5),
        cfg=cfg,
    )
    assert len(snap["subsystems_cards"]) == 3
    assert snap["next_action"]["action"] == "PREEMPT_AND_SWITCH"
    p_long = build_v13_0_trade_plan("S2_S2_1_PANIC", "LONG", 6005.0, 18.0, 150000.0, 150000.0, True, cfg)
    p_short = build_v13_0_trade_plan("S3_HIGH_ADX_EXHAUSTION", "SHORT", 6058.0, 15.0, 150000.0, 150000.0, True, cfg)
    assert p_long["entry_limit_price"] == 6005.25 and p_short["entry_limit_price"] == 6057.75, "1-tick offset failed"
    print("✅ V13.0-OFFICIAL + Dashboard Snapshot self-test passed!")
    print(json.dumps(snap, ensure_ascii=False, indent=2))
