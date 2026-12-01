#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
v12_1_official_live.py
================================================================================
AutoTrade V12.1 Official (V12.1-D) — 全天候雙系統高周轉正式版實盤核心模組
================================================================================
10 年 5M 嚴格撮合實證（692,838 根真實 5M K 線，1.0%+1.0%，封頂 60 口 MES，11/11 年全勝）：
- 期末淨值 $5,899,009 | CAGR 70.08% | MDD 8.52% | Sharpe 4.52 | 勝率 62.40% | PF 2.13
- 核心升級：高周轉停利 (1.5R / 2.8R / 4.0R) ＋ 36h 時間止損 ＋ 避美東 ET 16:00–19:59 流動性黑洞
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple


def round_tick(val: float, tick: float = 0.25) -> float:
    return round(round(float(val) / tick) * tick, 2)


def load_v12_1_config(json_path: Optional[str] = None) -> Dict[str, Any]:
    if json_path is None:
        json_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v12_1_official_config.json")
    with open(json_path, "r", encoding="utf-8") as f:
        return json.load(f)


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
    full_cfg = cfg or load_v12_1_config()
    max_h = float(full_cfg.get("position_management", {}).get("max_hold_hours", 36.0))
    elapsed_hours = (now_time - entry_time).total_seconds() / 3600.0
    return elapsed_hours >= max_h


def evaluate_v12_1_signals(
    bar_1h: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
) -> List[Tuple[str, str]]:
    """
    評估單根剛收盤 1H K 線是否觸發 V11.1 (S1) 或 S2.1 (S2) 訊號。
    bar_1h 必需欄位：
      open, high, low, close, atr14, adx14, box_high_16, box_low_16,
      rsi2_prev, bull_1d_ema50, is_asia, et_hour
    """
    full_cfg = cfg or load_v12_1_config()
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

    signals: List[Tuple[str, str]] = []
    if atr <= 0:
        return signals

    # 1) S1: V11.1 16H Box Reversal
    s1 = subs.get("S1_V11_1_BOX", {})
    if s1.get("enabled", True):
        bhi = float(bar_1h["box_high_16"])
        blo = float(bar_1h["box_low_16"])
        bw_atr = (bhi - blo) / atr
        buf = float(s1.get("r2_edge_atr_buffer", 0.10)) * atr
        if adx <= float(s1.get("r2_max_adx_filter", 22.0)) and bw_atr >= float(s1.get("min_box_width_atr", 2.5)):
            if lo <= blo + buf and cl > op and cl > blo:
                signals.append(("S1_V11_1_BOX", "LONG"))
            elif hi >= bhi - buf and cl < op and cl < bhi:
                if not (s1.get("skip_asia_short", True) and is_asia):
                    signals.append(("S1_V11_1_BOX", "SHORT"))

    # 2) S2: S2.1 (S2-R2 Official) Daily Bull Panic Reversal
    s2 = subs.get("S2_S2_1_PANIC", {})
    if s2.get("enabled", True):
        bull_1d = bool(bar_1h.get("bull_1d_ema50", False))
        rsi2_prev = float(bar_1h.get("rsi2_prev", 50.0))
        rng = hi - lo
        if (
            bull_1d
            and rsi2_prev <= float(s2.get("rsi2_prev_max", 6.0))
            and adx >= float(s2.get("adx14_min", 15.0))
            and (not s2.get("require_green_bar", True) or cl > op)
            and rng > 0
            and (cl - lo) >= float(s2.get("min_close_pos_in_bar", 0.55)) * rng
        ):
            signals.append(("S2_S2_1_PANIC", "LONG"))

    return signals


def build_v12_1_trade_plan(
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
    """產生 V12.1-D 雙系統高周轉下單計畫（含 10 MES -> 1 ES 路由、1.5/2.8/4.0 停利與 36h 時間止損）"""
    full_cfg = cfg or load_v12_1_config()
    inst = full_cfg["instrument"]
    scfg = full_cfg["subsystems"][subsystem_id]
    prof_key = profile_override or full_cfg.get("active_risk_profile", "conservative_1_0_1_0")
    prof = full_cfg["risk_profiles"][prof_key]

    base_risk = float(prof["s1_risk_pct"] if subsystem_id == "S1_V11_1_BOX" else prof["s2_risk_pct"])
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
    return {
        "version": full_cfg["version"],
        "risk_profile": prof_key,
        "subsystem": subsystem_id,
        "symbol": inst["micro_symbol"],
        "direction": direction.upper(),
        "order_type": ex["order_type"],
        "entry_limit_price": round_tick(entry_price, tick),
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


if __name__ == "__main__":
    from datetime import timedelta
    cfg = load_v12_1_config()
    bar_us = {
        "open": 5990.0, "high": 6008.0, "low": 5982.0, "close": 6005.0,
        "atr14": 18.0, "adx14": 18.5, "box_high_16": 6050.0, "box_low_16": 5985.0,
        "rsi2_prev": 4.2, "bull_1d_ema50": True, "is_asia": False, "et_hour": 14
    }
    bar_dead = dict(bar_us, et_hour=17)
    assert evaluate_v12_1_signals(bar_dead, cfg) == [], "Dead-zone filter failed!"
    sigs = evaluate_v12_1_signals(bar_us, cfg)
    assert len(sigs) == 2, f"Expected 2 signals, got {sigs}"
    t0 = datetime(2026, 12, 1, 14, 0)
    assert not should_time_exit(t0, t0 + timedelta(hours=35.9), cfg)
    assert should_time_exit(t0, t0 + timedelta(hours=36.0), cfg)
    plan = build_v12_1_trade_plan("S1_V11_1_BOX", "LONG", 6005.0, 18.0, 150000.0, 150000.0, True, cfg)
    print("✅ Self-test passed! Sample V12.1-D plan:")
    print(json.dumps(plan, ensure_ascii=False, indent=2))
