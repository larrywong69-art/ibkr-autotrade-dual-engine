#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
from pathlib import Path

THIS_DIR = Path(__file__).resolve().parent
PROJECT_DIR = THIS_DIR.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from tools.backtest_engine_a_standalone import run_engine_a_backtest
import pandas as pd
import numpy as np

def main():
    res = run_engine_a_backtest()
    trades = pd.DataFrame(res['trades'])
    print("=== TRADES SUMMARY ===")
    print("Total trades:", len(trades))
    if len(trades) == 0:
        return

    trades['entry_ts_utc'] = pd.to_datetime(trades['entry_ts'], utc=True)
    trades['exit_ts_utc'] = pd.to_datetime(trades['exit_ts'], utc=True)
    trades['entry_ts_et'] = trades['entry_ts_utc'].dt.tz_convert('America/New_York')
    trades['exit_ts_et'] = trades['exit_ts_utc'].dt.tz_convert('America/New_York')
    trades['year'] = trades['entry_ts_et'].dt.year
    trades['hour_et'] = trades['entry_ts_et'].dt.hour
    
    wins = trades[trades['pnl'] > 0]
    losses = trades[trades['pnl'] < 0]
    be = trades[trades['pnl'] == 0]
    
    win_rate = len(wins) / len(trades) * 100
    gross_profit = wins['pnl'].sum()
    gross_loss = abs(losses['pnl'].sum())
    pf = gross_profit / gross_loss if gross_loss > 0 else float('inf')
    net_pnl = trades['pnl'].sum()
    
    print(f"Win Rate: {win_rate:.2f}% ({len(wins)} wins, {len(losses)} losses, {len(be)} be)")
    print(f"Gross Profit: ${gross_profit:,.2f}")
    print(f"Gross Loss:   ${gross_loss:,.2f}")
    print(f"Profit Factor: {pf:.2f}")
    print(f"Net PnL:       ${net_pnl:,.2f}")
    print(f"Average PnL:   ${trades['pnl'].mean():,.2f}")
    print(f"Average Win:   ${wins['pnl'].mean():,.2f}")
    print(f"Average Loss:  ${losses['pnl'].mean():,.2f}")
    print(f"Payoff Ratio (Avg Win / Avg Loss): {wins['pnl'].mean() / abs(losses['pnl'].mean()):.2f}")
    
    # Calculate drawdown curve
    equity_curve = [res['initial_equity']]
    for p in trades['pnl']:
        equity_curve.append(equity_curve[-1] + p)
    eq_series = pd.Series(equity_curve)
    peak = eq_series.cummax()
    dd = (peak - eq_series) / peak
    max_dd = dd.max() * 100
    print(f"Max Drawdown: {max_dd:.2f}%")
    
    print("\n=== PERFORMANCE BY EXIT REASON ===")
    grp_reason = trades.groupby('reason').agg(
        count=('pnl', 'count'),
        sum_pnl=('pnl', 'sum'),
        mean_pnl=('pnl', 'mean'),
        win_rate=('pnl', lambda x: round((x > 0).mean() * 100, 1))
    )
    print(grp_reason.to_string())
    
    print("\n=== PERFORMANCE BY DIRECTION (SIDE: 1=LONG, -1=SHORT) ===")
    grp_side = trades.groupby('side').agg(
        count=('pnl', 'count'),
        sum_pnl=('pnl', 'sum'),
        mean_pnl=('pnl', 'mean'),
        win_rate=('pnl', lambda x: round((x > 0).mean() * 100, 1)),
        avg_holding_min=('holding_mins', 'mean')
    )
    print(grp_side.to_string())
    
    print("\n=== PERFORMANCE BY YEAR ===")
    grp_year = trades.groupby('year').agg(
        count=('pnl', 'count'),
        sum_pnl=('pnl', 'sum'),
        mean_pnl=('pnl', 'mean'),
        win_rate=('pnl', lambda x: round((x > 0).mean() * 100, 1))
    )
    print(grp_year.to_string())

    print("\n=== PERFORMANCE BY HOUR (ET) ===")
    grp_hr = trades.groupby('hour_et').agg(
        count=('pnl', 'count'),
        sum_pnl=('pnl', 'sum'),
        mean_pnl=('pnl', 'mean'),
        win_rate=('pnl', lambda x: round((x > 0).mean() * 100, 1))
    )
    print(grp_hr.to_string())

    print("\n=== DETAILED OUTCOME CLASSIFICATION ===")
    full_sl = trades[(trades['reason'] == 'SL') & (trades['pnl'] < -50)]
    be_sl = trades[(trades['reason'] == 'SL') & (trades['pnl'].between(-50, 50))]
    tp_trail_sl = trades[(trades['reason'] == 'SL') & (trades['pnl'] > 50)]
    tp_complete = trades[trades['reason'].str.startswith('TP')]

    print(f"1. Full SL Hit (Big Loss): {len(full_sl)} trades ({len(full_sl)/len(trades)*100:.1f}%), Sum PnL: ${full_sl['pnl'].sum():,.2f}")
    print(f"2. BE / Scratch Stopped Out: {len(be_sl)} trades ({len(be_sl)/len(trades)*100:.1f}%), Sum PnL: ${be_sl['pnl'].sum():,.2f}")
    print(f"3. TP1 Hit then Trailed Out (Net Profit): {len(tp_trail_sl)} trades ({len(tp_trail_sl)/len(trades)*100:.1f}%), Sum PnL: ${tp_trail_sl['pnl'].sum():,.2f}")
    print(f"4. TP Full Target Hit: {len(tp_complete)} trades ({len(tp_complete)/len(trades)*100:.1f}%), Sum PnL: ${tp_complete['pnl'].sum():,.2f}")

    # Export trade details to csv for audit
    trades.to_csv("reports/backtests/engine_a_2y_trades.csv", index=False)
    print("\nTrade log exported to reports/backtests/engine_a_2y_trades.csv")

if __name__ == "__main__":
    main()
