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

def main():
    with open("new_strategy_staging/VM 運行版/v16_0_dual_config.json") as f:
        base_cfg = json.load(f)

    hour_configs = [
        ("Core [22-01]", [22, 23, 0, 1]),
        ("Core+21 [21-01]", [21, 22, 23, 0, 1]),
    ]

    min_sl_vals = [3.5, 3.8, 4.0, 4.5]
    ext_vals = [1.6, 1.7, 1.8]
    tp_configs = [
        ("TP_Base [1.2,2.2,3.2]", [1.2, 2.2, 3.2]),
        ("TP_Tight [1.0,1.8,2.5]", [1.0, 1.8, 2.5]),
        ("TP_Quick [0.8,1.5,2.2]", [0.8, 1.5, 2.2]),
        ("TP_Std [1.0,2.0,3.0]", [1.0, 2.0, 3.0]),
    ]

    results = []
    
    total_runs = len(hour_configs) * len(min_sl_vals) * len(ext_vals) * len(tp_configs)
    print(f"Starting targeted grid test: {total_runs} combinations...")

    count = 0
    for (h_name, hours), min_sl, ext, (tp_name, tp_r) in itertools.product(
        hour_configs, min_sl_vals, ext_vals, tp_configs
    ):
        count += 1
        cfg = json.loads(json.dumps(base_cfg))
        cfg["engine_a_v1525"]["active_hours_et"] = hours
        cfg["engine_a_v1525"]["min_sl_pts"] = min_sl
        cfg["engine_a_v1525"]["ema20_ext_atr"] = ext
        cfg["engine_a_v1525"]["tp_r_levels"] = tp_r

        tmp_path = f"/tmp/fine_tune_{count}.json"
        with open(tmp_path, "w") as f:
            json.dump(cfg, f)

        res = run_engine_a_backtest(config_path=tmp_path)
        trades = pd.DataFrame(res["trades"])
        if len(trades) == 0:
            continue

        wins = trades[trades["pnl"] > 0]
        losses = trades[trades["pnl"] < 0]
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

        years = 2.23
        final_eq = res["final_equity"]
        cagr = ((final_eq / 30000.0) ** (1.0 / years) - 1.0) * 100
        trades_per_year = round(len(trades) / years, 1)

        results.append({
            "Hours": h_name,
            "MinSL": min_sl,
            "Ext": ext,
            "TP": tp_name,
            "Trades": len(trades),
            "Trades/Yr": trades_per_year,
            "WinRate": round(win_rate, 1),
            "PF": round(pf, 2),
            "NetPnL": round(net_pnl, 2),
            "CAGR%": round(cagr, 2),
            "MDD%": round(mdd, 2),
            "Score": round(net_pnl / (mdd + 1e-4), 1),  # PnL / MDD ratio
        })

    df = pd.DataFrame(results)
    df_sorted = df.sort_values(by="NetPnL", ascending=False)
    print("\n============================== TOP 25 PERFORMING PARAMETER COMBINATIONS ==============================")
    print(df_sorted.head(25).to_string(index=False))

    df_high_freq = df[df["Trades/Yr"] >= 15.0].sort_values(by="NetPnL", ascending=False)
    print("\n============================== TOP HIGH FREQUENCY (>= 15 Trades/Yr) ==============================")
    print(df_high_freq.head(20).to_string(index=False))

    df_sorted.to_csv("reports/backtests/engine_a_fine_tuned_grid.csv", index=False)
    print("\nSaved full results to reports/backtests/engine_a_fine_tuned_grid.csv")

if __name__ == "__main__":
    main()
