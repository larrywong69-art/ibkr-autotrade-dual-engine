#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
v9_9e2_official_live.py
================================================================================
AutoTrade MES 旗艦策略模組 — V9.9E (抗洗盤組合拳版：動態止蝕 + 風險定倉 + 延後保本 + 純 R2)
================================================================================
通過 10 年「1H 訊號 + 5M 逐根嚴格撮合」(692,838 根真實 5M K 線) 驗證：
  - 期末淨值 $484,150 | 年化 CAGR 32.23% | 最大回撤 MDD 8.77% | PF 1.69 | 勝率 58.90%
  - 60 分鐘內被掃止蝕率由 V9.9 原版 17.89% 降至 8.86%

核心機制：
1. 純 R2 箱體反彈（停用長期負期望值的 R1 順勢回踩），亞盤禁空。
2. 動態止蝕尺度：sl_dist = max(min_sl_fixed, round_tick(entry * 0.0025), round_tick(atr14 * 1.20))。
3. 0.8% 單筆風險定倉：lots = floor((equity * 0.008) / (sl_dist * point_mult + comm_rt))，封頂 8 口且保證金佔用 <= 65%。
4. 延後保本防洗盤：TP1 (1.5R) 先平第一梯次並將止蝕縮減至 -0.35R；觸及 TP2 (3.0R) 才移至保本 (+0.75pt) 並啟動尾倉追蹤 (Runner 5.5R)。
5. 單日 4% 淨值熔斷保護。
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional, Tuple

import numpy as np
import pandas as pd


def round_tick(val: float, tick: float = 0.25) -> float:
    """對齊 CME 期貨最小跳動點 (MES / MNQ = 0.25 pt)"""
    return round(round(float(val) / tick) * tick, 2)


CONFIG: Dict[str, Any] = {
    "id": "v9.9e2_official",
    "version": "9.9E2-OFFICIAL",
    "name": "V9.9E2 正式定版 (MES 純淨箱體抗洗盤旗艦)",
    "color": "#10b981",
    "allowed_rules": ["R2"],
    "tp1_r": 1.50,
    "tp2_r": 3.00,
    "runner_r": 5.50,
    "tp1_reduce_sl_r": -0.35,
    "delay_breakeven_to_tp2": True,
    "breakeven_buffer_pts": 0.75,
    "trailing_after_tp2_ratio": 0.55,
    "trailing_min_distance_pts": 2.0,
    "sl_atr_mult": 1.20,
    "min_sl_golden_pts": 7.0,
    "min_sl_offpeak_pts": 5.5,
    "min_sl_pct_of_price": 0.0025,
    "risk_pct_per_trade": 0.008,
    "max_contracts_cap": 8,
    "margin_usage_cap_pct": 0.65,
    "r2_max_adx_filter": 22.0,
    "r2_box_lookback": 20,
    "r2_edge_atr_buffer": 0.15,
    "skip_asia_short": True,
    "skip_eu_short": False,
    "min_box_width_atr": 2.5,
    "daily_max_loss_pct": 0.04,
    "slippage_points": 0.25,
    "commission_round_trip": 1.24,
    "lot_split_map": {
        1: (0, 0, 1),
        2: (1, 0, 1),
        3: (1, 1, 1),
        4: (1, 1, 2),
        5: (1, 2, 2),
        6: (2, 2, 2),
        7: (2, 2, 3),
        8: (2, 2, 4),
    },
}


