#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
深入檢查 V9.1 交易記錄與原始邏輯差異 (修正版)
"""

import os
import pandas as pd
import numpy as np

def run_inspection():
    df = pd.read_csv("reports/backtests/v9_1_2y_trades_MES.csv")
    print(f"Total MES Trades: {len(df)}")
    
    # 轉換時間
    df["entry_time"] = pd.to_datetime(df["entry_time"])
    df["exit_time"] = pd.to_datetime(df["exit_time"])
    df["duration_h"] = (df["exit_time"] - df["entry_time"]).dt.total_seconds() / 3600.0
    df["sl_dist_pts"] = (df["entry_price"] - df["sl_price"]).abs()
    
    print("\n=== 1. 各規則分佈與盈虧 ===")
    for rule, g in df.groupby("rule_type"):
        wins = g[g["pnl"] > 0]
        wr = len(wins) / len(g) * 100
        total_pnl = g["pnl"].sum()
        total_comm = g["commission"].sum()
        avg_pnl = g["pnl"].mean()
        avg_sl = g["sl_dist_pts"].mean()
        print(f"[{rule}] 總筆數: {len(g)} (佔比 {len(g)/len(df)*100:.1f}%), 勝率: {wr:.1f}%, 總淨利: ${total_pnl:,.2f}, 平均每筆: ${avg_pnl:.2f}, 平均止損: {avg_sl:.2f}pt, 佣金磨損: ${total_comm:,.2f}")
    
    print("\n=== 2. 多空方向與表現 ===")
    for direction, g in df.groupby("direction"):
        wins = g[g["pnl"] > 0]
        wr = len(wins) / len(g) * 100
        total_pnl = g["pnl"].sum()
        print(f"[{direction}] 筆數: {len(g)}, 勝率: {wr:.1f}%, 總淨利: ${total_pnl:,.2f}")
        for rule, rg in g.groupby("rule_type"):
            r_wr = (rg["pnl"] > 0).mean() * 100
            print(f"    - {rule}: 筆數 {len(rg)}, 勝率 {r_wr:.1f}%, 淨利: ${rg['pnl'].sum():,.2f}")
            
    print("\n=== 3. 出場原因統計 ===")
    for reason, g in df.groupby("exit_reason"):
        total_pnl = g["pnl"].sum()
        print(f"[{reason}] 筆數: {len(g)} (佔比 {len(g)/len(df)*100:.1f}%), 淨利: ${total_pnl:,.2f}, 平均持倉: {g['duration_h'].mean():.1f}小時")
        
    print("\n=== 4. 交易時段統計 ===")
    for sess, g in df.groupby("session"):
        wins = g[g["pnl"] > 0]
        wr = len(wins) / len(g) * 100
        print(f"[{sess}] 筆數: {len(g)}, 勝率: {wr:.1f}%, 淨利: ${g['pnl'].sum():,.2f}")
        short_g = g[g["direction"] == "SHORT"]
        if not short_g.empty:
            print(f"    -> 空單: {len(short_g)} 筆, 勝率: {(short_g['pnl']>0).mean()*100:.1f}%, 淨利: ${short_g['pnl'].sum():,.2f}")

    print("\n=== 5. 止損深度與持倉時間分析 ===")
    sl_trades = df[df["exit_reason"].str.contains("止損", na=False)]
    print(f"所有觸發止損的筆數: {len(sl_trades)} (佔總筆數 {len(sl_trades)/len(df)*100:.1f}%)")
    quick_sl = sl_trades[sl_trades["duration_h"] <= 1.0]
    quick_sl_2h = sl_trades[sl_trades["duration_h"] <= 2.0]
    print(f"  - 1 小時內秒損筆數: {len(quick_sl)} 筆 (佔所有止損的 {len(quick_sl)/len(sl_trades)*100:.1f}%)")
    print(f"  - 2 小時內被止損筆數: {len(quick_sl_2h)} 筆 (佔所有止損的 {len(quick_sl_2h)/len(sl_trades)*100:.1f}%)")
    print(f"  - 止損單平均持倉時間: {sl_trades['duration_h'].mean():.2f} 小時")
    print(f"  - 止損點數統計: 最小值 {sl_trades['sl_dist_pts'].min():.2f}pt, 平均 {sl_trades['sl_dist_pts'].mean():.2f}pt, 最大值 {sl_trades['sl_dist_pts'].max():.2f}pt")

    print("\n=== 6. 倉位口數分佈 (Tranche 執行狀況) ===")
    for c, g in df.groupby("contracts"):
        print(f"合約口數 {c} 口: {len(g)} 筆 (佔比 {len(g)/len(df)*100:.1f}%), 勝率: {(g['pnl']>0).mean()*100:.1f}%, 總淨利: ${g['pnl'].sum():,.2f}")

if __name__ == "__main__":
    run_inspection()
