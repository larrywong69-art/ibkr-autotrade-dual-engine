#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
import json
import itertools
from pathlib import Path
import pandas as pd
import numpy as np

THIS_DIR = Path(__file__).resolve().parent
PROJECT_DIR = THIS_DIR.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from tools.backtest_engine_a_standalone import run_engine_a_backtest

def run_grid():
    with open("new_strategy_staging/VM 運行版/v16_0_dual_config.json") as f:
        base_cfg = json.load(f)

    # Base active hours: Option 1 [22, 23, 0, 1], and test including 21
    hour_sets = [
        ("Opt1 [22,23,0,1]", [22, 23, 0, 1]),
        ("Opt1+21 [21,22,23,0,1]", [21, 22, 23, 0, 1]),
    ]

    # Parameters to test
    ext_list = [1.2, 1.4, 1.5, 1.6, 1.8]
    adx_min_list = [16.0, 18.0, 20.0, 22.0]
    ac_max_list = [-0.02, 0.0]
    min_sl_list = [3.5, 4.5]
    tp_sets = [
        ("Base [1.2, 2.2, 3.2]", [1.2, 2.2, 3.2]),
        ("Tight [1.0, 1.8, 2.5]", [1.0, 1.8, 2.5]),
        ("Quick [0.8, 1.5, 2.2]", [0.8, 1.5, 2.2]),
    ]

    results = []
    
    # We first test each parameter independently against Option 1 baseline
    # Baseline:
    # active_hours: [22, 23, 0, 1]
    # ema20_ext_atr: 1.8
    # adx_min: 22.0
    # ac_max: -0.02
    # min_sl_pts: 4.5
    # tp_r_levels: [1.2, 2.2, 3.2]

    test_configs = []

    # 1. Baseline Opt 1
    test_configs.append(("0. Baseline Opt 1", {}))

    # 2. Test active hours with ET 21 (Asian open)
    test_configs.append(("1. Add ET 21 (Asian Open)", {"active_hours_et": [21, 22, 23, 0, 1]}))

    # 3. Test ema20_ext_atr (lower extension = more trades)
    for ext in [1.2, 1.4, 1.5, 1.6]:
        test_configs.append((f"2. Ext={ext} ATR", {"ema20_ext_atr": ext}))

    # 4. Test adx_min (in Asian hours, ADX is lower)
    for adx in [16.0, 18.0, 20.0]:
        test_configs.append((f"3. ADX_min={adx}", {"adx_min": adx}))

    # 5. Test min_sl_pts (Asian ATR is lower)
    for msl in [3.0, 3.5, 4.0]:
        test_configs.append((f"4. Min_SL={msl}pt", {"min_sl_pts": msl}))

    # 6. Test TP ladder
    for tp_label, tp in tp_sets[1:]:
        test_configs.append((f"5. TP={tp_label}", {"tp_r_levels": tp}))

    # 7. Test Combinations (Higher Frequency + Asian Hours)
    # Combo A: Ext=1.5, ADX_min=18.0
    test_configs.append(("Combo A: Ext=1.5, ADX_min=18", {"ema20_ext_atr": 1.5, "adx_min": 18.0}))
    # Combo B: Ext=1.5, ADX_min=18, Min_SL=3.5
    test_configs.append(("Combo B: Ext=1.5, ADX_min=18, MinSL=3.5", {"ema20_ext_atr": 1.5, "adx_min": 18.0, "min_sl_pts": 3.5}))
    # Combo C: Ext=1.4, ADX_min=18, TP Quick
    test_configs.append(("Combo C: Ext=1.4, ADX_min=18, TP Quick", {"ema20_ext_atr": 1.4, "adx_min": 18.0, "tp_r_levels": [0.8, 1.5, 2.2]}))
    # Combo D: Ext=1.5, ADX_min=18, TP Tight
    test_configs.append(("Combo D: Ext=1.5, ADX_min=18, TP Tight", {"ema20_ext_atr": 1.5, "adx_min": 18.0, "tp_r_levels": [1.0, 1.8, 2.5]}))
    # Combo E: Ext=1.4, ADX_min=16, MinSL=3.5
    test_configs.append(("Combo E: Ext=1.4, ADX_min=16, MinSL=3.5", {"ema20_ext_atr": 1.4, "adx_min": 16.0, "min_sl_pts": 3.5}))
    # Combo F: Hours [21..1], Ext=1.5, ADX_min=18
    test_configs.append(("Combo F: [21..1], Ext=1.5, ADX_min=18", {"active_hours_et": [21, 22, 23, 0, 1], "ema20_ext_atr": 1.5, "adx_min": 18.0}))

    for label, overrides in test_configs:
        cfg = json.loads(json.dumps(base_cfg))
        # Default to Opt 1 hours
        cfg["engine_a_v1525"]["active_hours_et"] = [22, 23, 0, 1]
        for k, v in overrides.items():
            cfg["engine_a_v1525"][k] = v

        tmp_path = "/tmp/test_grid_cfg.json"
        with open(tmp_path, "w") as f:
            json.dump(cfg, f)

        res = run_engine_a_backtest(config_path=tmp_path)
        trades = pd.DataFrame(res["trades"])
        if len(trades) == 0:
            continue

        wins = trades[trades["pnl"] > 0]
        losses = trades[trades["pnl"] < 0]
        be = trades[trades["pnl"] == 0]
        win_rate = len(wins) / len(trades) * 100
        gp = wins["pnl"].sum()
        gl = abs(losses["pnl"].sum())
        pf = gp / gl if gl > 0 else 999.0
        net_pnl = trades["pnl"].sum()
        
        # Max drawdown
        eq_curve = [res["initial_equity"]]
        for p in trades["pnl"]:
            eq_curve.append(eq_curve[-1] + p)
        eq_s = pd.Series(eq_curve)
        peak = eq_s.cummax()
        mdd = ((peak - eq_s) / peak).max() * 100

        # Annualized return
        years = 2.23
        final_eq = res["final_equity"]
        cagr = ((final_eq / 30000.0) ** (1.0 / years) - 1.0) * 100
        trades_per_year = round(len(trades) / years, 1)

        results.append({
            "Label": label,
            "Trades": len(trades),
            "Trades/Yr": trades_per_year,
            "WinRate": round(win_rate, 1),
            "PF": round(pf, 2),
            "NetPnL": round(net_pnl, 2),
            "FinalEq": round(final_eq, 2),
            "CAGR%": round(cagr, 2),
            "MDD%": round(mdd, 2),
        })

    df_res = pd.DataFrame(results)
    df_sorted = df_res.sort_values(by="NetPnL", ascending=False)
    print("\n============================== PARAMETER EXPLORATION RESULTS ==============================")
    print(df_sorted.to_string(index=False))

    df_sorted.to_csv("reports/backtests/engine_a_param_exploration.csv", index=False)
    print("\nSaved to reports/backtests/engine_a_param_exploration.csv")

if __name__ == "__main__":
    run_grid()
