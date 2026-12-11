#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoTrade 量化策略工廠 (Strategy Factory & Registry)
===================================================
管理最新確認之核心策略版本：
0. V12.1: 全天候雙系統高周轉正式版 (V12.1-D) — 36h時間止損＋避收盤黑洞 (CAGR 70.1% / MDD 8.5% 旗艦冠軍)
1. V12.0: 全天候雙系統正式版 — V11.1 (16H 箱體) ＋ S2.1 (恐慌極值反彈) (CAGR 65.8% 旗艦冠軍)
2. V11.0: 正式定版 — 高能真複利＋5M 原價限價版 (CAGR 57.3% 旗艦冠軍)
3. V9.3: 旗艦雙引擎整數自適應實盤基準版 (Baseline Benchmark)
4. V9.9: 弱點優化終極冠軍版 (Live Takeover Champion, 50輪定向演化, 接管實盤)
5. V10.0: 旗艦雙引擎 100 輪演化終極冠軍版 (Grand Champion)
6. V10.0-Compound: 100 輪演化階梯複利高回報版 (Compound Growth Champion)
"""

import os
import json
import re
from typing import Dict, Any, List, Optional

STRATEGY_STORE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "strategy_store.json")
BUILTIN_ORDERED_KEYS = ["v9.13", "v11.1", "v13.0", "v12.1", "v15.2", "v9.1-pro-cagr50", "v9.1-enhanced", "v9.1-defensive", "v9.1"]

V15_25_CONFIG = {
    "id": "v15.25",
    "version": "15.25.0-OFFICIAL",
    "name": "V15.25 正式旗艦版 — 5M 乖離回歸 (2.5% 高回報增長版)",
    "color": "#8b5cf6",
    "stage": "👑 V15.25 正式實盤 (5M S3_EXT_FADE · 2.5% 風險 · CAGR 46.1%)",
    "description": "2024-2026 CME 實證：5M 乖離回歸 (S3_EXT_FADE) ＋ 活躍時段 (ET 22–08) ＋ SL≥4.5pt ＋ 1-Tick 限價 ＋ BE@+0.7R ＋ TP 1.2/2.2/3.2R ＋ 6h 時限 (CAGR 46.06%, MDD 12.18%, PF 1.64)",
    "trend_mode": "4H_LOCK",
    "tp1_r": 1.20,
    "tp2_r": 2.20,
    "runner_r": 3.20,
    "sl_atr": 1.00,
    "min_sl_pts": 4.5,
    "r2_max_adx_filter": 22.0,
    "min_box_width_atr": 2.5,
    "allowed_rules": ["S3_EXT_FADE"],
    "trailing_runner": True,
    "edge_mult": 0.0,
    "risk_pct_per_trade": 0.025,
    "max_micro_contracts_cap": 60,
    "auto_upgrade_to_full_contract": True,
    "full_contract_ratio": 10,
    "full_contract_symbol": "ES",
    "active_hours_et": [22, 23, 0, 1, 2, 3, 4, 5, 6, 7, 8],
    "skip_et_hours": [9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21],
    "max_hold_hours": 6.0,
    "tp1_reduce_sl_r": 0.05,
    "be_trigger_r": 0.70,
    "be_offset_pts": 0.25,
}

V15_2_CONFIG = {
    "id": "v15.2",
    "version": "15.2.0-OFFICIAL",
    "name": "V15.2 正式平衡版 — 5M 乖離回歸 (2.0% 低回撤均衡版)",
    "color": "#6366f1",
    "stage": "🛡️ V15.2 影子/實盤 (5M S3_EXT_FADE · 2.0% 風險 · MDD 9.8%)",
    "description": "2024-2026 CME 實證：5M 乖離回歸 ＋ 2.0% 穩健風險 ＋ 活躍時段 (ET 22–08) ＋ SL≥4.5pt ＋ 1-Tick 限價 ＋ BE@+0.7R ＋ TP 1.2/2.2/3.2R ＋ 6h 時限 (CAGR 36.11%, MDD 9.78%, PF 1.61)",
    "trend_mode": "4H_LOCK",
    "tp1_r": 1.20,
    "tp2_r": 2.20,
    "runner_r": 3.20,
    "sl_atr": 1.00,
    "min_sl_pts": 4.5,
    "r2_max_adx_filter": 22.0,
    "min_box_width_atr": 2.5,
    "allowed_rules": ["S3_EXT_FADE"],
    "trailing_runner": True,
    "edge_mult": 0.0,
    "risk_pct_per_trade": 0.020,
    "max_micro_contracts_cap": 60,
    "auto_upgrade_to_full_contract": True,
    "full_contract_ratio": 10,
    "full_contract_symbol": "ES",
    "active_hours_et": [22, 23, 0, 1, 2, 3, 4, 5, 6, 7, 8],
    "skip_et_hours": [9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21],
    "max_hold_hours": 6.0,
    "tp1_reduce_sl_r": 0.05,
    "be_trigger_r": 0.70,
    "be_offset_pts": 0.25,
}

V14_0_CONFIG = {
    "id": "v14.0",
    "version": "14.0-O-v4-PE",
    "name": "V14.0_O — S1箱體＋S3乖離回歸＋PE-A漸進風險旗艦版",
    "color": "#a855f7",
    "stage": "🚀 V14.0_O 實盤 (PE-A 漸進風險 0.35x/0.65x/1.00x ＋ 6h時限)",
    "description": "最新 V14 引擎：S1 16H箱體反彈 ＋ S3 均值回歸 (自相關 AC<=-0.01 + 日線牛熊過濾) ＋ PE-A 三階漸進曝險風控 (0.35x -> 0.65x -> 1.00x) ＋ TP 1.4/2.4/3.5R ＋ 6h 時間止損 ＋ 避 ET 16-20 黑洞",
    "trend_mode": "4H_LOCK",
    "tp1_r": 1.40,
    "tp2_r": 2.40,
    "runner_r": 3.50,
    "sl_atr": 1.00,
    "min_sl_pts": 3.0,
    "r2_max_adx_filter": 22.0,
    "min_box_width_atr": 2.5,
    "allowed_rules": ["S1_BOX_REV", "S3_EXT_FADE"],
    "trailing_runner": True,
    "edge_mult": 0.0,
    "risk_pct_per_trade": 0.005,
    "max_micro_contracts_cap": 60,
    "auto_upgrade_to_full_contract": True,
    "full_contract_ratio": 10,
    "full_contract_symbol": "ES",
    "skip_et_hours": [16, 17, 18, 19, 20],
    "max_hold_hours": 6.0,
    "tp1_reduce_sl_r": -0.20,
}

V13_0_CONFIG = {
    "id": "v13.0",
    "version": "13.0-OFFICIAL (V13.0-2A)",
    "name": "V13.0 正式定版 — 三引擎優先權調度 (S2>S1>S3-F) 單倉旗艦版",
    "color": "#06b6d4",
    "stage": "👑 V13.0 正式定版 (三引擎 S2+S1+S3-F ＋ 60口硬鎖 ＋ CAGR 72.5%)",
    "description": "10年 5M 實證：V12.1 雙系統 ＋ 新增 S3-F (高 ADX>22 趨勢衰竭與乖離回歸) 填補高波動空窗 ＋ 1.5/2.8/4.0R ＋ 36h 時間止損 ＋ 避 ET 16-19 黑洞 (CAGR 72.46%, MDD 7.45%, Sharpe 4.35)",
    "trend_mode": "4H_LOCK",
    "tp1_r": 1.50,
    "tp2_r": 2.80,
    "runner_r": 4.00,
    "sl_atr": 1.20,
    "s1_sl_atr": 1.20,
    "s2_sl_atr": 1.30,
    "s3_sl_atr": 1.30,
    "min_sl_pct": 0.0025,
    "r2_max_adx_filter": 22.0,
    "min_box_width_atr": 2.5,
    "allowed_rules": ["S2_PANIC", "S1_BOX", "S3F_EXH", "S3F_EXT"],
    "trailing_runner": True,
    "edge_mult": 0.0,
    "risk_pct_per_trade": 0.01,
    "max_micro_contracts_cap": 60,
    "auto_upgrade_to_full_contract": True,
    "full_contract_ratio": 10,
    "full_contract_symbol": "ES",
    "skip_et_hours": [16, 17, 18, 19],
    "max_hold_hours": 36.0,
    "skip_asia_short": True,
    "delay_breakeven_to_tp2": True,
    "tp1_reduce_sl_r": -0.20,
    "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
    "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
    "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
}

try:
    from strategies.v12_1 import CONFIG as V12_1_CONFIG
except ImportError:
    try:
        from v12_1 import CONFIG as V12_1_CONFIG
    except ImportError:
        try:
            from strategies.defense_champion_v12_1.strategy import CONFIG as V12_1_CONFIG
        except ImportError:
            V12_1_CONFIG = {
                "id": "v12.1",
                "version": "12.1-OFFICIAL",
                "name": "V12.1 全天候雙系統高周轉正式版 (V12.1-D) — 36h時間止損＋避收盤黑洞 (CAGR 70.1% / MDD 8.5% 旗艦冠軍)",
                "color": "#10b981",
                "stage": "👑 V12.1 正式定版 (高周轉 1.5R/2.8R/4.0R ＋ 36h 時間止損 ＋ 避 ET 16-19 黑洞)",
                "description": "雙系統獨立訊號 (V11.1 16H 箱體 + S2.1 日線牛市恐慌反彈) + 5M 原價限價 (300s 撤單) + 高周轉 1.5R/2.8R/4.0R + 36h 時間止損 + 避 ET 16-19 黑洞 + 8%/12% 減速閥",
                "trend_mode": "4H_LOCK",
                "tp1_r": 1.50,
                "tp2_r": 2.80,
                "runner_r": 4.00,
                "sl_atr": 1.20,
                "s1_sl_atr": 1.20,
                "s2_sl_atr": 1.30,
                "min_sl_pct": 0.0025,
                "r2_max_adx_filter": 22.0,
                "min_box_width_atr": 2.5,
                "allowed_rules": ["S1_V11_1_BOX", "S2_S2_1_PANIC", "R2"],
                "trailing_runner": True,
                "edge_mult": 0.0,
                "risk_pct_per_trade": 0.01,
                "max_micro_contracts_cap": 60,
                "auto_upgrade_to_full_contract": True,
                "full_contract_ratio": 10,
                "full_contract_symbol": "ES",
                "skip_et_hours": [16, 17, 18, 19],
                "max_hold_hours": 36.0,
                "skip_asia_short": True,
                "delay_breakeven_to_tp2": True,
                "tp1_reduce_sl_r": -0.20,
                "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
                "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
                "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
            }

try:
    from strategies.v12_0 import CONFIG as V12_CONFIG
except ImportError:
    try:
        from v12_0 import CONFIG as V12_CONFIG
    except ImportError:
        try:
            from strategies.defense_champion_v12_0.strategy import CONFIG as V12_CONFIG
        except ImportError:
            V12_CONFIG = {
                "id": "v12.0",
                "version": "12.0-OFFICIAL",
                "name": "V12.0 全天候雙系統正式版 — V11.1 (16H 箱體) ＋ S2.1 (恐慌極值反彈) (CAGR 65.8% 旗艦冠軍)",
                "color": "#10b981",
                "stage": "👑 V12.0 正式定版 (全天候雙系統＋5M 原價限價＋真複利)",
                "description": "雙系統獨立訊號 (V11.1 16H 箱體 + S2.1 日線牛市恐慌反彈) + 共享真複利資金池 (1.0%+1.0%/1.2%+1.0%, 封頂 60 口/滿 10 口轉 ES) + 5M 原價限價入場 (300s 逾時撤單) + 8%/12% 回撤減速閥",
                "trend_mode": "4H_LOCK",
                "tp1_r": 1.50,
                "tp2_r": 3.00,
                "runner_r": 5.50,
                "sl_atr": 1.20,
                "s1_sl_atr": 1.20,
                "s2_sl_atr": 1.30,
                "min_sl_pct": 0.0025,
                "r2_max_adx_filter": 22.0,
                "min_box_width_atr": 2.5,
                "allowed_rules": ["S1_V11_1_BOX", "S2_S2_1_PANIC", "R2"],
                "trailing_runner": True,
                "edge_mult": 0.0,
                "risk_pct_per_trade": 0.01,
                "max_micro_contracts_cap": 60,
                "auto_upgrade_to_full_contract": True,
                "full_contract_ratio": 10,
                "full_contract_symbol": "ES",
                "skip_asia_short": True,
                "delay_breakeven_to_tp2": True,
                "tp1_reduce_sl_r": -0.20,
                "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
                "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
                "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
            }

try:
    from strategies.v11_1 import CONFIG as V11_1_CONFIG
except ImportError:
    try:
        from v11_1 import CONFIG as V11_1_CONFIG
    except ImportError:
        V11_1_CONFIG = {
            "id": "v11.1",
            "version": "11.1-OFFICIAL",
            "name": "V11.1 正式定版 — 16H 箱體＋5M 限價真複利版 (CAGR 59.7% / MDD 7.8% 旗艦冠軍)",
            "color": "#3b82f6",
            "stage": "👑 V11.1 正式定版 (16H 箱體＋5M 限價＋真複利)",
            "description": "10年 1H+5M 撮合驗證冠軍：純 16H 箱體反彈 (ADX<=22, Box>=2.5×ATR, Edge 0.10) + 1.2% 風險真複利 (封頂 60 口/滿 10 口轉 ES) + 5M 原價限價入場 (300s 逾時撤單) + TP1縮損至-0.20R + 8%/12% 回撤減速閥",
            "trend_mode": "4H_LOCK",
            "tp1_r": 1.50,
            "tp2_r": 3.00,
            "runner_r": 5.50,
            "sl_atr": 1.20,
            "r2_sl_atr": 1.20,
            "min_sl_pct": 0.0025,
            "r2_max_adx_filter": 22.0,
            "min_box_width_atr": 2.5,
            "r2_box_lookback": 16,
            "r2_edge_atr_buffer": 0.10,
            "allowed_rules": ["R2"],
            "drop_r1": True,
            "trailing_runner": True,
            "edge_mult": 0.0,
            "risk_pct_per_trade": 0.012,
            "max_micro_contracts_cap": 60,
            "auto_upgrade_to_full_contract": True,
            "full_contract_ratio": 10,
            "full_contract_symbol": "ES",
            "skip_asia_short": True,
            "delay_breakeven_to_tp2": True,
            "tp1_reduce_sl_r": -0.20,
            "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
            "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
            "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
        }

try:
    from strategies.v11_0 import CONFIG as V11_CONFIG
except ImportError:
    try:
        from v11_0 import CONFIG as V11_CONFIG
    except ImportError:
        try:
            from strategies.defense_champion_v11_0.strategy import CONFIG as V11_CONFIG
        except ImportError:
            V11_CONFIG = {
                "id": "v11.0",
                "version": "11.0-OFFICIAL",
                "name": "V11.0 正式定版 — 高能真複利＋5M 原價限價版 (CAGR 57.3% 旗艦冠軍)",
                "color": "#8b5cf6",
                "stage": "👑 V11.0 正式定版 (5M 原價限價＋真複利)",
                "description": "純 R2 箱體反彈 (ADX<=22, Box>=2.5×ATR) + 1.2% 風險真複利 (封頂 60 口/滿 10 口轉 ES) + 5M 原價限價入場 (300s 逾時撤單) + 8%/12% 回撤減速閥",
                "trend_mode": "4H_LOCK",
                "tp1_r": 1.50,
                "tp2_r": 3.00,
                "runner_r": 5.50,
                "sl_atr": 1.20,
                "r2_sl_atr": 1.20,
                "r2_max_adx_filter": 22.0,
                "min_box_width_atr": 2.5,
                "allowed_rules": ["R2"],
                "drop_r1": True,
                "trailing_runner": True,
                "edge_mult": 0.0,
                "risk_pct_per_trade": 0.012,
                "max_micro_contracts_cap": 60,
                "auto_upgrade_to_full_contract": True,
                "full_contract_ratio": 10,
                "full_contract_symbol": "ES",
                "skip_asia_short": True,
                "delay_breakeven_to_tp2": True,
                "tp1_reduce_sl_r": -0.35,
                "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
                "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
                "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
            }

try:
    from strategies.v9_9 import CONFIG as V99_CONFIG
except ImportError:
    try:
        from v9_9 import CONFIG as V99_CONFIG
    except ImportError:
        V99_CONFIG = {
            "id": "v9.9",
            "name": "V9.9 弱點優化終極冠軍版 (CAGR 27% 旗艦雙引擎)",
            "color": "#f59e0b",
            "stage": "👑 終極優化冠軍版 (V9.9)",
            "description": "10年真實數據 50 輪弱點定向演化冠軍：動態階梯複利 (每$10k增1口/封頂8口) + 引擎強化 (R2 權重 1.25x / Runner 5.5R) + R1 趨勢過濾 (ADX>=22) + 亞盤避空 + 雙倍滑價保本",
            "trend_mode": "4H_LOCK",
            "tp1_r": 1.50,
            "tp2_r": 3.00,
            "runner_r": 5.50,
            "sl_atr": 0.80,
            "r2_sl_atr": 0.82,
            "r1_min_adx": 22.0,
            "r2_max_adx_filter": 30.0,
            "allowed_rules": ["R1", "R2"],
            "trailing_runner": True,
            "edge_mult": 0.0,
            "legacy_edge_mult": 0.46,
            "risk_mult": 1.15,
            "is_integer_lot_mode": True,
            "compounding_mode": True,
            "base_lots": 2,
            "equity_per_lot": 10000.0,
            "max_contracts_per_order": 8,
            "r2_lot_scale": 1.25,
            "skip_asia_short": True,
            "asia_lot_discount": 0.40,
            "consec_loss_reset_min_pnl_usd": 30.0,
            "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
            "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
            "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
        }

try:
    from strategies.v10_0 import CONFIG as V10_CONFIG, CONFIG_COMPOUND as V10_COMPOUND_CONFIG
except ImportError:
    try:
        from v10_0 import CONFIG as V10_CONFIG, CONFIG_COMPOUND as V10_COMPOUND_CONFIG
    except ImportError:
        V10_CONFIG = dict(V99_CONFIG)
        V10_CONFIG.update({"id": "v10.0", "name": "V10.0 旗艦雙引擎 100 輪演化終極冠軍版 (Grand Champion)"})
        V10_COMPOUND_CONFIG = dict(V10_CONFIG)
        V10_COMPOUND_CONFIG.update({"id": "v10.0-compound", "name": "V10.0 階梯複利高回報演化版"})

# 核心策略配置庫：僅保留最新確認之核心版本
STRATEGY_REGISTRY: Dict[str, Dict[str, Any]] = {
    # V15.25 / V15.2 5M S3 乖離回歸旗艦版
    "v15.25": V15_25_CONFIG,
    "v15_25": V15_25_CONFIG,
    "v15.25-official": V15_25_CONFIG,
    "v15": V15_25_CONFIG,
    "v15.0": V15_25_CONFIG,
    "v15_0": V15_25_CONFIG,
    "v15.2": V15_2_CONFIG,
    "v15_2": V15_2_CONFIG,
    "v15.2-official": V15_2_CONFIG,

    # V14.0_O 5M S1+S3 + PE-A 漸進風險旗艦版
    "v14.0": V14_0_CONFIG,
    "v14_0": V14_0_CONFIG,
    "v14.0_o": V14_0_CONFIG,
    "v14_0_o": V14_0_CONFIG,

    # V13.0 正式定版 (三引擎優先權調度 S2 > S1 > S3-F)
    "v13.0": V13_0_CONFIG,
    "v13_0": V13_0_CONFIG,
    "v13.0_official": V13_0_CONFIG,
    "v13_0_official": V13_0_CONFIG,
    "v13.0-official": V13_0_CONFIG,

    # 0. V12.1 全天候雙系統高周轉正式版 (Official Production Champion V12.1-D)
    "v12.1": V12_1_CONFIG,
    "v12_1": V12_1_CONFIG,
    "v12.1_official": V12_1_CONFIG,
    "v12_1_official": V12_1_CONFIG,
    "v12.1-official": V12_1_CONFIG,
    "v12.1-d": V12_1_CONFIG,
    "v12_1_d": V12_1_CONFIG,

    # 1. V12.0 全天候雙系統正式版 (Official Production Champion)
    "v12.0": V12_CONFIG,
    "v12_0": V12_CONFIG,
    "v12.0_official": V12_CONFIG,
    "v12_0_official": V12_CONFIG,
    "v12.0-official": V12_CONFIG,

    # 2. V11.1 正式定版 (Official Production Champion)
    "v11.1": V11_1_CONFIG,
    "v11_1": V11_1_CONFIG,
    "v11.1_official": V11_1_CONFIG,
    "v11_1_official": V11_1_CONFIG,
    "v11.1-official": V11_1_CONFIG,

    # 3. V11.0 正式定版 (Official Production Champion)
    "v11.0": V11_CONFIG,
    "v11_0": V11_CONFIG,
    "v11.0_official": V11_CONFIG,
    "v11_0_official": V11_CONFIG,
    "v11.0-official": V11_CONFIG,

    # 1. 實盤基準對照組 (Baseline)
    "v9.3": {
        "id": "v9.3",
        "name": "V9.3 旗艦雙引擎整數自適應實盤版 (Master Hybrid Live)",
        "color": "#e11d48",
        "stage": "📌 實盤基準對照 (V9.3)",
        "description": "全整數口三梯次拆單 + R2 隨淨值三階擴口 (1->2->3口) + 低效時段減半濾網 + 1H ADX>30 強趨勢保護",
        "trend_mode": "4H_LOCK",
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "sl_atr": 0.82,
        "r2_sl_atr": 0.85,
        "allowed_rules": ["R1", "R2"],
        "trailing_runner": True,
        "edge_mult": 0.0,
        "legacy_edge_mult": 0.46,
        "risk_mult": 1.15,
        "r2_max_adx_filter": 30.0,
        "is_integer_lot_mode": True
    },
    "v9.3.13": {
        "id": "v9.3",
        "name": "V9.3 旗艦雙引擎整數自適應實盤版 (Master Hybrid Live)",
        "color": "#e11d48",
        "stage": "📌 實盤基準對照 (V9.3)",
        "description": "全整數口三梯次拆單 + R2 隨淨值三階擴口 (1->2->3口) + 低效時段減半濾網 + 1H ADX>30 強趨勢保護",
        "trend_mode": "4H_LOCK",
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "sl_atr": 0.82,
        "r2_sl_atr": 0.85,
        "allowed_rules": ["R1", "R2"],
        "trailing_runner": True,
        "edge_mult": 0.0,
        "legacy_edge_mult": 0.46,
        "risk_mult": 1.15,
        "r2_max_adx_filter": 30.0,
        "is_integer_lot_mode": True
    },

    # 2. 弱點優化實盤接管冠軍版 (Live Takeover Champion)
    "v9.9": V99_CONFIG,
    "v9_9": V99_CONFIG,

    # 3. 100 輪演化終極冠軍版 (Grand Champion)
    "v10.0": V10_CONFIG,
    "v10_0": V10_CONFIG,
    "v10.0-champ": V10_CONFIG,

    # 4. 100 輪演化階梯複利版 (Compound Growth Champion)
    "v10.0-compound": V10_COMPOUND_CONFIG,
    "v10_0_compound": V10_COMPOUND_CONFIG,

    # 5. V9.13 正式定版 (53% CAGR 演化冠軍官方定版)
    "v9.13": {
        "id": "v9.13",
        "version": "9.13-OFFICIAL-CAGR53",
        "name": "V9.13 正式定版 — 終極高能複利版 (53% CAGR 演化冠軍)",
        "color": "#10b981",
        "stage": "👑 官方最新旗艦定版 (V9.13 · 2.5% 真複利 · 2年實測 CAGR 53.18%)",
        "description": "2年 CME 1M 微結構 20 輪演化終極定版：16H 震盪箱體下沿支撐與上沿阻力反彈 (ADX<=22, Box>=2.5 ATR) + 2.5% 動態真複利注碼 (封頂 60 口) + 連輸折半風控減速閥 (consecutive_loss_brake) + 1.20 ATR 防禦止損 + 5.5/7.0 pt 防秒斬地板 + 1.5R/3.0R/5.5R 三階梯收割 + TP1縮損至-0.20R防二次回踩洗盤 + 36h 時間止損 (實測 2年 CAGR 53.18%, 總回報 +134.24%, 淨利 +$40,270.61, 夏普 1.07, MDD 34.49%)",
        "trend_mode": "4H_LOCK",
        "is_custom": True,
        "base_template": "S1_BOX",
        "tp1_r": 1.5,
        "tp2_r": 3.0,
        "runner_r": 5.5,
        "sl_atr": 1.2,
        "r2_sl_atr": 1.2,
        "min_sl_pct": 0.0025,
        "r2_max_adx_filter": 22.0,
        "min_box_width_atr": 2.5,
        "r2_box_lookback": 16,
        "r2_edge_atr_buffer": 0.1,
        "allowed_rules": ["R2", "S1_V11_1_BOX", "S2_S2_1_PANIC"],
        "drop_r1": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_pct_per_trade": 0.025,
        "max_micro_contracts_cap": 60,
        "auto_upgrade_to_full_contract": True,
        "full_contract_ratio": 10,
        "full_contract_symbol": "ES",
        "entry_execution": {
            "order_type": "LIMIT",
            "limit_price_source": "SIGNAL_1H_CLOSE",
            "offset_pts": 0.0,
            "timeout_seconds": 300,
            "on_timeout": "CANCEL_NO_CHASE"
        },
        "skip_asia_short": True,
        "delay_breakeven_to_tp2": True,
        "tp1_reduce_sl_r": -0.2,
        "consecutive_loss_brake": True,
        "max_hold_hours": 36,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },
    "v9_13": {
        "id": "v9.13",
        "version": "9.13-OFFICIAL-CAGR53",
        "name": "V9.13 正式定版 — 終極高能複利版 (53% CAGR 演化冠軍)",
        "color": "#10b981",
        "stage": "👑 官方最新旗艦定版 (V9.13 · 2.5% 真複利 · 2年實測 CAGR 53.18%)",
        "description": "2年 CME 1M 微結構 20 輪演化終極定版：16H 震盪箱體下沿支撐與上沿阻力反彈 (ADX<=22, Box>=2.5 ATR) + 2.5% 動態真複利注碼 (封頂 60 口) + 連輸折半風控減速閥 (consecutive_loss_brake) + 1.20 ATR 防禦止損 + 5.5/7.0 pt 防秒斬地板 + 1.5R/3.0R/5.5R 三階梯收割 + TP1縮損至-0.20R防二次回踩洗盤 + 36h 時間止損 (實測 2年 CAGR 53.18%, 總回報 +134.24%, 淨利 +$40,270.61, 夏普 1.07, MDD 34.49%)",
        "trend_mode": "4H_LOCK",
        "is_custom": True,
        "base_template": "S1_BOX",
        "tp1_r": 1.5,
        "tp2_r": 3.0,
        "runner_r": 5.5,
        "sl_atr": 1.2,
        "r2_sl_atr": 1.2,
        "min_sl_pct": 0.0025,
        "r2_max_adx_filter": 22.0,
        "min_box_width_atr": 2.5,
        "r2_box_lookback": 16,
        "r2_edge_atr_buffer": 0.1,
        "allowed_rules": ["R2", "S1_V11_1_BOX", "S2_S2_1_PANIC"],
        "drop_r1": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_pct_per_trade": 0.025,
        "max_micro_contracts_cap": 60,
        "auto_upgrade_to_full_contract": True,
        "full_contract_ratio": 10,
        "full_contract_symbol": "ES",
        "entry_execution": {
            "order_type": "LIMIT",
            "limit_price_source": "SIGNAL_1H_CLOSE",
            "offset_pts": 0.0,
            "timeout_seconds": 300,
            "on_timeout": "CANCEL_NO_CHASE"
        },
        "skip_asia_short": True,
        "delay_breakeven_to_tp2": True,
        "tp1_reduce_sl_r": -0.2,
        "consecutive_loss_brake": True,
        "max_hold_hours": 36,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },
    "v9.13-official": {
        "id": "v9.13",
        "version": "9.13-OFFICIAL-CAGR53",
        "name": "V9.13 正式定版 — 終極高能複利版 (53% CAGR 演化冠軍)",
        "color": "#10b981",
        "stage": "👑 官方最新旗艦定版 (V9.13 · 2.5% 真複利 · 2年實測 CAGR 53.18%)",
        "description": "2年 CME 1M 微結構 20 輪演化終極定版：16H 震盪箱體下沿支撐與上沿阻力反彈 (ADX<=22, Box>=2.5 ATR) + 2.5% 動態真複利注碼 (封頂 60 口) + 連輸折半風控減速閥 (consecutive_loss_brake) + 1.20 ATR 防禦止損 + 5.5/7.0 pt 防秒斬地板 + 1.5R/3.0R/5.5R 三階梯收割 + TP1縮損至-0.20R防二次回踩洗盤 + 36h 時間止損 (實測 2年 CAGR 53.18%, 總回報 +134.24%, 淨利 +$40,270.61, 夏普 1.07, MDD 34.49%)",
        "trend_mode": "4H_LOCK",
        "is_custom": True,
        "base_template": "S1_BOX",
        "tp1_r": 1.5,
        "tp2_r": 3.0,
        "runner_r": 5.5,
        "sl_atr": 1.2,
        "r2_sl_atr": 1.2,
        "min_sl_pct": 0.0025,
        "r2_max_adx_filter": 22.0,
        "min_box_width_atr": 2.5,
        "r2_box_lookback": 16,
        "r2_edge_atr_buffer": 0.1,
        "allowed_rules": ["R2", "S1_V11_1_BOX", "S2_S2_1_PANIC"],
        "drop_r1": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_pct_per_trade": 0.025,
        "max_micro_contracts_cap": 60,
        "auto_upgrade_to_full_contract": True,
        "full_contract_ratio": 10,
        "full_contract_symbol": "ES",
        "entry_execution": {
            "order_type": "LIMIT",
            "limit_price_source": "SIGNAL_1H_CLOSE",
            "offset_pts": 0.0,
            "timeout_seconds": 300,
            "on_timeout": "CANCEL_NO_CHASE"
        },
        "skip_asia_short": True,
        "delay_breakeven_to_tp2": True,
        "tp1_reduce_sl_r": -0.2,
        "consecutive_loss_brake": True,
        "max_hold_hours": 36,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },
    "v9_13_official": {
        "id": "v9.13",
        "version": "9.13-OFFICIAL-CAGR53",
        "name": "V9.13 正式定版 — 終極高能複利版 (53% CAGR 演化冠軍)",
        "color": "#10b981",
        "stage": "👑 官方最新旗艦定版 (V9.13 · 2.5% 真複利 · 2年實測 CAGR 53.18%)",
        "description": "2年 CME 1M 微結構 20 輪演化終極定版：16H 震盪箱體下沿支撐與上沿阻力反彈 (ADX<=22, Box>=2.5 ATR) + 2.5% 動態真複利注碼 (封頂 60 口) + 連輸折半風控減速閥 (consecutive_loss_brake) + 1.20 ATR 防禦止損 + 5.5/7.0 pt 防秒斬地板 + 1.5R/3.0R/5.5R 三階梯收割 + TP1縮損至-0.20R防二次回踩洗盤 + 36h 時間止損 (實測 2年 CAGR 53.18%, 總回報 +134.24%, 淨利 +$40,270.61, 夏普 1.07, MDD 34.49%)",
        "trend_mode": "4H_LOCK",
        "is_custom": True,
        "base_template": "S1_BOX",
        "tp1_r": 1.5,
        "tp2_r": 3.0,
        "runner_r": 5.5,
        "sl_atr": 1.2,
        "r2_sl_atr": 1.2,
        "min_sl_pct": 0.0025,
        "r2_max_adx_filter": 22.0,
        "min_box_width_atr": 2.5,
        "r2_box_lookback": 16,
        "r2_edge_atr_buffer": 0.1,
        "allowed_rules": ["R2", "S1_V11_1_BOX", "S2_S2_1_PANIC"],
        "drop_r1": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_pct_per_trade": 0.025,
        "max_micro_contracts_cap": 60,
        "auto_upgrade_to_full_contract": True,
        "full_contract_ratio": 10,
        "full_contract_symbol": "ES",
        "entry_execution": {
            "order_type": "LIMIT",
            "limit_price_source": "SIGNAL_1H_CLOSE",
            "offset_pts": 0.0,
            "timeout_seconds": 300,
            "on_timeout": "CANCEL_NO_CHASE"
        },
        "skip_asia_short": True,
        "delay_breakeven_to_tp2": True,
        "tp1_reduce_sl_r": -0.2,
        "consecutive_loss_brake": True,
        "max_hold_hours": 36,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },

    # 6. V9.1-Pro 終極高能複利版 (53% CAGR 演化冠軍)
    "v9.1-pro-cagr50": {
        "id": "v9.1-pro-cagr50",
        "version": "9.1.50-CAGR-CHAMPION",
        "name": "V9.1-Pro 終極高能複利版 (53% CAGR 演化冠軍)",
        "color": "#10b981",
        "stage": "👑 20輪演化終極冠軍 (V9.1-Pro-CAGR50 · 2.5% 真複利 · CAGR 53.18%)",
        "description": "2年 CME 1M 微結構 20 輪演化終極冠軍：16H 震盪箱體下沿支撐與上沿阻力反彈 (ADX<=22, Box>=2.5 ATR) + 2.5% 動態真複利注碼 (封頂 60 口) + 連輸折半風控減速閥 (consecutive_loss_brake) + 1.20 ATR 防禦止損 + 5.5/7.0 pt 防秒斬地板 + 1.5R/3.0R/5.5R 三階梯收割 + TP1縮損至-0.20R防二次回踩洗盤 + 36h 時間止損 (實測 2年 CAGR 53.18%, 總回報 +134.24%, 淨利 +$40,270.61, 夏普 1.07, MDD 34.49%)",
        "trend_mode": "4H_LOCK",
        "is_custom": True,
        "base_template": "S1_BOX",
        "tp1_r": 1.5,
        "tp2_r": 3.0,
        "runner_r": 5.5,
        "sl_atr": 1.2,
        "r2_sl_atr": 1.2,
        "min_sl_pct": 0.0025,
        "r2_max_adx_filter": 22.0,
        "min_box_width_atr": 2.5,
        "r2_box_lookback": 16,
        "r2_edge_atr_buffer": 0.1,
        "allowed_rules": ["R2"],
        "drop_r1": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_pct_per_trade": 0.025,
        "max_micro_contracts_cap": 60,
        "auto_upgrade_to_full_contract": True,
        "full_contract_ratio": 10,
        "full_contract_symbol": "ES",
        "entry_execution": {
            "order_type": "LIMIT",
            "limit_price_source": "SIGNAL_1H_CLOSE",
            "offset_pts": 0.0,
            "timeout_seconds": 300,
            "on_timeout": "CANCEL_NO_CHASE"
        },
        "skip_asia_short": True,
        "delay_breakeven_to_tp2": True,
        "tp1_reduce_sl_r": -0.2,
        "consecutive_loss_brake": True,
        "max_hold_hours": 36,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },
    "v9_1_pro_cagr50": {
        "id": "v9.1-pro-cagr50",
        "version": "9.1.50-CAGR-CHAMPION",
        "name": "V9.1-Pro 終極高能複利版 (53% CAGR 演化冠軍)",
        "color": "#10b981",
        "stage": "👑 20輪演化終極冠軍 (V9.1-Pro-CAGR50 · 2.5% 真複利 · CAGR 53.18%)",
        "description": "2年 CME 1M 微結構 20 輪演化終極冠軍：16H 震盪箱體下沿支撐與上沿阻力反彈 (ADX<=22, Box>=2.5 ATR) + 2.5% 動態真複利注碼 (封頂 60 口) + 連輸折半風控減速閥 (consecutive_loss_brake) + 1.20 ATR 防禦止損 + 5.5/7.0 pt 防秒斬地板 + 1.5R/3.0R/5.5R 三階梯收割 + TP1縮損至-0.20R防二次回踩洗盤 + 36h 時間止損 (實測 2年 CAGR 53.18%, 總回報 +134.24%, 淨利 +$40,270.61, 夏普 1.07, MDD 34.49%)",
        "trend_mode": "4H_LOCK",
        "is_custom": True,
        "base_template": "S1_BOX",
        "tp1_r": 1.5,
        "tp2_r": 3.0,
        "runner_r": 5.5,
        "sl_atr": 1.2,
        "r2_sl_atr": 1.2,
        "min_sl_pct": 0.0025,
        "r2_max_adx_filter": 22.0,
        "min_box_width_atr": 2.5,
        "r2_box_lookback": 16,
        "r2_edge_atr_buffer": 0.1,
        "allowed_rules": ["R2"],
        "drop_r1": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_pct_per_trade": 0.025,
        "max_micro_contracts_cap": 60,
        "auto_upgrade_to_full_contract": True,
        "full_contract_ratio": 10,
        "full_contract_symbol": "ES",
        "entry_execution": {
            "order_type": "LIMIT",
            "limit_price_source": "SIGNAL_1H_CLOSE",
            "offset_pts": 0.0,
            "timeout_seconds": 300,
            "on_timeout": "CANCEL_NO_CHASE"
        },
        "skip_asia_short": True,
        "delay_breakeven_to_tp2": True,
        "tp1_reduce_sl_r": -0.2,
        "consecutive_loss_brake": True,
        "max_hold_hours": 36,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },
    "v9.1-cagr50": {
        "id": "v9.1-pro-cagr50",
        "version": "9.1.50-CAGR-CHAMPION",
        "name": "V9.1-Pro 終極高能複利版 (53% CAGR 演化冠軍)",
        "color": "#10b981",
        "stage": "👑 20輪演化終極冠軍 (V9.1-Pro-CAGR50 · 2.5% 真複利 · CAGR 53.18%)",
        "description": "2年 CME 1M 微結構 20 輪演化終極冠軍：16H 震盪箱體下沿支撐與上沿阻力反彈 (ADX<=22, Box>=2.5 ATR) + 2.5% 動態真複利注碼 (封頂 60 口) + 連輸折半風控減速閥 (consecutive_loss_brake) + 1.20 ATR 防禦止損 + 5.5/7.0 pt 防秒斬地板 + 1.5R/3.0R/5.5R 三階梯收割 + TP1縮損至-0.20R防二次回踩洗盤 + 36h 時間止損 (實測 2年 CAGR 53.18%, 總回報 +134.24%, 淨利 +$40,270.61, 夏普 1.07, MDD 34.49%)",
        "trend_mode": "4H_LOCK",
        "is_custom": True,
        "base_template": "S1_BOX",
        "tp1_r": 1.5,
        "tp2_r": 3.0,
        "runner_r": 5.5,
        "sl_atr": 1.2,
        "r2_sl_atr": 1.2,
        "min_sl_pct": 0.0025,
        "r2_max_adx_filter": 22.0,
        "min_box_width_atr": 2.5,
        "r2_box_lookback": 16,
        "r2_edge_atr_buffer": 0.1,
        "allowed_rules": ["R2"],
        "drop_r1": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_pct_per_trade": 0.025,
        "max_micro_contracts_cap": 60,
        "auto_upgrade_to_full_contract": True,
        "full_contract_ratio": 10,
        "full_contract_symbol": "ES",
        "entry_execution": {
            "order_type": "LIMIT",
            "limit_price_source": "SIGNAL_1H_CLOSE",
            "offset_pts": 0.0,
            "timeout_seconds": 300,
            "on_timeout": "CANCEL_NO_CHASE"
        },
        "skip_asia_short": True,
        "delay_breakeven_to_tp2": True,
        "tp1_reduce_sl_r": -0.2,
        "consecutive_loss_brake": True,
        "max_hold_hours": 36,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },
    "v9_1_cagr50": {
        "id": "v9.1-pro-cagr50",
        "version": "9.1.50-CAGR-CHAMPION",
        "name": "V9.1-Pro 終極高能複利版 (53% CAGR 演化冠軍)",
        "color": "#10b981",
        "stage": "👑 20輪演化終極冠軍 (V9.1-Pro-CAGR50 · 2.5% 真複利 · CAGR 53.18%)",
        "description": "2年 CME 1M 微結構 20 輪演化終極冠軍：16H 震盪箱體下沿支撐與上沿阻力反彈 (ADX<=22, Box>=2.5 ATR) + 2.5% 動態真複利注碼 (封頂 60 口) + 連輸折半風控減速閥 (consecutive_loss_brake) + 1.20 ATR 防禦止損 + 5.5/7.0 pt 防秒斬地板 + 1.5R/3.0R/5.5R 三階梯收割 + TP1縮損至-0.20R防二次回踩洗盤 + 36h 時間止損 (實測 2年 CAGR 53.18%, 總回報 +134.24%, 淨利 +$40,270.61, 夏普 1.07, MDD 34.49%)",
        "trend_mode": "4H_LOCK",
        "is_custom": True,
        "base_template": "S1_BOX",
        "tp1_r": 1.5,
        "tp2_r": 3.0,
        "runner_r": 5.5,
        "sl_atr": 1.2,
        "r2_sl_atr": 1.2,
        "min_sl_pct": 0.0025,
        "r2_max_adx_filter": 22.0,
        "min_box_width_atr": 2.5,
        "r2_box_lookback": 16,
        "r2_edge_atr_buffer": 0.1,
        "allowed_rules": ["R2"],
        "drop_r1": True,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_pct_per_trade": 0.025,
        "max_micro_contracts_cap": 60,
        "auto_upgrade_to_full_contract": True,
        "full_contract_ratio": 10,
        "full_contract_symbol": "ES",
        "entry_execution": {
            "order_type": "LIMIT",
            "limit_price_source": "SIGNAL_1H_CLOSE",
            "offset_pts": 0.0,
            "timeout_seconds": 300,
            "on_timeout": "CANCEL_NO_CHASE"
        },
        "skip_asia_short": True,
        "delay_breakeven_to_tp2": True,
        "tp1_reduce_sl_r": -0.2,
        "consecutive_loss_brake": True,
        "max_hold_hours": 36,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },

    # 6. V9.1 旗艦自適應擴口終極版 (Master Hybrid Plus)
    "v9.1": {
        "id": "v9.1",
        "name": "V9.1 旗艦自適應擴口終極版 (Master Hybrid Plus)",
        "color": "#f43f5e",
        "stage": "👑 終極旗艦版 (V9.1 Master Hybrid Plus)",
        "description": "4H宏觀趨勢鎖定 (4H_LOCK) + 斐波那契浪3回踩 + 箱體邊界反彈/假突破反轉 (R1/R2/R3) + 38/42/20三階梯收割 (1.55R/3.10R/5.50R) + 0.82x ATR緊密止損 + 1.15x動態資金擴口 + ATR動態移動止盈",
        "trend_mode": "4H_LOCK",
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "w_tp1": 0.38,
        "w_tp2": 0.42,
        "sl_atr": 0.82,
        "r2_sl_atr": 0.85,
        "allowed_rules": ["R1", "R2", "R3"],
        "trailing_runner": True,
        "edge_mult": 0.0,
        "legacy_edge_mult": 0.46,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
    },
    "v9_1": {
        "id": "v9.1",
        "name": "V9.1 旗艦自適應擴口終極版 (Master Hybrid Plus)",
        "color": "#f43f5e",
        "stage": "👑 終極旗艦版 (V9.1 Master Hybrid Plus)",
        "description": "4H宏觀趨勢鎖定 (4H_LOCK) + 斐波那契浪3回踩 + 箱體邊界反彈/假突破反轉 (R1/R2/R3) + 38/42/20三階梯收割 (1.55R/3.10R/5.50R) + 0.82x ATR緊密止損 + 1.15x動態資金擴口 + ATR動態移動止盈",
        "trend_mode": "4H_LOCK",
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "w_tp1": 0.38,
        "w_tp2": 0.42,
        "sl_atr": 0.82,
        "r2_sl_atr": 0.85,
        "allowed_rules": ["R1", "R2", "R3"],
        "trailing_runner": True,
        "edge_mult": 0.0,
        "legacy_edge_mult": 0.46,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
    },
    "v9.1-official": {
        "id": "v9.1",
        "name": "V9.1 旗艦自適應擴口終極版 (Master Hybrid Plus)",
        "color": "#f43f5e",
        "stage": "👑 終極旗艦版 (V9.1 Master Hybrid Plus)",
        "description": "4H宏觀趨勢鎖定 (4H_LOCK) + 斐波那契浪3回踩 + 箱體邊界反彈/假突破反轉 (R1/R2/R3) + 38/42/20三階梯收割 (1.55R/3.10R/5.50R) + 0.82x ATR緊密止損 + 1.15x動態資金擴口 + ATR動態移動止盈",
        "trend_mode": "4H_LOCK",
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "w_tp1": 0.38,
        "w_tp2": 0.42,
        "sl_atr": 0.82,
        "r2_sl_atr": 0.85,
        "allowed_rules": ["R1", "R2", "R3"],
        "trailing_runner": True,
        "edge_mult": 0.0,
        "legacy_edge_mult": 0.46,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
    },

    # 6. V9.1 精準增強版 (V9.1 Enhanced Trend Resonance)
    "v9.1-enhanced": {
        "id": "v9.1-enhanced",
        "name": "V9.1 精準增強版 (V9.1 Enhanced Trend Resonance)",
        "color": "#0ea5e9",
        "stage": "🛡️ 精準防禦升級 (V9.1-Enhanced 雙宏觀共振＋防秒斬止損地板)",
        "description": "雙宏觀趨勢共振 (HYBRID_4H_1D) + R1 浪3強動量過濾 (ADX>=18) + 亞盤全域禁空 (skip_asia_short) + 防秒斬止損地板 (5.5/7.0 pt) + 防噪聲保本緩衝 (0.75 pt) + 三階梯指引",
        "trend_mode": "HYBRID_4H_1D",
        "allowed_rules": ["R1"],
        "r1_min_adx": 18.0,
        "skip_asia_short": True,
        "use_enhanced_be_buffer": True,
        "use_min_sl_floor": True,
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "w_tp1": 0.38,
        "w_tp2": 0.42,
        "sl_atr": 0.82,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },
    "v9_1_enhanced": {
        "id": "v9.1-enhanced",
        "name": "V9.1 精準增強版 (V9.1 Enhanced Trend Resonance)",
        "color": "#0ea5e9",
        "stage": "🛡️ 精準防禦升級 (V9.1-Enhanced 雙宏觀共振＋防秒斬止損地板)",
        "description": "雙宏觀趨勢共振 (HYBRID_4H_1D) + R1 浪3強動量過濾 (ADX>=18) + 亞盤全域禁空 (skip_asia_short) + 防秒斬止損地板 (5.5/7.0 pt) + 防噪聲保本緩衝 (0.75 pt) + 三階梯指引",
        "trend_mode": "HYBRID_4H_1D",
        "allowed_rules": ["R1"],
        "r1_min_adx": 18.0,
        "skip_asia_short": True,
        "use_enhanced_be_buffer": True,
        "use_min_sl_floor": True,
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "w_tp1": 0.38,
        "w_tp2": 0.42,
        "sl_atr": 0.82,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },

    # 7. V9.1 全規則精準防禦版 (V9.1 Full Defensive Hybrid)
    "v9.1-defensive": {
        "id": "v9.1-defensive",
        "name": "V9.1 全規則精準防禦版 (V9.1 Full Defensive Hybrid)",
        "color": "#8b5cf6",
        "stage": "🛡️ 全規則防禦 (V9.1-Defensive R1+R2+R3 宏觀對齊＋ADX震盪濾網)",
        "description": "R1+R2+R3 全規則 ＋ 4H 宏觀趨勢強制對齊 (嚴禁逆勢摸頂) ＋ R2 ADX<=22 震盪門檻 ＋ R1 ADX>=18 ＋ 亞盤禁空 ＋ 防秒斬止損地板 ＋ 0.75 pt 保本緩衝",
        "trend_mode": "4H_LOCK",
        "allowed_rules": ["R1", "R2", "R3"],
        "r2_require_macro": True,
        "r2_max_adx_filter": 22.0,
        "r1_min_adx": 18.0,
        "skip_asia_short": True,
        "use_enhanced_be_buffer": True,
        "use_min_sl_floor": True,
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "w_tp1": 0.38,
        "w_tp2": 0.42,
        "sl_atr": 0.82,
        "r2_sl_atr": 0.85,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },
    "v9_1_defensive": {
        "id": "v9.1-defensive",
        "name": "V9.1 全規則精準防禦版 (V9.1 Full Defensive Hybrid)",
        "color": "#8b5cf6",
        "stage": "🛡️ 全規則防禦 (V9.1-Defensive R1+R2+R3 宏觀對齊＋ADX震盪濾網)",
        "description": "R1+R2+R3 全規則 ＋ 4H 宏觀趨勢強制對齊 (嚴禁逆勢摸頂) ＋ R2 ADX<=22 震盪門檻 ＋ R1 ADX>=18 ＋ 亞盤禁空 ＋ 防秒斬止損地板 ＋ 0.75 pt 保本緩衝",
        "trend_mode": "4H_LOCK",
        "allowed_rules": ["R1", "R2", "R3"],
        "r2_require_macro": True,
        "r2_max_adx_filter": 22.0,
        "r1_min_adx": 18.0,
        "skip_asia_short": True,
        "use_enhanced_be_buffer": True,
        "use_min_sl_floor": True,
        "tp1_r": 1.55,
        "tp2_r": 3.10,
        "runner_r": 5.50,
        "w_tp1": 0.38,
        "w_tp2": 0.42,
        "sl_atr": 0.82,
        "r2_sl_atr": 0.85,
        "trailing_runner": True,
        "edge_mult": 0.0,
        "risk_mult": 1.15,
        "is_integer_lot_mode": True,
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    },
}


def load_strategy_store() -> Dict[str, Any]:
    """讀取動態策略存儲檔 (custom_strategies & hidden_builtins)"""
    default_store = {"custom_strategies": {}, "hidden_builtins": []}
    if not os.path.exists(STRATEGY_STORE_PATH):
        return default_store
    try:
        with open(STRATEGY_STORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return default_store
        if not isinstance(data.get("custom_strategies"), dict):
            data["custom_strategies"] = {}
        if not isinstance(data.get("hidden_builtins"), list):
            data["hidden_builtins"] = []
        return data
    except Exception:
        return default_store


def save_strategy_store(store: Dict[str, Any]) -> None:
    """寫入動態策略存儲檔"""
    with open(STRATEGY_STORE_PATH, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)


def _sync_custom_strategies_into_registry() -> None:
    """將自訂策略載入 STRATEGY_REGISTRY"""
    store = load_strategy_store()
    for sid, cfg in store.get("custom_strategies", {}).items():
        if isinstance(cfg, dict):
            STRATEGY_REGISTRY[sid.lower().strip()] = cfg


def get_strategy_config(strategy_id: str) -> Dict[str, Any]:
    """獲取指定策略配置"""
    _sync_custom_strategies_into_registry()
    s_id = strategy_id.lower().strip()
    if s_id in STRATEGY_REGISTRY:
        return STRATEGY_REGISTRY[s_id]
    raise ValueError(f"未知的策略代號: {strategy_id}。支援清單: {list(STRATEGY_REGISTRY.keys())}")


def list_strategies(include_hidden: bool = False) -> List[Dict[str, Any]]:
    """列出所有啟用中的策略元資料（含內建未隱藏策略與自訂策略）"""
    _sync_custom_strategies_into_registry()
    store = load_strategy_store()
    hidden = set(str(x).lower().strip() for x in store.get("hidden_builtins", []))
    custom_map = store.get("custom_strategies", {})

    seen = set()
    result = []

    for k in BUILTIN_ORDERED_KEYS:
        if not include_hidden and k.lower() in hidden:
            continue
        if k in STRATEGY_REGISTRY:
            s = dict(STRATEGY_REGISTRY[k])
            sid = s.get("id", k)
            if sid and sid not in seen:
                seen.add(sid)
                s["is_builtin"] = True
                s["is_custom"] = False
                result.append(s)

    for sid, cfg in custom_map.items():
        if isinstance(cfg, dict) and sid not in seen:
            s = dict(cfg)
            s["id"] = sid
            s["is_builtin"] = False
            s["is_custom"] = True
            seen.add(sid)
            result.append(s)

    return result


def get_hidden_builtins() -> List[str]:
    """取得被使用者隱藏/刪除的內建策略 ID"""
    store = load_strategy_store()
    return list(store.get("hidden_builtins", []))


def add_custom_strategy(payload: Dict[str, Any]) -> Dict[str, Any]:
    """新增自訂量化策略並持久化"""
    raw_name = str(payload.get("name", "")).strip()
    if not raw_name:
        raise ValueError("策略名稱不可為空")

    raw_id = str(payload.get("id", "")).strip().lower()
    if not raw_id:
        slug = re.sub(r"[^a-z0-9_]+", "_", raw_name.lower()).strip("_")
        raw_id = f"custom_{slug}" if slug else "custom_strat"
    else:
        raw_id = re.sub(r"[^a-z0-9._-]+", "_", raw_id)

    store = load_strategy_store()
    if raw_id in STRATEGY_REGISTRY or raw_id in store["custom_strategies"]:
        # 若 ID 衝突則自動附加序號
        idx = 2
        while f"{raw_id}_{idx}" in STRATEGY_REGISTRY or f"{raw_id}_{idx}" in store["custom_strategies"]:
            idx += 1
        raw_id = f"{raw_id}_{idx}"

    template = str(payload.get("base_template", "S1_S2_DUAL")).upper().strip()
    if template not in ("S1_S2_DUAL", "S1_BOX", "R1_R2_HYBRID", "R1_TREND", "R2_BOX"):
        template = "S1_S2_DUAL"

    allowed_rules = ["S1_V11_1_BOX", "S2_S2_1_PANIC", "R2"]
    if template == "S1_BOX":
        allowed_rules = ["S1_V11_1_BOX", "R2"]
    elif template == "R1_R2_HYBRID":
        allowed_rules = ["R1", "R2"]
    elif template == "R1_TREND":
        allowed_rules = ["R1"]
    elif template == "R2_BOX":
        allowed_rules = ["R2"]

    tp1_r = max(0.3, float(payload.get("tp1_r", 1.5)))
    tp2_r = max(tp1_r + 0.1, float(payload.get("tp2_r", 2.8)))
    runner_r = max(tp2_r + 0.1, float(payload.get("runner_r", 4.0)))
    sl_atr = max(0.3, float(payload.get("sl_atr", 1.2)))
    risk_pct = max(0.001, min(0.10, float(payload.get("risk_pct_per_trade", 0.01))))
    max_cap = max(1, min(200, int(payload.get("max_micro_contracts_cap", 60))))
    max_hold = max(0.0, float(payload.get("max_hold_hours", 36.0)))
    tp1_reduce_r = max(0.0, float(payload.get("tp1_reduce_sl_r", 0.20)))
    r2_max_adx = max(5.0, float(payload.get("r2_max_adx_filter", 22.0)))
    min_box_w = max(0.5, float(payload.get("min_box_width_atr", 2.5)))

    cfg = {
        "id": raw_id,
        "version": "CUSTOM",
        "name": raw_name,
        "color": str(payload.get("color", "#ec4899")).strip() or "#ec4899",
        "stage": str(payload.get("stage", "")).strip() or f"✨ 自訂策略 ({template})",
        "description": str(payload.get("description", "")).strip() or (
            f"自訂引擎 {template} | 風險 {risk_pct*100:.1f}% | 封頂 {max_cap} 口 | "
            f"TP {tp1_r}/{tp2_r}/{runner_r}R | SL {sl_atr}×ATR | 時限 {int(max_hold) if max_hold > 0 else '無'}h"
        ),
        "is_custom": True,
        "is_builtin": False,
        "base_template": template,
        "trend_mode": str(payload.get("trend_mode", "4H_LOCK")).upper(),
        "tp1_r": tp1_r,
        "tp2_r": tp2_r,
        "runner_r": runner_r,
        "sl_atr": sl_atr,
        "r2_sl_atr": sl_atr,
        "s1_sl_atr": sl_atr,
        "s2_sl_atr": round(sl_atr + 0.1, 2),
        "min_sl_pct": 0.0025,
        "r2_max_adx_filter": r2_max_adx,
        "min_box_width_atr": min_box_w,
        "allowed_rules": allowed_rules,
        "trailing_runner": bool(payload.get("trailing_runner", True)),
        "edge_mult": 0.0,
        "risk_pct_per_trade": risk_pct,
        "max_micro_contracts_cap": max_cap,
        "auto_upgrade_to_full_contract": bool(payload.get("auto_upgrade_to_full_contract", True)),
        "full_contract_ratio": 10,
        "full_contract_symbol": "ES",
        "skip_et_hours": [16, 17, 18, 19] if bool(payload.get("skip_et_blackout", True)) else [],
        "max_hold_hours": max_hold,
        "skip_asia_short": bool(payload.get("skip_asia_short", True)),
        "delay_breakeven_to_tp2": True,
        "tp1_reduce_sl_r": -abs(tp1_reduce_r),
        "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
        "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
        "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    }

    store["custom_strategies"][raw_id] = cfg
    save_strategy_store(store)
    STRATEGY_REGISTRY[raw_id] = cfg
    return cfg


def delete_strategy(strategy_id: str) -> Dict[str, Any]:
    """刪除指定策略（自訂策略永久刪除，內建策略標記為隱藏可還原）"""
    sid = str(strategy_id or "").lower().strip()
    if not sid:
        raise ValueError("未指定策略 ID")

    store = load_strategy_store()
    if sid in store["custom_strategies"]:
        del store["custom_strategies"][sid]
        STRATEGY_REGISTRY.pop(sid, None)
        save_strategy_store(store)
        return {"deleted": sid, "type": "custom"}

    if sid in [k.lower() for k in BUILTIN_ORDERED_KEYS]:
        if sid not in store["hidden_builtins"]:
            store["hidden_builtins"].append(sid)
            save_strategy_store(store)
        return {"deleted": sid, "type": "builtin_hidden"}

    raise ValueError(f"找不到可刪除的策略: {strategy_id}")


def restore_builtin_strategies() -> int:
    """還原所有被隱藏的系統內建策略"""
    store = load_strategy_store()
    count = len(store.get("hidden_builtins", []))
    store["hidden_builtins"] = []
    save_strategy_store(store)
    return count


_sync_custom_strategies_into_registry()
