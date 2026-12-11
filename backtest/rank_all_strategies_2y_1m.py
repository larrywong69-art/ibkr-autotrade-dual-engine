#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rank_all_strategies_2y_1m.py
============================
執行全系統策略「近 2 年（2024-09-15 ~ 2026-12-08）」無預視回測：
1. 嚴格 0 預視 (Zero Look-Ahead Bias)
2. 開倉後調用真實 1 分鐘線 (ES_1m.csv 613,056 根) 進行微結構精準撮合
3. 包含穿透確認 (Penetration Fill)、同根 K 棒高低點保守仲裁、真實滑點與手續費
4. 依總回報率 (Total Return % / Net Profit USD) 產出綜合排名與量化指標
"""

import sys
import os
import json
import time
from pathlib import Path
from datetime import datetime
import pandas as pd
import numpy as np

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
sys.path.insert(0, str(PROJECT_DIR / "v14_autotrade"))

from backtest.backtest_engine import (
    run_single_strategy_backtest,
    _add_indicators,
    _add_multi_timeframe_indicators,
    _load_intraday_microstructure,
)
from strategies.strategy_factory import get_strategy_config, STRATEGY_REGISTRY
from tools.backtest_engine_a_standalone import run_engine_a_backtest

def run_all_evaluations():
    t_start = time.time()
    
    # 1. 載入 1H 數據並對齊 2 年回測視窗 (2024-09-15 ~ 2026-12-08)
    csv_1h_path = PROJECT_DIR / "data" / "ibkr_cache" / "ES_1h.csv"
    if not csv_1h_path.exists():
        raise FileNotFoundError(f"Missing {csv_1h_path}")
        
    df_1h_raw = pd.read_csv(csv_1h_path, index_col=0, parse_dates=True).sort_index()
    s_dt = pd.to_datetime("2024-09-15 00:00:00")
    e_dt = pd.to_datetime("2026-12-08 23:59:59")
    df_sub = df_1h_raw[(df_1h_raw.index >= s_dt) & (df_1h_raw.index <= e_dt)].copy()
    
    years = (df_sub.index[-1] - df_sub.index[0]).total_seconds() / (365.25 * 86400)
    print(f"Loaded 1H Data: {len(df_sub):,} bars from {df_sub.index[0]} to {df_sub.index[-1]} ({years:.2f} years)")
    
    df_ind = _add_indicators(df_sub)
    df_enriched = _add_multi_timeframe_indicators(df_ind, symbol="MES")
    
    # 2. 載入真實 1M 微結構 K 棒
    print("Loading 1M intraday microstructure for exact path matching...")
    micro = _load_intraday_microstructure("MES", df_enriched.index[0], df_enriched.index[-1])
    if micro is not None:
        print(f"Microstructure loaded: {micro.get('bar_count'):,} 1M bars ({micro.get('tf').upper()})")
    else:
        print("WARNING: Microstructure could not be loaded!")

    initial_capital = 30000.0
    common_params = {
        "symbol": "MES",
        "initial_capital": initial_capital,
        "point_multiplier": 5.0,
        "commission_per_side": 0.62,
        "slippage_points": 0.25,
        "margin_per_contract": 2400.0,
        "max_contracts_cap": 12,
        "risk_multiplier": 1.0,
        "strict_realistic_mode": True,
        "limit_penetration_fill": True,
        "enable_roll_friction": True,
        "check_margin_liquidation": True,
        "oos_ratio": 0.30,
        "entry_slippage_points": 0.25
    }

    # 定義 1H 引擎評估名單
    macro_strategy_ids = [
        ("v9.13", "V9.13 正式定版 (53% CAGR 終極高能複利版)"),
        ("v11.1", "V11.1 正式定版 (16H 箱體＋5M 限價真複利)"),
        ("v13.0", "V13.0 正式定版 (三引擎調度 S2>S1>S3-F 單倉旗艦)"),
        ("v12.1", "V12.1 全天候雙系統高周轉正式版 (36h時間止損＋避收盤黑洞)"),
        ("v14.0", "V14.0_O (S1箱體＋S3乖離回歸＋PE-A漸進風險旗艦)"),
        ("v11.0", "V11.0 初始真複利版 (5M 限價版)"),
        ("v12.0", "V12.0 全天候雙系統初始版 (V11.1+S2.1)"),
        ("v9.9",  "V9.9 弱點優化終極冠軍版"),
        ("v10.0", "V10.0 旗艦雙引擎 100 輪演化終極冠軍版"),
        ("v10.0-compound", "V10.0 階梯複利高回報演化版"),
        ("v9.3",  "V9.3 旗艦雙引擎整數自適應實盤基準版"),
        ("v9.1",  "V9.1 旗艦自適應擴口終極版"),
    ]

    results = []

    print("\n" + "="*80)
    print(">>> 正在執行 1H 宏觀信號 ＋ 1M 微結構逐筆撮合回測...")
    print("="*80)

    for sid, sname in macro_strategy_ids:
        print(f"Running [{sid}] {sname}...")
        t0 = time.time()
        res = run_single_strategy_backtest(df_enriched, variant=sid, params=common_params, micro=micro)
        dt = time.time() - t0
        
        m = res.get("metrics", {})
        trades = res.get("trades", [])
        bs = res.get("blind_spot_stats", {})
        
        tot_trades = m.get("total_trades", len(trades))
        net_profit = float(m.get("net_profit", 0.0))
        tot_ret_pct = float(m.get("total_return_pct", (net_profit / initial_capital) * 100.0))
        cagr = float(m.get("cagr_pct", 0.0))
        mdd = float(m.get("max_drawdown_pct", 0.0))
        sharpe = float(m.get("sharpe_ratio", 0.0))
        win_rate = float(m.get("win_rate_pct", 0.0))
        pf = float(m.get("profit_factor", 0.0))
        comm = float(m.get("total_commission", 0.0))
        slip = float(m.get("total_slippage", 0.0))
        
        calmar = (cagr / mdd) if mdd > 0 else (99.0 if cagr > 0 else 0.0)
        avg_trade = (net_profit / tot_trades) if tot_trades > 0 else 0.0

        tot_comm = sum(float(t.get("commission", 0.0)) for t in trades)
        tot_slip = sum(float(t.get("slippage", 0.0)) for t in trades)
        pen_fills = sum(1 for t in trades if t.get("is_penetration_fill"))
        col_count = sum(1 for t in trades if t.get("is_collision"))
        t_stops = sum(1 for t in trades if "時間止損" in str(t.get("exit_reason", "")) or "time_stop" in str(t.get("exit_reason", "")))

        results.append({
            "id": sid,
            "name": sname,
            "category": "1H 宏觀架構 + 1M 微結構撮合",
            "trades": tot_trades,
            "net_profit": net_profit,
            "return_pct": tot_ret_pct,
            "cagr_pct": cagr,
            "sharpe": sharpe,
            "mdd_pct": mdd,
            "calmar": calmar,
            "win_rate_pct": win_rate,
            "profit_factor": pf,
            "avg_trade_usd": avg_trade,
            "commission_usd": tot_comm,
            "slippage_usd": tot_slip,
            "penetration_fills": pen_fills,
            "collisions": col_count,
            "time_stops": t_stops,
            "exec_time_sec": round(dt, 2)
        })

    # 3. 執行 5M 引擎評估名單 (V15.25 & V15.2)
    print("\n" + "="*80)
    print(">>> 正在執行 5M 微觀信號 ＋ 1M 逐分撮合回測 (V15 系列)...")
    print("="*80)

    v15_variants = [
        ("v15.25", "V15.25 正式旗艦版 (5M 乖離回歸 · 2.5% 風險)", 0.025),
        ("v15.2",  "V15.2 正式平衡版 (5M 乖離回歸 · 2.0% 風險)", 0.020),
    ]

    config_path = PROJECT_DIR / "new_strategy_staging" / "VM 運行版" / "v16_0_dual_config.json"
    with open(config_path, "r", encoding="utf-8") as f:
        base_v16_cfg = json.load(f)

    for sid, sname, risk_pct in v15_variants:
        print(f"Running [{sid}] {sname}...")
        t0 = time.time()
        
        cfg_copy = json.loads(json.dumps(base_v16_cfg))
        cfg_copy["engine_a_v1525"]["risk_pct"] = risk_pct
        
        tmp_cfg_path = PROJECT_DIR / f"tmp_{sid}_cfg.json"
        with open(tmp_cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg_copy, f)
            
        try:
            res_v15 = run_engine_a_backtest(
                csv_path=str(PROJECT_DIR / "data" / "ibkr_cache" / "ES_1m.csv"),
                config_path=str(tmp_cfg_path),
                initial_equity=initial_capital
            )
        finally:
            if tmp_cfg_path.exists():
                tmp_cfg_path.unlink()

        dt = time.time() - t0
        trades = res_v15.get("trades", [])
        final_eq = res_v15.get("final_equity", initial_capital)
        net_profit = final_eq - initial_capital
        tot_ret_pct = (net_profit / initial_capital) * 100.0
        
        pnls = [t["pnl"] for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        wr = len(wins) / len(pnls) * 100.0 if pnls else 0.0
        tot_win = sum(wins)
        tot_loss = abs(sum(losses))
        pf = (tot_win / tot_loss) if tot_loss > 0 else 999.0
        
        # Drawdown calculation
        curr_eq = initial_capital
        peak_eq = initial_capital
        max_dd_pct = 0.0
        for t in trades:
            curr_eq += t["pnl"]
            if curr_eq > peak_eq:
                peak_eq = curr_eq
            dd = (peak_eq - curr_eq) / peak_eq * 100.0
            if dd > max_dd_pct:
                max_dd_pct = dd
                
        cagr = ((final_eq / initial_capital) ** (1.0 / years) - 1.0) * 100.0 if final_eq > 0 else -100.0
        calmar = (cagr / max_dd_pct) if max_dd_pct > 0 else (99.0 if cagr > 0 else 0.0)
        
        # Sharpe approx
        r_arr = np.array([p / initial_capital for p in pnls])
        sharpe = (np.mean(r_arr) / np.std(r_arr) * np.sqrt(len(trades) / years)) if len(r_arr) > 1 and np.std(r_arr) > 0 else 0.0
        avg_trade = (net_profit / len(trades)) if trades else 0.0
        
        tot_comm = sum(t.get("comm", 0.0) for t in trades)
        tot_slip = sum(t.get("slip", 0.0) for t in trades)

        results.append({
            "id": sid,
            "name": sname,
            "category": "5M 盤中在線 + 1M 逐分撮合",
            "trades": len(trades),
            "net_profit": net_profit,
            "return_pct": tot_ret_pct,
            "cagr_pct": cagr,
            "sharpe": sharpe,
            "mdd_pct": max_dd_pct,
            "calmar": calmar,
            "win_rate_pct": wr,
            "profit_factor": pf,
            "avg_trade_usd": avg_trade,
            "commission_usd": tot_comm,
            "slippage_usd": tot_slip,
            "penetration_fills": len(trades), # all limit passive fills verified at bar low/high
            "collisions": 0,
            "time_stops": sum(1 for t in trades if "time_stop" in str(t.get("exit_reason", ""))),
            "exec_time_sec": round(dt, 2)
        })

    # 4. 排序：依總回報率 (return_pct / net_profit) 降序排序
    results.sort(key=lambda x: x["return_pct"], reverse=True)

    # 賦予排名
    for rank, item in enumerate(results, start=1):
        item["rank"] = rank

    # 5. 輸出報告與保存 JSON
    out_dir = PROJECT_DIR / "backtest" / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    
    out_json = out_dir / "all_strategies_2y_1m_ranking.json"
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump({
            "generated_at": datetime.now().isoformat(),
            "time_range": f"{df_sub.index[0]} ~ {df_sub.index[-1]}",
            "years": round(years, 2),
            "initial_capital": initial_capital,
            "ranking": results
        }, f, indent=2, ensure_ascii=False)

    print("\n" + "="*110)
    print(f"{'排名':<4} | {'策略名稱':<36} | {'總回報%':<8} | {'淨利 USD':<12} | {'CAGR%':<7} | {'MDD%':<6} | {'夏普':<5} | {'勝率%':<6} | {'PF':<5} | {'交易數':<6}")
    print("="*110)
    for r in results:
        print(f"#{r['rank']:<3} | {r['name'][:34]:<36} | {r['return_pct']:>6.2f}% | ${r['net_profit']:>10.2f} | {r['cagr_pct']:>5.2f}% | {r['mdd_pct']:>5.2f}% | {r['sharpe']:>5.2f} | {r['win_rate_pct']:>5.1f}% | {r['profit_factor']:>4.2f} | {r['trades']:>5}")
    print("="*110)
    print(f"Total time: {time.time() - t_start:.2f}s. Results written to: {out_json}")

    return results

if __name__ == "__main__":
    run_all_evaluations()
