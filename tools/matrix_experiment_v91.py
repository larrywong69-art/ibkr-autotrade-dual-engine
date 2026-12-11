#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
測試 R1_MIN_ADX 對 V9.1-P4 策略的提純效果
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

candidates = {
    # 基準原版 V9.1
    "v9.1": {
        "id": "v9.1",
        "trend_mode": "4H_LOCK",
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "sl_atr": 0.82,
        "r2_sl_atr": 0.85,
        "allowed_rules": ["R1", "R2", "R3"],
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
    },
    # P4 (ADX = 0)
    "v9.1-p4": {
        "id": "v9.1-p4",
        "trend_mode": "HYBRID_4H_1D",
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "sl_atr": 1.10,
        "allowed_rules": ["R1"],
        "skip_asia_short": True,
        "use_min_sl_floor": True,
        "use_enhanced_be_buffer": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
    },
    # P4 + ADX >= 18
    "v9.1-adx18": {
        "id": "v9.1-adx18",
        "trend_mode": "HYBRID_4H_1D",
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "sl_atr": 1.10,
        "allowed_rules": ["R1"],
        "r1_min_adx": 18.0,
        "skip_asia_short": True,
        "use_min_sl_floor": True,
        "use_enhanced_be_buffer": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
    },
    # P4 + ADX >= 22
    "v9.1-adx22": {
        "id": "v9.1-adx22",
        "trend_mode": "HYBRID_4H_1D",
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "sl_atr": 1.10,
        "allowed_rules": ["R1"],
        "r1_min_adx": 22.0,
        "skip_asia_short": True,
        "use_min_sl_floor": True,
        "use_enhanced_be_buffer": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
    },
    # P4 + ADX >= 22 + SL 1.20
    "v9.1-adx22-sl12": {
        "id": "v9.1-adx22-sl12",
        "trend_mode": "HYBRID_4H_1D",
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "sl_atr": 1.20,
        "allowed_rules": ["R1"],
        "r1_min_adx": 22.0,
        "skip_asia_short": True,
        "use_min_sl_floor": True,
        "use_enhanced_be_buffer": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
    },
}

for k, v in candidates.items():
    STRATEGY_REGISTRY[k] = v

def run_fine_tune():
    start_date = "2024-12-08"
    end_date = "2026-12-08"
    
    for sym in ["MES", "MNQ"]:
        print(f"\n=======================================================")
        print(f"標的: {sym} ADX 門檻優化 (2024-12-08 ~ 2026-12-08)")
        print(f"=======================================================")
        payload = {
            "strategies": list(candidates.keys()),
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
        for s in candidates.keys():
            m = results.get(s, {}).get("metrics", {})
            ret = m.get("total_return_pct", 0)
            mdd = m.get("max_drawdown_pct", 0)
            trades = m.get("total_trades", 0)
            wr = m.get("win_rate_pct", 0)
            pf = m.get("profit_factor", 0)
            sharpe = m.get("sharpe_ratio", 0)
            pnl = m.get("net_profit", 0)
            comm = m.get("total_commission_usd", 0)
            slip = m.get("total_slippage_usd", 0)
            rows.append({
                "Strategy": s,
                "Net PnL": f"${pnl:,.2f}",
                "Return": f"{ret:.2f}%",
                "MDD": f"{mdd:.2f}%",
                "WinRate": f"{wr:.1f}%",
                "PF": f"{pf:.2f}",
                "Trades": trades,
                "Sharpe": f"{sharpe:.2f}",
                "Friction": f"${comm+slip:,.0f}"
            })
        print(pd.DataFrame(rows).to_string(index=False))

if __name__ == "__main__":
    run_fine_tune()
