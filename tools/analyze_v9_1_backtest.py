#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V9.1 策略兩年回測與逐筆深度分析工具
=====================================
回測區間：2024-12-08 至 2026-12-08 (共 2 年真實 CME 微結構數據)
標的：MES (標普微型期貨) & MNQ (那斯達克微型期貨)
模式：嚴格實盤撮合 (Strict Realistic Mode, 0 預視, 0 順向加點作弊)
"""

import os
import sys
import json
from datetime import datetime
import pandas as pd
import numpy as np

WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

from backtest.backtest_engine import run_multi_strategy_backtest_api

def run_v91_analysis():
    start_date = "2024-12-08"
    end_date = "2026-12-08"
    
    print(f"==================================================")
    print(f"啟動 V9.1 兩年嚴格回測 ({start_date} ~ {end_date})")
    print(f"==================================================")
    
    symbols = ["MES", "MNQ"]
    results_dict = {}
    
    for sym in symbols:
        print(f"\n[1] 正在運行 {sym} 兩年回測...")
        payload = {
            "strategies": ["v9.1"],
            "start_date": start_date,
            "end_date": end_date,
            "symbol": sym,
            "initial_capital": 30000.0,
            "timeframe": "1h",
            "data_source": "AUTO",
            "strict_realistic_mode": True
        }
        res = run_multi_strategy_backtest_api(payload)
        strat_res = res.get("results", {}).get("v9.1", {})
        metrics = strat_res.get("metrics", {})
        trades = strat_res.get("trades", [])
        
        # 轉換為 DataFrame 進行逐筆分析
        df_trades = pd.DataFrame(trades)
        
        # 儲存 CSV
        csv_path = os.path.join(WORKSPACE_DIR, "reports", "backtests", f"v9_1_2y_trades_{sym}.csv")
        os.makedirs(os.path.dirname(csv_path), exist_ok=True)
        if not df_trades.empty:
            df_trades.to_csv(csv_path, index=False, encoding="utf-8-sig")
            print(f"  -> 已導出 {len(df_trades)} 筆交易記錄至: {csv_path}")
        
        # 執行統計分析
        analysis = analyze_trades(df_trades, metrics, sym)
        results_dict[sym] = {
            "metrics": metrics,
            "analysis": analysis,
            "csv_path": csv_path
        }
    
    # 輸出分析總結 JSON
    summary_path = os.path.join(WORKSPACE_DIR, "reports", "backtests", "v9_1_2y_analysis_summary.json")
    with open(summary_path, "w", encoding="utf-8") as f:
        # 處理無法序列化的物件
        json.dump(results_dict, f, ensure_ascii=False, indent=2, default=str)
    print(f"\n[2] 綜合分析報告已儲存至: {summary_path}")
    
    return results_dict

def analyze_trades(df: pd.DataFrame, metrics: dict, symbol: str) -> dict:
    if df.empty:
        return {"total_trades": 0}
    
    # 日期時間處理
    df["entry_time"] = pd.to_datetime(df["entry_time"])
    df["exit_time"] = pd.to_datetime(df["exit_time"])
    df["holding_hours"] = (df["exit_time"] - df["entry_time"]).dt.total_seconds() / 3600.0
    df["year_month"] = df["entry_time"].dt.to_period("M").astype(str)
    df["year"] = df["entry_time"].dt.year
    df["is_win"] = df["pnl"] > 0
    df["is_loss"] = df["pnl"] < 0
    
    # 1. 規則分佈分析 (R1, R2, R3)
    rule_stats = {}
    for r, group in df.groupby("rule_type"):
        wins = group[group["pnl"] > 0]
        losses = group[group["pnl"] < 0]
        tot = len(group)
        w_cnt = len(wins)
        wr = (w_cnt / tot * 100) if tot > 0 else 0
        tot_pnl = group["pnl"].sum()
        win_sum = wins["pnl"].sum()
        loss_sum = abs(losses["pnl"].sum())
        pf = (win_sum / loss_sum) if loss_sum > 0 else (99.0 if win_sum > 0 else 0.0)
        rule_stats[r] = {
            "count": tot,
            "win_count": w_cnt,
            "loss_count": len(losses),
            "win_rate_pct": round(wr, 2),
            "total_pnl": round(tot_pnl, 2),
            "avg_pnl": round(tot_pnl / tot, 2) if tot > 0 else 0,
            "profit_factor": round(pf, 2),
            "avg_holding_hours": round(group["holding_hours"].mean(), 1)
        }
    
    # 2. 方向分析 (LONG vs SHORT)
    dir_stats = {}
    for d, group in df.groupby("direction"):
        wins = group[group["pnl"] > 0]
        losses = group[group["pnl"] < 0]
        tot = len(group)
        w_cnt = len(wins)
        wr = (w_cnt / tot * 100) if tot > 0 else 0
        tot_pnl = group["pnl"].sum()
        win_sum = wins["pnl"].sum()
        loss_sum = abs(losses["pnl"].sum())
        pf = (win_sum / loss_sum) if loss_sum > 0 else (99.0 if win_sum > 0 else 0.0)
        dir_stats[d] = {
            "count": tot,
            "win_count": w_cnt,
            "loss_count": len(losses),
            "win_rate_pct": round(wr, 2),
            "total_pnl": round(tot_pnl, 2),
            "avg_pnl": round(tot_pnl / tot, 2) if tot > 0 else 0,
            "profit_factor": round(pf, 2)
        }
        
    # 3. 時段分析 (Session)
    session_stats = {}
    for s, group in df.groupby("session"):
        wins = group[group["pnl"] > 0]
        losses = group[group["pnl"] < 0]
        tot = len(group)
        w_cnt = len(wins)
        wr = (w_cnt / tot * 100) if tot > 0 else 0
        tot_pnl = group["pnl"].sum()
        win_sum = wins["pnl"].sum()
        loss_sum = abs(losses["pnl"].sum())
        pf = (win_sum / loss_sum) if loss_sum > 0 else (99.0 if win_sum > 0 else 0.0)
        session_stats[s] = {
            "count": tot,
            "win_count": w_cnt,
            "loss_count": len(losses),
            "win_rate_pct": round(wr, 2),
            "total_pnl": round(tot_pnl, 2),
            "avg_pnl": round(tot_pnl / tot, 2) if tot > 0 else 0,
            "profit_factor": round(pf, 2)
        }
        
    # 4. 出場原因統計 (Exit Reason)
    exit_stats = {}
    for er, group in df.groupby("exit_reason"):
        tot = len(group)
        tot_pnl = group["pnl"].sum()
        exit_stats[er] = {
            "count": tot,
            "pct": round(tot / len(df) * 100, 2),
            "total_pnl": round(tot_pnl, 2),
            "avg_pnl": round(tot_pnl / tot, 2) if tot > 0 else 0
        }
        
    # 5. 月度損益 (Monthly PnL)
    monthly_stats = {}
    for ym, group in df.groupby("year_month"):
        wins = group[group["pnl"] > 0]
        tot = len(group)
        monthly_stats[ym] = {
            "trades": tot,
            "win_rate_pct": round(len(wins) / tot * 100, 2) if tot > 0 else 0,
            "pnl": round(group["pnl"].sum(), 2)
        }
        
    # 6. 極端交易 (Top 5 Wins & Top 5 Losses)
    top_wins = df.sort_values(by="pnl", ascending=False).head(5)[
        ["trade_id", "entry_time", "direction", "rule_type", "entry_price", "exit_price", "points", "pnl", "exit_reason", "holding_hours"]
    ].to_dict(orient="records")
    
    top_losses = df.sort_values(by="pnl", ascending=True).head(5)[
        ["trade_id", "entry_time", "direction", "rule_type", "entry_price", "exit_price", "points", "pnl", "exit_reason", "holding_hours"]
    ].to_dict(orient="records")
    
    return {
        "symbol": symbol,
        "total_trades": len(df),
        "rule_stats": rule_stats,
        "dir_stats": dir_stats,
        "session_stats": session_stats,
        "exit_stats": exit_stats,
        "monthly_stats": monthly_stats,
        "top_wins": top_wins,
        "top_losses": top_losses
    }

if __name__ == "__main__":
    run_v91_analysis()
