#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
v11_0_official_live.py
================================================================================
AutoTrade V11.0 Turbo — 50%+ 年化目標策略模組（真複利動態擴容 ＋ 自動換大合約 ＋ 雙引擎）
================================================================================
設計核心：
1. 單引擎 MES (V11.0-Single)：保留 V9.9E2 純淨箱體核心 (ADX<=22, Box>=2.5ATR, 動態止蝕, TP2保本)，
   將單筆風險提升至 1.0%、解除 8 口上限至 50 口（滿 10 口 MES 自動升級為 1 口 ES 節省 80% 佣金）。
   10 年嚴格回測預估 CAGR 54.78% / MDD 8.96% / Sharpe 2.89。
2. 雙引擎共享資金池 (V11.0-Dual)：MES (1.0% 風險, ADX<=22) ＋ MNQ (0.5% 風險, ADX<=30)，
   搭配總保證金 <= 70% 與回撤自動減速閥 (DD 8%->75%, DD 12%->50%)。
   10 年嚴格回測預估 CAGR 71.42% / MDD 12.65% / Sharpe 2.84。
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional, Tuple

import numpy as np


def round_tick(val: float, tick: float = 0.25) -> float:
    return round(round(float(val) / tick) * tick, 2)


def load_v11_config(json_path: Optional[Any] = None) -> Dict[str, Any]:
    if isinstance(json_path, dict):
        return json_path
    if json_path is None:
        json_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v11_0_official_config.json")
    with open(json_path, "r", encoding="utf-8") as f:
        return json.load(f)


def split_dynamic_tranches(total_micro_lots: int) -> Tuple[int, int, int]:
    """任意口數的 25% / 25% / 50% 尾倉加權拆單 (TP1, TP2, Runner)"""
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
    """每滿 10 口微型合約自動轉為 1 口標準大合約以節省手續費"""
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
    """回撤自動減速閥：保護真複利曲線避免連續大回撤"""
    dt = cfg.get("portfolio_risk_controls", {}).get("drawdown_throttle", {})
    if not dt.get("enabled", True) or peak_equity <= 0:
        return 1.0
    dd = max(0.0, (peak_equity - current_equity) / peak_equity)
    if dd >= float(dt.get("dd_pct_tier2", 0.12)):
        return float(dt.get("tier2_risk_mult", 0.50))
    if dd >= float(dt.get("dd_pct_tier1", 0.08)):
        return float(dt.get("tier1_risk_mult", 0.75))
    return 1.0


def build_v11_trade_plan(
    symbol: str,
    sig_dir: str,
    entry_price: float,
    atr14: float,
    equity: float,
    peak_equity: float,
    is_golden_hkt: bool,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """產生 V11.0 真複利下單結構（含自動換大合約路由與回撤減速閥）"""
    full_cfg = cfg or load_v11_config()
    sym = symbol.upper()
    ecfg = full_cfg["engines"][sym]
    pt_val = float(ecfg["point_multiplier"])
    margin = float(ecfg["margin_per_contract"])
    is_long = (sig_dir.upper() == "LONG")

    min_fixed = float(ecfg["min_sl_golden_pts"] if is_golden_hkt else ecfg["min_sl_offpeak_pts"])
    sl_dist = round_tick(max(min_fixed, entry_price * float(ecfg["min_sl_pct_of_price"]), atr14 * float(ecfg["sl_atr_mult"])))

    throttle = compute_drawdown_throttle_mult(equity, peak_equity, full_cfg)
    eff_risk_pct = float(ecfg["risk_pct_per_trade"]) * throttle
    risk_lots = int((equity * eff_risk_pct) // max(1.0, sl_dist * pt_val + 1.24))
    margin_lots = int((equity * float(ecfg["margin_usage_cap_pct"])) // margin)
    total_micro = max(1, min(risk_lots, margin_lots, int(ecfg["max_micro_contracts_cap"])))

    ca, cb, cc = split_dynamic_tranches(total_micro)
    up = ecfg.get("auto_upgrade_to_full_contract", {})
    if up.get("enabled", False):
        routed = route_micro_to_full_contracts(total_micro, up["full_symbol"], sym, int(up.get("ratio", 10)))
    else:
        routed = {sym: total_micro}

    sign = 1.0 if is_long else -1.0
    return {
        "version": full_cfg["version"],
        "symbol": sym,
        "direction": sig_dir.upper(),
        "order_type": ecfg.get("entry_execution", {}).get("order_type", "LIMIT"),
        "entry_limit_price": round_tick(entry_price),
        "entry_timeout_seconds": int(ecfg.get("entry_execution", {}).get("timeout_seconds", 300)),
        "on_timeout": ecfg.get("entry_execution", {}).get("on_timeout", "CANCEL_NO_CHASE"),
        "sl_dist": sl_dist,
        "initial_sl": round_tick(entry_price - sign * sl_dist),
        "tp1": round_tick(entry_price + sign * float(ecfg["tp1_r"]) * sl_dist),
        "tp2": round_tick(entry_price + sign * float(ecfg["tp2_r"]) * sl_dist),
        "runner": round_tick(entry_price + sign * float(ecfg["runner_r"]) * sl_dist),
        "sl_after_tp1": round_tick(entry_price + sign * float(ecfg["tp1_reduce_sl_r"]) * sl_dist),
        "sl_after_tp2_be": round_tick(entry_price + sign * float(ecfg["breakeven_buffer_pts"])),
        "throttle_mult": throttle,
        "total_micro_equiv_lots": total_micro,
        "ibkr_contract_routing": routed,
        "tranches_micro_equiv": {"tp1": ca, "tp2": cb, "runner": cc},
    }


if __name__ == "__main__":
    p = build_v11_trade_plan("MES", "LONG", 7000.0, 14.0, 200000.0, 200000.0, True)
    print("V11.0 Self-Test ($200k equity):", json.dumps(p, ensure_ascii=False, indent=2))
