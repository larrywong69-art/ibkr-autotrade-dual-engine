#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
測試 V9.1 精準升級方案的盈虧表現
"""

import os
import sys
import pandas as pd
import numpy as np

WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

from backtest.backtest_engine import run_multi_strategy_backtest_api
from strategies.strategy_factory import STRATEGY_REGISTRY

# 註冊三種進階防禦方案
STRATEGY_REGISTRY["v9.1-def-v1"] = {
    "id": "v9.1-def-v1",
    "name": "V9.1-Def-V1 (宏觀共振+ADX22+亞盤禁空+防秒斬)",
    "color": "#10b981",
    "trend_mode": "4H_LOCK",
    "tp1_r": 1.55,
    "tp2_r": 3.10,
    "runner_r": 5.50,
    "sl_atr": 1.15,
    "r2_sl_atr": 1.15,
    "allowed_rules": ["R1", "R2", "R3"],
    "r2_max_adx_filter": 22.0,
    "r2_require_macro": True,
    "skip_asia_short": True,
    "use_min_sl_floor": True,
    "use_enhanced_be_buffer": True,
    "trailing_runner": True,
    "edge_mult": 0.0,
    "legacy_edge_mult": 0.0,
    "risk_mult": 1.15,
    "is_integer_lot_mode": True,
    "tp1_reduce_sl_r": 0.20,
}

STRATEGY_REGISTRY["v9.1-def-v2"] = {
    "id": "v9.1-def-v2",
    "name": "V9.1-Def-V2 (雙宏觀 4H+1D + 減短止盈 1.2R/2.4R + 鎖利)",
    "color": "#3b82f6",
    "trend_mode": "HYBRID_4H_1D",
    "tp1_r": 1.25,
    "tp2_r": 2.50,
    "runner_r": 4.00,
    "sl_atr": 1.15,
    "r2_sl_atr": 1.15,
    "allowed_rules": ["R1", "R2", "R3"],
    "r2_max_adx_filter": 22.0,
    "r2_require_macro": True,
    "skip_asia_short": True,
    "use_min_sl_floor": True,
    "use_enhanced_be_buffer": True,
    "trailing_runner": True,
    "edge_mult": 0.0,
    "legacy_edge_mult": 0.0,
    "risk_mult": 1.15,
    "is_integer_lot_mode": True,
    "tp1_reduce_sl_r": 0.20,
    "max_hold_hours": 18.0,
}

STRATEGY_REGISTRY["v9.1-def-bull"] = {
    "id": "v9.1-def-bull",
    "name": "V9.1-Def-Bull (純順多頭保護版: 禁逆勢空)",
    "color": "#f59e0b",
    "trend_mode": "4H_LOCK",
    "tp1_r": 1.55,
    "tp2_r": 3.10,
    "runner_r": 5.50,
    "sl_atr": 1.15,
    "r2_sl_atr": 1.15,
    "allowed_rules": ["R1", "R2"],
    "r2_max_adx_filter": 22.0,
    "r2_require_macro": True,
    "skip_asia_short": True,
    "use_min_sl_floor": True,
    "use_enhanced_be_buffer": True,
    "trailing_runner": True,
    "edge_mult": 0.0,
    "legacy_edge_mult": 0.0,
    "risk_mult": 1.15,
    "is_integer_lot_mode": True,
    "tp1_reduce_sl_r": 0.20,
}

def run_tests():
    start_date = "2024-12-08"
    end_date = "2026-12-08"
    strats = ["v9.1", "v9.1-def-v1", "v9.1-def-v2"]
    
    for sym in ["MES", "MNQ"]:
        print(f"\n==========================================")
        print(f"回測標的: {sym} (2024-12-08 ~ 2026-12-08)")
        print(f"==========================================")
        payload = {
            "strategies": strats,
            "start_date": start_date,
            "end_date": end_date,
            "symbol": sym,
            "initial_capital": 30000.0,
            "timeframe": "1h",
            "data_source": "AUTO",
            "strict_realistic_mode": True
        }
        res = run_multi_strategy_backtest_api(payload)
        results = res.get("results", {})
        
        rows = []
        for s in strats:
            m = results.get(s, {}).get("metrics", {})
            ret = m.get("total_return_pct", 0)
            mdd = m.get("max_drawdown_pct", 0)
            trades = m.get("total_trades", 0)
            wr = m.get("win_rate_pct", 0)
            pf = m.get("profit_factor", 0)
            sharpe = m.get("sharpe_ratio", 0)
            pnl = m.get("net_profit", 0)
            rows.append({
                "Strategy": s,
                "Net PnL ($)": f"${pnl:,.2f}",
                "Return (%)": f"{ret:.2f}%",
                "MDD (%)": f"{mdd:.2f}%",
                "Win Rate (%)": f"{wr:.1f}%",
                "PF": f"{pf:.2f}",
                "Trades": trades,
                "Sharpe": f"{sharpe:.2f}"
            })
        print(pd.DataFrame(rows).to_string(index=False))

if __name__ == "__main__":
    run_tests()