def load_config_override(json_path: Optional[str] = None) -> Dict[str, Any]:
    """讀取同目錄 v9_9e2_official_config.json 並覆蓋預設參數"""
    cfg = dict(CONFIG)
    if json_path is None:
        json_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v9_9e2_official_config.json")
    if os.path.exists(json_path):
        with open(json_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        rr = raw.get("rr_targets", {})
        sl = raw.get("stop_loss", {})
        pos = raw.get("position_sizing", {})
        flt = raw.get("filters", {})
        rc = raw.get("risk_controls", {})
        cfg["tp1_r"] = float(rr.get("tp1_r", cfg["tp1_r"]))
        cfg["tp2_r"] = float(rr.get("tp2_r", cfg["tp2_r"]))
        cfg["runner_r"] = float(rr.get("runner_r", cfg["runner_r"]))
        cfg["tp1_reduce_sl_r"] = float(rr.get("tp1_reduce_sl_r", cfg["tp1_reduce_sl_r"]))
        cfg["delay_breakeven_to_tp2"] = bool(rr.get("delay_breakeven_to_tp2", cfg["delay_breakeven_to_tp2"]))
        cfg["breakeven_buffer_pts"] = float(rr.get("breakeven_buffer_pts", cfg["breakeven_buffer_pts"]))
        cfg["sl_atr_mult"] = float(sl.get("sl_atr_mult", cfg["sl_atr_mult"]))
        cfg["min_sl_golden_pts"] = float(sl.get("min_sl_golden_pts", cfg["min_sl_golden_pts"]))
        cfg["min_sl_offpeak_pts"] = float(sl.get("min_sl_offpeak_pts", cfg["min_sl_offpeak_pts"]))
        cfg["min_sl_pct_of_price"] = float(sl.get("min_sl_pct_of_price", cfg["min_sl_pct_of_price"]))
        cfg["risk_pct_per_trade"] = float(pos.get("risk_pct_per_trade", cfg["risk_pct_per_trade"]))
        cfg["max_contracts_cap"] = int(pos.get("max_contracts_cap", cfg["max_contracts_cap"]))
        cfg["margin_usage_cap_pct"] = float(pos.get("margin_usage_cap_pct", cfg["margin_usage_cap_pct"]))
        cfg["r2_max_adx_filter"] = float(flt.get("r2_max_adx_filter", cfg["r2_max_adx_filter"]))
        cfg["skip_asia_short"] = bool(flt.get("skip_asia_short", cfg["skip_asia_short"]))
        cfg["skip_eu_short"] = bool(flt.get("skip_eu_short", cfg["skip_eu_short"]))
        cfg["min_box_width_atr"] = float(flt.get("min_box_width_atr", cfg["min_box_width_atr"]))
        cfg["daily_max_loss_pct"] = float(rc.get("daily_max_loss_pct", cfg["daily_max_loss_pct"]))
        cfg["slippage_points"] = float(rc.get("slippage_points", cfg["slippage_points"]))
        cfg["commission_round_trip"] = float(rc.get("commission_round_trip", cfg["commission_round_trip"]))
    return cfg


def compute_dynamic_sl_dist(entry_price: float, atr14: float, is_golden_hkt: bool, cfg: Dict[str, Any]) -> float:
    """計算 V9.9E 動態止蝕距離（點數，對齊 0.25 tick）"""
    min_fixed = cfg["min_sl_golden_pts"] if is_golden_hkt else cfg["min_sl_offpeak_pts"]
    min_pct = entry_price * cfg["min_sl_pct_of_price"]
    atr_sl = atr14 * cfg["sl_atr_mult"]
    return round_tick(max(min_fixed, min_pct, atr_sl))


def compute_order_lots(equity: float, sl_dist: float, point_mult: float = 5.0,
                       margin_per_contract: float = 2400.0, cfg: Optional[Dict[str, Any]] = None) -> int:
    """依單筆風險上限 (0.8%) 與保證金上限 (65%) 反推開倉口數"""
    c = cfg or CONFIG
    risk_per_lot = sl_dist * point_mult + c["commission_round_trip"]
    risk_lots = int((equity * c["risk_pct_per_trade"]) // max(1.0, risk_per_lot))
    margin_lots = int((equity * c["margin_usage_cap_pct"]) // margin_per_contract)
    return max(1, min(risk_lots, margin_lots, int(c["max_contracts_cap"])))


def split_tranches(lots: int, cfg: Optional[Dict[str, Any]] = None) -> Tuple[int, int, int]:
    """三梯次拆單 (TP1, TP2, Runner)"""
    c = cfg or CONFIG
    q = max(1, min(int(lots), int(c["max_contracts_cap"])))
    return tuple(c["lot_split_map"].get(q, (1, 1, max(1, q - 2))))


def evaluate_r2_signal(bar_open: float, bar_high: float, bar_low: float, bar_close: float,
                       box_high: float, box_low: float, atr14: float, adx14: float,
                       is_asia: bool, is_eu: bool, cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """評估單根已收盤 1H K 線是否觸發 V9.9E 純 R2 進場訊號，回傳 'LONG' / 'SHORT' / None"""
    c = cfg or CONFIG
    if np.isnan(box_high) or np.isnan(box_low) or atr14 <= 0 or adx14 > c["r2_max_adx_filter"]:
        return None
    if c["min_box_width_atr"] > 0 and ((box_high - box_low) / atr14) < c["min_box_width_atr"]:
        return None

    buf = c["r2_edge_atr_buffer"] * atr14
    sig_dir = None
    if bar_low <= box_low + buf and bar_close > bar_open and bar_close > box_low:
        sig_dir = "LONG"
    elif bar_high >= box_high - buf and bar_close < bar_open and bar_close < box_high:
        sig_dir = "SHORT"

    if sig_dir == "SHORT":
        if c["skip_asia_short"] and is_asia:
            return None
        if c["skip_eu_short"] and is_eu:
            return None
    return sig_dir


def build_trade_plan(sig_dir: str, entry_price: float, atr14: float, equity: float,
                     is_golden_hkt: bool, symbol: str = "MES",
                     cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """產出實盤下單結構（止蝕、三梯次止盈、TP1 後縮損價、TP2 後保本價、拆單口數）"""
    c = cfg or CONFIG
    pt_mult = 5.0 if symbol.upper() == "MES" else 2.0
    margin = 2400.0 if symbol.upper() == "MES" else 2000.0
    is_long = (sig_dir == "LONG")

    sl_dist = compute_dynamic_sl_dist(entry_price, atr14, is_golden_hkt, c)
    lots = compute_order_lots(equity, sl_dist, pt_mult, margin, c)
    ca, cb, cc = split_tranches(lots, c)

    sign = 1.0 if is_long else -1.0
    return {
        "version": c["version"],
        "symbol": symbol.upper(),
        "rule": "R2",
        "direction": sig_dir,
        "entry_price": round_tick(entry_price),
        "sl_dist": sl_dist,
        "initial_sl": round_tick(entry_price - sign * sl_dist),
        "tp1": round_tick(entry_price + sign * c["tp1_r"] * sl_dist),
        "tp2": round_tick(entry_price + sign * c["tp2_r"] * sl_dist),
        "runner": round_tick(entry_price + sign * c["runner_r"] * sl_dist),
        "sl_after_tp1": round_tick(entry_price + sign * c["tp1_reduce_sl_r"] * sl_dist),
        "sl_after_tp2_be": round_tick(entry_price + sign * c["breakeven_buffer_pts"]),
        "total_lots": lots,
        "tranches": {"tp1_lots": ca, "tp2_lots": cb, "runner_lots": cc},
    }


if __name__ == "__main__":
    cfg_test = load_config_override()
    plan = build_trade_plan("LONG", 7000.0, 14.0, 50000.0, True, "MES", cfg_test)
    print("V9.9E Self-Test Trade Plan:", json.dumps(plan, ensure_ascii=False, indent=2))
