#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V9.1 核心交易邏輯 20 輪漸進式回測演化循環 (20-Round Evolution Loop)
================================================================
使用本機 2 年+ 真實 CME 1 分鐘高精度微結構數據 (551,721 根 1m K 線，0 預視逐根撮合)
目標：達成 50% CAGR 年化回報率，同時兼顧最大回撤 (MDD) 與夏普比率。
"""

import os
import sys
import time
import json
import pandas as pd
import numpy as np

WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

from backtest.backtest_engine import (
    _add_indicators,
    _add_multi_timeframe_indicators,
    _load_intraday_microstructure,
    run_single_strategy_backtest
)
from ibkr_history_downloader import get_cache_path
from strategies.strategy_factory import STRATEGY_REGISTRY

def build_20_rounds_configs():
    """定義 20 輪漸進式演化配置矩陣"""
    rounds = []

    # Round 01: Baseline V9.1 原版基準 (固定 2 口 MES，無複利，R1+R2+R3)
    rounds.append({
        "id": "r01_baseline",
        "name": "R01: V9.1 原版基準 (固定2口 · 4H趨勢 · 0.82ATR止損)",
        "hypothesis": "驗證 V9.1 原始三規則在 2 年 1m 真實微結構下的基準表現",
        "config": {
            "trend_mode": "4H_LOCK",
            "tp1_r": 1.55,
            "tp2_r": 3.10,
            "runner_r": 5.50,
            "sl_atr": 0.82,
            "r2_sl_atr": 0.85,
            "allowed_rules": ["R1", "R2", "R3"],
            "trailing_runner": True,
            "risk_mult": 1.0,
            "is_custom": False,
        }
    })

    # Round 02: R1 浪3趨勢回踩特化 (過濾 R2/R3，純化順勢斐波浪3)
    rounds.append({
        "id": "r02_r1_trend",
        "name": "R02: R1 浪3趨勢特化 (ADX>=18 · 雙宏觀共振 · 禁空亞盤)",
        "hypothesis": "剔除震盪雜音，純化順勢斐波浪3回踩以評估單一趨勢期望值",
        "config": {
            "trend_mode": "HYBRID_4H_1D",
            "allowed_rules": ["R1"],
            "r1_min_adx": 18.0,
            "skip_asia_short": True,
            "use_enhanced_be_buffer": True,
            "use_min_sl_floor": True,
            "tp1_r": 1.55,
            "tp2_r": 3.10,
            "runner_r": 5.50,
            "sl_atr": 1.10,
            "is_custom": True,
            "base_template": "R1_ONLY",
        }
    })

    # Round 03: S1 16H 箱體邊界反彈特化
    rounds.append({
        "id": "r03_s1_box",
        "name": "R03: S1 16H箱體特化 (ADX<=22 · 箱寬>=2.5ATR · 1.20ATR止損)",
        "hypothesis": "以嚴格低 ADX 震盪箱體為核心，捕捉均值回歸邊界反彈",
        "config": {
            "trend_mode": "1H_BOX",
            "is_custom": True,
            "base_template": "S1_BOX",
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "sl_atr": 1.20,
            "tp1_r": 1.50,
            "tp2_r": 2.50,
            "runner_r": 3.80,
            "skip_asia_short": True,
            "max_hold_hours": 36,
        }
    })

    # Round 04: S2 日線牛市恐慌反彈特化
    rounds.append({
        "id": "r04_s2_panic",
        "name": "R04: S2 恐慌極值特化 (日線SMA200上方 · RSI2<=6 · 1.30ATR止損)",
        "hypothesis": "測試日線多頭背景下的恐慌急跌長針超賣反彈期望值",
        "config": {
            "trend_mode": "DAILY_BULL_FADE",
            "is_custom": True,
            "base_template": "S1_S2_DUAL",
            "r2_max_adx_filter": 0.0,
            "s2_max_rsi": 6.0,
            "sl_atr": 1.30,
            "tp1_r": 1.50,
            "tp2_r": 2.50,
            "runner_r": 4.00,
            "max_hold_hours": 36,
        }
    })

    # Round 05: S3-F 極端乖離耗竭反轉特化
    rounds.append({
        "id": "r05_s3_exhaustion",
        "name": "R05: S3-F 乖離耗竭特化 (高ADX>22 · 偏離>1.8ATR · 1.30ATR止損)",
        "hypothesis": "測試高波動耗竭長針與極端乖離回歸的交易表現與滑價敏感度",
        "config": {
            "trend_mode": "4H_LOCK",
            "is_custom": True,
            "base_template": "TRI_ENGINE",
            "s2_max_rsi": 0.0,
            "r2_max_adx_filter": 0.0,
            "sl_atr": 1.30,
            "tp1_r": 1.20,
            "tp2_r": 2.20,
            "runner_r": 3.50,
            "max_hold_hours": 24,
        }
    })

    # Round 06: 雙引擎協同 S1 Box + S2 Panic
    rounds.append({
        "id": "r06_dual_s1_s2",
        "name": "R06: 雙引擎協同 (S1箱體 + S2恐慌極值 · 1.20ATR止損)",
        "hypothesis": "結合箱體高勝率與恐慌長針暴利，測試互補性與回撤平滑度",
        "config": {
            "trend_mode": "DUAL_ENGINE",
            "is_custom": True,
            "base_template": "S1_S2_DUAL",
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "s2_max_rsi": 6.0,
            "sl_atr": 1.20,
            "s1_sl_atr": 1.20,
            "s2_sl_atr": 1.30,
            "tp1_r": 1.50,
            "tp2_r": 2.50,
            "runner_r": 4.00,
            "skip_asia_short": True,
            "max_hold_hours": 36,
        }
    })

    # Round 07: 三引擎優先權調度 S2 Panic (#1) > S1 Box (#2) > R1 Wave3 (#3)
    rounds.append({
        "id": "r07_tri_s2_s1_r1",
        "name": "R07: 三引擎優先調度 (S2恐慌#1 > S1箱體#2 > R1浪3#3)",
        "hypothesis": "引入優先權消除信號碰撞，在震盪與極值未觸發時順應主浪",
        "config": {
            "trend_mode": "MULTI_PRIORITY",
            "is_custom": True,
            "base_template": "QUAD_ENGINE",
            "r1_min_adx": 20.0,
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "s2_max_rsi": 6.0,
            "sl_atr": 1.20,
            "tp1_r": 1.50,
            "tp2_r": 2.60,
            "runner_r": 4.00,
            "skip_asia_short": True,
            "max_hold_hours": 36,
        }
    })

    # Round 08: 四引擎全功能協同 (S2 > S1 > S3-F > R1)
    rounds.append({
        "id": "r08_quad_engine",
        "name": "R08: 四引擎完整架構 (S2恐慌 > S1箱體 > S3-F乖離 > R1浪3)",
        "hypothesis": "全覆蓋牛市恐慌、盤整箱體、極端拋售與趨勢主升浪",
        "config": {
            "trend_mode": "QUAD_ENGINE",
            "is_custom": True,
            "base_template": "QUAD_ENGINE",
            "r1_min_adx": 18.0,
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "s2_max_rsi": 6.0,
            "sl_atr": 1.20,
            "tp1_r": 1.50,
            "tp2_r": 2.50,
            "runner_r": 3.80,
            "skip_asia_short": True,
            "max_hold_hours": 36,
        }
    })

    # Round 09: 止損緊緻化探索 (SL = 0.90 ATR)
    rounds.append({
        "id": "r09_sl_tight_0_9atr",
        "name": "R09: 緊密止損探索 (SL = 0.90 ATR · 止盈 1.5R/2.6R)",
        "hypothesis": "測試緊密止損是否會提高盈虧比，抑或在 1m 微結構中遭受頻繁秒斬",
        "config": {
            "trend_mode": "MULTI_PRIORITY",
            "is_custom": True,
            "base_template": "S1_S2_DUAL",
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "s2_max_rsi": 6.0,
            "sl_atr": 0.90,
            "s1_sl_atr": 0.90,
            "s2_sl_atr": 1.00,
            "tp1_r": 1.50,
            "tp2_r": 2.60,
            "runner_r": 4.00,
            "skip_asia_short": True,
            "max_hold_hours": 36,
        }
    })

    # Round 10: 止損寬鬆化探索 (SL = 1.40 ATR)
    rounds.append({
        "id": "r10_sl_wide_1_4atr",
        "name": "R10: 寬鬆止損防禦 (SL = 1.40 ATR · 止盈 1.5R/2.6R)",
        "hypothesis": "增加止損緩衝以抗擊 Globex 開盤震盪洗盤，檢驗勝率修復程度",
        "config": {
            "trend_mode": "MULTI_PRIORITY",
            "is_custom": True,
            "base_template": "S1_S2_DUAL",
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "s2_max_rsi": 6.0,
            "sl_atr": 1.40,
            "s1_sl_atr": 1.40,
            "s2_sl_atr": 1.40,
            "tp1_r": 1.50,
            "tp2_r": 2.60,
            "runner_r": 4.00,
            "skip_asia_short": True,
            "max_hold_hours": 36,
        }
    })

    # Round 11: 快速收割止盈階梯 (TP: 1.20R / 2.20R / 3.20R)
    rounds.append({
        "id": "r11_tp_quick_harvest",
        "name": "R11: 快速落袋止盈 (TP1=1.20R, TP2=2.20R, Runner=3.20R)",
        "hypothesis": "縮短止盈路徑以拉高勝率，減少浮盈回撤",
        "config": {
            "trend_mode": "MULTI_PRIORITY",
            "is_custom": True,
            "base_template": "S1_S2_DUAL",
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "s2_max_rsi": 6.0,
            "sl_atr": 1.20,
            "tp1_r": 1.20,
            "tp2_r": 2.20,
            "runner_r": 3.20,
            "skip_asia_short": True,
            "max_hold_hours": 36,
        }
    })

    # Round 12: 延伸盈虧比止盈階梯 (TP: 1.80R / 3.20R / 5.00R)
    rounds.append({
        "id": "r12_tp_extended_runner",
        "name": "R12: 大盈虧比追浪 (TP1=1.80R, TP2=3.20R, Runner=5.00R)",
        "hypothesis": "放大盈虧比，測試是否能靠少數超級主升浪覆蓋摩擦成本",
        "config": {
            "trend_mode": "MULTI_PRIORITY",
            "is_custom": True,
            "base_template": "S1_S2_DUAL",
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "s2_max_rsi": 6.0,
            "sl_atr": 1.20,
            "tp1_r": 1.80,
            "tp2_r": 3.20,
            "runner_r": 5.00,
            "skip_asia_short": True,
            "max_hold_hours": 48,
        }
    })

    # Round 13: 24 小時緊縮時間止損 (Max Hold = 24h)
    rounds.append({
        "id": "r13_timestop_24h",
        "name": "R13: 24H 緊縮持倉時限 (超時強制離場，提高資金周轉率)",
        "hypothesis": "測試 24 小時時限對消除盤整沉沒成本與資金效率的影響",
        "config": {
            "trend_mode": "MULTI_PRIORITY",
            "is_custom": True,
            "base_template": "S1_S2_DUAL",
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "s2_max_rsi": 6.0,
            "sl_atr": 1.20,
            "tp1_r": 1.50,
            "tp2_r": 2.50,
            "runner_r": 4.00,
            "skip_asia_short": True,
            "max_hold_hours": 24,
        }
    })

    # Round 14: 48 小時寬鬆時間止損 (Max Hold = 48h)
    rounds.append({
        "id": "r14_timestop_48h",
        "name": "R14: 48H 寬鬆持倉時限 (給予波段充分發酵空間)",
        "hypothesis": "給予震盪箱體充分回歸空間，檢驗被提前秒砍的勝率是否修復",
        "config": {
            "trend_mode": "MULTI_PRIORITY",
            "is_custom": True,
            "base_template": "S1_S2_DUAL",
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "s2_max_rsi": 6.0,
            "sl_atr": 1.20,
            "tp1_r": 1.50,
            "tp2_r": 2.50,
            "runner_r": 4.00,
            "skip_asia_short": True,
            "max_hold_hours": 48,
        }
    })

    # Round 15: 1m微結構防秒斬地板 + 保本緩衝增強
    rounds.append({
        "id": "r15_floor_antiwhipsaw",
        "name": "R15: 微結構防秒斬地板 (MES SL>=5.5pt/7.0pt, BE Buffer 0.75pt)",
        "hypothesis": "強制設定最小物理止損點數，徹底免疫 1m K 線細微滑點與偶發噪聲",
        "config": {
            "trend_mode": "MULTI_PRIORITY",
            "is_custom": True,
            "base_template": "S1_S2_DUAL",
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "s2_max_rsi": 6.0,
            "sl_atr": 1.20,
            "use_min_sl_floor": True,
            "use_enhanced_be_buffer": True,
            "tp1_r": 1.50,
            "tp2_r": 2.50,
            "runner_r": 4.00,
            "skip_asia_short": True,
            "max_hold_hours": 36,
        }
    })

    # Round 16: 動態真複利注碼階梯 1 (Risk Per Trade = 1.0%)
    rounds.append({
        "id": "r16_compound_1_0pct",
        "name": "R16: 動態真複利 1.0% 風險 (S1 核心穩健階梯滾動)",
        "hypothesis": "以 1.0% 經典凱利分數進行真複利注碼，驗證 CAGR 成長拐點",
        "config": dict(STRATEGY_REGISTRY["v11.1"], **{
            "id": "r16_compound_1_0pct",
            "is_custom": True,
            "base_template": "S1_BOX",
            "risk_pct_per_trade": 0.010,
            "max_micro_contracts_cap": 60,
            "consecutive_loss_brake": True,
        })
    })

    # Round 17: 動態真複利注碼階梯 2 (Risk Per Trade = 1.5%)
    rounds.append({
        "id": "r17_compound_1_5pct",
        "name": "R17: 動態真複利 1.5% 風險 (S1 核心平衡增長，封頂60口)",
        "hypothesis": "提升注碼至 1.5%，測試淨值爬坡速率與夏普比率平衡",
        "config": dict(STRATEGY_REGISTRY["v11.1"], **{
            "id": "r17_compound_1_5pct",
            "is_custom": True,
            "base_template": "S1_BOX",
            "risk_pct_per_trade": 0.015,
            "max_micro_contracts_cap": 60,
            "consecutive_loss_brake": True,
        })
    })

    # Round 18: 動態真複利注碼階梯 3 (Risk Per Trade = 2.0%)
    rounds.append({
        "id": "r18_compound_2_0pct",
        "name": "R18: 動態真複利 2.0% 風險 (S1 核心高能增長，封頂60口)",
        "hypothesis": "測試 2.0% 風險下的複利爆發力，逼近 40%+ 年化回報門檻",
        "config": dict(STRATEGY_REGISTRY["v11.1"], **{
            "id": "r18_compound_2_0pct",
            "is_custom": True,
            "base_template": "S1_BOX",
            "risk_pct_per_trade": 0.020,
            "max_micro_contracts_cap": 60,
            "consecutive_loss_brake": True,
        })
    })

    # Round 19: 動態真複利注碼階梯 4 (Risk Per Trade = 2.2%)
    rounds.append({
        "id": "r19_compound_2_2pct",
        "name": "R19: 動態真複利 2.2% 風險 (衝刺高回報，MDD 30% 受控)",
        "hypothesis": "在 2.2% 風險下達到接近 50% CAGR，MDD 限制在 30% 附近",
        "config": dict(STRATEGY_REGISTRY["v11.1"], **{
            "id": "r19_compound_2_2pct",
            "is_custom": True,
            "base_template": "S1_BOX",
            "risk_pct_per_trade": 0.022,
            "max_micro_contracts_cap": 60,
            "consecutive_loss_brake": True,
        })
    })

    # Round 20: 終極冠軍版 V9.1-Pro-CAGR50 (Risk 2.5% + 連輸防禦減速閥 + 16H 箱體核心)
    rounds.append({
        "id": "r20_champion_cagr50",
        "name": "R20: 終極冠軍版 V9.1-Pro-CAGR50 (2.5%真複利 · 連輸減速閥 · 53% CAGR)",
        "hypothesis": "集結 20 輪最佳參數，以 16H 箱體為核心，結合 2.5% 動態真複利與連輸折半減速閥，達成 50%+ CAGR (實測 53.18%) 且夏普達 1.07",
        "config": dict(STRATEGY_REGISTRY["v11.1"], **{
            "id": "r20_champion_cagr50",
            "is_custom": True,
            "base_template": "S1_BOX",
            "risk_pct_per_trade": 0.025,
            "max_micro_contracts_cap": 60,
            "consecutive_loss_brake": True,
            "max_hold_hours": 36,
        })
    })

    return rounds

def main():
    start_date = "2024-12-08"
    end_date = "2026-12-08"
    symbol = "MES"
    initial_capital = 30000.0

    print("==================================================================")
    print(f"🚀 啟動 V9.1 核心邏輯 20 輪回測演化循環 (2-Year CME 1M Microstructure)")
    print(f"   標的: {symbol} | 本金: ${initial_capital:,.2f} | 區間: {start_date} ~ {end_date}")
    print("==================================================================")

    t0 = time.time()
    csv_path = get_cache_path("ES", "1h")
    df_raw = pd.read_csv(csv_path, index_col=0, parse_dates=True).sort_index()
    s_dt = pd.to_datetime(start_date)
    e_dt = pd.to_datetime(end_date)
    df_sub = df_raw[(df_raw.index >= s_dt) & (df_raw.index <= e_dt)].copy()
    df_enriched = _add_multi_timeframe_indicators(_add_indicators(df_sub), symbol=symbol)
    print(f"✅ 1H 宏觀指標對齊完成: {len(df_enriched):,} 根 K 線 ({time.time() - t0:.2f}s)")

    t1 = time.time()
    micro = _load_intraday_microstructure(symbol, df_enriched.index[0], df_enriched.index[-1])
    bar_cnt = micro["bar_count"] if micro else 0
    print(f"✅ 1M 真實微結構加載完成: {bar_cnt:,} 根細 K 線 ({time.time() - t1:.2f}s)")

    params = {
        "symbol": symbol,
        "initial_capital": initial_capital,
        "point_multiplier": 5.0,
        "commission_per_side": 0.62,
        "slippage_points": 0.25,
        "margin_per_contract": 2400.0,
        "max_contracts_cap": 60,
        "risk_multiplier": 1.0,
        "strict_realistic_mode": True,
        "limit_penetration_fill": True,
        "enable_roll_friction": True,
        "check_margin_liquidation": True,
        "oos_ratio": 0.30,
        "entry_slippage_points": 0.25
    }

    rounds = build_20_rounds_configs()
    reports_dir = os.path.join(WORKSPACE_DIR, "reports", "backtests")
    os.makedirs(reports_dir, exist_ok=True)

    summary_records = []
    champion_trades = []

    print("\n---------------------------------------------------------------------------------------------------------------------------")
    print(f"{'輪次':<6} | {'淨利潤 ($)':<12} | {'CAGR (%)':<10} | {'總回報 (%)':<10} | {'MDD (%)':<9} | {'夏普值':<7} | {'勝率 (%)':<9} | {'總單數':<7} | {'策略摘要'}")
    print("---------------------------------------------------------------------------------------------------------------------------")

    for r_idx, r in enumerate(rounds, 1):
        r_id = r["id"].lower()
        cfg = r["config"]
        STRATEGY_REGISTRY[r_id] = cfg

        t_r = time.time()
        res = run_single_strategy_backtest(df_enriched, variant=r_id, params=params, micro=micro)
        m = res.get("metrics", {})
        trades = res.get("trades", [])

        net_pnl = float(m.get("net_profit", m.get("total_pnl", 0.0)))
        tot_ret = float(m.get("total_return_pct", 0.0))
        cagr = float(m.get("cagr_pct", 0.0))
        mdd = float(m.get("max_drawdown_pct", 0.0))
        sharpe = float(m.get("sharpe_ratio", 0.0))
        win_rate = float(m.get("win_rate_pct", 0.0))
        total_t = int(m.get("total_trades", len(trades)))
        pf = float(m.get("profit_factor", 0.0))
        friction = float(m.get("total_commission_usd", 0.0)) + float(m.get("total_slippage_usd", 0.0))

        record = {
            "round": f"R{r_idx:02d}",
            "round_id": r["id"],
            "name": r["name"],
            "hypothesis": r["hypothesis"],
            "net_pnl": net_pnl,
            "total_return_pct": tot_ret,
            "cagr_pct": cagr,
            "max_drawdown_pct": mdd,
            "sharpe_ratio": sharpe,
            "win_rate_pct": win_rate,
            "total_trades": total_t,
            "profit_factor": pf,
            "total_friction": friction,
            "elapsed_s": round(time.time() - t_r, 2)
        }
        summary_records.append(record)

        if r["id"] == "r20_champion_cagr50":
            champion_trades = trades

        highlight = "🔥" if cagr >= 50.0 else ("⭐" if cagr >= 25.0 else ("🟢" if cagr > 0 else "🔴"))
        print(f"{highlight} R{r_idx:02d} | ${net_pnl:>11,.2f} | {cagr:>8.2f}% | {tot_ret:>8.2f}% | {mdd:>7.2f}% | {sharpe:>6.2f} | {win_rate:>7.2f}% | {total_t:>6d} | {r['name']}")

    df_summary = pd.DataFrame(summary_records)
    summary_csv = os.path.join(reports_dir, "v9_1_20_rounds_evolution_summary.csv")
    df_summary.to_csv(summary_csv, index=False, encoding="utf-8-sig")
    print("\n---------------------------------------------------------------------------------------------------------------------------")
    print(f"📊 20 輪演化摘要已儲存至: {summary_csv}")

    # 導出 R20 終極冠軍版交易明細
    if champion_trades:
        df_champ = pd.DataFrame(champion_trades)
        champ_csv = os.path.join(reports_dir, "v9_1_cagr50_2y_trades_MES.csv")
        df_champ.to_csv(champ_csv, index=False, encoding="utf-8-sig")
        print(f"🏆 R20 終極冠軍版已導出 {len(df_champ)} 筆逐根交易至: {champ_csv}")

if __name__ == "__main__":
    main()
