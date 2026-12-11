#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
import pandas as pd
from pathlib import Path

THIS_DIR = Path(__file__).resolve().parent
PROJECT_DIR = THIS_DIR.parent
sys.path.insert(0, str(PROJECT_DIR))

from tools.test_timeframes import run_timeframe_backtest, summarize_result

def main():
    experiments = [
        # --- 5M Benchmarks ---
        ("5M: Core [22-01], Ext=1.8, TP=Base, 6H (Opt 1 Baseline)", {
            "timeframe_min": 5, "active_hours_et": [22, 23, 0, 1], "min_sl_pts": 4.5, "ema20_ext_atr": 1.8,
            "tp_r_levels": [1.2, 2.2, 3.2], "time_stop_hours": 6.0
        }),
        ("5M: Core [22-01], Ext=1.8, MinSL=3.5, TP=Std, 6H (Opt 1A Recom)", {
            "timeframe_min": 5, "active_hours_et": [22, 23, 0, 1], "min_sl_pts": 3.5, "ema20_ext_atr": 1.8,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 6.0
        }),

        # --- 15M Timeframe Tests ---
        ("15M: Asian [22-01], Ext=1.8, TP=Std, 6H", {
            "timeframe_min": 15, "active_hours_et": [22, 23, 0, 1], "min_sl_pts": 4.5, "ema20_ext_atr": 1.8,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 6.0
        }),
        ("15M: Asian [22-01], Ext=1.5, TP=Std, 6H", {
            "timeframe_min": 15, "active_hours_et": [22, 23, 0, 1], "min_sl_pts": 4.5, "ema20_ext_atr": 1.5,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 6.0
        }),
        ("15M: Asian [22-01], Ext=1.2, TP=Std, 6H", {
            "timeframe_min": 15, "active_hours_et": [22, 23, 0, 1], "min_sl_pts": 4.5, "ema20_ext_atr": 1.2,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 6.0
        }),
        ("15M: Asian+21 [21-01], Ext=1.5, TP=Std, 6H", {
            "timeframe_min": 15, "active_hours_et": [21, 22, 23, 0, 1], "min_sl_pts": 4.5, "ema20_ext_atr": 1.5,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 6.0
        }),
        ("15M: Extended [21-03], Ext=1.5, TP=Std, 8H", {
            "timeframe_min": 15, "active_hours_et": [21, 22, 23, 0, 1, 2, 3], "min_sl_pts": 4.5, "ema20_ext_atr": 1.5,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 8.0
        }),
        ("15M: All Hours (0-23), Ext=1.8, TP=Std, 6H", {
            "timeframe_min": 15, "active_hours_et": list(range(24)), "min_sl_pts": 4.5, "ema20_ext_atr": 1.8,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 6.0
        }),
        ("15M: All Hours (0-23), Ext=1.5, TP=Std, 8H", {
            "timeframe_min": 15, "active_hours_et": list(range(24)), "min_sl_pts": 4.5, "ema20_ext_atr": 1.5,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 8.0
        }),
        ("15M: All Hours (0-23), Ext=1.2, TP=Std, 8H", {
            "timeframe_min": 15, "active_hours_et": list(range(24)), "min_sl_pts": 4.5, "ema20_ext_atr": 1.2,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 8.0
        }),

        # --- 1H Timeframe Tests ---
        ("1H: Asian [22-01], Ext=1.8, TP=Std, 12H", {
            "timeframe_min": 60, "active_hours_et": [22, 23, 0, 1], "min_sl_pts": 4.5, "ema20_ext_atr": 1.8,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 12.0
        }),
        ("1H: Asian [22-01], Ext=1.5, TP=Std, 12H", {
            "timeframe_min": 60, "active_hours_et": [22, 23, 0, 1], "min_sl_pts": 4.5, "ema20_ext_atr": 1.5,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 12.0
        }),
        ("1H: Asian [22-01], Ext=1.2, TP=Std, 12H", {
            "timeframe_min": 60, "active_hours_et": [22, 23, 0, 1], "min_sl_pts": 4.5, "ema20_ext_atr": 1.2,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 12.0
        }),
        ("1H: Extended [21-04], Ext=1.5, TP=Std, 24H", {
            "timeframe_min": 60, "active_hours_et": [21, 22, 23, 0, 1, 2, 3, 4], "min_sl_pts": 4.5, "ema20_ext_atr": 1.5,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 24.0
        }),
        ("1H: All Hours (0-23), Ext=1.8, TP=Std, 24H", {
            "timeframe_min": 60, "active_hours_et": list(range(24)), "min_sl_pts": 4.5, "ema20_ext_atr": 1.8,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 24.0
        }),
        ("1H: All Hours (0-23), Ext=1.5, TP=Std, 24H", {
            "timeframe_min": 60, "active_hours_et": list(range(24)), "min_sl_pts": 4.5, "ema20_ext_atr": 1.5,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 24.0
        }),
        ("1H: All Hours (0-23), Ext=1.2, TP=Std, 24H", {
            "timeframe_min": 60, "active_hours_et": list(range(24)), "min_sl_pts": 4.5, "ema20_ext_atr": 1.2,
            "tp_r_levels": [1.0, 2.0, 3.0], "time_stop_hours": 24.0
        }),
        ("1H: All Hours (0-23), Ext=1.5, TP=Base, 48H", {
            "timeframe_min": 60, "active_hours_et": list(range(24)), "min_sl_pts": 4.5, "ema20_ext_atr": 1.5,
            "tp_r_levels": [1.2, 2.2, 3.2], "time_stop_hours": 48.0
        }),
    ]

    results = []
    print(f"Running timeframe comparative test ({len(experiments)} scenarios)...")
    for i, (label, kwargs) in enumerate(experiments, 1):
        print(f"[{i}/{len(experiments)}] Running: {label}...")
        res = run_timeframe_backtest(**kwargs)
        sum_dict = summarize_result(label, res)
        results.append(sum_dict)

    df = pd.DataFrame(results)
    print("\n============================== TIMEFRAME COMPARISON RESULTS (5M vs 15M vs 1H) ==============================")
    print(df.to_string(index=False))
    df.to_csv("reports/backtests/engine_a_timeframe_comparison.csv", index=False)
    print("\nSaved report to reports/backtests/engine_a_timeframe_comparison.csv")

if __name__ == "__main__":
    main()
