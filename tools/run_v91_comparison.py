#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V9.1 vs V9.1-Enhanced vs V9.1-Defensive 兩年完整對比回測與數據導出
"""

import os
import sys
import json
import pandas as pd

WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

from backtest.backtest_engine import run_multi_strategy_backtest_api

def main():
    start_date = "2024-12-08"
    end_date = "2026-12-08"
    strategies = ["v9.1", "v9.1-enhanced", "v9.1-defensive"]
    symbols = ["MES", "MNQ"]
    reports_dir = os.path.join(WORKSPACE_DIR, "reports", "backtests")
    os.makedirs(reports_dir, exist_ok=True)

    summary_records = []

    for sym in symbols:
        print(f"\n==========================================")
        print(f"運行 {sym} 2 年回測 ({start_date} ~ {end_date})")
        print(f"==========================================")
        payload = {
            "strategies": strategies,
            "start_date": start_date,
            "end_date": end_date,
            "symbol": sym,
            "initial_capital": 30000.0,
            "timeframe": "1h",
            "data_source": "AUTO",
            "strict_realistic_mode": True
        }
        res = run_multi_strategy_backtest_api(payload)
        strat_dict = res.get("results", {})

        for s_id in strategies:
            data = strat_dict.get(s_id, {})
            metrics = data.get("metrics", {})
            trades = data.get("trades", [])
            df_trades = pd.DataFrame(trades)

            # Export trades CSV
            safe_id = s_id.replace(".", "_").replace("-", "_")
            csv_path = os.path.join(reports_dir, f"{safe_id}_2y_trades_{sym}.csv")
            if not df_trades.empty:
                df_trades.to_csv(csv_path, index=False, encoding="utf-8-sig")
                print(f"[{sym}] {s_id}: 導出 {len(df_trades)} 筆交易至 {csv_path}")

            rec = {
                "symbol": sym,
                "strategy_id": s_id,
                "total_trades": metrics.get("total_trades", len(trades)),
                "win_rate_pct": metrics.get("win_rate_pct", 0.0),
                "net_pnl": metrics.get("total_pnl", 0.0),
                "total_return_pct": metrics.get("total_return_pct", 0.0),
                "sharpe_ratio": metrics.get("sharpe_ratio", 0.0),
                "max_drawdown_pct": metrics.get("max_drawdown_pct", 0.0),
                "profit_factor": metrics.get("profit_factor", 0.0),
                "total_friction": metrics.get("total_commission_and_slippage", 0.0),
                "csv_path": csv_path
            }
            summary_records.append(rec)
            print(f"  -> PnL: ${rec['net_pnl']:,.2f} ({rec['total_return_pct']:.2f}%), WinRate: {rec['win_rate_pct']}%, Sharpe: {rec['sharpe_ratio']:.2f}, MDD: {rec['max_drawdown_pct']:.2f}%, Friction: ${rec['total_friction']:,.2f}")

    df_sum = pd.DataFrame(summary_records)
    sum_csv = os.path.join(reports_dir, "v9_1_comparison_2y_summary.csv")
    df_sum.to_csv(sum_csv, index=False, encoding="utf-8-sig")
    print(f"\n綜合對比已儲存至: {sum_csv}")
    print(df_sum.to_string(index=False))

if __name__ == "__main__":
    main()
