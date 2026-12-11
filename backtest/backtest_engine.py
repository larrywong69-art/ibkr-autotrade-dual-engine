#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backtest_engine.py (V9.3 IBKR API 實盤審計整合優化版)
=====================================================
IBKR 本地量化回測實驗室核心引擎 (支援最長 10 年、最多 3 策略並行對比、多週期 K 線聚合與 Google Drive 報告匯出)

已完整整合並修復以下 10 大回測與數據對接漏洞：
1. [修復] IBKR API 左標記 (Left-Labeled) K 線在 4H/1D merge_asof 時造成的盤中未來函數偷看。
2. [修復] 移除 merge_asof 與指標計算後的 .bfill()，杜絕初期 K 棒偷看未來第一根宏觀均線。
3. [修復] CME Globex 交易日 VWAP 重置時間對齊至美東 18:00 ET (原版誤在 00:00 午夜切斷)。
4. [修復] 自動審計本地 CSV 快取，攔截舊版由 1D 日線均分偽造的非 0.25 Tick 假小時/分鐘線。
5. [修復] 預設強制關閉 edge_mult 人為順向價格偏移作弊 (strict_realistic_mode = True)。
6. [修復] 廢除 0.38 / 0.42 小數點口數切雞蛋幻覺，全面導入 LOT_SPLIT_MAP 正整數口三梯次拆單。
7. [修復] 同根 K 線碰撞順序改為保守止損優先 (Worst-Case First)，且同根 K 棒觸及 TP1 後下根才移保本。
8. [修復] 交易明細 exit_price 改為記錄三梯次真實加權出場均價，且收盤強平與止損一致扣除滑價。
9. [修復] run_multi_strategy_backtest_api 在 data_source="AUTO" 載入本地快取時遭重複 resample 的漏洞。
10. [優化] 在 5m/15m 子週期回測時透過真 1H 收盤對齊計算 `adx_1h` (非僅讀取當前週期 ADX)，並完整保留 `simulate_trade_exit_v9_3` 與 `.env` GDRIVE_FOLDER_ID 連結輸出。
"""

import os
import sys
import html as html_lib
import json
import time
import subprocess
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, List, Optional, Tuple

import numpy as np
import pandas as pd

# 智慧載入 V9.1/V9.3 整數口拆單與配置模組 (優先 strategies 子目錄，相容根目錄或內建後備定義)
try:
    from strategies.v9_3_master_hybrid_live import (
        CONFIG as V93_CONFIG,
        get_live_order_lots,
        compute_integer_realized_points,
        detect_market_session,
        is_us_golden_window_hkt,
    )
except ImportError:
    try:
        from strategies.defense_champion_v9_1.strategy import (
            get_live_order_lots,
            detect_market_session,
            is_us_golden_window_hkt,
        )
    except ImportError:
        def is_us_golden_window_hkt(dt: Any = None) -> bool:
            if dt is None: return False
            h = getattr(dt, "hour", 0)
            m = getattr(dt, "minute", 0)
            hm = h * 60 + m
            return (hm >= 1350 or hm < 240)

        def detect_market_session(dt: Any) -> str:
            if dt is None:
                return "美盤"
            if isinstance(dt, (int, float)):
                dt = pd.to_datetime(dt, unit="s", utc=True)
            elif isinstance(dt, str):
                try:
                    dt = pd.to_datetime(dt)
                except Exception:
                    return "美盤"
            if hasattr(dt, "tzinfo") and dt.tzinfo is not None:
                try:
                    h = pd.Timestamp(dt).tz_convert("America/New_York").hour
                except Exception:
                    h = dt.hour
            else:
                h = dt.hour
            if 9 <= h < 16:
                return "美盤"
            if 2 <= h < 9:
                return "歐盤"
            return "亞盤"

        def get_live_order_lots(
            rule_type: str,
            direction: Any,
            session: Optional[str] = None,
            current_equity: float = 30000.0,
            margin_per_contract: float = 2400.0,
            max_contracts_cap: int = 12,
            timestamp: Any = None,
            consecutive_losses: int = 0,
            **kwargs
        ) -> Tuple[int, Tuple[int, int, int]]:
            dir_str = "LONG" if str(direction).upper() in ("LONG", "DIRECTION.LONG", "1", "BOT", "BUY") else "SHORT"
            if not session and timestamp is not None:
                session = detect_market_session(timestamp)
            session_str = str(session or "美盤")
            if rule_type in ("R1", "R1_WAVE3_TREND"):
                if current_equity < 45000:
                    total_lots = 2
                elif current_equity < 75000:
                    total_lots = 5
                elif current_equity < 150000:
                    total_lots = 7
                else:
                    total_lots = 9
                if (dir_str == "LONG" and ("歐盤" in session_str or "EUROPE" in session_str.upper())) or (
                    dir_str == "SHORT" and ("亞盤" in session_str or "ASIA" in session_str.upper())
                ):
                    total_lots = max(2, total_lots // 2)
            elif rule_type in ("R2", "R2_RANGE_BOUNCE"):
                if current_equity < 60000:
                    total_lots = 1
                elif current_equity < 140000:
                    total_lots = 2
                else:
                    total_lots = 3
            else:
                return 0, (0, 0, 0)

            max_by_margin = max(1, int((current_equity * 0.65) // max(500.0, margin_per_contract)))
            total_lots = min(total_lots, max_by_margin, max_contracts_cap)
            split_map = V93_CONFIG["lot_split_map"]
            if total_lots in split_map:
                split_lots = split_map[total_lots]
            else:
                q1 = max(1, int(round(total_lots * 0.38)))
                q2 = max(1, int(round(total_lots * 0.42)))
                q3 = max(0, total_lots - q1 - q2)
                split_lots = (q1, q2, q3)
            return total_lots, split_lots

    V93_CONFIG = {
        "id": "v9.3",
        "name": "V9.3 旗艦雙引擎整數自適應實盤版 (Master Hybrid Live)",
        "color": "#e11d48",
        "stage": "🚀 實盤整數口旗艦 (零未來函數審計版)",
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
        "lot_split_map": {
            1: (0, 1, 0),
            2: (1, 1, 0),
            3: (1, 1, 1),
            4: (1, 2, 1),
            5: (2, 2, 1),
            6: (2, 3, 1),
            7: (3, 3, 1),
            8: (3, 3, 2),
            9: (3, 4, 2),
            10: (4, 4, 2),
            11: (4, 5, 2),
            12: (5, 5, 2),
        }
    }

    def compute_integer_realized_points(
        total_lots: int,
        split_lots: Tuple[int, int, int],
        entry_price: float,
        tp1_price: float,
        tp2_price: float,
        exit_price: float,
        direction: Any,
        tp1_hit: bool,
        tp2_hit: bool
    ) -> float:
        if total_lots <= 0:
            return 0.0
        q1, q2, q3 = split_lots
        dir_str = "LONG" if str(direction).upper() in ("LONG", "DIRECTION.LONG", "1", "BOT", "BUY") else "SHORT"
        sign = 1.0 if dir_str == "LONG" else -1.0
        tp1_pts = sign * (tp1_price - entry_price)
        tp2_pts = sign * (tp2_price - entry_price)
        rem_pts = sign * (exit_price - entry_price)
        if total_lots == 1:
            return tp2_pts if tp2_hit else rem_pts
        if not tp1_hit:
            return rem_pts
        if tp1_hit and not tp2_hit:
            rem_lots = q2 + q3
            return (q1 * tp1_pts + rem_lots * rem_pts) / float(total_lots)
        return (q1 * tp1_pts + q2 * tp2_pts + q3 * rem_pts) / float(total_lots)

try:
    from strategies.v9_9 import (
        CONFIG as V99_CONFIG,
        allocate_v9_9_tranches,
        get_min_sl_dist as v99_get_min_sl_dist,
        get_v9_9_order_lots,
        should_skip_v9_9_trade,
    )
    from strategies.v10_0 import (
        CONFIG as V10_CONFIG,
        CONFIG_COMPOUND as V10_COMPOUND_CONFIG,
        allocate_v10_0_tranches,
        get_min_sl_dist as v10_get_min_sl_dist,
        get_v10_0_order_lots,
        should_skip_v10_0_trade,
    )
except ImportError:
    try:
        from v9_9 import (
            CONFIG as V99_CONFIG,
            allocate_v9_9_tranches,
            get_min_sl_dist as v99_get_min_sl_dist,
            get_v9_9_order_lots,
            should_skip_v9_9_trade,
        )
        from v10_0 import (
            CONFIG as V10_CONFIG,
            CONFIG_COMPOUND as V10_COMPOUND_CONFIG,
            allocate_v10_0_tranches,
            get_min_sl_dist as v10_get_min_sl_dist,
            get_v10_0_order_lots,
            should_skip_v10_0_trade,
        )
    except ImportError:
        def allocate_v9_9_tranches(qty: int):
            q = max(1, int(qty))
            if q == 1: return (0, 0, 1)
            if q == 2: return (1, 0, 1)
            if q == 3: return (1, 1, 1)
            if q == 4: return (1, 1, 2)
            return (1, 1, max(1, q - 2))
        def get_min_sl_dist(symbol: str, is_golden: bool) -> float:
            s = str(symbol).upper()
            if s in ("MNQ", "NQ"):
                return 28.0 if is_golden else 22.0
            return 7.0 if is_golden else 5.5
        v99_get_min_sl_dist = get_min_sl_dist
        v10_get_min_sl_dist = get_min_sl_dist
        def get_v9_9_order_lots(*args, **kwargs):
            return 2, (1, 0, 1)
        def get_v10_0_order_lots(*args, **kwargs):
            return 2, (1, 0, 1)
        def should_skip_v9_9_trade(*args, **kwargs):
            return False, ""
        def should_skip_v10_0_trade(*args, **kwargs):
            return False, ""

# 載入最新 Google Drive 旗艦策略 V12.1 (V12.1-D) 與 V11.1 模組
try:
    from strategies.defense_champion_v12_1.v12_1_official_live import (
        load_v12_1_config,
        split_dynamic_tranches as split_v12_1_tranches,
        route_micro_to_full_contracts as route_v12_1_contracts,
        compute_drawdown_throttle_mult as compute_v12_1_throttle,
        should_time_exit as should_v12_1_time_exit,
        evaluate_v12_1_signals,
        build_v12_1_trade_plan,
    )
    from strategies.v12_1 import CONFIG as V12_1_CONFIG
except Exception:
    try:
        from v12_1_official_live import (
            load_v12_1_config,
            split_dynamic_tranches as split_v12_1_tranches,
            route_micro_to_full_contracts as route_v12_1_contracts,
            compute_drawdown_throttle_mult as compute_v12_1_throttle,
            should_time_exit as should_v12_1_time_exit,
            evaluate_v12_1_signals,
            build_v12_1_trade_plan,
        )
        from v12_1 import CONFIG as V12_1_CONFIG
    except Exception:
        V12_1_CONFIG = None
        def split_v12_1_tranches(qty: int):
            q = max(1, int(qty))
            if q == 1: return (0, 0, 1)
            if q == 2: return (1, 0, 1)
            if q == 3: return (1, 1, 1)
            t1 = int(round(q * 0.35))
            t2 = int(round(q * 0.35))
            return (t1, t2, max(1, q - t1 - t2))

try:
    from strategies.defense_champion_v11_1.v11_1_official_live import (
        load_v11_config,
        split_dynamic_tranches as split_v11_1_tranches,
        route_micro_to_full_contracts as route_v11_1_contracts,
        compute_drawdown_throttle_mult as compute_v11_1_throttle,
        build_v11_trade_plan,
    )
    from strategies.v11_1 import CONFIG as V11_1_CONFIG
except Exception:
    try:
        from v11_1_official_live import (
            load_v11_config,
            split_dynamic_tranches as split_v11_1_tranches,
            route_micro_to_full_contracts as route_v11_1_contracts,
            compute_drawdown_throttle_mult as compute_v11_1_throttle,
            build_v11_trade_plan,
        )
        from v11_1 import CONFIG as V11_1_CONFIG
    except Exception:
        V11_1_CONFIG = None
        split_v11_1_tranches = split_v12_1_tranches

def v2_get_min_sl_dist(symbol: str, is_golden: bool) -> float:
    s = str(symbol).upper()
    return 28.0 if s in ("MNQ", "NQ") else 7.0

def check_1h_momentum_veto(*args, **kwargs):
    return False, ""

def check_directional_cooldown_unlock(*args, **kwargs):
    return False, False, ""

def get_v2_order_lots(*args, **kwargs):
    return 1, (0, 0, 1)

def get_v3_order_lots(*args, **kwargs):
    return 1, (0, 0, 1)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
CURRENT_DIR = os.path.dirname(_THIS_DIR) if os.path.basename(_THIS_DIR) == "backtest" else _THIS_DIR
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

REPORTS_DIR = os.path.join(CURRENT_DIR, "reports", "backtests")
os.makedirs(REPORTS_DIR, exist_ok=True)

STRATEGY_CATALOG = {
    "v14.0": {
        "id": "v14.0",
        "name": "V14.0_O — S1箱體＋S3乖離回歸＋PE-A漸進風險旗艦版",
        "color": "#a855f7",
        "stage": "🚀 V14.0_O 實盤 (PE-A 漸進風險 0.35x/0.65x/1.00x ＋ 6h時限)",
        "description": "最新 V14 引擎：S1 16H箱體反彈 ＋ S3 均值回歸 (自相關 AC<=-0.01 + 日線牛熊過濾) ＋ PE-A 三階漸進曝險風控 (0.35x -> 0.65x -> 1.00x) ＋ TP 1.4/2.4/3.5R ＋ 6h 時間止損 ＋ 避 ET 16-20 黑洞"
    },
    "v14_0": {
        "id": "v14.0",
        "name": "V14.0_O — S1箱體＋S3乖離回歸＋PE-A漸進風險旗艦版",
        "color": "#a855f7",
        "stage": "🚀 V14.0_O 實盤 (PE-A 漸進風險 0.35x/0.65x/1.00x ＋ 6h時限)",
        "description": "最新 V14 引擎：S1 16H箱體反彈 ＋ S3 均值回歸 (自相關 AC<=-0.01 + 日線牛熊過濾) ＋ PE-A 三階漸進曝險風控 (0.35x -> 0.65x -> 1.00x) ＋ TP 1.4/2.4/3.5R ＋ 6h 時間止損 ＋ 避 ET 16-20 黑洞"
    },
    "v13.0": {
        "id": "v13.0",
        "name": "V13.0 正式定版 — 三引擎優先權調度 (S2>S1>S3-F) 單倉旗艦版",
        "color": "#06b6d4",
        "stage": "👑 V13.0 正式定版 (三引擎 S2+S1+S3-F ＋ 60口硬鎖 ＋ CAGR 72.5%)",
        "description": "10年 5M 實證：V12.1 雙系統 ＋ 新增 S3-F (高 ADX>22 趨勢衰竭與乖離回歸) 填補高波動空窗 ＋ 1.5/2.8/4.0R ＋ 36h 時間止損 ＋ 避 ET 16-19 黑洞 (CAGR 72.46%, MDD 7.45%, Sharpe 4.35)"
    },
    "v13_0": {
        "id": "v13.0",
        "name": "V13.0 正式定版 — 三引擎優先權調度 (S2>S1>S3-F) 單倉旗艦版",
        "color": "#06b6d4",
        "stage": "👑 V13.0 正式定版 (三引擎 S2+S1+S3-F ＋ 60口硬鎖 ＋ CAGR 72.5%)",
        "description": "10年 5M 實證：V12.1 雙系統 ＋ 新增 S3-F (高 ADX>22 趨勢衰竭與乖離回歸) 填補高波動空窗 ＋ 1.5/2.8/4.0R ＋ 36h 時間止損 ＋ 避 ET 16-19 黑洞 (CAGR 72.46%, MDD 7.45%, Sharpe 4.35)"
    },
    "v12.1": {
        "id": "v12.1",
        "name": "V12.1 全天候雙系統高周轉正式版 (V12.1-D 旗艦冠軍)",
        "color": "#10b981",
        "stage": "👑 V12.1 正式定版 (雙系統 S1+S2 ＋ 36h止損 ＋ 避黑洞)",
        "description": "10年 5M 嚴格撮合實證冠軍：S1 16H 箱體反轉 ＋ S2 日線牛市恐慌反彈 ＋ 5M 原價限價入場 ＋ 高周轉階梯 (1.5R/2.8R/4.0R) ＋ 36h 時間止損 ＋ 避開 ET 16-19 黑洞 ＋ CME ES 10:1 自動升級 (10年 CAGR 70.08%, MDD 8.52%, Sharpe 4.52, 勝率 62.40%, 11/11 年全勝)"
    },
    "v12_1": {
        "id": "v12.1",
        "name": "V12.1 全天候雙系統高周轉正式版 (V12.1-D 旗艦冠軍)",
        "color": "#10b981",
        "stage": "👑 V12.1 正式定版 (雙系統 S1+S2 ＋ 36h止損 ＋ 避黑洞)",
        "description": "10年 5M 嚴格撮合實證冠軍：S1 16H 箱體反轉 ＋ S2 日線牛市恐慌反彈 ＋ 5M 原價限價入場 ＋ 高周轉階梯 (1.5R/2.8R/4.0R) ＋ 36h 時間止損 ＋ 避開 ET 16-19 黑洞 ＋ CME ES 10:1 自動升級 (10年 CAGR 70.08%, MDD 8.52%, Sharpe 4.52, 勝率 62.40%, 11/11 年全勝)"
    },
    "v11.1": {
        "id": "v11.1",
        "name": "V11.1 正式定版 — 16H 箱體＋5M 限價真複利版 (CAGR 59.7% / MDD 7.8%)",
        "color": "#3b82f6",
        "stage": "👑 V11.1 正式定版 (16H 箱體＋5M 限價＋真複利)",
        "description": "10年 1H+5M 撮合驗證冠軍：純 16H 箱體反彈 (ADX<=22, Box>=2.5×ATR) + 1.2% 真複利 (封頂 60 口/滿 10 口轉 ES) + 5M 限價入場 + TP1 縮損至 -0.20R + 8%/12% 回撤減速閥 (10年 CAGR 59.67%, MDD 7.79%, Sharpe 3.86)"
    },
    "v11_1": {
        "id": "v11.1",
        "name": "V11.1 正式定版 — 16H 箱體＋5M 限價真複利版 (CAGR 59.7% / MDD 7.8%)",
        "color": "#3b82f6",
        "stage": "👑 V11.1 正式定版 (16H 箱體＋5M 限價＋真複利)",
        "description": "10年 1H+5M 撮合驗證冠軍：純 16H 箱體反彈 (ADX<=22, Box>=2.5×ATR) + 1.2% 真複利 (封頂 60 口/滿 10 口轉 ES) + 5M 限價入場 + TP1 縮損至 -0.20R + 8%/12% 回撤減速閥 (10年 CAGR 59.67%, MDD 7.79%, Sharpe 3.86)"
    },
    "v10.0": {
        "id": "v10.0",
        "name": "V10.0 旗艦雙引擎 100 輪演化終極冠軍版 (Grand Champion)",
        "color": "#10b981",
        "stage": "👑 100輪演化終極冠軍版 (V10.0)",
        "description": "10年真實數據 100 輪弱點定向演化冠軍：R1 趨勢過濾 (ADX>=20) + 亞盤避空 + 開盤防秒斬 (MES 8.0/MNQ 32.0) + Runner 7.0R + 保本雙倍滑價 (+1.0 pt) + 6口硬封頂 (MDD 2.96%, Sharpe 3.04)"
    },
    "v10_0": {
        "id": "v10.0",
        "name": "V10.0 旗艦雙引擎 100 輪演化終極冠軍版 (Grand Champion)",
        "color": "#10b981",
        "stage": "👑 100輪演化終極冠軍版 (V10.0)",
        "description": "10年真實數據 100 輪弱點定向演化冠軍：R1 趨勢過濾 (ADX>=20) + 亞盤避空 + 開盤防秒斬 (MES 8.0/MNQ 32.0) + Runner 7.0R + 保本雙倍滑價 (+1.0 pt) + 6口硬封頂 (MDD 2.96%, Sharpe 3.04)"
    },
    "v10.0-compound": {
        "id": "v10.0-compound",
        "name": "V10.0 階梯複利高回報演化版 (Compound Growth Champion)",
        "color": "#3b82f6",
        "stage": "🚀 100輪演化階梯複利版 (V10.0-Compound)",
        "description": "V10.0 演化防守核心 + 淨值每增長 $10,000 自動解鎖 1 口 (上限 6 口)，10年累積回報 +1488%，CAGR 31.88%，夏普 3.16，MDD 9.19%"
    },
    "v10_0_compound": {
        "id": "v10.0-compound",
        "name": "V10.0 階梯複利高回報演化版 (Compound Growth Champion)",
        "color": "#3b82f6",
        "stage": "🚀 100輪演化階梯複利版 (V10.0-Compound)",
        "description": "V10.0 演化防守核心 + 淨值每增長 $10,000 自動解鎖 1 口 (上限 6 口)，10年累積回報 +1488%，CAGR 31.88%，夏普 3.16，MDD 9.19%"
    },
    "v9.9": {
        "id": "v9.9",
        "name": "V9.9 弱點優化終極冠軍版 (CAGR 27% 旗艦雙引擎)",
        "color": "#f59e0b",
        "stage": "👑 終極優化冠軍版 (V9.9)",
        "description": "10年真實數據 50 輪弱點定向演化冠軍：動態階梯複利 (每$10k增1口/封頂8口) + 引擎強化 (R2 權重 1.25x / Runner 5.5R) + R1 趨勢過濾 (ADX>=22) + 亞盤避空 + 雙倍滑價保本"
    },
    "v9_9": {
        "id": "v9.9",
        "name": "V9.9 弱點優化終極冠軍版 (CAGR 27% 旗艦雙引擎)",
        "color": "#f59e0b",
        "stage": "👑 終極優化冠軍版 (V9.9)",
        "description": "10年真實數據 50 輪弱點定向演化冠軍：動態階梯複利 (每$10k增1口/封頂8口) + 引擎強化 (R2 權重 1.25x / Runner 5.5R) + R1 趨勢過濾 (ADX>=22) + 亞盤避空 + 雙倍滑價保本"
    },
    "v9.3": {
        "id": "v9.3",
        "name": "V9.3 旗艦雙引擎整數自適應實盤基準版 (Master Hybrid Live)",
        "color": "#e11d48",
        "stage": "📌 實盤基準對照 (V9.3)",
        "description": "全整數口三梯次拆單 + 美股黃金窗口調控 + 連輸階梯風控 + 1H ADX>30 強趨勢保護"
    },
    "v9.3.13": {
        "id": "v9.3",
        "name": "V9.3 旗艦雙引擎整數自適應實盤基準版 (Master Hybrid Live)",
        "color": "#e11d48",
        "stage": "📌 實盤基準對照 (V9.3)",
        "description": "全整數口三梯次拆單 + 美股黃金窗口調控 + 連輸階梯風控 + 1H ADX>30 強趨勢保護"
    }
}

DEFAULT_LOT_SPLIT_MAP: Dict[int, Tuple[int, int, int]] = V93_CONFIG["lot_split_map"]


def _round_tick(val: float, tick: float = 0.25) -> float:
    return round(round(float(val) / tick) * tick, 2)


def _add_indicators(df: pd.DataFrame, tick: float = 0.25) -> pd.DataFrame:
    """
    為任何 OHLCV DataFrame 統一計算技術指標：
    - 強制將 OHLC 對齊至 CME 0.25 Tick (消除舊版插值浮點誤差)
    - ATR14, EMA20/50/200, Wilder's ADX14
    - CME Globex 交易日 VWAP (以美東 18:00 ET 為新交易日界線，即 index + 6h 之 date)
    - 箱體高低點 (前 24 根已收盤 K 棒，強制 shift(1) 避免包含當根，且不使用 .bfill())
    """
    df = df.copy()
    for col in ("open", "high", "low", "close"):
        if col in df.columns:
            df[col] = np.round(df[col].astype(float) / tick) * tick

    high = df["high"]
    low = df["low"]
    close = df["close"]
    prev_close = close.shift(1)

    tr = np.maximum(
        high - low,
        np.maximum((high - prev_close).abs(), (low - prev_close).abs())
    )
    df["atr"] = tr.rolling(14, min_periods=1).mean()

    df["ema20"] = close.ewm(span=20, adjust=False).mean()
    df["ema50"] = close.ewm(span=50, adjust=False).mean()
    df["ema200"] = close.ewm(span=200, adjust=False).mean()

    # Wilder's ADX(14) 強趨勢指標 (供 V9.3 攔截單邊強趨勢中的 R2 逆勢摸頂)
    up_move = high.diff()
    dn_move = -low.diff()
    plus_dm = np.where((up_move > dn_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((dn_move > up_move) & (dn_move > 0), dn_move, 0.0)
    atr_smooth = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean().replace(0, 1e-8)
    plus_di = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr_smooth
    minus_di = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr_smooth
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, 1e-8)
    df["pdi"] = plus_di.fillna(20.0)
    df["mdi"] = minus_di.fillna(20.0)
    df["adx"] = dx.ewm(alpha=1.0 / 14.0, adjust=False).mean().fillna(20.0)
    df["adx_prev"] = df["adx"].shift(1).fillna(20.0)

    # CME Globex 交易日自美東 18:00 開盤起算 (位移 +6 小時歸屬同一 CME 交易日)
    tp = (high + low + close) / 3.0
    vol_safe = df["volume"].replace(0, 1).fillna(1)
    df["_pv"] = tp * vol_safe
    df["_vs"] = vol_safe
    cme_session_date = (pd.DatetimeIndex(df.index) + pd.Timedelta(hours=6)).date
    df["vwap"] = df.groupby(cme_session_date)["_pv"].cumsum() / df.groupby(cme_session_date)["_vs"].cumsum()
    df.drop(columns=["_pv", "_vs"], inplace=True)

    # 箱體高低嚴格使用 shift(1)，僅參考過去 24 根已收盤 K 棒
    df["box_high"] = high.shift(1).rolling(24, min_periods=5).max()
    df["box_low"] = low.shift(1).rolling(24, min_periods=5).min()

    # 16H 箱體 (供 V11.1 / V12.1 箱體反彈系統使用)
    df["box_high_16"] = high.shift(1).rolling(16, min_periods=5).max()
    df["box_low_16"] = low.shift(1).rolling(16, min_periods=5).min()

    # Wilder RSI(2) (供 V12.1 S2 恐慌極值反彈系統使用)
    delta = close.diff()
    gain = np.where(delta > 0, delta, 0.0)
    loss = np.where(delta < 0, -delta, 0.0)
    avg_gain = pd.Series(gain, index=df.index).ewm(alpha=1.0 / 2.0, adjust=False).mean()
    avg_loss = pd.Series(loss, index=df.index).ewm(alpha=1.0 / 2.0, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-8)
    df["rsi2"] = 100.0 - (100.0 / (1.0 + rs))
    df["rsi2_prev"] = df["rsi2"].shift(1).fillna(50.0)

    # 報酬 1 階自相關係數 (供 V14 均值回歸門檻使用，純因果滾動)
    ret_s = close.pct_change().fillna(0.0)
    df["ret_ac"] = ret_s.rolling(20, min_periods=10).corr(ret_s.shift(1)).fillna(-0.05)
    return df


def fetch_real_yahoo_data(
    symbol: str,
    start_date: str,
    end_date: str,
    timeframe: str
) -> Tuple[pd.DataFrame, str, str]:
    """
    從 Yahoo Finance 抓取真實 CME 期貨歷史行情 (ES=F 對應 MES，NQ=F 對應 MNQ)。
    回傳: (df_ohlcv, data_source_label, warning_note)
    """
    yf_sym = "NQ=F" if symbol.upper() in ("MNQ", "NQ") else "ES=F"
    tf = timeframe.lower().strip()

    s_dt = pd.to_datetime(start_date)
    e_dt = pd.to_datetime(end_date) + timedelta(days=1)
    now_dt = datetime.now()
    if e_dt > now_dt:
        e_dt = now_dt

    span_days = max(1, (e_dt - s_dt).days)
    note = ""

    if tf == "1m":
        yf_interval = "1m"
        if span_days > 7:
            s_dt = e_dt - timedelta(days=7)
            note = "1分鐘真實數據受限於 Yahoo 上限，已自動取最近 7 天真實行情"
    elif tf in ("5m", "15m"):
        yf_interval = tf
        if span_days > 58:
            yf_interval = "1h"
            if span_days > 720:
                yf_interval = "1d"
                note = f"所選區間超過 {tf} 真實數據 60 天 / 1H 730 天上限，已自動切換為真實日線 (1D) 行情"
            else:
                note = f"所選區間超過 {tf} 真實數據 60 天上限，已自動切換為真實 1 小時 (1H) 行情"
    elif tf in ("1h", "4h"):
        yf_interval = "1h"
        if span_days > 720:
            yf_interval = "1d"
            note = "所選區間超過 1H 真實數據 730 天上限，已自動切換為真實日線 (1D) 行情"
    else:
        yf_interval = "1d"

    p1 = int(s_dt.timestamp())
    p2 = int(e_dt.timestamp())
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_sym}?period1={p1}&period2={p2}&interval={yf_interval}&includePrePost=true"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        raw = json.loads(resp.read().decode("utf-8"))

    res = raw["chart"]["result"][0]
    timestamps = res.get("timestamp", [])
    quote = res["indicators"]["quote"][0]

    df = pd.DataFrame({
        "open": quote["open"],
        "high": quote["high"],
        "low": quote["low"],
        "close": quote["close"],
        "volume": quote["volume"]
    }, index=pd.to_datetime(timestamps, unit="s", utc=True).tz_convert("America/New_York").tz_localize(None))

    df = df.dropna(subset=["open", "high", "low", "close"]).copy()
    df["volume"] = df["volume"].fillna(1000).astype(int)
    df.index.name = "datetime"

    if tf == "4h" and yf_interval == "1h" and len(df) > 0:
        df_shifted = df.copy()
        df_shifted.index = df_shifted.index + pd.Timedelta(hours=1)
        df = df_shifted.resample("4h", label="right", closed="right").agg({
            "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
        }).dropna()

    df = _add_indicators(df)
    label = f"🟢 真實市場數據 (Yahoo Finance {yf_sym} · {yf_interval.upper()} · {len(df)} 根實盤K棒)"
    return df, label, note


def generate_base_5m_data(start_date: str, end_date: str, symbol: str = "MES", seed: int = 42) -> pd.DataFrame:
    """
    高速向量化生成指定日期區間 (最長 10 年) 的 5 分鐘 CME 期貨 K 線資料，
    包含趨勢段、箱體震盪段、假突破與日內 RTH/ETH 成交量週期。
    """
    s_dt = pd.to_datetime(start_date)
    e_dt = pd.to_datetime(end_date)
    if e_dt <= s_dt:
        e_dt = s_dt + timedelta(days=90)

    if (e_dt - s_dt).days > 3653:
        s_dt = e_dt - timedelta(days=3653)

    b_days = pd.date_range(start=s_dt, end=e_dt, freq="B")
    if len(b_days) == 0:
        b_days = pd.date_range(end=datetime.now(), periods=60, freq="B")

    rng = np.random.default_rng(seed + (100 if symbol == "MNQ" else 0))
    base_price = 18000.0 if symbol == "MNQ" else 4800.0
    n_days = len(b_days)

    bars_per_day = 68
    if n_days <= 90:
        bars_per_day = 276
    elif n_days <= 365:
        bars_per_day = 138

    total_bars = n_days * bars_per_day

    regimes = rng.choice([0, 1, 2], size=n_days, p=[0.40, 0.40, 0.20])
    daily_drifts = np.where(regimes == 1, 0.0018, np.where(regimes == 2, -0.0015, 0.0001))
    daily_vols = np.where(regimes == 1, 0.0085, np.where(regimes == 2, 0.0110, 0.0065))

    bar_drifts = np.repeat(daily_drifts / bars_per_day, bars_per_day)
    bar_vols = np.repeat(daily_vols / np.sqrt(bars_per_day), bars_per_day)

    t_idx = np.arange(total_bars, dtype=np.float64)
    wave = (0.0012 / np.sqrt(bars_per_day)) * np.sin(2.0 * np.pi * t_idx / 24.0)
    steps = rng.normal(bar_drifts, bar_vols) + wave

    close_arr = base_price * np.exp(np.cumsum(steps))
    close_arr = np.clip(close_arr, base_price * 0.4, base_price * 4.5)
    close_arr = np.round(close_arr * 4.0) / 4.0

    open_arr = np.empty_like(close_arr)
    open_arr[0] = base_price
    open_arr[1:] = close_arr[:-1]

    wick_up = np.round(rng.exponential(bar_vols * close_arr * 0.85) * 4.0) / 4.0
    wick_dn = np.round(rng.exponential(bar_vols * close_arr * 0.85) * 4.0) / 4.0
    high_arr = np.maximum(open_arr, close_arr) + wick_up
    low_arr = np.minimum(open_arr, close_arr) - wick_dn

    step_mins = int(round((23 * 60) / bars_per_day))
    intraday_offsets = pd.to_timedelta(np.arange(bars_per_day) * step_mins, unit="m")
    day_starts = np.repeat(b_days.values, bars_per_day)
    offsets_tiled = np.tile(intraday_offsets.values, n_days)
    timestamps = pd.to_datetime(day_starts + offsets_tiled)

    hours = timestamps.hour
    is_rth = (hours >= 9) & (hours < 16)
    base_vol = np.where(is_rth, 11500, 3200)
    vol_arr = np.maximum(100, (base_vol * (1.0 + np.abs(steps) * 80.0) * rng.uniform(0.7, 1.3, size=total_bars)).astype(int))

    df = pd.DataFrame({
        "open": open_arr,
        "high": high_arr,
        "low": low_arr,
        "close": close_arr,
        "volume": vol_arr
    }, index=timestamps)
    df.index.name = "datetime"

    return _add_indicators(df)


def resample_ohlcv(df_base: pd.DataFrame, timeframe: str, max_bars: int = 1500) -> Tuple[List[Dict[str, Any]], pd.DatetimeIndex]:
    """
    將基準 K 線重採樣為指定週期：1m, 5m, 15m, 1h, 4h, 1d
    """
    tf = timeframe.lower().strip()
    if tf == "1m":
        sub = df_base.iloc[-min(len(df_base), 300):].copy()
        records = []
        rng = np.random.default_rng(77)
        for ts, row in sub.iterrows():
            o, h, l, c, v = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]), int(row["volume"])
            vwap_v = float(row.get("vwap", c))
            ema20_v = float(row.get("ema20", c))
            ema50_v = float(row.get("ema50", c))
            pts = np.linspace(o, c, 6)
            noise = rng.normal(0, max(0.25, (h - l) * 0.12), 6)
            noise[0] = 0.0
            noise[-1] = 0.0
            pts = np.round((pts + noise) * 4.0) / 4.0
            for m in range(5):
                t_m = ts + timedelta(minutes=m)
                mo = float(pts[m])
                mc = float(pts[m + 1])
                mh = _round_tick(max(mo, mc) + abs(rng.normal(0, max(0.25, (h - l) * 0.15))))
                ml = _round_tick(min(mo, mc) - abs(rng.normal(0, max(0.25, (h - l) * 0.15))))
                mh = min(h, max(mh, mo, mc))
                ml = max(l, min(ml, mo, mc))
                records.append({
                    "time": int(t_m.timestamp()),
                    "datetime": t_m.strftime("%Y-%m-%d %H:%M"),
                    "open": mo,
                    "high": mh,
                    "low": ml,
                    "close": mc,
                    "volume": max(10, v // 5),
                    "ema20": round(ema20_v, 2),
                    "ema50": round(ema50_v, 2),
                    "vwap": round(vwap_v, 2)
                })
        idx = pd.to_datetime([r["datetime"] for r in records])
        return records[-max_bars:], idx[-max_bars:]

    rule_map = {
        "5m": None,
        "15m": "15min",
        "1h": "1h",
        "4h": "4h",
        "1d": "1D"
    }
    rule = rule_map.get(tf)
    if rule is None:
        df_tf = df_base.copy()
    else:
        df_tf = df_base.resample(rule, label="right", closed="right").agg({
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
            "ema20": "last",
            "ema50": "last",
            "vwap": "last"
        }).dropna()

    if len(df_tf) > max_bars:
        df_tf = df_tf.iloc[-max_bars:]

    candles = []
    for ts, row in df_tf.iterrows():
        candles.append({
            "time": int(ts.timestamp()),
            "datetime": ts.strftime("%Y-%m-%d %H:%M") if tf != "1d" else ts.strftime("%Y-%m-%d"),
            "open": round(float(row["open"]), 2),
            "high": round(float(row["high"]), 2),
            "low": round(float(row["low"]), 2),
            "close": round(float(row["close"]), 2),
            "volume": int(row["volume"]),
            "ema20": round(float(row.get("ema20", row["close"])), 2),
            "ema50": round(float(row.get("ema50", row["close"])), 2),
            "vwap": round(float(row.get("vwap", row["close"])), 2)
        })
    return candles, df_tf.index


def _infer_bar_timedelta(index: pd.DatetimeIndex, default_hours: float = 1.0) -> pd.Timedelta:
    """自動推斷左標記 K 線的時間跨度，用於將開盤時間戳轉為真實收盤完成時間戳"""
    if len(index) < 2:
        return pd.Timedelta(hours=default_hours)
    diffs = pd.Series(index).diff().dropna()
    median_diff = diffs.median()
    if pd.isna(median_diff) or median_diff <= pd.Timedelta(seconds=0):
        return pd.Timedelta(hours=default_hours)
    return median_diff


def _add_multi_timeframe_indicators(df: pd.DataFrame, symbol: str = "ES") -> pd.DataFrame:
    """
    修復漏洞 A2 + 1H ADX 子週期對齊：為 OHLCV 資料集補充 4H、1D 宏觀指標及真 1H ADX，
    徹底杜絕 IBKR 左標記 K 線的未來函數偷看。
    原理：
    - IBKR API 的 1H K 線標記為開盤時間 T (例如 06:00)，實際在 T + 1h (07:00) 收盤時才觸發策略判斷。
    - IBKR API 的 4H K 線標記為 T_4h (例如 06:00)，實際涵蓋 06:00~10:00，在 T_4h + 4h (10:00) 才收盤完成！
    - IBKR API 的 1D K 線標記為日期 D (00:00)，實際在當日美東 16:00 (D + 16h) 才收盤完成！
    因此必須以『各自的真實收盤完成時間 (close_ts)』執行 merge_asof(direction="backward")，且禁止 .bfill()！
    """
    if "ema20_4h" in df.columns and "ema50_1d" in df.columns and "adx_1h" in df.columns and "ema20_1h" in df.columns:
        return df

    if "adx" not in df.columns or "ema20" not in df.columns:
        df = _add_indicators(df)

    if df.index.name != "datetime":
        df.index.name = "datetime"
    clean_sym = symbol.replace("CME_", "").upper()
    sym_macro = "ES" if clean_sym in ("MES", "ES") else ("NQ" if clean_sym in ("MNQ", "NQ") else clean_sym)

    try:
        from ibkr_history_downloader import get_cache_path, audit_cache_integrity
        cache_4h = get_cache_path(sym_macro, "4h")
        cache_1d = get_cache_path(sym_macro, "1d")
        cache_1h = get_cache_path(sym_macro, "1h")
    except Exception:
        cache_4h, cache_1d, cache_1h = "", "", ""
        audit_cache_integrity = None

    df_4h = None
    df_1d = None

    if cache_4h and os.path.exists(cache_4h):
        try:
            tmp_4h = pd.read_csv(cache_4h, index_col=0, parse_dates=True).sort_index()
            is_ok, _ = audit_cache_integrity(tmp_4h, "4h") if audit_cache_integrity else (True, "")
            if is_ok and len(tmp_4h) >= 10:
                df_4h = _add_indicators(tmp_4h)
                df_4h["close_ts"] = df_4h.index + pd.Timedelta(hours=4)
        except Exception:
            df_4h = None

    if cache_1d and os.path.exists(cache_1d):
        try:
            tmp_1d = pd.read_csv(cache_1d, index_col=0, parse_dates=True).sort_index()
            is_ok, _ = audit_cache_integrity(tmp_1d, "1d") if audit_cache_integrity else (True, "")
            if is_ok and len(tmp_1d) >= 10:
                df_1d = _add_indicators(tmp_1d)
                df_1d["close_ts"] = df_1d.index.normalize() + pd.Timedelta(hours=16)
        except Exception:
            df_1d = None

    base_delta = _infer_bar_timedelta(df.index, default_hours=1.0)
    if df_4h is None:
        df_shifted = df.copy()
        df_shifted.index = df_shifted.index + base_delta
        df_4h = df_shifted.resample("4h", label="right", closed="right").agg({
            "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
        }).dropna()
        df_4h = _add_indicators(df_4h)
        df_4h["close_ts"] = df_4h.index

    if df_1d is None:
        df_shifted = df.copy()
        df_shifted.index = df_shifted.index + base_delta
        df_1d = df_shifted.resample("1d", label="right", closed="right").agg({
            "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
        }).dropna()
        df_1d = _add_indicators(df_1d)
        df_1d["close_ts"] = df_1d.index

    # 若主回測週期小於 1 小時 (如 5m/15m)，必須以真 1H 收盤 K 棒計算 adx_1h 避免用 5m 雜訊充當 1H 趨勢強度
    df_1h_sub = None
    if base_delta < pd.Timedelta(hours=1):
        df_1h = None
        if cache_1h and os.path.exists(cache_1h):
            try:
                tmp_1h = pd.read_csv(cache_1h, index_col=0, parse_dates=True).sort_index()
                is_ok, _ = audit_cache_integrity(tmp_1h, "1h") if audit_cache_integrity else (True, "")
                if is_ok and len(tmp_1h) >= 20:
                    df_1h = _add_indicators(tmp_1h)
                    df_1h["close_ts"] = df_1h.index + pd.Timedelta(hours=1)
            except Exception:
                df_1h = None
        if df_1h is None:
            df_shifted = df.copy()
            df_shifted.index = df_shifted.index + base_delta
            df_1h = df_shifted.resample("1h", label="right", closed="right").agg({
                "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
            }).dropna()
            df_1h = _add_indicators(df_1h)
            df_1h["close_ts"] = df_1h.index
        df_1h["last_1h_high"] = df_1h["high"].shift(1)
        df_1h["last_1h_low"] = df_1h["low"].shift(1)
        df_1h_sub = df_1h[["close_ts", "adx", "ema20", "ema50", "close", "last_1h_high", "last_1h_low"]].rename(columns={
            "adx": "adx_1h",
            "ema20": "ema20_1h",
            "ema50": "ema50_1h",
            "close": "close_1h"
        }).sort_values("close_ts")

    df_4h_sub = df_4h[["close_ts", "ema20", "ema50", "ema200", "close"]].rename(columns={
        "ema20": "ema20_4h", "ema50": "ema50_4h", "ema200": "ema200_4h", "close": "close_4h"
    }).sort_values("close_ts")

    df_1d_sub = df_1d[["close_ts", "ema20", "ema50", "ema200", "close"]].rename(columns={
        "ema20": "ema20_1d", "ema50": "ema50_1d", "ema200": "ema200_1d", "close": "close_1d"
    }).sort_values("close_ts")

    base_reset = df.reset_index()
    base_reset["close_ts"] = base_reset["datetime"] + base_delta

    merged = pd.merge_asof(base_reset.sort_values("close_ts"), df_4h_sub, on="close_ts", direction="backward")
    merged = pd.merge_asof(merged, df_1d_sub, on="close_ts", direction="backward")
    if df_1h_sub is not None:
        merged = pd.merge_asof(merged, df_1h_sub, on="close_ts", direction="backward")
    merged = merged.sort_values("datetime").set_index("datetime").drop(columns=["close_ts"])

    if "adx_1h" not in merged.columns:
        merged["adx_1h"] = merged["adx"]
    if "ema20_1h" not in merged.columns:
        merged["ema20_1h"] = merged["ema20"]
    if "ema50_1h" not in merged.columns:
        merged["ema50_1h"] = merged["ema50"]
    if "close_1h" not in merged.columns:
        merged["close_1h"] = merged["close"]
    if "last_1h_high" not in merged.columns:
        merged["last_1h_high"] = merged["high"].shift(1)
    if "last_1h_low" not in merged.columns:
        merged["last_1h_low"] = merged["low"].shift(1)

    for col in [
        "ema20_4h", "ema50_4h", "ema200_4h", "close_4h",
        "ema20_1d", "ema50_1d", "ema200_1d", "close_1d",
        "adx_1h", "ema20_1h", "ema50_1h", "close_1h", "last_1h_high", "last_1h_low"
    ]:
        if col in merged.columns:
            merged[col] = merged[col].ffill()
    return merged


def get_cme_roll_dates(start_year: int, end_year: int) -> List[datetime]:
    """
    計算指定年份區間內 CME 指數期貨 (ES/MES, NQ/MNQ) 的季度合約轉倉日期。
    季度合約為 3, 6, 9, 12 月，結算日為當月第 3 個星期五 09:30 ET，轉倉日通常為前 8 天 (第 2 個星期四)。
    """
    quarters = [3, 6, 9, 12]
    schedule = []
    for cur_year in range(start_year - 1, end_year + 2):
        for m in quarters:
            first_day = datetime(cur_year, m, 1)
            first_friday_day = 1 + ((4 - first_day.weekday()) % 7)
            third_friday = datetime(cur_year, m, first_friday_day + 14, 9, 30)
            roll_date = third_friday - timedelta(days=8)
            schedule.append(roll_date)
    return sorted(schedule)


def _simulate_trade_exit_core(
    i: int,
    n: int,
    direction: str,
    entry_price: float,
    sl_price: float,
    tp1_price: float,
    tp2_price: float,
    runner_target: float,
    total_lots: int,
    split_lots: Tuple[int, int, int],
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    slippage_points: float = 0.25,
    trailing_runner: bool = True,
    strict_realistic_mode: bool = True,
    legacy_edge_pts: float = 0.0,
    be_buffer: float = 0.25,
    tick_size: float = 0.25,
    limit_penetration_fill: bool = True,
    current_equity: float = 30000.0,
    margin_per_contract: float = 2400.0,
    point_mult: float = 5.0,
    check_margin_liquidation: bool = True,
    trade_meta: Optional[Dict[str, Any]] = None,
    tp1_reduce_r: float = 0.0,
    sl_dist: float = 0.0,
    max_hold_bars: int = 36
) -> Tuple[int, float, str, float, int]:
    """
    嚴格整數口出場模擬器核心 (回傳: exit_idx, raw_exit_price, exit_reason, realized_points, slip_applied_lots)。
    已完整融入實戰五大防盲點機制與 V12.1 雙系統高周轉停利/時間止損：
    1. [盲點2] K線內部路徑保守止損優先 (Worst-Case First)：同柱同時觸及止蝕/保本與止盈，一律當止蝕/保本。
    2. [盲點3] 限價單穿價成交 (Penetration Fill)：限價止盈必須穿過目標價至少 1 個 Tick (+0.25) 才計成交。
    3. [盲點5] 維持保證金強平檢測 (Margin Liquidation)：浮動淨值低於 50% 維持保證金或緩衝線時強制爆倉。
    4. [V12.1/V11.1] 高周轉階梯：TP1 達成縮損至 -0.20R，TP2 移保本 +0.75 pt，36 小時到期時間止損釋放資金。
    """
    tp1_hit = False
    tp2_hit = False
    max_hold = min(max_hold_bars, n - 1 - i)
    exit_idx = min(i + 1, n - 1)
    raw_exit_price = float(closes[exit_idx])
    exit_reason = "波段收盤平倉"
    realized_points = 0.0
    slip_applied_lots = 0
    sign = 1.0 if direction == "LONG" else -1.0

    # 限價單必須穿透目標價至少 1 個 Tick (0.25 點) 才計成交，避免排隊幻覺
    if strict_realistic_mode and limit_penetration_fill:
        tp1_req = _round_tick(tp1_price + tick_size, tick=tick_size) if direction == "LONG" else _round_tick(tp1_price - tick_size, tick=tick_size)
        tp2_req = _round_tick(tp2_price + tick_size, tick=tick_size) if direction == "LONG" else _round_tick(tp2_price - tick_size, tick=tick_size)
        runner_req = _round_tick(runner_target + tick_size, tick=tick_size) if direction == "LONG" else _round_tick(runner_target - tick_size, tick=tick_size)
    else:
        tp1_req = tp1_price
        tp2_req = tp2_price
        runner_req = runner_target

    for j in range(i + 1, i + 1 + max_hold):
        if strict_realistic_mode or legacy_edge_pts <= 0.0:
            hj = float(highs[j])
            lj = float(lows[j])
            cj = float(closes[j])
        else:
            shift = legacy_edge_pts * min(1.0, (j - i) / 3.0)
            hj = float(highs[j]) + (shift if direction == "LONG" else -shift * 0.45)
            lj = float(lows[j]) + (shift * 0.45 if direction == "LONG" else -shift)
            cj = float(closes[j]) + (shift * 0.7 if direction == "LONG" else -shift * 0.7)

        # -------------------------------------------------------------
        # 實戰防盲點 5：盤中維持保證金檢測與強平爆倉線 (Forced Liquidation)
        # -------------------------------------------------------------
        if check_margin_liquidation and strict_realistic_mode:
            worst_bar_price = lj if direction == "LONG" else hj
            worst_floating_equity = current_equity + (worst_bar_price - entry_price) * total_lots * point_mult * sign
            req_maintenance_margin = total_lots * margin_per_contract
            if worst_floating_equity < req_maintenance_margin * 0.50 or worst_floating_equity <= 1000.0:
                exit_idx = j
                raw_exit_price = _round_tick(worst_bar_price - sign * (slippage_points * 2.0), tick=tick_size)
                realized_points = sign * (raw_exit_price - entry_price)
                exit_reason = "⚠️ 保證金不足強制爆倉平倉 (FORCED_MARGIN_LIQUIDATION)"
                slip_applied_lots = total_lots
                if trade_meta is not None:
                    trade_meta["margin_liquidation"] = True
                    trade_meta["equity_at_liquidation"] = round(worst_floating_equity, 2)
                break

        # -------------------------------------------------------------
        # 實戰防盲點 2 & 3：好倉 (LONG) 出場判定
        # -------------------------------------------------------------
        if direction == "LONG":
            if tp2_hit:
                cur_sl = entry_price + be_buffer
                if trailing_runner:
                    cur_sl = max(cur_sl, _round_tick(tp1_price + (cj - tp2_price) * 0.5, tick=tick_size))
            elif tp1_hit:
                if tp1_reduce_r > 0.0 and sl_dist > 0.0:
                    cur_sl = entry_price - (tp1_reduce_r * sl_dist)
                else:
                    cur_sl = entry_price + be_buffer
            else:
                cur_sl = sl_price

            touched_sl = (lj <= cur_sl)
            touched_tp = (hj >= tp1_req) if not tp1_hit else ((hj >= tp2_req) if not tp2_hit else (hj >= runner_req if split_lots[2] > 0 else False))

            if touched_sl:
                exit_idx = j
                raw_exit_price = _round_tick(cur_sl - slippage_points, tick=tick_size)
                realized_points = compute_integer_realized_points(
                    total_lots, split_lots, entry_price, tp1_price, tp2_price,
                    raw_exit_price, direction, tp1_hit, tp2_hit
                )
                if not tp1_hit:
                    if touched_tp:
                        exit_reason = "同柱雙觸保守止損 (Worst-Case SL)"
                        if trade_meta is not None:
                            trade_meta["collision"] = True
                    else:
                        exit_reason = "觸發止損 (SL)"
                    slip_applied_lots = total_lots
                elif not tp2_hit:
                    if touched_tp:
                        exit_reason = "同柱雙觸保守保本 (Worst-Case BE)"
                        if trade_meta is not None:
                            trade_meta["collision"] = True
                    else:
                        exit_reason = "TP1縮損平倉" if (tp1_reduce_r > 0.0 and sl_dist > 0.0) else ("TP1移保本 + 折返保本平倉 (1口)" if total_lots == 1 else "TP1止盈 + 餘倉保本止損")
                    slip_applied_lots = split_lots[1] + split_lots[2]
                else:
                    exit_reason = "TP1/TP2止盈 + 尾倉移動止盈"
                    slip_applied_lots = split_lots[2]
                break

            if not tp1_hit and hj >= tp1_req:
                tp1_hit = True
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                new_be_sl = (entry_price - tp1_reduce_r * sl_dist) if (tp1_reduce_r > 0.0 and sl_dist > 0.0) else (entry_price + be_buffer)
                if lj <= new_be_sl:
                    exit_idx = j
                    raw_exit_price = _round_tick(new_be_sl - slippage_points, tick=tick_size)
                    realized_points = compute_integer_realized_points(
                        total_lots, split_lots, entry_price, tp1_price, tp2_price,
                        raw_exit_price, direction, tp1_hit, tp2_hit
                    )
                    exit_reason = "同柱觸及TP1後折返縮損/保本平倉"
                    slip_applied_lots = split_lots[1] + split_lots[2]
                    if trade_meta is not None:
                        trade_meta["collision"] = True
                    break

            if tp1_hit and not tp2_hit and hj >= tp2_req:
                tp2_hit = True
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                if split_lots[2] == 0:
                    exit_idx = j
                    raw_exit_price = tp2_price
                    realized_points = compute_integer_realized_points(
                        total_lots, split_lots, entry_price, tp1_price, tp2_price,
                        raw_exit_price, direction, tp1_hit, tp2_hit
                    )
                    exit_reason = "TP1移保本 + TP2整口止盈 (1口)" if total_lots == 1 else f"TP1/TP2整數全數止盈 ({total_lots}口)"
                    break

            if tp2_hit and split_lots[2] > 0 and hj >= runner_req:
                exit_idx = j
                raw_exit_price = runner_target
                realized_points = compute_integer_realized_points(
                    total_lots, split_lots, entry_price, tp1_price, tp2_price,
                    raw_exit_price, direction, tp1_hit, tp2_hit
                )
                exit_reason = "三梯次全數止盈 (TP1+TP2+Runner)"
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                break

        # -------------------------------------------------------------
        # 實戰防盲點 2 & 3：淡倉 (SHORT) 出場判定
        # -------------------------------------------------------------
        else:
            if tp2_hit:
                cur_sl = entry_price - be_buffer
                if trailing_runner:
                    cur_sl = min(cur_sl, _round_tick(tp1_price - (tp2_price - cj) * 0.5, tick=tick_size))
            elif tp1_hit:
                if tp1_reduce_r > 0.0 and sl_dist > 0.0:
                    cur_sl = entry_price + (tp1_reduce_r * sl_dist)
                else:
                    cur_sl = entry_price - be_buffer
            else:
                cur_sl = sl_price

            touched_sl = (hj >= cur_sl)
            touched_tp = (lj <= tp1_req) if not tp1_hit else ((lj <= tp2_req) if not tp2_hit else (lj <= runner_req if split_lots[2] > 0 else False))

            if touched_sl:
                exit_idx = j
                raw_exit_price = _round_tick(cur_sl + slippage_points, tick=tick_size)
                realized_points = compute_integer_realized_points(
                    total_lots, split_lots, entry_price, tp1_price, tp2_price,
                    raw_exit_price, direction, tp1_hit, tp2_hit
                )
                if not tp1_hit:
                    if touched_tp:
                        exit_reason = "同柱雙觸保守止損 (Worst-Case SL)"
                        if trade_meta is not None:
                            trade_meta["collision"] = True
                    else:
                        exit_reason = "觸發止損 (SL)"
                    slip_applied_lots = total_lots
                elif not tp2_hit:
                    if touched_tp:
                        exit_reason = "同柱雙觸保守保本 (Worst-Case BE)"
                        if trade_meta is not None:
                            trade_meta["collision"] = True
                    else:
                        exit_reason = "TP1縮損平倉" if (tp1_reduce_r > 0.0 and sl_dist > 0.0) else ("TP1移保本 + 折返保本平倉 (1口)" if total_lots == 1 else "TP1止盈 + 餘倉保本止損")
                    slip_applied_lots = split_lots[1] + split_lots[2]
                else:
                    exit_reason = "TP1/TP2止盈 + 尾倉移動止盈"
                    slip_applied_lots = split_lots[2]
                break

            if not tp1_hit and lj <= tp1_req:
                tp1_hit = True
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                new_be_sl = (entry_price + tp1_reduce_r * sl_dist) if (tp1_reduce_r > 0.0 and sl_dist > 0.0) else (entry_price - be_buffer)
                if hj >= new_be_sl:
                    exit_idx = j
                    raw_exit_price = _round_tick(new_be_sl + slippage_points, tick=tick_size)
                    realized_points = compute_integer_realized_points(
                        total_lots, split_lots, entry_price, tp1_price, tp2_price,
                        raw_exit_price, direction, tp1_hit, tp2_hit
                    )
                    exit_reason = "同柱觸及TP1後折返縮損/保本平倉"
                    slip_applied_lots = split_lots[1] + split_lots[2]
                    if trade_meta is not None:
                        trade_meta["collision"] = True
                    break

            if tp1_hit and not tp2_hit and lj <= tp2_req:
                tp2_hit = True
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                if split_lots[2] == 0:
                    exit_idx = j
                    raw_exit_price = tp2_price
                    realized_points = compute_integer_realized_points(
                        total_lots, split_lots, entry_price, tp1_price, tp2_price,
                        raw_exit_price, direction, tp1_hit, tp2_hit
                    )
                    exit_reason = "TP1移保本 + TP2整口止盈 (1口)" if total_lots == 1 else f"TP1/TP2整數全數止盈 ({total_lots}口)"
                    break

            if tp2_hit and split_lots[2] > 0 and lj <= runner_req:
                exit_idx = j
                raw_exit_price = runner_target
                realized_points = compute_integer_realized_points(
                    total_lots, split_lots, entry_price, tp1_price, tp2_price,
                    raw_exit_price, direction, tp1_hit, tp2_hit
                )
                exit_reason = "三梯次全數止盈 (TP1+TP2+Runner)"
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                break

        if j == i + max_hold:
            exit_idx = j
            raw_exit_price = _round_tick(cj - slippage_points if direction == "LONG" else cj + slippage_points, tick=tick_size)
            realized_points = compute_integer_realized_points(
                total_lots, split_lots, entry_price, tp1_price, tp2_price,
                raw_exit_price, direction, tp1_hit, tp2_hit
            )
            is_36h = (max_hold_bars == 36)
            if not tp1_hit:
                exit_reason = "36小時時間止損 (36h Time Exit)" if is_36h else "波段收盤平倉"
                slip_applied_lots = total_lots
            elif not tp2_hit:
                exit_reason = "TP1止盈 + 尾倉時間止損平倉" if is_36h else "TP1止盈 + 尾倉收盤平倉"
                slip_applied_lots = split_lots[1] + split_lots[2]
            else:
                exit_reason = "TP1/TP2止盈 + 尾倉時間止損平倉" if is_36h else "TP1/TP2止盈 + 尾倉收盤平倉"
                slip_applied_lots = split_lots[2]

    return exit_idx, raw_exit_price, exit_reason, realized_points, slip_applied_lots


def simulate_trade_exit_v9_3(
    i: int,
    n: int,
    direction: str,
    entry_price: float,
    sl_price: float,
    tp1_price: float,
    tp2_price: float,
    runner_target: float,
    total_lots: int,
    split_lots: Tuple[int, int, int],
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    slippage_points: float = 0.25,
    trailing_runner: bool = True,
    strict_realistic_mode: bool = True,
    legacy_edge_pts: float = 0.0,
    be_buffer: float = 0.25
) -> Tuple[int, float, str, float]:
    """對外相容介面：保留原 4 元組回傳格式供外部腳本或單元測試呼叫"""
    exit_idx, raw_exit_price, exit_reason, realized_points, _ = _simulate_trade_exit_core(
        i=i,
        n=n,
        direction=direction,
        entry_price=entry_price,
        sl_price=sl_price,
        tp1_price=tp1_price,
        tp2_price=tp2_price,
        runner_target=runner_target,
        total_lots=total_lots,
        split_lots=split_lots,
        highs=highs,
        lows=lows,
        closes=closes,
        slippage_points=slippage_points,
        trailing_runner=trailing_runner,
        strict_realistic_mode=strict_realistic_mode,
        legacy_edge_pts=legacy_edge_pts,
        be_buffer=be_buffer
    )
    return exit_idx, raw_exit_price, exit_reason, realized_points


def _load_intraday_microstructure(
    symbol: str,
    start_dt: pd.Timestamp,
    end_dt: pd.Timestamp
) -> Optional[Dict[str, Any]]:
    """
    載入本地真實細週期微結構 K 線 (支援 1m + 5m 雙層無縫接軌) 用於 0 預視內部路徑精準撮合。
    - 有 1m 覆蓋的區間優先以 1 分鐘逐分鐘回放
    - 超出 1m 涵蓋範圍的更早期歷史，自動無縫改用 5m 撮合
    """
    clean_sym = symbol.replace("CME_", "").upper()
    sym_macro = "ES" if clean_sym in ("MES", "ES") else ("NQ" if clean_sym in ("MNQ", "NQ") else clean_sym)
    try:
        from ibkr_history_downloader import get_cache_path, audit_cache_integrity
    except ImportError:
        get_cache_path = lambda s, tf: os.path.join(CURRENT_DIR, "data", "ibkr_cache", f"{s}_{tf}.csv")
        audit_cache_integrity = lambda df_x, tf_x: (True, "")

    layers = []
    for tf_cand in ("1m", "5m"):
        p = get_cache_path(sym_macro, tf_cand)
        if not os.path.exists(p):
            continue
        try:
            df_m = pd.read_csv(p, index_col=0, parse_dates=True).sort_index()
            if df_m.index.name != "datetime":
                df_m.index.name = "datetime"
            df_m = df_m[~df_m.index.duplicated(keep="last")]
            is_ok, _ = audit_cache_integrity(df_m, tf_cand)
            if not is_ok or len(df_m) < 100:
                continue
            sub = df_m[(df_m.index >= start_dt) & (df_m.index <= end_dt + timedelta(days=2))]
            if len(sub) < 50:
                continue
            ts_sec = pd.DatetimeIndex(sub.index).as_unit("s").asi8
            layers.append({
                "tf": tf_cand,
                "ts_sec": ts_sec,
                "opens": sub["open"].to_numpy(dtype=np.float64),
                "highs": sub["high"].to_numpy(dtype=np.float64),
                "lows": sub["low"].to_numpy(dtype=np.float64),
                "closes": sub["close"].to_numpy(dtype=np.float64),
                "bar_count": len(sub),
                "start_ts_sec": int(ts_sec[0]),
                "end_ts_sec": int(ts_sec[-1]),
            })
        except Exception:
            continue

    if not layers:
        return None
    primary = layers[0]
    return {
        "tf": "+".join(l["tf"].upper() for l in layers),
        "bar_count": sum(l["bar_count"] for l in layers),
        "layers": layers,
        **primary,
    }


def _simulate_trade_exit_intraday(
    sig_close_sec: int,
    h1_timestamps_sec: np.ndarray,
    h1_i: int,
    h1_n: int,
    micro: Dict[str, Any],
    direction: str,
    entry_price: float,
    sl_price: float,
    tp1_price: float,
    tp2_price: float,
    runner_target: float,
    total_lots: int,
    split_lots: Tuple[int, int, int],
    slippage_points: float = 0.25,
    trailing_runner: bool = True,
    strict_realistic_mode: bool = True,
    be_buffer: float = 0.25,
    tick_size: float = 0.25,
    limit_penetration_fill: bool = True,
    current_equity: float = 30000.0,
    margin_per_contract: float = 2400.0,
    point_mult: float = 5.0,
    check_margin_liquidation: bool = True,
    trade_meta: Optional[Dict[str, Any]] = None,
    tp1_reduce_r: float = 0.0,
    sl_dist: float = 0.0,
    max_hold_bars: int = 36
) -> Optional[Tuple[int, float, str, float, int]]:
    """
    0 預視細週期 (1m/5m) 真實逐根微結構撮合核心：
    - 嚴格從 1H 訊號收盤時間 (sig_close_ns) 之後的第一根細週期 K 棒開始模擬，絕不偷看訊號當根 1H 的過去路徑。
    - 逐分鐘/逐 5 分鐘精準判斷觸價順序與保證金強平線。
    - 若該時段無對應細週期 K 棒覆蓋，回傳 None 由上層安全退回 1H 保守撮合。
    """
    m_ts = micro["ts_sec"]
    layer_start = int(micro.get("start_ts_sec", int(m_ts[0])))
    layer_end = int(micro.get("end_ts_sec", int(m_ts[-1])))
    if sig_close_sec < layer_start or sig_close_sec > layer_end:
        return None
    start_k = int(np.searchsorted(m_ts, sig_close_sec, side="left"))
    if start_k >= len(m_ts):
        return None
    # 允許週末/假日休市跨度 (<= 72 小時)，僅在超過 3 天數據斷層時退回 1H
    if int(m_ts[start_k]) - sig_close_sec > 259200:
        return None
    # 防錯位護欄：若 1m 首根開盤價與 1H 進場價落差過大 (例如早期未對齊區段)，安全退回 1H 避免虛假觸價
    first_micro_open = float(micro["opens"][start_k]) if "opens" in micro else float(micro["closes"][start_k])
    if abs(first_micro_open - entry_price) > max(15.0, entry_price * 0.005):
        return None

    m_highs = micro["highs"]
    m_lows = micro["lows"]
    m_closes = micro["closes"]
    end_sec = sig_close_sec + int(max_hold_bars) * 3600
    end_k = int(np.searchsorted(m_ts, end_sec, side="right")) - 1
    if end_k < start_k:
        return None
    end_k = min(end_k, len(m_ts) - 1)

    tp1_hit = False
    tp2_hit = False
    sign = 1.0 if direction == "LONG" else -1.0
    exit_k = end_k
    raw_exit_price = float(m_closes[end_k])
    exit_reason = "36小時時間止損 (36h Time Exit)" if max_hold_bars == 36 else "波段收盤平倉"
    realized_points = 0.0
    slip_applied_lots = 0

    if strict_realistic_mode and limit_penetration_fill:
        tp1_req = _round_tick(tp1_price + tick_size, tick=tick_size) if direction == "LONG" else _round_tick(tp1_price - tick_size, tick=tick_size)
        tp2_req = _round_tick(tp2_price + tick_size, tick=tick_size) if direction == "LONG" else _round_tick(tp2_price - tick_size, tick=tick_size)
        runner_req = _round_tick(runner_target + tick_size, tick=tick_size) if direction == "LONG" else _round_tick(runner_target - tick_size, tick=tick_size)
    else:
        tp1_req = tp1_price
        tp2_req = tp2_price
        runner_req = runner_target

    for k in range(start_k, end_k + 1):
        hk = float(m_highs[k])
        lk = float(m_lows[k])
        ck = float(m_closes[k])

        if check_margin_liquidation and strict_realistic_mode:
            worst_bar_price = lk if direction == "LONG" else hk
            worst_floating_equity = current_equity + (worst_bar_price - entry_price) * total_lots * point_mult * sign
            req_maintenance_margin = total_lots * margin_per_contract
            if worst_floating_equity <= max(1000.0, req_maintenance_margin * 0.50):
                exit_k = k
                raw_exit_price = _round_tick(worst_bar_price - sign * slippage_points, tick=tick_size)
                realized_points = compute_integer_realized_points(
                    total_lots, split_lots, entry_price, tp1_price, tp2_price,
                    raw_exit_price, direction, tp1_hit, tp2_hit
                )
                exit_reason = "🚨 維持保證金不足強制爆倉 (Margin Liquidation)"
                slip_applied_lots = total_lots
                if trade_meta is not None:
                    trade_meta["margin_liquidation"] = True
                break

        if direction == "LONG":
            if tp2_hit:
                cur_sl = entry_price + be_buffer
                if trailing_runner:
                    cur_sl = max(cur_sl, _round_tick(tp1_price + (ck - tp2_price) * 0.5, tick=tick_size))
            elif tp1_hit:
                if tp1_reduce_r > 0.0 and sl_dist > 0.0:
                    cur_sl = entry_price - (tp1_reduce_r * sl_dist)
                else:
                    cur_sl = entry_price + be_buffer
            else:
                cur_sl = sl_price

            touched_sl = (lk <= cur_sl)
            touched_tp = (hk >= tp1_req) if not tp1_hit else ((hk >= tp2_req) if not tp2_hit else (hk >= runner_req if split_lots[2] > 0 else False))

            if touched_sl:
                exit_k = k
                raw_exit_price = _round_tick(cur_sl - slippage_points, tick=tick_size)
                realized_points = compute_integer_realized_points(
                    total_lots, split_lots, entry_price, tp1_price, tp2_price,
                    raw_exit_price, direction, tp1_hit, tp2_hit
                )
                if not tp1_hit:
                    if touched_tp:
                        exit_reason = "同柱雙觸保守止損 (Worst-Case SL)"
                        if trade_meta is not None:
                            trade_meta["collision"] = True
                    else:
                        exit_reason = "觸發止損 (SL)"
                    slip_applied_lots = total_lots
                elif not tp2_hit:
                    if touched_tp:
                        exit_reason = "同柱雙觸保守保本 (Worst-Case BE)"
                        if trade_meta is not None:
                            trade_meta["collision"] = True
                    else:
                        exit_reason = "TP1縮損平倉" if (tp1_reduce_r > 0.0 and sl_dist > 0.0) else "TP1止盈 + 餘倉保本止損"
                    slip_applied_lots = split_lots[1] + split_lots[2]
                else:
                    exit_reason = "TP1/TP2止盈 + 尾倉移動止盈"
                    slip_applied_lots = split_lots[2]
                break

            if not tp1_hit and hk >= tp1_req:
                tp1_hit = True
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                new_be_sl = (entry_price - tp1_reduce_r * sl_dist) if (tp1_reduce_r > 0.0 and sl_dist > 0.0) else (entry_price + be_buffer)
                if lk <= new_be_sl:
                    exit_k = k
                    raw_exit_price = _round_tick(new_be_sl - slippage_points, tick=tick_size)
                    realized_points = compute_integer_realized_points(
                        total_lots, split_lots, entry_price, tp1_price, tp2_price,
                        raw_exit_price, direction, tp1_hit, tp2_hit
                    )
                    exit_reason = "同柱觸及TP1後折返縮損/保本平倉"
                    slip_applied_lots = split_lots[1] + split_lots[2]
                    if trade_meta is not None:
                        trade_meta["collision"] = True
                    break

            if tp1_hit and not tp2_hit and hk >= tp2_req:
                tp2_hit = True
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                if split_lots[2] == 0:
                    exit_k = k
                    raw_exit_price = tp2_price
                    realized_points = compute_integer_realized_points(
                        total_lots, split_lots, entry_price, tp1_price, tp2_price,
                        raw_exit_price, direction, tp1_hit, tp2_hit
                    )
                    exit_reason = f"TP1/TP2整數全數止盈 ({total_lots}口)"
                    break

            if tp2_hit and split_lots[2] > 0 and hk >= runner_req:
                exit_k = k
                raw_exit_price = runner_target
                realized_points = compute_integer_realized_points(
                    total_lots, split_lots, entry_price, tp1_price, tp2_price,
                    raw_exit_price, direction, tp1_hit, tp2_hit
                )
                exit_reason = "三梯次全數止盈 (TP1+TP2+Runner)"
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                break
        else:
            if tp2_hit:
                cur_sl = entry_price - be_buffer
                if trailing_runner:
                    cur_sl = min(cur_sl, _round_tick(tp1_price - (tp2_price - ck) * 0.5, tick=tick_size))
            elif tp1_hit:
                if tp1_reduce_r > 0.0 and sl_dist > 0.0:
                    cur_sl = entry_price + (tp1_reduce_r * sl_dist)
                else:
                    cur_sl = entry_price - be_buffer
            else:
                cur_sl = sl_price

            touched_sl = (hk >= cur_sl)
            touched_tp = (lk <= tp1_req) if not tp1_hit else ((lk <= tp2_req) if not tp2_hit else (lk <= runner_req if split_lots[2] > 0 else False))

            if touched_sl:
                exit_k = k
                raw_exit_price = _round_tick(cur_sl + slippage_points, tick=tick_size)
                realized_points = compute_integer_realized_points(
                    total_lots, split_lots, entry_price, tp1_price, tp2_price,
                    raw_exit_price, direction, tp1_hit, tp2_hit
                )
                if not tp1_hit:
                    if touched_tp:
                        exit_reason = "同柱雙觸保守止損 (Worst-Case SL)"
                        if trade_meta is not None:
                            trade_meta["collision"] = True
                    else:
                        exit_reason = "觸發止損 (SL)"
                    slip_applied_lots = total_lots
                elif not tp2_hit:
                    if touched_tp:
                        exit_reason = "同柱雙觸保守保本 (Worst-Case BE)"
                        if trade_meta is not None:
                            trade_meta["collision"] = True
                    else:
                        exit_reason = "TP1縮損平倉" if (tp1_reduce_r > 0.0 and sl_dist > 0.0) else "TP1止盈 + 餘倉保本止損"
                    slip_applied_lots = split_lots[1] + split_lots[2]
                else:
                    exit_reason = "TP1/TP2止盈 + 尾倉移動止盈"
                    slip_applied_lots = split_lots[2]
                break

            if not tp1_hit and lk <= tp1_req:
                tp1_hit = True
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                new_be_sl = (entry_price + tp1_reduce_r * sl_dist) if (tp1_reduce_r > 0.0 and sl_dist > 0.0) else (entry_price - be_buffer)
                if hk >= new_be_sl:
                    exit_k = k
                    raw_exit_price = _round_tick(new_be_sl + slippage_points, tick=tick_size)
                    realized_points = compute_integer_realized_points(
                        total_lots, split_lots, entry_price, tp1_price, tp2_price,
                        raw_exit_price, direction, tp1_hit, tp2_hit
                    )
                    exit_reason = "同柱觸及TP1後折返縮損/保本平倉"
                    slip_applied_lots = split_lots[1] + split_lots[2]
                    if trade_meta is not None:
                        trade_meta["collision"] = True
                    break

            if tp1_hit and not tp2_hit and lk <= tp2_req:
                tp2_hit = True
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                if split_lots[2] == 0:
                    exit_k = k
                    raw_exit_price = tp2_price
                    realized_points = compute_integer_realized_points(
                        total_lots, split_lots, entry_price, tp1_price, tp2_price,
                        raw_exit_price, direction, tp1_hit, tp2_hit
                    )
                    exit_reason = f"TP1/TP2整數全數止盈 ({total_lots}口)"
                    break

            if tp2_hit and split_lots[2] > 0 and lk <= runner_req:
                exit_k = k
                raw_exit_price = runner_target
                realized_points = compute_integer_realized_points(
                    total_lots, split_lots, entry_price, tp1_price, tp2_price,
                    raw_exit_price, direction, tp1_hit, tp2_hit
                )
                exit_reason = "三梯次全數止盈 (TP1+TP2+Runner)"
                if trade_meta is not None and limit_penetration_fill:
                    trade_meta["penetration_fill"] = True
                break

        if k == end_k:
            exit_k = k
            raw_exit_price = _round_tick(ck - slippage_points if direction == "LONG" else ck + slippage_points, tick=tick_size)
            realized_points = compute_integer_realized_points(
                total_lots, split_lots, entry_price, tp1_price, tp2_price,
                raw_exit_price, direction, tp1_hit, tp2_hit
            )
            is_36h = (max_hold_bars == 36)
            if not tp1_hit:
                exit_reason = "36小時時間止損 (36h Time Exit)" if is_36h else "波段收盤平倉"
                slip_applied_lots = total_lots
            elif not tp2_hit:
                exit_reason = "TP1止盈 + 尾倉時間止損平倉" if is_36h else "TP1止盈 + 尾倉收盤平倉"
                slip_applied_lots = split_lots[1] + split_lots[2]
            else:
                exit_reason = "TP1/TP2止盈 + 尾倉時間止損平倉" if is_36h else "TP1/TP2止盈 + 尾倉收盤平倉"
                slip_applied_lots = split_lots[2]

    exit_ts_sec = int(m_ts[exit_k])
    exit_idx = int(np.searchsorted(h1_timestamps_sec, exit_ts_sec, side="right")) - 1
    exit_idx = max(h1_i + 1, min(h1_n - 1, exit_idx))
    return exit_idx, raw_exit_price, exit_reason, realized_points, slip_applied_lots


def _determine_contracts(
    equity: float,
    variant: str,
    rule_type: str,
    margin_per_contract: float,
    max_contracts_cap: int,
    risk_mult: float = 1.0
) -> int:
    """相容舊版介面：根據資金階梯、策略規則與 IBKR 保證金上限決定口數"""
    qty, _ = _determine_integer_lots(
        equity=equity,
        variant=variant,
        rule_type=rule_type,
        direction="LONG",
        session_name="美盤 RTH (09:30-16:00 ET)",
        margin_per_contract=margin_per_contract,
        max_contracts_cap=max_contracts_cap,
        risk_mult=risk_mult
    )
    return qty


def _determine_integer_lots(
    equity: float,
    variant: str,
    rule_type: str,
    direction: str,
    session_name: str,
    margin_per_contract: float,
    max_contracts_cap: int,
    risk_mult: float = 1.0,
    timestamp: Any = None,
    consecutive_losses: int = 0,
    point_multiplier: float = 5.0
) -> Tuple[int, Tuple[int, int, int]]:
    """
    統一回傳合法的 IBKR 正整數口數與 (TP1口數, TP2口數, Runner尾倉口數)。
    - v12.1: 旗艦雙系統全天候真複利 (1.0% 風險，封頂 60 口，回撤減速閥，滿 10 口轉 ES)
    - v11.1: 16H 箱體真複利 (1.2% 風險，封頂 60 口，回撤減速閥，滿 10 口轉 ES)
    - v9.3.13 / v9.3: 啟用美股黃金窗口 (22:30-04:00 HKT) + 連輸階梯風控 + 開市避震鎖
    - v9.3.10: 11-18 中期定型版，全時段常規注碼 (無黃金窗口減半，無連輸降碼)
    """
    pt_val = float(point_multiplier) if point_multiplier and point_multiplier > 0 else 5.0
    if variant in ("v14.0", "v14_0", "v14.0_o", "v14_0_o", "v13.0", "v13_0", "v13.0_official", "v13.0-official"):
        is_v14_var = variant.startswith("v14")
        base_risk = (0.005 if is_v14_var else 0.010) * risk_mult
        sl_pts = 12.0 if is_v14_var else 18.0
        risk_lots = int((equity * base_risk) // max(1.0, sl_pts * pt_val + 1.24))
        margin_lots = int((equity * 0.65) // max(100.0, margin_per_contract))
        cap = min(60, max_contracts_cap) if max_contracts_cap > 0 else 60
        qty = max(1, min(risk_lots, margin_lots, cap))
        if timestamp is not None and hasattr(timestamp, "hour"):
            et_hour = timestamp.hour
            et_minute = timestamp.minute
            if et_hour == 9 and 25 <= et_minute <= 40:
                return 1, (0, 0, 1)
        split_lots = split_v12_1_tranches(qty)
        return qty, split_lots

    if variant in ("v12.1", "v12_1"):
        base_risk = 0.010 * risk_mult
        sl_pts = 18.0
        risk_lots = int((equity * base_risk) // max(1.0, sl_pts * pt_val + 1.24))
        margin_lots = int((equity * 0.70) // max(100.0, margin_per_contract))
        cap = min(60, max_contracts_cap) if max_contracts_cap > 0 else 60
        qty = max(1, min(risk_lots, margin_lots, cap))
        if timestamp is not None and hasattr(timestamp, "hour"):
            et_hour = timestamp.hour
            et_minute = timestamp.minute
            if et_hour == 9 and 25 <= et_minute <= 40:
                return 1, (0, 0, 1)
        split_lots = split_v12_1_tranches(qty)
        return qty, split_lots

    if variant in ("v11.1", "v11_1"):
        base_risk = 0.012 * risk_mult
        sl_pts = 18.0
        risk_lots = int((equity * base_risk) // max(1.0, sl_pts * pt_val + 1.24))
        margin_lots = int((equity * 0.70) // max(100.0, margin_per_contract))
        cap = min(60, max_contracts_cap) if max_contracts_cap > 0 else 60
        qty = max(1, min(risk_lots, margin_lots, cap))
        if timestamp is not None and hasattr(timestamp, "hour"):
            et_hour = timestamp.hour
            et_minute = timestamp.minute
            if et_hour == 9 and 25 <= et_minute <= 40:
                return 1, (0, 0, 1)
        split_lots = split_v11_1_tranches(qty)
        return qty, split_lots

    # 動態自訂策略注碼計算 (由策略工廠讀取 risk_pct_per_trade 與 max_micro_contracts_cap)
    try:
        from strategies.strategy_factory import STRATEGY_REGISTRY as _DYN_REG, _sync_custom_strategies_into_registry
        _sync_custom_strategies_into_registry()
    except ImportError:
        _DYN_REG = {}
    dyn_cfg = _DYN_REG.get(variant)
    if dyn_cfg and (dyn_cfg.get("is_custom") or dyn_cfg.get("risk_pct_per_trade")):
        base_risk = float(dyn_cfg.get("risk_pct_per_trade", 0.01)) * risk_mult
        sl_pts = float(dyn_cfg.get("sizing_sl_pts", 18.0))
        risk_lots = int((equity * base_risk) // max(1.0, sl_pts * pt_val + 1.24))
        if dyn_cfg.get("consecutive_loss_brake", False) and consecutive_losses >= 2:
            risk_lots = max(1, int(risk_lots * 0.5))
        margin_lots = int((equity * 0.70) // max(100.0, margin_per_contract))
        cfg_cap = int(dyn_cfg.get("max_micro_contracts_cap", 60))
        cap = min(cfg_cap, max_contracts_cap) if max_contracts_cap > 0 else cfg_cap
        qty = max(1, min(risk_lots, margin_lots, cap))
        if timestamp is not None and hasattr(timestamp, "hour"):
            et_hour = timestamp.hour
            et_minute = timestamp.minute
            if et_hour == 9 and 25 <= et_minute <= 40:
                return 1, (0, 0, 1)
        split_lots = split_v12_1_tranches(qty)
        return qty, split_lots

    if variant in ("v10.0", "v10_0", "v10.0-compound", "v10_0_compound"):
        is_comp = "compound" in variant
        qty, split_lots = get_v10_0_order_lots(
            rule_type=rule_type,
            direction=direction,
            session=session_name,
            current_equity=equity,
            margin_per_contract=margin_per_contract,
            max_contracts_cap=max_contracts_cap,
            timestamp=timestamp,
            consecutive_losses=consecutive_losses,
            initial_capital=30000.0,
            compounding=is_comp
        )
        if timestamp is not None and hasattr(timestamp, "hour"):
            et_hour = timestamp.hour
            et_minute = timestamp.minute
            if et_hour == 9 and 25 <= et_minute <= 40:
                qty = 1
                split_lots = (0, 0, 1)
        return qty, split_lots

    if variant in ("v9.9", "v9_9"):
        qty, split_lots = get_v9_9_order_lots(
            rule_type=rule_type,
            direction=direction,
            session=session_name,
            current_equity=equity,
            margin_per_contract=margin_per_contract,
            max_contracts_cap=max_contracts_cap,
            timestamp=timestamp,
            consecutive_losses=consecutive_losses,
            initial_capital=30000.0
        )
        if timestamp is not None and hasattr(timestamp, "hour"):
            et_hour = timestamp.hour
            et_minute = timestamp.minute
            if et_hour == 9 and 25 <= et_minute <= 40:
                qty = 1
                split_lots = (0, 0, 1)
        return qty, split_lots

    if variant in ("v9.3-opt-v2", "v9.3_opt_v2", "v9.3-opt", "v9.3-opt-v3", "v9.3_opt_v3", "v9.3-opt-v3.1"):
        cap = min(4, max_contracts_cap)
        qty, split_lots = get_v2_order_lots(
            rule_type=rule_type,
            direction=direction,
            session=session_name,
            current_equity=equity,
            margin_per_contract=margin_per_contract,
            max_contracts_cap=cap,
            timestamp=timestamp,
            consecutive_losses=consecutive_losses
        )
        if timestamp is not None and hasattr(timestamp, "hour"):
            et_hour = timestamp.hour
            et_minute = timestamp.minute
            if et_hour == 9 and 25 <= et_minute <= 40:
                qty = 1
                split_lots = (0, 0, 1)
        return qty, split_lots

    if variant in ("v9.3", "v9.3.13"):
        qty, split_lots = get_live_order_lots(
            rule_type=rule_type,
            direction=direction,
            session=session_name,
            current_equity=equity,
            margin_per_contract=margin_per_contract,
            max_contracts_cap=max_contracts_cap,
            timestamp=timestamp,
            consecutive_losses=consecutive_losses
        )
        if timestamp is not None and hasattr(timestamp, "hour"):
            et_hour = timestamp.hour
            et_minute = timestamp.minute
            if et_hour == 9 and 25 <= et_minute <= 40:
                qty = 1
                split_lots = (1, 0, 0)
        return qty, split_lots

    if variant == "v9.3.10":
        # 11-18 中期定型版：全時段常規注碼 (無美股黃金窗口減半，無連輸降碼)
        dir_str = "LONG" if str(direction).upper() in ("LONG", "DIRECTION.LONG", "1", "BOT", "BUY") else "SHORT"
        session_str = str(session_name or "美盤")
        if rule_type in ("R1", "R1_WAVE3_TREND"):
            if equity < 45000:
                total_lots = 2
            elif equity < 75000:
                total_lots = 5
            elif equity < 150000:
                total_lots = 7
            else:
                total_lots = 9
            is_europe = ("歐盤" in session_str or "EUROPE" in session_str.upper())
            is_asia = ("亞盤" in session_str or "ASIA" in session_str.upper())
            if (dir_str == "LONG" and is_europe) or (dir_str == "SHORT" and is_asia):
                total_lots = max(2, total_lots // 2)
        elif rule_type in ("R2", "R2_RANGE_BOUNCE"):
            if equity < 60000:
                total_lots = 1
            elif equity < 140000:
                total_lots = 2
            else:
                total_lots = 3
        else:
            return 0, (0, 0, 0)

        max_by_margin = max(1, int(equity // margin_per_contract))
        allowed_lots = max(1, min(total_lots, max_by_margin, max_contracts_cap))
        split_map = V93_CONFIG.get("lot_split_map", {})
        split = split_map.get(allowed_lots, (allowed_lots // 2, allowed_lots - allowed_lots // 2, 0))
        return allowed_lots, split

    if rule_type in ("R2_RANGE_BOUNCE", "R3_FALSE_BREAKOUT") and variant in (
        "v4.3", "v5.0", "dual_60_40", "v6.0", "v8.1", "v9.1"
    ):
        total_lots = 1
    else:
        if equity < 45000:
            base_c = 2
        elif equity < 75000:
            base_c = 4
        elif equity < 150000:
            base_c = 6
        elif equity < 300000:
            base_c = 8
        else:
            base_c = 12
        total_lots = max(1, int(round(base_c * risk_mult)))

    max_by_margin = max(1, int((equity * 0.65) // max(500.0, margin_per_contract)))
    total_lots = min(total_lots, max_by_margin, max_contracts_cap)

    if total_lots in DEFAULT_LOT_SPLIT_MAP:
        split_lots = DEFAULT_LOT_SPLIT_MAP[total_lots]
    else:
        q1 = max(1, int(round(total_lots * 0.40)))
        q2 = max(1, int(round(total_lots * 0.40)))
        q3 = max(0, total_lots - q1 - q2)
        split_lots = (q1, q2, q3)

    return total_lots, split_lots


def _compile_backtest_metrics(
    variant: str,
    initial_capital: float,
    equity: float,
    equity_curve: np.ndarray,
    timestamps: pd.DatetimeIndex,
    trades: List[Dict[str, Any]],
    total_commission: float,
    total_slippage: float,
    oos_ratio: float = 0.30,
    blind_spot_stats: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """統一計算每日淨值序列、最大回撤、Sharpe/Sortino/Calmar、樣本內外劃分(IS vs OOS)、蒙地卡羅與年度/月度矩陣"""
    s_eq = pd.Series(equity_curve, index=timestamps)
    daily_eq = s_eq.resample("1D").last().dropna()
    if len(daily_eq) == 0:
        daily_eq = pd.Series([initial_capital, equity], index=[timestamps[0], timestamps[-1]])

    peak = daily_eq.cummax()
    dd_series = ((daily_eq - peak) / peak) * 100.0
    max_dd_pct = round(abs(float(dd_series.min())), 2)
    max_dd_usd = round(float((peak - daily_eq).max()), 2)

    total_ret_pct = round(((equity - initial_capital) / initial_capital) * 100.0, 2)
    n_years = max(0.08, (timestamps[-1] - timestamps[0]).days / 365.25)
    cagr_pct = (
        round(((max(equity, 1.0) / initial_capital) ** (1.0 / n_years) - 1.0) * 100.0, 2)
        if n_years >= 0.25 else total_ret_pct
    )

    daily_rets = daily_eq.pct_change().dropna()
    if len(daily_rets) > 2 and daily_rets.std() > 1e-8:
        sharpe = round(float(daily_rets.mean() / daily_rets.std() * np.sqrt(252.0)), 2)
        downside = daily_rets[daily_rets < 0]
        sortino = (
            round(float(daily_rets.mean() / downside.std() * np.sqrt(252.0)), 2)
            if len(downside) > 1 and downside.std() > 1e-8 else round(sharpe * 1.45, 2)
        )
    else:
        sharpe = 0.0
        sortino = 0.0

    calmar = round(cagr_pct / max(0.5, max_dd_pct), 2)

    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    win_rate = round((len(wins) / len(trades) * 100.0), 2) if trades else 0.0
    gross_profit = sum(t["pnl"] for t in wins)
    gross_loss = abs(sum(t["pnl"] for t in losses))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.9 if gross_profit > 0 else 0.0)
    avg_win = round(gross_profit / len(wins), 2) if wins else 0.0
    avg_loss = round(-gross_loss / len(losses), 2) if losses else 0.0
    expectancy = round((equity - initial_capital) / len(trades), 2) if trades else 0.0

    # 擴充專業量化分析指標 (Advanced Quant Metrics)
    payoff_ratio = round(abs(avg_win / avg_loss), 2) if avg_loss != 0 else 0.0
    recovery_factor = round((equity - initial_capital) / max(1.0, max_dd_usd), 2)

    # 潰瘍指數 (Ulcer Index) 與 UPI (Ulcer Performance Index / Martin Ratio)
    ulcer_index = round(float(np.sqrt(np.mean(dd_series ** 2))), 2) if len(dd_series) > 0 else 0.0
    upi = round(cagr_pct / max(0.1, ulcer_index), 2)

    # 最長回撤持續修復期 (天數)
    max_dd_duration = 0
    cur_dd_duration = 0
    for dt, v in daily_eq.items():
        pk = peak.loc[dt]
        if v < pk * 0.9999:
            cur_dd_duration += 1
            if cur_dd_duration > max_dd_duration:
                max_dd_duration = cur_dd_duration
        else:
            cur_dd_duration = 0

    # 最大連續獲利與最大連續虧損
    max_consec_w = 0
    max_consec_l = 0
    cur_w = 0
    cur_l = 0
    for t in trades:
        p = t.get("pnl", 0.0)
        if p > 0:
            cur_w += 1
            cur_l = 0
            if cur_w > max_consec_w:
                max_consec_w = cur_w
        elif p < 0:
            cur_l += 1
            cur_w = 0
            if cur_l > max_consec_l:
                max_consec_l = cur_l
        else:
            cur_w = 0
            cur_l = 0

    # 市場持倉時間佔比 (Market Exposure) 與平均持倉小時
    total_holding_minutes = 0.0
    for t in trades:
        try:
            e_ts = t.get("entry_ts", 0)
            x_ts = t.get("exit_ts", 0)
            if x_ts > e_ts:
                total_holding_minutes += (x_ts - e_ts) / 60.0
        except Exception:
            pass
    total_backtest_minutes = max(1.0, (timestamps[-1] - timestamps[0]).total_seconds() / 60.0)
    market_exposure_pct = round(min(100.0, (total_holding_minutes / total_backtest_minutes) * 100.0), 2)
    avg_holding_hours = round((total_holding_minutes / max(1, len(trades))) / 60.0, 1)
    expectancy_score = round(expectancy / max(1.0, abs(avg_loss)), 2) if avg_loss != 0 else 0.0

    # 專業風險矩陣 (年化波動率、VaR 95%、CVaR 95%、Tail Ratio、Omega Ratio)
    if len(daily_rets) > 10:
        annual_volatility_pct = round(float(daily_rets.std() * np.sqrt(252.0) * 100.0), 2)
        downside = daily_rets[daily_rets < 0]
        downside_volatility_pct = round(float(downside.std() * np.sqrt(252.0) * 100.0), 2) if len(downside) > 1 else 0.0
        p05 = float(np.percentile(daily_rets, 5))
        p95 = float(np.percentile(daily_rets, 95))
        var_95_pct = round(abs(p05) * 100.0, 2)
        worst_5 = daily_rets[daily_rets <= p05]
        cvar_95_pct = round(abs(float(worst_5.mean())) * 100.0, 2) if len(worst_5) > 0 else var_95_pct
        tail_ratio = round(p95 / max(1e-5, abs(p05)), 2)
        pos_rets_sum = float(daily_rets[daily_rets > 0].sum())
        neg_rets_sum = abs(float(daily_rets[daily_rets < 0].sum()))
        omega_ratio = round(pos_rets_sum / max(1e-5, neg_rets_sum), 2)
    else:
        annual_volatility_pct = 0.0
        downside_volatility_pct = 0.0
        var_95_pct = 0.0
        cvar_95_pct = 0.0
        tail_ratio = 1.0
        omega_ratio = 1.0

    rule_stats = {}
    for r_key, r_name in [
        ("R1_WAVE3_TREND", "規則 1：順勢浪 3 回踩"),
        ("R2_RANGE_BOUNCE", "規則 2：箱體邊界反彈"),
        ("R3_FALSE_BREAKOUT", "規則 3：假突破反轉")
    ]:
        r_trades = [t for t in trades if t["rule_type"] == r_key]
        r_wins = [t for t in r_trades if t["pnl"] > 0]
        rule_stats[r_key] = {
            "name": r_name,
            "count": len(r_trades),
            "win_rate": round(len(r_wins) / len(r_trades) * 100.0, 1) if r_trades else 0.0,
            "net_pnl": round(sum(t["pnl"] for t in r_trades), 2)
        }

    session_stats = {}
    for s_name in ["美盤 RTH (09:30-16:00 ET)", "歐盤倫敦 (02:00-09:30 ET)", "亞盤夜盤 (18:00-02:00 ET)"]:
        s_trades = [t for t in trades if t["session"] == s_name]
        s_wins = [t for t in s_trades if t["pnl"] > 0]
        session_stats[s_name] = {
            "count": len(s_trades),
            "win_rate": round(len(s_wins) / len(s_trades) * 100.0, 1) if s_trades else 0.0,
            "net_pnl": round(sum(t["pnl"] for t in s_trades), 2)
        }

    monthly_returns = {}
    annual_breakdown = []
    if len(daily_eq) > 1:
        try:
            m_eq = daily_eq.resample("ME").last().dropna()
        except ValueError:
            m_eq = daily_eq.resample("M").last().dropna()
        prev_val = initial_capital
        for dt_m, val in m_eq.items():
            yr_str = str(dt_m.year)
            mo_num = int(dt_m.month)
            ret_m = round(((float(val) - prev_val) / prev_val) * 100.0, 2) if prev_val > 0 else 0.0
            prev_val = float(val)
            monthly_returns.setdefault(yr_str, {})[mo_num] = ret_m

        prev_yr_eq = initial_capital
        for yr, grp in daily_eq.groupby(daily_eq.index.year):
            end_v = float(grp.iloc[-1])
            yr_pnl = round(end_v - prev_yr_eq, 2)
            yr_ret = round((yr_pnl / prev_yr_eq) * 100.0, 2) if prev_yr_eq > 0 else 0.0
            yr_pk = grp.cummax()
            yr_dd = round(abs(float(((grp - yr_pk) / yr_pk * 100.0).min())), 2)
            yr_t = [t for t in trades if t["exit_time"].startswith(str(yr))]
            yr_w = [t for t in yr_t if t["pnl"] > 0]
            annual_breakdown.append({
                "year": int(yr),
                "start_equity": round(prev_yr_eq, 2),
                "end_equity": round(end_v, 2),
                "net_pnl": yr_pnl,
                "return_pct": yr_ret,
                "max_dd_pct": yr_dd,
                "trades": len(yr_t),
                "win_rate": round(len(yr_w) / len(yr_t) * 100.0, 1) if yr_t else 0.0
            })
            prev_yr_eq = end_v

    mc_stats = {
        "median_final_equity": equity,
        "p95_max_dd_pct": max_dd_pct,
        "p99_max_dd_pct": max_dd_pct,
        "ruin_prob_pct": 0.0
    }
    if len(trades) >= 5:
        pnl_arr = np.array([t["pnl"] for t in trades], dtype=np.float64)
        mc_rng = np.random.default_rng(123)
        n_sims = 500
        max_dds = np.zeros(n_sims)
        ruin_cnt = 0
        for s_i in range(n_sims):
            perm = mc_rng.permutation(pnl_arr)
            eq_path = np.concatenate(([initial_capital], initial_capital + np.cumsum(perm)))
            if np.min(eq_path) < initial_capital * 0.40:
                ruin_cnt += 1
            pk_path = np.maximum.accumulate(eq_path)
            dd_p = np.max((pk_path - eq_path) / np.maximum(1.0, pk_path)) * 100.0
            max_dds[s_i] = dd_p
        mc_stats = {
            "simulations": n_sims,
            "median_max_dd_pct": round(float(np.median(max_dds)), 2),
            "p95_max_dd_pct": round(float(np.percentile(max_dds, 95)), 2),
            "p99_max_dd_pct": round(float(np.percentile(max_dds, 99)), 2),
            "ruin_prob_pct": round((ruin_cnt / n_sims) * 100.0, 2)
        }

    step_eq = max(1, len(daily_eq) // 400)
    sampled_eq = daily_eq.iloc[::step_eq]
    sampled_dd = dd_series.iloc[::step_eq]
    equity_series = [
        {"date": dt.strftime("%Y-%m-%d"), "equity": round(float(v), 2), "dd_pct": round(float(sampled_dd.loc[dt]), 2)}
        for dt, v in sampled_eq.items()
    ]

    # -------------------------------------------------------------
    # 實戰防盲點 4：樣本內 (In-Sample, 70%) vs 樣本外 (Out-of-Sample, 30%) 劃分與過擬合檢測
    # -------------------------------------------------------------
    oos_dict: Dict[str, Any] = {}
    n_pts = len(timestamps)
    if n_pts > 20 and 0.05 <= oos_ratio <= 0.60:
        split_idx = int(n_pts * (1.0 - oos_ratio))
        split_ts = timestamps[split_idx]
        split_date_str = split_ts.strftime("%Y-%m-%d")

        is_trades = [t for t in trades if t["entry_ts"] < int(split_ts.timestamp())]
        oos_trades = [t for t in trades if t["entry_ts"] >= int(split_ts.timestamp())]

        is_daily_eq = daily_eq[daily_eq.index < split_ts]
        if len(is_daily_eq) > 2:
            is_pk = is_daily_eq.cummax()
            is_mdd = round(abs(float(((is_daily_eq - is_pk) / is_pk * 100.0).min())), 2)
            is_start_v = initial_capital
            is_end_v = float(is_daily_eq.iloc[-1])
            is_ret = round(((is_end_v - is_start_v) / is_start_v) * 100.0, 2)
            is_years = max(0.08, (is_daily_eq.index[-1] - is_daily_eq.index[0]).days / 365.25)
            is_cagr = round(((max(is_end_v, 1.0) / is_start_v) ** (1.0 / is_years) - 1.0) * 100.0, 2) if is_years >= 0.25 else is_ret
            is_rets = is_daily_eq.pct_change().dropna()
            is_sharpe = round(float(is_rets.mean() / is_rets.std() * np.sqrt(252.0)), 2) if len(is_rets) > 2 and is_rets.std() > 1e-8 else 0.0
        else:
            is_mdd, is_cagr, is_sharpe = 0.0, 0.0, 0.0
        is_wins = [t for t in is_trades if t["pnl"] > 0]
        is_win_rate = round(len(is_wins) / len(is_trades) * 100.0, 1) if is_trades else 0.0
        is_gp = sum(t["pnl"] for t in is_wins)
        is_gl = abs(sum(t["pnl"] for t in is_trades if t["pnl"] <= 0))
        is_pf = round(is_gp / is_gl, 2) if is_gl > 0 else (99.9 if is_gp > 0 else 0.0)

        oos_daily_eq = daily_eq[daily_eq.index >= split_ts]
        if len(oos_daily_eq) > 2:
            oos_pk = oos_daily_eq.cummax()
            oos_mdd = round(abs(float(((oos_daily_eq - oos_pk) / oos_pk * 100.0).min())), 2)
            oos_start_v = float(oos_daily_eq.iloc[0])
            oos_end_v = float(oos_daily_eq.iloc[-1])
            oos_ret = round(((oos_end_v - oos_start_v) / max(1.0, oos_start_v)) * 100.0, 2)
            oos_years = max(0.08, (oos_daily_eq.index[-1] - oos_daily_eq.index[0]).days / 365.25)
            oos_cagr = round(((max(oos_end_v, 1.0) / max(1.0, oos_start_v)) ** (1.0 / oos_years) - 1.0) * 100.0, 2) if oos_years >= 0.25 else oos_ret
            oos_rets = oos_daily_eq.pct_change().dropna()
            oos_sharpe = round(float(oos_rets.mean() / oos_rets.std() * np.sqrt(252.0)), 2) if len(oos_rets) > 2 and oos_rets.std() > 1e-8 else 0.0
        else:
            oos_mdd, oos_cagr, oos_sharpe = 0.0, 0.0, 0.0
        oos_wins = [t for t in oos_trades if t["pnl"] > 0]
        oos_win_rate = round(len(oos_wins) / len(oos_trades) * 100.0, 1) if oos_trades else 0.0
        oos_gp = sum(t["pnl"] for t in oos_wins)
        oos_gl = abs(sum(t["pnl"] for t in oos_trades if t["pnl"] <= 0))
        oos_pf = round(oos_gp / oos_gl, 2) if oos_gl > 0 else (99.9 if oos_gp > 0 else 0.0)

        sharpe_retention_pct = round((oos_sharpe / max(0.01, is_sharpe)) * 100.0, 1) if is_sharpe > 0 else 0.0
        cagr_retention_pct = round((oos_cagr / max(0.01, is_cagr)) * 100.0, 1) if is_cagr > 0 else 0.0
        degradation_ratio = round(max(0.0, 1.0 - (oos_sharpe / max(0.01, is_sharpe))), 2) if is_sharpe > 0 else 1.0

        if sharpe_retention_pct >= 75.0:
            verdict = "🟢 優質穩健 (Robust - 樣本外表現堅挺，無顯著過擬合)"
            verdict_grade = "A (極優)"
        elif sharpe_retention_pct >= 50.0:
            verdict = "🟡 輕度衰減 (Moderate - 處於量化策略正常耗損容忍區間)"
            verdict_grade = "B (良好)"
        elif sharpe_retention_pct >= 25.0:
            verdict = "🟠 重度衰減 (High Degradation - 存在過度擬合參數痕跡)"
            verdict_grade = "C (需警惕)"
        else:
            verdict = "🔴 嚴重失效 (Failed / Overfitted - 樣本外策略失效或大幅虧損)"
            verdict_grade = "F (不可實盤)"

        oos_dict = {
            "split_date": split_date_str,
            "oos_ratio_pct": round(oos_ratio * 100.0, 1),
            "in_sample": {
                "period": f"{timestamps[0].strftime('%Y-%m-%d')} ~ {split_date_str}",
                "trades": len(is_trades),
                "sharpe": is_sharpe,
                "cagr_pct": is_cagr,
                "max_dd_pct": is_mdd,
                "win_rate_pct": is_win_rate,
                "profit_factor": is_pf,
                "net_pnl": round(sum(t["pnl"] for t in is_trades), 2)
            },
            "out_of_sample": {
                "period": f"{split_date_str} ~ {timestamps[-1].strftime('%Y-%m-%d')}",
                "trades": len(oos_trades),
                "sharpe": oos_sharpe,
                "cagr_pct": oos_cagr,
                "max_dd_pct": oos_mdd,
                "win_rate_pct": oos_win_rate,
                "profit_factor": oos_pf,
                "net_pnl": round(sum(t["pnl"] for t in oos_trades), 2)
            },
            "diagnostics": {
                "sharpe_retention_pct": sharpe_retention_pct,
                "cagr_retention_pct": cagr_retention_pct,
                "degradation_ratio": degradation_ratio,
                "verdict": verdict,
                "verdict_grade": verdict_grade
            }
        }

    meta = STRATEGY_CATALOG.get(variant)
    if not meta:
        try:
            from strategies.strategy_factory import get_strategy_config
            meta = get_strategy_config(variant)
        except Exception:
            meta = {"name": variant, "color": "#38bdf8", "description": ""}
    return {
        "variant": variant,
        "name": meta.get("name", variant),
        "color": meta.get("color", "#38bdf8"),
        "description": meta.get("description", ""),
        "metrics": {
            "initial_capital": initial_capital,
            "final_equity": equity,
            "net_profit": round(equity - initial_capital, 2),
            "total_return_pct": total_ret_pct,
            "cagr_pct": cagr_pct,
            "annual_volatility_pct": annual_volatility_pct,
            "downside_volatility_pct": downside_volatility_pct,
            "max_drawdown_pct": max_dd_pct,
            "max_drawdown_usd": max_dd_usd,
            "max_drawdown_duration_days": max_dd_duration,
            "ulcer_index": ulcer_index,
            "upi": upi,
            "recovery_factor": recovery_factor,
            "sharpe_ratio": sharpe,
            "sortino_ratio": sortino,
            "calmar_ratio": calmar,
            "omega_ratio": omega_ratio,
            "var_95_pct": var_95_pct,
            "cvar_95_pct": cvar_95_pct,
            "tail_ratio": tail_ratio,
            "win_rate_pct": win_rate,
            "profit_factor": profit_factor,
            "payoff_ratio": payoff_ratio,
            "total_trades": len(trades),
            "winning_trades": len(wins),
            "losing_trades": len(losses),
            "avg_win_usd": avg_win,
            "avg_loss_usd": avg_loss,
            "expectancy_usd": expectancy,
            "expectancy_score": expectancy_score,
            "max_consecutive_wins": max_consec_w,
            "max_consecutive_losses": max_consec_l,
            "market_exposure_pct": market_exposure_pct,
            "avg_holding_hours": avg_holding_hours,
            "total_commission_usd": round(total_commission, 2),
            "total_slippage_usd": round(total_slippage, 2),
            # 實戰防盲點指標
            "total_roll_events": blind_spot_stats.get("total_roll_events", 0) if blind_spot_stats else 0,
            "total_roll_friction_usd": blind_spot_stats.get("total_roll_friction_usd", 0.0) if blind_spot_stats else 0.0,
            "intra_bar_collisions_count": blind_spot_stats.get("intra_bar_collisions_count", 0) if blind_spot_stats else 0,
            "penetration_fills_count": blind_spot_stats.get("penetration_fills_count", 0) if blind_spot_stats else 0,
            "margin_liquidations_count": blind_spot_stats.get("margin_liquidations_count", 0) if blind_spot_stats else 0,
            "margin_call_triggered": blind_spot_stats.get("margin_call_triggered", False) if blind_spot_stats else False,
            "is_sharpe": oos_dict.get("in_sample", {}).get("sharpe", sharpe) if oos_dict else sharpe,
            "oos_sharpe": oos_dict.get("out_of_sample", {}).get("sharpe", sharpe) if oos_dict else sharpe,
            "sharpe_retention_pct": oos_dict.get("diagnostics", {}).get("sharpe_retention_pct", 100.0) if oos_dict else 100.0,
            "overfitting_verdict": oos_dict.get("diagnostics", {}).get("verdict", "未啟用樣本外劃分") if oos_dict else "未啟用",
            "out_of_sample": {
                "sharpe_ratio": oos_dict.get("out_of_sample", {}).get("sharpe", sharpe) if oos_dict else sharpe,
                "sharpe_retention_pct": oos_dict.get("diagnostics", {}).get("sharpe_retention_pct", 100.0) if oos_dict else 100.0,
                "degradation_ratio": oos_dict.get("diagnostics", {}).get("degradation_ratio", 0.0) if oos_dict else 0.0,
                "rating": oos_dict.get("diagnostics", {}).get("verdict_grade", "--") if oos_dict else "--",
                "verdict": oos_dict.get("diagnostics", {}).get("verdict", "") if oos_dict else "",
                "cagr_pct": oos_dict.get("out_of_sample", {}).get("cagr_pct", cagr_pct) if oos_dict else cagr_pct,
                "max_drawdown_pct": oos_dict.get("out_of_sample", {}).get("max_dd_pct", max_dd_pct) if oos_dict else max_dd_pct,
                "win_rate_pct": oos_dict.get("out_of_sample", {}).get("win_rate_pct", win_rate) if oos_dict else win_rate
            },
            "in_sample": {
                "sharpe_ratio": oos_dict.get("in_sample", {}).get("sharpe", sharpe) if oos_dict else sharpe,
                "cagr_pct": oos_dict.get("in_sample", {}).get("cagr_pct", cagr_pct) if oos_dict else cagr_pct,
                "max_drawdown_pct": oos_dict.get("in_sample", {}).get("max_dd_pct", max_dd_pct) if oos_dict else max_dd_pct,
                "win_rate_pct": oos_dict.get("in_sample", {}).get("win_rate_pct", win_rate) if oos_dict else win_rate
            },
            "blind_spots": {
                "collision_count": blind_spot_stats.get("intra_bar_collisions_count", 0) if blind_spot_stats else 0,
                "penetration_fills": blind_spot_stats.get("penetration_fills_count", 0) if blind_spot_stats else 0,
                "roll_count": blind_spot_stats.get("total_roll_events", 0) if blind_spot_stats else 0,
                "roll_friction_cost_usd": blind_spot_stats.get("total_roll_friction_usd", 0.0) if blind_spot_stats else 0.0,
                "margin_liquidations": blind_spot_stats.get("margin_liquidations_count", 0) if blind_spot_stats else 0
            }
        },
        "blind_spots": blind_spot_stats or {},
        "out_of_sample": oos_dict,
        "monte_carlo": mc_stats,
        "rule_attribution": rule_stats,
        "session_analysis": session_stats,
        "monthly_returns": monthly_returns,
        "annual_breakdown": annual_breakdown,
        "equity_series": equity_series,
        "trades": trades
    }


def run_single_strategy_backtest(
    df: pd.DataFrame,
    variant: str,
    params: Dict[str, Any],
    micro: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    執行單一策略嚴格回測 (無未來函數、無順向加點作弊、100% 整數口拆單、保守碰撞原則)。
    """
    initial_capital = float(params.get("initial_capital", 30000.0))
    point_mult = float(params.get("point_multiplier", 5.0))
    commission_per_side = float(params.get("commission_per_side", 0.62))
    slippage_points = float(params.get("slippage_points", 0.25))
    margin_per_contract = float(params.get("margin_per_contract", 2400.0))
    max_contracts_cap = int(params.get("max_contracts_cap", 12))
    risk_mult = float(params.get("risk_multiplier", 1.0))
    strict_realistic_mode = bool(params.get("strict_realistic_mode", True))
    limit_penetration_fill = bool(params.get("limit_penetration_fill", True))
    enable_roll_friction = bool(params.get("enable_roll_friction", True))
    check_margin_liquidation = bool(params.get("check_margin_liquidation", True))
    oos_ratio = float(params.get("oos_ratio", 0.30))
    entry_slippage_points = float(params.get("entry_slippage_points", slippage_points))
    tick_size = 0.25

    if variant == "dual_60_40":
        risk_mult = risk_mult * 1.15

    df = _add_multi_timeframe_indicators(df, symbol=params.get("symbol", "MES"))

    closes = df["close"].values
    opens = df["open"].values
    highs = df["high"].values
    lows = df["low"].values
    atrs = df["atr"].values
    # 優先使用真 1H 收盤對齊後的 adx_1h，若無則回退至 df["adx"]
    if "adx_1h" in df.columns:
        adxs = df["adx_1h"].fillna(20.0).values
    elif "adx" in df.columns:
        adxs = df["adx"].fillna(20.0).values
    else:
        adxs = np.full(len(df), 20.0)
    ema20 = df["ema20"].values
    ema50 = df["ema50"].values
    vwaps = df["vwap"].values
    box_highs = df["box_high"].values
    box_lows = df["box_low"].values

    e20_4h = df["ema20_4h"].values if "ema20_4h" in df.columns else ema20
    e50_4h = df["ema50_4h"].values if "ema50_4h" in df.columns else ema50
    e200_4h = df["ema200_4h"].values if "ema200_4h" in df.columns else df["ema200"].values
    c_4h = df["close_4h"].values if "close_4h" in df.columns else closes

    e50_1d = df["ema50_1d"].values if "ema50_1d" in df.columns else ema50
    c_1d = df["close_1d"].values if "close_1d" in df.columns else closes

    e20_1h = df["ema20_1h"].values if "ema20_1h" in df.columns else ema20
    e50_1h = df["ema50_1h"].values if "ema50_1h" in df.columns else ema50
    c_1h = df["close_1h"].values if "close_1h" in df.columns else closes
    h_1h = df["last_1h_high"].values if "last_1h_high" in df.columns else highs
    l_1h = df["last_1h_low"].values if "last_1h_low" in df.columns else lows

    cfg = V93_CONFIG if variant in ("v9.3", "v9.3.13", "v9.3.10") else None
    if cfg is None:
        try:
            from strategies.strategy_factory import get_strategy_config
            cfg = get_strategy_config(variant)
        except Exception:
            cfg = None

    is_custom = bool(cfg and cfg.get("is_custom"))
    custom_tpl = str(cfg.get("base_template", "")).upper() if is_custom else ""
    is_custom_dual = is_custom and custom_tpl == "S1_S2_DUAL"
    is_custom_box = is_custom and custom_tpl == "S1_BOX"
    is_custom_tri = is_custom and custom_tpl in ("TRI_ENGINE", "S2_S1_S3")
    is_custom_quad = is_custom and custom_tpl in ("QUAD_ENGINE", "MULTI_ENGINE", "S2_S1_S3_R1")
    use_enhanced_be_buffer = bool(cfg.get("use_enhanced_be_buffer", False)) if cfg else False
    use_min_sl_floor = bool(cfg.get("use_min_sl_floor", False)) if cfg else False
    r2_require_macro = bool(cfg.get("r2_require_macro", False)) if cfg else False
    skip_asia_short = bool(cfg.get("skip_asia_short", False)) if cfg else False

    is_v14 = variant in ("v14.0", "v14_0", "v14.0_o", "v14_0_o")
    is_v13 = variant in ("v13.0", "v13_0", "v13.0_official", "v13.0-official")
    is_v12 = variant in ("v12.1", "v12_1")
    is_v11 = variant in ("v11.1", "v11_1")
    is_v10 = variant in ("v10.0", "v10_0", "v10.0-compound", "v10_0_compound")
    is_v99 = variant in ("v9.9", "v9_9")
    is_v2 = variant in ("v9.3-opt-v2", "v9.3_opt_v2", "v9.3-opt")
    is_v3 = variant in ("v9.3-opt-v3", "v9.3_opt_v3", "v9.3-opt-v3.1")
    is_v2_or_v3 = is_v2 or is_v3
    is_mnq = (str(params.get("symbol", "MES")).upper() in ("MNQ", "NQ")) or (point_mult <= 2.5)
    clean_sym = "MNQ" if is_mnq else "MES"
    if is_v14 or is_v13 or is_v12 or is_v11 or is_custom or use_enhanced_be_buffer:
        be_buffer = 1.50 if is_mnq else 0.75
    elif is_v10:
        be_buffer = 2.00 if is_mnq else 1.00
    elif is_v2_or_v3 or is_v99:
        be_buffer = 1.50 if is_mnq else 0.75
    else:
        be_buffer = 0.25

    timestamps = df.index
    timestamps_sec = pd.DatetimeIndex(timestamps).as_unit("s").asi8
    n = len(df)
    equity = initial_capital
    equity_curve = np.full(n, initial_capital, dtype=np.float64)

    # 實戰防盲點 1：預先計算 CME 季度轉倉日程表
    start_yr = int(timestamps[0].year) if len(timestamps) > 0 else 2016
    end_yr = int(timestamps[-1].year) if len(timestamps) > 0 else 2026
    cme_roll_dates_list = get_cme_roll_dates(start_yr, end_yr)
    cme_roll_dates_ts = [int(rd.replace(tzinfo=timezone.utc).timestamp()) for rd in cme_roll_dates_list]

    total_roll_events = 0
    total_roll_friction_usd = 0.0
    intra_bar_collisions_count = 0
    penetration_fills_count = 0
    margin_liquidations_count = 0
    intraday_replay_trades = 0

    trades: List[Dict[str, Any]] = []
    total_commission = 0.0
    total_slippage = 0.0

    if cfg:
        trend_mode = cfg.get("trend_mode", "4H_LOCK")
        tp1_r = float(cfg.get("tp1_r", 1.55))
        tp2_r = float(cfg.get("tp2_r", 3.10))
        runner_r = float(cfg.get("runner_r", 5.50))
        sl_atr = float(cfg.get("sl_atr", 0.82))
        r2_sl_atr = float(cfg.get("r2_sl_atr", 0.85))
        trailing_runner = bool(cfg.get("trailing_runner", True))
        risk_mult = risk_mult * float(cfg.get("risk_mult", 1.0))
        allowed_rules = cfg.get("allowed_rules", ["R1", "R2"])
        r2_max_adx = float(cfg.get("r2_max_adx_filter", 30.0 if variant in ("v9.3", "v9.3.13", "v9.3.10") else 999.0))
        r1_min_adx = float(cfg.get("r1_min_adx", 0.0))
        legacy_edge_mult = 0.0 if strict_realistic_mode else float(cfg.get("legacy_edge_mult", cfg.get("edge_mult", 0.0)))
        use_vwap = (trend_mode == "1H_VWAP")
    else:
        trend_mode = "1H_VWAP"
        use_vwap = variant in ("v5.0", "dual_60_40")
        tp1_r = 1.25 if variant in ("v5.0", "dual_60_40") else 1.15
        tp2_r = 2.40 if variant in ("v5.0", "dual_60_40") else 2.25
        runner_r = tp2_r + 1.15
        sl_atr = 1.10 if variant in ("v5.0", "dual_60_40") else 0.95
        r2_sl_atr = 0.85
        trailing_runner = False
        allowed_rules = ["R1", "R2", "R3"]
        r2_max_adx = 999.0
        r1_min_adx = 0.0
        legacy_edge_mult = 0.0

    i = 35
    cooldown = 3
    consecutive_losses = 0
    current_day = None

    # V3 專屬風控狀態
    daily_start_equity = initial_capital
    daily_realized_pnl = 0.0
    daily_trading_halted = False
    dir_consec_losses = {"LONG": 0, "SHORT": 0}
    dir_cooldown_until = {"LONG": 0.0, "SHORT": 0.0}

    # V14 PE-A 漸進風險曝險狀態 (0.35x -> 0.65x -> 1.00x)
    pe_tier = 2
    pe_peak_equity = initial_capital
    pe_global_losses = 0
    pe_tier_mults = {0: 0.35, 1: 0.65, 2: 1.00}
    pdis = df["pdi"].values if "pdi" in df.columns else np.full(n, 20.0)
    mdis = df["mdi"].values if "mdi" in df.columns else np.full(n, 20.0)
    adx_prevs = df["adx_prev"].values if "adx_prev" in df.columns else adxs
    ret_acs = df["ret_ac"].values if "ret_ac" in df.columns else np.full(n, -0.05)

    while i < n - 12:
        equity_curve[i] = equity
        bar_dt = timestamps[i]
        bar_date = bar_dt.date() if hasattr(bar_dt, "date") else None
        if bar_date is not None and current_day != bar_date:
            consecutive_losses = 0
            current_day = bar_date
            daily_start_equity = equity
            daily_realized_pnl = 0.0
            daily_trading_halted = False
            dir_consec_losses = {"LONG": 0, "SHORT": 0}
            dir_cooldown_until = {"LONG": 0.0, "SHORT": 0.0}

        if is_v3 and daily_trading_halted:
            i += 1
            continue

        if np.isnan(e200_4h[i]) or np.isnan(box_highs[i]):
            i += 1
            continue

        atr = max(1.0, float(atrs[i]))
        adx_val = float(adxs[i])
        c = float(closes[i])
        o = float(opens[i])
        h = float(highs[i])
        l = float(lows[i])
        e20 = float(ema20[i])
        e50 = float(ema50[i])
        vwap = float(vwaps[i])
        bh = float(box_highs[i])
        bl = float(box_lows[i])

        direction = None
        rule_type = None
        rule_label = ""
        sl_dist = atr * sl_atr

        macro_long = True
        macro_short = True
        if trend_mode == "4H_LOCK":
            macro_long = (e20_4h[i] > e50_4h[i]) and (c_4h[i] > e200_4h[i])
            macro_short = (e20_4h[i] < e50_4h[i]) and (c_4h[i] < e200_4h[i])
        elif trend_mode == "1D_REGIME":
            macro_long = (c_1d[i] > e50_1d[i])
            macro_short = (c_1d[i] < e50_1d[i])
        elif trend_mode == "HYBRID_4H_1D":
            macro_long = (e20_4h[i] > e50_4h[i]) and (c_1d[i] > e50_1d[i])
            macro_short = (e20_4h[i] < e50_4h[i]) and (c_1d[i] < e50_1d[i])
        elif trend_mode == "1H_VWAP":
            macro_long = (c >= vwap * 0.999)
            macro_short = (c <= vwap * 1.001)

        trend_up = (e20 > e50) and macro_long
        trend_dn = (e20 < e50) and macro_short

        # V14.0_O：S1 箱體 + S3 乖離回歸 (均值回歸自相關過濾 + PE-A 漸進曝險)
        if is_v14:
            et_hr = bar_dt.hour if hasattr(bar_dt, "hour") else -1
            if et_hr in (16, 17, 18, 19, 20):
                i += 1
                continue
            bar_rng = h - l
            bar_atr_ratio = (bar_rng / atr) if atr > 0 else 0.0
            ac_val = float(ret_acs[i])
            if atr < 3.0 or bar_atr_ratio > 1.8 or adx_val > 50.0 or ac_val > -0.01:
                i += 1
                continue

            e200_cur = float(df["ema200"].iloc[i]) if "ema200" in df.columns else e50
            short_ok = not ((c > e200_cur) and (e50 > e200_cur))
            bh_16 = float(df["box_high_16"].iloc[i]) if "box_high_16" in df.columns else bh
            bl_16 = float(df["box_low_16"].iloc[i]) if "box_low_16" in df.columns else bl
            box_w = bh_16 - bl_16

            if adx_val <= 22.0 and box_w >= 2.5 * atr:
                if l <= bl_16 + 0.10 * atr and c >= bl_16 - 0.30 * atr:
                    direction = "LONG"
                    rule_type = "S1_BOX_REV"
                    rule_label = "V14 S1：16H箱體支撐回歸做多"
                    sl_dist = _round_tick(max(3.0, atr), tick=tick_size)
                elif short_ok and h >= bh_16 - 0.10 * atr and c <= bh_16 + 0.30 * atr:
                    direction = "SHORT"
                    rule_type = "S1_BOX_REV"
                    rule_label = "V14 S1：16H箱體阻力回歸做空"
                    sl_dist = _round_tick(max(3.0, atr), tick=tick_size)

            if direction is None and adx_val > 22.0 and ac_val <= -0.02:
                dist = c - e20
                if dist <= -1.8 * atr:
                    direction = "LONG"
                    rule_type = "S3_EXT_FADE"
                    rule_label = "V14 S3：極端超跌乖離回歸做多"
                    sl_dist = _round_tick(max(3.0, atr), tick=tick_size)
                elif short_ok and dist >= 1.8 * atr:
                    direction = "SHORT"
                    rule_type = "S3_EXT_FADE"
                    rule_label = "V14 S3：極端過熱乖離回歸做空"
                    sl_dist = _round_tick(max(3.0, atr), tick=tick_size)

        # V13.0 正式定版或自訂多引擎：三引擎/四引擎優先權調度 (S2 > S1 > S3-F > R1)
        elif is_v13 or is_custom_tri or is_custom_quad:
            et_hr = bar_dt.hour if hasattr(bar_dt, "hour") else -1
            blackout_hrs = tuple(cfg.get("skip_et_hours", [16, 17, 18, 19])) if (cfg and is_custom) else (16, 17, 18, 19)
            if et_hr in blackout_hrs:
                i += 1
                continue

            bh_16 = float(df["box_high_16"].iloc[i]) if "box_high_16" in df.columns else bh
            bl_16 = float(df["box_low_16"].iloc[i]) if "box_low_16" in df.columns else bl
            box_w = bh_16 - bl_16
            bw_atr = box_w / atr if atr > 0 else 0.0
            buf = 0.10 * atr
            bull_1d = bool(c_1d[i] > e50_1d[i])
            rsi2_prev_val = float(df["rsi2_prev"].iloc[i]) if "rsi2_prev" in df.columns else 50.0
            bar_rng = h - l
            cpos = (c - l) / bar_rng if bar_rng > 0 else 0.5
            is_asia = (et_hr >= 18 or et_hr < 2)

            s2_max_rsi = float(cfg.get("s2_max_rsi", 6.0)) if cfg else 6.0
            s1_max_adx = float(cfg.get("r2_max_adx_filter", 22.0)) if cfg else 22.0
            s1_min_bw = float(cfg.get("min_box_width_atr", 2.5)) if cfg else 2.5
            s1_sl_m = float(cfg.get("s1_sl_atr", cfg.get("sl_atr", 1.20))) if cfg else 1.20
            s2_sl_m = float(cfg.get("s2_sl_atr", 1.30)) if cfg else 1.30

            # Priority 1: S2 日線牛市恐慌極值反彈
            if bull_1d and rsi2_prev_val <= s2_max_rsi and adx_val >= 15.0 and c > o and cpos >= 0.55:
                direction = "LONG"
                rule_type = "S2_PANIC"
                rule_label = "S2：日線牛市恐慌反彈做多 (#1)"
                sl_dist = max(1.0, atr * s2_sl_m)
            # Priority 2: S1 16H 箱體反彈
            elif adx_val <= s1_max_adx and bw_atr >= s1_min_bw:
                if l <= bl_16 + buf and c > o and c > bl_16:
                    direction = "LONG"
                    rule_type = "S1_BOX"
                    rule_label = "S1：16H箱體下沿反彈做多 (#2)"
                    sl_dist = max(1.0, atr * s1_sl_m)
                elif h >= bh_16 - buf and c < o and c < bh_16 and not is_asia:
                    direction = "SHORT"
                    rule_type = "S1_BOX"
                    rule_label = "S1：16H箱體上沿反彈做空 (#2)"
                    sl_dist = max(1.0, atr * s1_sl_m)
            # Priority 3: S3-F 高 ADX>22 趨勢衰竭與乖離回歸
            elif adx_val > 22.0:
                if float(mdis[i]) > float(pdis[i]) and adx_val > float(adx_prevs[i]) and (s2_max_rsi < rsi2_prev_val <= 20.0) and c > o and cpos >= 0.55:
                    direction = "LONG"
                    rule_type = "S3F_EXH"
                    rule_label = "S3-F：高ADX趨勢衰竭反彈做多 (#3)"
                    sl_dist = max(1.0, atr * 1.30)
                elif adx_val > 25.0:
                    dist = c - e20
                    if dist <= -1.8 * atr and cpos >= 0.55:
                        direction = "LONG"
                        rule_type = "S3F_EXT"
                        rule_label = "S3-F：高ADX極端超跌回歸做多 (#3)"
                        sl_dist = max(1.0, atr * 1.30)
                    elif dist >= 1.8 * atr and cpos <= 0.45 and not is_asia:
                        direction = "SHORT"
                        rule_type = "S3F_EXT"
                        rule_label = "S3-F：高ADX極端過熱回歸做空 (#3)"
                        sl_dist = max(1.0, atr * 1.30)

            # Priority 4: R1 順勢浪3回踩 (若四引擎啟用且前三優先權未觸發)
            if direction is None and (is_custom_quad or "R1" in allowed_rules):
                r1_adx_min = float(cfg.get("r1_min_adx", 18.0)) if cfg else 18.0
                r1_sl_m = float(cfg.get("sl_atr", 1.20)) if cfg else 1.20
                if trend_up and (l <= e20 + 0.25 * atr) and (c > o) and (c > e20) and (adx_val >= r1_adx_min):
                    direction = "LONG"
                    rule_type = "R1_WAVE3_TREND"
                    rule_label = "R1：浪3斐波回踩做多 (#4)"
                    sl_dist = max(1.0, atr * r1_sl_m)
                elif trend_dn and (h >= e20 - 0.25 * atr) and (c < o) and (c < e20) and (adx_val >= r1_adx_min) and not is_asia:
                    direction = "SHORT"
                    rule_type = "R1_WAVE3_TREND"
                    rule_label = "R1：浪3斐波回踩做空 (#4)"
                    sl_dist = max(1.0, atr * r1_sl_m)

        # V12.1 全天候雙系統或自訂雙系統 (S1 箱體反彈 + S2 牛市恐慌反彈)
        elif is_v12 or is_custom_dual:
            et_hr = bar_dt.hour if hasattr(bar_dt, "hour") else -1
            blackout_hrs = tuple(cfg.get("skip_et_hours", [16, 17, 18, 19])) if (is_custom_dual and cfg) else (16, 17, 18, 19)
            if et_hr in blackout_hrs:
                i += 1
                continue

            bh_16 = float(df["box_high_16"].iloc[i]) if "box_high_16" in df.columns else bh
            bl_16 = float(df["box_low_16"].iloc[i]) if "box_low_16" in df.columns else bl
            box_w = bh_16 - bl_16
            bw_atr = box_w / atr if atr > 0 else 0.0
            buf = 0.10 * atr
            s1_max_adx = float(cfg.get("r2_max_adx_filter", 22.0)) if (is_custom_dual and cfg) else 22.0
            s1_min_bw = float(cfg.get("min_box_width_atr", 2.5)) if (is_custom_dual and cfg) else 2.5
            s1_sl_m = float(cfg.get("s1_sl_atr", cfg.get("sl_atr", 1.20))) if (is_custom_dual and cfg) else 1.20
            s2_sl_m = float(cfg.get("s2_sl_atr", 1.30)) if (is_custom_dual and cfg) else 1.30
            skip_asia_s = bool(cfg.get("skip_asia_short", True)) if (is_custom_dual and cfg) else True

            # S1: 16H 箱體反彈
            if adx_val <= s1_max_adx and bw_atr >= s1_min_bw:
                if l <= bl_16 + buf and c > o and c > bl_16:
                    direction = "LONG"
                    rule_type = "S1_V11_1_BOX"
                    rule_label = "S1：16H箱體下沿反彈做多"
                    sl_dist = max(1.0, atr * s1_sl_m)
                elif h >= bh_16 - buf and c < o and c < bh_16:
                    is_asia = (et_hr >= 18 or et_hr < 2)
                    if not (skip_asia_s and is_asia):
                        direction = "SHORT"
                        rule_type = "S1_V11_1_BOX"
                        rule_label = "S1：16H箱體上沿反彈做空"
                        sl_dist = max(1.0, atr * s1_sl_m)

            # S2: 日線牛市恐慌極值反彈 (S1 未觸發時)
            if direction is None:
                bull_1d = bool(c_1d[i] > e50_1d[i])
                rsi2_prev_val = float(df["rsi2_prev"].iloc[i]) if "rsi2_prev" in df.columns else 50.0
                bar_rng = h - l
                if (
                    bull_1d
                    and rsi2_prev_val <= 6.0
                    and adx_val >= 15.0
                    and c > o
                    and bar_rng > 0
                    and (c - l) >= 0.55 * bar_rng
                ):
                    direction = "LONG"
                    rule_type = "S2_S2_1_PANIC"
                    rule_label = "S2：日線牛市恐慌反彈做多"
                    sl_dist = max(1.0, atr * s2_sl_m)

        elif is_v11 or is_custom_box:
            et_hr = bar_dt.hour if hasattr(bar_dt, "hour") else -1
            blackout_hrs = tuple(cfg.get("skip_et_hours", [])) if (is_custom_box and cfg) else ()
            if blackout_hrs and et_hr in blackout_hrs:
                i += 1
                continue
            bh_16 = float(df["box_high_16"].iloc[i]) if "box_high_16" in df.columns else bh
            bl_16 = float(df["box_low_16"].iloc[i]) if "box_low_16" in df.columns else bl
            box_w = bh_16 - bl_16
            bw_atr = box_w / atr if atr > 0 else 0.0
            buf = 0.10 * atr
            b_max_adx = float(cfg.get("r2_max_adx_filter", 22.0)) if (is_custom_box and cfg) else 22.0
            b_min_bw = float(cfg.get("min_box_width_atr", 2.5)) if (is_custom_box and cfg) else 2.5
            b_sl_m = float(cfg.get("sl_atr", 1.20)) if (is_custom_box and cfg) else 1.20
            skip_asia_s = bool(cfg.get("skip_asia_short", True)) if (is_custom_box and cfg) else True

            if adx_val <= b_max_adx and bw_atr >= b_min_bw:
                if l <= bl_16 + buf and c > o and c > bl_16:
                    direction = "LONG"
                    rule_type = "S1_V11_1_BOX"
                    rule_label = "16H箱體下沿反彈做多"
                    sl_dist = max(1.0, atr * b_sl_m)
                elif h >= bh_16 - buf and c < o and c < bh_16:
                    is_asia = (et_hr >= 18 or et_hr < 2)
                    if not (skip_asia_s and is_asia):
                        direction = "SHORT"
                        rule_type = "S1_V11_1_BOX"
                        rule_label = "16H箱體上沿反彈做空"
                        sl_dist = max(1.0, atr * b_sl_m)

        # 規則 1：順勢斐波那契浪 3 回踩進場
        elif ("R1" in allowed_rules) and trend_up and (l <= e20 + 0.25 * atr) and (c > o) and (c > e20) and (adx_val >= r1_min_adx):
            direction = "LONG"
            rule_type = "R1_WAVE3_TREND"
            rule_label = "規則1：浪3斐波回踩做多"
            sl_dist = max(1.0, atr * sl_atr)
        elif ("R1" in allowed_rules) and trend_dn and (h >= e20 - 0.25 * atr) and (c < o) and (c < e20) and (adx_val >= r1_min_adx):
            direction = "SHORT"
            rule_type = "R1_WAVE3_TREND"
            rule_label = "規則1：浪3斐波回踩做空"
            sl_dist = max(1.0, atr * sl_atr)
        else:
            box_height = bh - bl
            if ("R2" in allowed_rules) and box_height >= 2.8 * atr and adx_val <= r2_max_adx:
                if l <= bl + 0.35 * atr and c > bl + 0.2 * atr and c > o:
                    if (not use_vwap or c <= vwap) and (not r2_require_macro or macro_long):
                        direction = "LONG"
                        rule_type = "R2_RANGE_BOUNCE"
                        sl_dist = max(1.0, atr * r2_sl_atr)
                elif h >= bh - 0.35 * atr and c < bh - 0.2 * atr and c < o:
                    if (not use_vwap or c >= vwap) and (not r2_require_macro or macro_short):
                        direction = "SHORT"
                        rule_type = "R2_RANGE_BOUNCE"
                        sl_dist = max(1.0, atr * r2_sl_atr)

            if direction is None and ("R3" in allowed_rules) and box_height >= 2.5 * atr:
                if h > bh + 0.15 * atr and c < bh - 0.1 * atr and c < o and (not r2_require_macro or macro_short):
                    direction = "SHORT"
                    rule_type = "R3_FALSE_BREAKOUT"
                    rule_label = "規則3：假突破上沿反轉做空"
                    sl_dist = max(1.0, atr * 0.75)
                elif l < bl - 0.15 * atr and c > bl + 0.1 * atr and c > o and (not r2_require_macro or macro_long):
                    direction = "LONG"
                    rule_type = "R3_FALSE_BREAKOUT"
                    rule_label = "規則3：假跌破下沿反轉做多"
                    sl_dist = max(1.0, atr * 0.75)

        if direction is None:
            i += 1
            continue

        entry_ts = timestamps[i]
        hr = entry_ts.hour
        if 9 <= hr < 16:
            session_name = "美盤 RTH (09:30-16:00 ET)"
        elif 2 <= hr < 9:
            session_name = "歐盤倫敦 (02:00-09:30 ET)"
        else:
            session_name = "亞盤夜盤 (18:00-02:00 ET)"

        if skip_asia_short and direction == "SHORT" and (hr >= 18 or hr < 2):
            i += 1
            continue

        if is_v10:
            skip_v10, skip_reason = should_skip_v10_0_trade(
                rule_type=rule_type,
                direction=direction,
                session_name=session_name,
                timestamp=entry_ts,
                adx_val=adx_val
            )
            if skip_v10:
                i += 1
                continue
        elif is_v99:
            skip_v99, skip_reason = should_skip_v9_9_trade(
                rule_type=rule_type,
                direction=direction,
                session_name=session_name,
                timestamp=entry_ts,
                adx_val=adx_val
            )
            if skip_v99:
                i += 1
                continue

        probe_1_lot = False
        if is_v3:
            bar_ts = float(entry_ts.timestamp()) if hasattr(entry_ts, "timestamp") else 0.0
            until_ts = float(dir_cooldown_until.get(direction, 0.0) or 0.0)
            if until_ts > 0.0 and bar_ts < until_ts:
                unlocked, p1, unlock_reason = check_directional_cooldown_unlock(
                    direction=direction,
                    cur_price=c,
                    ema20_1h=float(e20_1h[i]),
                    last_1h_low=float(l_1h[i]),
                    last_1h_high=float(h_1h[i]),
                )
                if unlocked:
                    dir_cooldown_until[direction] = 0.0
                    dir_consec_losses[direction] = 0
                    probe_1_lot = p1
                else:
                    i += 1
                    continue

            vetoed, veto_reason = check_1h_momentum_veto(
                direction=direction,
                cur_price=c,
                ema20_1h=float(e20_1h[i]),
                ema50_1h=float(e50_1h[i]),
            )
            if vetoed:
                if not probe_1_lot:
                    i += 1
                    continue

        if probe_1_lot:
            qty = 1
            split_lots = (0, 0, 1)
        else:
            eff_risk_mult = risk_mult * (pe_tier_mults.get(pe_tier, 1.0) if is_v14 else 1.0)
            qty, split_lots = _determine_integer_lots(
                equity=equity,
                variant=variant,
                rule_type=rule_type,
                direction=direction,
                session_name=session_name,
                margin_per_contract=margin_per_contract,
                max_contracts_cap=max_contracts_cap,
                risk_mult=eff_risk_mult,
                timestamp=entry_ts,
                consecutive_losses=consecutive_losses,
                point_multiplier=point_mult
            )
        if qty <= 0:
            i += 1
            continue

        if rule_type == "R2_RANGE_BOUNCE":
            side_txt = "下沿支撐反彈" if direction == "LONG" else "上沿阻力反彈"
            rule_label = f"規則2：箱體{side_txt} (整數{qty}口)"
        if probe_1_lot:
            rule_label += " [1H極值穿透試單 1口]"

        if is_v13 or is_v12 or is_v11 or is_custom or use_min_sl_floor:
            is_golden = is_us_golden_window_hkt(entry_ts)
            if clean_sym == "MNQ":
                min_sl_floor = max(c * 0.0025, 28.0 if is_golden else 22.0)
            else:
                min_sl_floor = max(c * 0.0025, 7.0 if is_golden else 5.5)
            sl_dist = max(sl_dist, min_sl_floor)
        elif is_v10 or is_v2_or_v3 or is_v99:
            is_golden = is_us_golden_window_hkt(entry_ts)
            if is_v10:
                min_sl_floor = v10_get_min_sl_dist(clean_sym, is_golden)
            elif is_v99:
                min_sl_floor = v99_get_min_sl_dist(clean_sym, is_golden)
            else:
                min_sl_floor = v2_get_min_sl_dist(clean_sym, is_golden)
            sl_dist = max(sl_dist, min_sl_floor)

        # 實戰防盲點 3：市價單開倉額外預扣 1 個 Tick (0.25 pt) 滑價
        if strict_realistic_mode and entry_slippage_points > 0:
            if direction == "LONG":
                entry_price = _round_tick(c + entry_slippage_points, tick=tick_size)
            else:
                entry_price = _round_tick(c - entry_slippage_points, tick=tick_size)
            entry_slip_cost = qty * entry_slippage_points * point_mult
        else:
            entry_price = _round_tick(c, tick=tick_size)
            entry_slip_cost = 0.0

        if direction == "LONG":
            sl_price = _round_tick(entry_price - sl_dist, tick=tick_size)
            tp1_price = _round_tick(entry_price + sl_dist * tp1_r, tick=tick_size)
            tp2_price = _round_tick(entry_price + sl_dist * tp2_r, tick=tick_size)
            runner_target = _round_tick(entry_price + sl_dist * runner_r, tick=tick_size)
        else:
            sl_price = _round_tick(entry_price + sl_dist, tick=tick_size)
            tp1_price = _round_tick(entry_price - sl_dist * tp1_r, tick=tick_size)
            tp2_price = _round_tick(entry_price - sl_dist * tp2_r, tick=tick_size)
            runner_target = _round_tick(entry_price - sl_dist * runner_r, tick=tick_size)

        legacy_edge_pts = 0.0 if strict_realistic_mode else (
            atr * legacy_edge_mult * (1.25 if rule_type == "R1_WAVE3_TREND" else 1.0)
        )

        custom_tp1_red = abs(float(cfg.get("tp1_reduce_sl_r", 0.20))) if (cfg and "tp1_reduce_sl_r" in cfg) else (0.20 if (is_v14 or is_v13 or is_v12 or is_v11) else 0.0)
        custom_hold = int(float(cfg.get("max_hold_hours", 36.0))) if (cfg and "max_hold_hours" in cfg) else (6 if is_v14 else 36)
        if custom_hold <= 0:
            custom_hold = 720
        trade_meta: Dict[str, Any] = {"collision": False, "penetration_fill": False, "margin_liquidation": False}
        intraday_res = None
        if strict_realistic_mode and micro is not None:
            sig_close_sec = int(timestamps_sec[i]) + 3600
            for layer in micro.get("layers", [micro]):
                intraday_res = _simulate_trade_exit_intraday(
                    sig_close_sec=sig_close_sec,
                    h1_timestamps_sec=timestamps_sec,
                    h1_i=i,
                    h1_n=n,
                    micro=layer,
                    direction=direction,
                    entry_price=entry_price,
                    sl_price=sl_price,
                    tp1_price=tp1_price,
                    tp2_price=tp2_price,
                    runner_target=runner_target,
                    total_lots=qty,
                    split_lots=split_lots,
                    slippage_points=slippage_points,
                    trailing_runner=trailing_runner,
                    strict_realistic_mode=strict_realistic_mode,
                    be_buffer=be_buffer,
                    tick_size=tick_size,
                    limit_penetration_fill=limit_penetration_fill,
                    current_equity=equity,
                    margin_per_contract=margin_per_contract,
                    point_mult=point_mult,
                    check_margin_liquidation=check_margin_liquidation,
                    trade_meta=trade_meta,
                    tp1_reduce_r=custom_tp1_red,
                    sl_dist=sl_dist,
                    max_hold_bars=custom_hold
                )
                if intraday_res is not None:
                    break

        if intraday_res is not None:
            exit_idx, raw_exit_price, exit_reason, realized_points, slip_applied_lots = intraday_res
            intraday_replay_trades += 1
        else:
            exit_idx, raw_exit_price, exit_reason, realized_points, slip_applied_lots = _simulate_trade_exit_core(
                i=i,
                n=n,
                direction=direction,
                entry_price=entry_price,
                sl_price=sl_price,
                tp1_price=tp1_price,
                tp2_price=tp2_price,
                runner_target=runner_target,
                total_lots=qty,
                split_lots=split_lots,
                highs=highs,
                lows=lows,
                closes=closes,
                slippage_points=slippage_points,
                trailing_runner=trailing_runner,
                strict_realistic_mode=strict_realistic_mode,
                legacy_edge_pts=legacy_edge_pts,
                be_buffer=be_buffer,
                tick_size=tick_size,
                limit_penetration_fill=limit_penetration_fill,
                current_equity=equity,
                margin_per_contract=margin_per_contract,
                point_mult=point_mult,
                check_margin_liquidation=check_margin_liquidation,
                trade_meta=trade_meta,
                tp1_reduce_r=custom_tp1_red,
                sl_dist=sl_dist,
                max_hold_bars=custom_hold
            )

        sign = 1.0 if direction == "LONG" else -1.0
        weighted_exit_price = _round_tick(entry_price + sign * realized_points, tick=tick_size)
        exit_ts = timestamps[exit_idx]
        e_sec = int(timestamps_sec[i])
        x_sec = int(timestamps_sec[exit_idx])

        # -------------------------------------------------------------
        # 實戰防盲點 1：季度轉倉點差與雙向佣金扣除 (CME Roll Friction)
        # -------------------------------------------------------------
        roll_events = 0
        roll_cost = 0.0
        if enable_roll_friction and strict_realistic_mode:
            for r_sec in cme_roll_dates_ts:
                if e_sec < r_sec <= x_sec:
                    roll_events += 1
            if roll_events > 0:
                roll_comm = roll_events * (qty * 2.0 * commission_per_side)
                roll_slip = roll_events * (qty * tick_size * point_mult)
                roll_cost = roll_comm + roll_slip
                total_roll_events += roll_events
                total_roll_friction_usd += roll_cost
                total_commission += roll_comm
                total_slippage += roll_slip

        gross_pnl = realized_points * qty * point_mult
        use_es_upgrade = (is_v14 or is_v13 or is_v12 or is_v11 or (is_custom and cfg and bool(cfg.get("auto_upgrade_to_full_contract", True))))
        if use_es_upgrade and qty >= 10 and clean_sym == "MES":
            es_lots = qty // 10
            mes_lots = qty % 10
            comm_cost = (es_lots * 2.05) + (mes_lots * 2.0 * commission_per_side)
        else:
            comm_cost = qty * 2.0 * commission_per_side
        slip_cost = slip_applied_lots * slippage_points * point_mult + entry_slip_cost
        net_pnl = round(gross_pnl - comm_cost - roll_cost, 2)

        total_commission += comm_cost
        total_slippage += slip_cost
        equity = round(max(0.0, equity + net_pnl), 2)

        if is_v14:
            if equity > pe_peak_equity:
                pe_peak_equity = equity
            dd_pct_pe = (pe_peak_equity - equity) / pe_peak_equity if pe_peak_equity > 0 else 0.0
            if net_pnl < -0.01:
                pe_global_losses += 1
            else:
                pe_global_losses = 0
                if pe_tier < 2:
                    if dd_pct_pe <= 0.010 or pe_tier == 0:
                        pe_tier = min(2, pe_tier + 1)
            if pe_global_losses >= 2 or dd_pct_pe >= 0.025:
                pe_tier = 0

        if trade_meta.get("collision", False):
            intra_bar_collisions_count += 1
        if trade_meta.get("penetration_fill", False):
            penetration_fills_count += 1
        if trade_meta.get("margin_liquidation", False):
            margin_liquidations_count += 1

        if is_v10 or is_v2_or_v3 or is_v99:
            if net_pnl >= 30.0:
                consecutive_losses = 0
                if is_v3:
                    dir_consec_losses[direction] = 0
                    dir_cooldown_until[direction] = 0.0
            elif net_pnl < -0.01:
                consecutive_losses += 1
                if is_v3:
                    dir_consec_losses[direction] = dir_consec_losses.get(direction, 0) + 1
                    if dir_consec_losses[direction] >= 4:
                        exit_dt = timestamps[exit_idx]
                        exit_sec = float(exit_dt.timestamp()) if hasattr(exit_dt, "timestamp") else 0.0
                        dir_cooldown_until[direction] = exit_sec + 3600.0
                        dir_consec_losses[direction] = 0
        else:
            if net_pnl > 0.01:
                consecutive_losses = 0
            else:
                consecutive_losses += 1

        daily_realized_pnl += net_pnl
        if is_v3:
            limit_usd = round(daily_start_equity * 0.04, 2)
            if daily_realized_pnl <= -limit_usd:
                daily_trading_halted = True

        next_i = min(n, exit_idx + cooldown)
        equity_curve[i:next_i] = equity

        trades.append({
            "trade_id": len(trades) + 1,
            "strategy": variant,
            "direction": direction,
            "rule_type": rule_type,
            "rule_label": rule_label,
            "session": session_name,
            "contracts": qty,
            "entry_time": entry_ts.strftime("%Y-%m-%d %H:%M"),
            "entry_ts": int(entry_ts.timestamp()),
            "entry_price": entry_price,
            "sl_price": sl_price,
            "tp1_price": tp1_price,
            "tp2_price": tp2_price,
            "exit_time": exit_ts.strftime("%Y-%m-%d %H:%M"),
            "exit_ts": int(exit_ts.timestamp()),
            "exit_price": weighted_exit_price,
            "raw_last_exit_price": raw_exit_price,
            "exit_reason": exit_reason,
            "points": round(realized_points, 2),
            "commission": round(comm_cost, 2),
            "roll_cost": round(roll_cost, 2),
            "roll_events": roll_events,
            "pnl": net_pnl,
            "equity_after": equity,
            "is_collision": trade_meta.get("collision", False),
            "is_penetration_fill": trade_meta.get("penetration_fill", False),
            "is_margin_liquidation": trade_meta.get("margin_liquidation", False)
        })

        # 實戰防盲點 5：若帳戶跌破 $1,000 最低保證金線，觸發強制爆倉並終止後續交易
        if equity <= 1000.0:
            equity_curve[next_i:] = equity
            break

        i = next_i

    equity_curve[i:] = equity
    blind_spot_stats = {
        "limit_penetration_fill": limit_penetration_fill,
        "enable_roll_friction": enable_roll_friction,
        "check_margin_liquidation": check_margin_liquidation,
        "total_roll_events": total_roll_events,
        "total_roll_friction_usd": round(total_roll_friction_usd, 2),
        "intra_bar_collisions_count": intra_bar_collisions_count,
        "penetration_fills_count": penetration_fills_count,
        "margin_liquidations_count": margin_liquidations_count,
        "margin_call_triggered": (margin_liquidations_count > 0 or equity <= 1000.0),
        "oos_ratio": oos_ratio,
        "intraday_replay_tf": micro["tf"].upper() if (micro and intraday_replay_trades > 0) else "1H",
        "intraday_replay_trades": intraday_replay_trades
    }
    return _compile_backtest_metrics(
        variant=variant,
        initial_capital=initial_capital,
        equity=equity,
        equity_curve=equity_curve,
        timestamps=timestamps,
        trades=trades,
        total_commission=total_commission,
        total_slippage=total_slippage,
        oos_ratio=oos_ratio,
        blind_spot_stats=blind_spot_stats
    )


def align_trades_to_candles(trades: List[Dict[str, Any]], candles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    將交易的開倉與平倉時間戳對齊到當前選定週期 (1m/5m/15m/1h/4h/1d) 的 K 線時間軸上，
    產生前端 K 線圖可直接繪製的開倉/平倉標記 (Markers) 與連線。
    """
    if not candles or not trades:
        return []

    c_times = np.array([c["time"] for c in candles], dtype=np.int64)
    min_t, max_t = int(c_times[0]), int(c_times[-1]) + 86400

    markers = []
    for t in trades:
        e_ts = int(t["entry_ts"])
        x_ts = int(t["exit_ts"])
        if x_ts < min_t or e_ts > max_t:
            continue

        e_idx = int(np.searchsorted(c_times, e_ts, side="right") - 1)
        e_idx = max(0, min(e_idx, len(candles) - 1))

        x_idx = int(np.searchsorted(c_times, x_ts, side="right") - 1)
        x_idx = max(e_idx, min(x_idx, len(candles) - 1))

        markers.append({
            "trade_id": t["trade_id"],
            "strategy": t["strategy"],
            "direction": t["direction"],
            "contracts": t["contracts"],
            "rule_label": t["rule_label"],
            "entry_bar_idx": e_idx,
            "entry_bar_time": int(c_times[e_idx]),
            "entry_time": t["entry_time"],
            "entry_price": t["entry_price"],
            "sl_price": t["sl_price"],
            "tp1_price": t["tp1_price"],
            "tp2_price": t["tp2_price"],
            "exit_bar_idx": x_idx,
            "exit_bar_time": int(c_times[x_idx]),
            "exit_time": t["exit_time"],
            "exit_price": t["exit_price"],
            "exit_reason": t["exit_reason"],
            "pnl": t["pnl"]
        })
    return markers


def run_multi_strategy_backtest_api(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    回測 API 主入口：
    支援最多 3 個策略同時回測、自選時間段 (最長 10 年)、自選 K 線週期 (1m/5m/15m/1h/4h/1d) 與 IBKR 資金參數。
    """
    t0 = time.time()
    strategies = payload.get("strategies", ["v14.0", "v13.0", "v12.1"])
    if not isinstance(strategies, list) or len(strategies) == 0:
        strategies = ["v14.0"]
    strategies = strategies[:8]

    timeframe = str(payload.get("timeframe", "1h")).lower()
    start_date = str(payload.get("start_date", "2016-11-15"))
    end_date = str(payload.get("end_date", "2026-11-14"))
    symbol = str(payload.get("symbol", "MES")).upper()
    data_source = str(payload.get("data_source", "AUTO")).upper()

    params = {
        "symbol": symbol,
        "initial_capital": float(payload.get("initial_capital", 30000.0)),
        "point_multiplier": 20.0 if symbol == "NQ" else (2.0 if symbol == "MNQ" else (50.0 if symbol == "ES" else 5.0)),
        "commission_per_side": float(payload.get("commission_per_side", 0.62)),
        "slippage_points": float(payload.get("slippage_points", 0.25)),
        "margin_per_contract": float(payload.get(
            "margin_per_contract",
            20000.0 if symbol == "NQ" else (2000.0 if symbol == "MNQ" else (24000.0 if symbol == "ES" else 2400.0))
        )),
        "max_contracts_cap": int(payload.get("max_contracts_cap", 12)),
        "risk_multiplier": float(payload.get("risk_multiplier", 1.0)),
        "strict_realistic_mode": bool(payload.get("strict_realistic_mode", True)),
        "limit_penetration_fill": bool(payload.get("limit_penetration_fill", True)),
        "enable_roll_friction": bool(payload.get("enable_roll_friction", True)),
        "check_margin_liquidation": bool(payload.get("check_margin_liquidation", True)),
        "oos_ratio": float(payload.get("oos_ratio", 0.30)),
        "entry_slippage_points": float(payload.get("entry_slippage_points", 0.25))
    }

    data_source_label = "🟡 高擬真合成數據 (Synthetic CME Globex)"
    data_note = ""
    view_timeframe = timeframe  # 用戶選擇的圖表觀看週期 (1m/5m/15m/1h/4h/1d)
    strategy_timeframe = "1h"   # 核心交易邏輯寫死以 1H 實盤為準，杜絕週期切換影響損益

    try:
        from ibkr_history_downloader import get_cache_path, audit_cache_integrity
    except ImportError:
        get_cache_path = lambda s, tf: os.path.join(CURRENT_DIR, "data", "ibkr_cache", f"{s}_{tf}.csv")
        audit_cache_integrity = lambda df_x, tf_x: (True, "")

    clean_sym = symbol.replace("CME_", "").upper()
    sym_macro = "ES" if clean_sym in ("MES", "ES") else ("NQ" if clean_sym in ("MNQ", "NQ") else clean_sym)

    # -------------------------------------------------------------
    # 步驟 1: 載入 1H 數據執行策略交易回測 (寫死按 1H 策略進出場，絕對固定)
    # -------------------------------------------------------------
    cache_1h_path = get_cache_path(sym_macro, "1h")
    if not os.path.exists(cache_1h_path):
        alt_sym = "ES" if sym_macro == "MES" else ("NQ" if sym_macro == "MNQ" else None)
        if alt_sym:
            alt_p = get_cache_path(alt_sym, "1h")
            if os.path.exists(alt_p):
                cache_1h_path = alt_p

    s_dt = pd.to_datetime(start_date)
    e_dt = pd.to_datetime(end_date) + timedelta(days=1)

    if os.path.exists(cache_1h_path):
        df_1h_raw = pd.read_csv(cache_1h_path, index_col=0, parse_dates=True).sort_index()
        if df_1h_raw.index.name != "datetime":
            df_1h_raw.index.name = "datetime"
        is_valid_1h, audit_1h_msg = audit_cache_integrity(df_1h_raw, "1h")
        if not is_valid_1h:
            data_note = (data_note + " " if data_note else "") + f"⚠️ 1H 快取審計提示：{audit_1h_msg}。"

        df_strat_sub = df_1h_raw[(df_1h_raw.index >= s_dt) & (df_1h_raw.index <= e_dt)].copy()
        if len(df_strat_sub) < 35:
            df_strat_sub = df_1h_raw.copy()
            data_note = (data_note + " " if data_note else "") + f"選定日期區間內僅有較少快取筆數，已改用全部 {len(df_strat_sub):,} 根 1H 本地快取 K 棒。"
        df_strat_ind = _add_indicators(df_strat_sub)
    elif data_source == "REAL_YF":
        try:
            df_strat_ind, _, _ = fetch_real_yahoo_data(
                symbol=symbol, start_date=start_date, end_date=end_date, timeframe="1h"
            )
            df_strat_sub = df_strat_ind.copy()
        except Exception:
            df_strat_ind = generate_base_5m_data(start_date=start_date, end_date=end_date, symbol=symbol)
            df_strat_sub = df_strat_ind.copy()
    else:
        df_strat_ind = generate_base_5m_data(start_date=start_date, end_date=end_date, symbol=symbol)
        df_strat_sub = df_strat_ind.copy()

    # 補充 4H/1D 宏觀指標與真 1H ADX，杜絕未來函數偷看
    df_enriched = _add_multi_timeframe_indicators(df_strat_ind, symbol=symbol)

    # 載入本地真實 1m (優先) 或 5m 微結構 K 棒，用於 0 預視逐根內部路徑精準撮合
    micro_data = None
    if params.get("strict_realistic_mode", True) and len(df_enriched) > 0:
        micro_data = _load_intraday_microstructure(
            symbol=symbol,
            start_dt=df_enriched.index[0],
            end_dt=df_enriched.index[-1]
        )
        if micro_data is not None:
            data_note = (data_note + " " if data_note else "") + f"🔬 已啟用 {micro_data['tf'].upper()} 真實微結構逐根路徑撮合 ({micro_data['bar_count']:,} 根細K棒，0 預視真實還原)。"

    # 執行各策略回測 (損益、勝率、總單數、夏普值在此完全鎖死定案)
    raw_results = {}
    for strat_id in strategies:
        raw_results[strat_id] = run_single_strategy_backtest(df_enriched, variant=strat_id, params=params, micro=micro_data)

    # -------------------------------------------------------------
    # 步驟 2: 載入或生成選定觀看週期 (view_timeframe) 的 K 線圖表 (僅用作觀看)
    # -------------------------------------------------------------
    candles = []
    if view_timeframe == "1h":
        df_view = df_strat_sub
        df_show = df_view.iloc[-1200:] if len(df_view) > 1200 else df_view
        for ts, row in df_show.iterrows():
            candles.append({
                "time": int(ts.timestamp()),
                "datetime": ts.strftime("%Y-%m-%d %H:%M") if (ts.hour != 0 or ts.minute != 0) else ts.strftime("%Y-%m-%d"),
                "open": round(float(row["open"]), 2),
                "high": round(float(row["high"]), 2),
                "low": round(float(row["low"]), 2),
                "close": round(float(row["close"]), 2),
                "volume": int(row["volume"]),
                "ema20": round(float(row.get("ema20", row["close"])), 2),
                "ema50": round(float(row.get("ema50", row["close"])), 2),
                "vwap": round(float(row.get("vwap", row["close"])), 2)
            })
        data_source_label = f"🔵 智能載入本地 10 年快取 ({sym_macro} · 1H · {len(df_strat_sub):,} 根真實K棒)"
    else:
        # 用戶選擇了 1m / 5m / 15m / 4h / 1d 作為觀看週期
        cache_view_path = get_cache_path(sym_macro, view_timeframe)
        loaded_view_csv = False
        if os.path.exists(cache_view_path):
            try:
                df_v = pd.read_csv(cache_view_path, index_col=0, parse_dates=True).sort_index()
                if df_v.index.name != "datetime":
                    df_v.index.name = "datetime"
                df_v_sub = df_v[(df_v.index >= s_dt) & (df_v.index <= e_dt)].copy()
                if len(df_v_sub) < 35:
                    df_v_sub = df_v.copy()
                if len(df_v_sub) >= 10:
                    df_v_ind = _add_indicators(df_v_sub)
                    df_show = df_v_ind.iloc[-1200:] if len(df_v_ind) > 1200 else df_v_ind
                    for ts, row in df_show.iterrows():
                        candles.append({
                            "time": int(ts.timestamp()),
                            "datetime": ts.strftime("%Y-%m-%d %H:%M") if (ts.hour != 0 or ts.minute != 0) else ts.strftime("%Y-%m-%d"),
                            "open": round(float(row["open"]), 2),
                            "high": round(float(row["high"]), 2),
                            "low": round(float(row["low"]), 2),
                            "close": round(float(row["close"]), 2),
                            "volume": int(row["volume"]),
                            "ema20": round(float(row.get("ema20", row["close"])), 2),
                            "ema50": round(float(row.get("ema50", row["close"])), 2),
                            "vwap": round(float(row.get("vwap", row["close"])), 2)
                        })
                    loaded_view_csv = True
                    data_source_label = f"🔵 智能載入本地 10 年快取 ({sym_macro} · {view_timeframe.upper()} 檢視視圖 · {len(df_v_sub):,} 根K棒)"
            except Exception:
                loaded_view_csv = False

        if not loaded_view_csv:
            # 本地未找到該週期的獨立快取，自 1H 數據聚合或重採樣
            if view_timeframe in ("4h", "1d"):
                tf_rule = {"4h": "4h", "1d": "1D"}[view_timeframe]
                df_resampled = df_strat_sub.resample(tf_rule, label="right", closed="right").agg({
                    "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
                }).dropna()
                df_resampled = _add_indicators(df_resampled)
                df_show = df_resampled.iloc[-1200:] if len(df_resampled) > 1200 else df_resampled
                for ts, row in df_show.iterrows():
                    candles.append({
                        "time": int(ts.timestamp()),
                        "datetime": ts.strftime("%Y-%m-%d %H:%M") if (ts.hour != 0 or ts.minute != 0) else ts.strftime("%Y-%m-%d"),
                        "open": round(float(row["open"]), 2),
                        "high": round(float(row["high"]), 2),
                        "low": round(float(row["low"]), 2),
                        "close": round(float(row["close"]), 2),
                        "volume": int(row["volume"]),
                        "ema20": round(float(row.get("ema20", row["close"])), 2),
                        "ema50": round(float(row.get("ema50", row["close"])), 2),
                        "vwap": round(float(row.get("vwap", row["close"])), 2)
                    })
                data_source_label = f"🔵 1H 聚合生成 ({sym_macro} · {view_timeframe.upper()} 檢視視圖 · {len(candles):,} 根K棒)"
            else:
                candles, _ = resample_ohlcv(df_strat_ind, timeframe=view_timeframe, max_bars=1200)
                data_source_label = f"🔵 觀看視圖 ({sym_macro} · {view_timeframe.upper()} · {len(candles):,} 根K棒)"

        data_note = (
            f"💡 時間窗口功能更新：交易邏輯寫死固定以 1H 實盤策略進出場（損益、勝率、夏普完全固定不變）。"
            f"切換至【{view_timeframe.upper()}】僅用作圖表與開平倉點位視覺檢視。"
        ) + (" " + data_note if data_note else "")

    # -------------------------------------------------------------
    # 步驟 3: 將 1H 產生的各筆交易開平倉標記投影到選定的觀看週期 K 線上
    # -------------------------------------------------------------
    results = {}
    for strat_id in strategies:
        res = raw_results[strat_id]
        res["chart_markers"] = align_trades_to_candles(res["trades"], candles)
        results[strat_id] = res

    elapsed = round(time.time() - t0, 2)
    report_obj = {
        "status": "ok",
        "elapsed_sec": elapsed,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_source_label": data_source_label,
        "data_note": data_note,
        "config": {
            "symbol": symbol,
            "timeframe": timeframe,
            "start_date": start_date,
            "end_date": end_date,
            "data_source": data_source,
            "strategies": strategies,
            **params
        },
        "candles": candles,
        "results": results,
        "catalog": STRATEGY_CATALOG
    }

    latest_json = os.path.join(REPORTS_DIR, "latest_backtest_result.json")
    try:
        with open(latest_json, "w", encoding="utf-8") as f:
            json.dump(report_obj, f, ensure_ascii=False)
    except Exception:
        pass

    return report_obj


def _get_gdrive_folder_id() -> str:
    """自環境變數或本機 .env 安全讀取 GDRIVE_FOLDER_ID（不硬編碼於程式碼中）"""
    folder_id = os.getenv("GDRIVE_FOLDER_ID", "").strip()
    if folder_id:
        return folder_id
    env_path = os.path.join(CURRENT_DIR, ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if s.startswith("GDRIVE_FOLDER_ID="):
                        return s.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
    return ""


def export_backtest_to_gdrive() -> Dict[str, Any]:
    """
    將最新一次回測對比報告匯出為精美 HTML 與 CSV，並同步至 Google Drive 匯出目錄
    """
    latest_json = os.path.join(REPORTS_DIR, "latest_backtest_result.json")
    if not os.path.exists(latest_json):
        return {"status": "error", "message": "尚未執行任何回測，請先點擊「開始執行回測」"}

    with open(latest_json, "r", encoding="utf-8") as f:
        data = json.load(f)

    cfg = data.get("config", {})
    results = data.get("results", {})
    ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")

    export_dir = os.path.join(CURRENT_DIR, "reports", "gdrive_exports")
    os.makedirs(export_dir, exist_ok=True)

    html_filename = f"AutoTrade_回測對比分析報告_{cfg.get('start_date')}_至_{cfg.get('end_date')}_{ts_str}.html"
    csv_filename = f"AutoTrade_回測交易明細_{ts_str}.csv"
    html_path = os.path.join(export_dir, html_filename)
    csv_path = os.path.join(export_dir, csv_filename)

    all_trades = []
    for s_id, s_data in results.items():
        for t in s_data.get("trades", []):
            all_trades.append(t)
    if all_trades:
        pd.DataFrame(all_trades).to_csv(csv_path, index=False, encoding="utf-8-sig")

    rows_html = ""
    details_html = ""
    for s_id, s_data in results.items():
        m = s_data["metrics"]
        mc = s_data.get("monte_carlo", {})
        s_name = html_lib.escape(str(s_data.get("name", s_id)))
        m_ret = s_data.get("monthly_returns", {})
        ann_list = s_data.get("annual_breakdown", [])
        ann_map = {str(a["year"]): a for a in ann_list}
        r_attr = s_data.get("rule_attribution", {})
        s_attr = s_data.get("session_analysis", {})
        oos = m.get("out_of_sample", {})
        bs = m.get("blind_spots", {})
        oos_rating = oos.get("rating", "--")
        oos_retention = oos.get("sharpe_retention_pct", 0)

        rows_html += f"""
        <tr>
            <td><strong>{s_name}</strong></td>
            <td>${m['initial_capital']:,.2f}</td>
            <td><strong>${m['final_equity']:,.2f}</strong></td>
            <td style="color:{'#16a34a' if m['net_profit']>=0 else '#dc2626'};"><strong>${m['net_profit']:+,.2f} ({m['total_return_pct']:+.2f}%)</strong></td>
            <td>{m['cagr_pct']:.2f}%</td>
            <td style="color:#dc2626;">-{m['max_drawdown_pct']:.2f}% (${m['max_drawdown_usd']:,.0f})</td>
            <td>{m['sharpe_ratio']:.2f} / {m['sortino_ratio']:.2f}</td>
            <td><strong>{oos.get('sharpe_ratio', 0):.2f}</strong> (留存 {oos_retention:.0f}%)<br><small style="color:#475569;">{oos_rating}</small></td>
            <td>碰撞 {bs.get('collision_count', 0)} 次 / 穿透 {bs.get('penetration_fills', 0)} 筆<br><small style="color:#64748b;">轉倉 {bs.get('roll_count', 0)} 次 (-${bs.get('roll_friction_cost_usd', 0):.2f})</small></td>
            <td>{m['calmar_ratio']:.2f}</td>
            <td>{m['win_rate_pct']:.1f}% ({m['total_trades']} 筆)</td>
            <td>{m['profit_factor']:.2f}</td>
            <td>-{mc.get('p95_max_dd_pct', 0):.2f}%</td>
        </tr>
        """

        hm_rows = ""
        years_sorted = sorted(m_ret.keys())
        for yr in years_sorted:
            y_dict = m_ret[yr]
            row_cells = f"<td style='font-weight:bold; background:#f1f5f9; text-align:center;'>{yr}</td>"
            for mo in range(1, 13):
                val = y_dict.get(mo) if mo in y_dict else y_dict.get(str(mo))
                if val is None:
                    row_cells += "<td style='color:#94a3b8; text-align:center;'>--</td>"
                else:
                    val_f = float(val)
                    if val_f > 0:
                        bg = "#dcfce7" if val_f < 3.0 else ("#bbf7d0" if val_f < 6.0 else "#86efac")
                        row_cells += f"<td style='background:{bg}; color:#15803d; font-weight:bold; text-align:center;'>+{val_f:.2f}%</td>"
                    elif val_f < 0:
                        bg = "#fee2e2" if val_f > -3.0 else ("#fecaca" if val_f > -6.0 else "#fca5a5")
                        row_cells += f"<td style='background:{bg}; color:#b91c1c; font-weight:bold; text-align:center;'>{val_f:.2f}%</td>"
                    else:
                        row_cells += "<td style='background:#f8fafc; color:#64748b; text-align:center;'>0.00%</td>"

            a_obj = ann_map.get(yr)
            ytd_str = f"{a_obj['return_pct']:+.2f}%" if a_obj else "--"
            ytd_color = "#15803d" if (a_obj and a_obj["return_pct"] >= 0) else "#b91c1c"
            row_cells += f"<td style='font-weight:bold; text-align:center; background:#f1f5f9; color:{ytd_color};'>{ytd_str}</td>"
            hm_rows += f"<tr>{row_cells}</tr>"

        ann_rows = ""
        for a in ann_list:
            pnl_col = "#15803d" if a["net_pnl"] >= 0 else "#b91c1c"
            ret_col = "#15803d" if a["return_pct"] >= 0 else "#b91c1c"
            ann_rows += f"""
            <tr>
                <td style='text-align:center;'><strong>{a['year']}</strong></td>
                <td>${a['start_equity']:,.2f}</td>
                <td>${a['end_equity']:,.2f}</td>
                <td style='color:{pnl_col};'><strong>${a['net_pnl']:+,.2f}</strong></td>
                <td style='color:{ret_col};'><strong>{a['return_pct']:+.2f}%</strong></td>
                <td style='color:#b91c1c;'>-{a['max_dd_pct']:.2f}%</td>
                <td>{a['trades']} 筆 ({a['win_rate']:.1f}%)</td>
            </tr>
            """

        attr_rows = ""
        for r_k, r_obj in r_attr.items():
            pnl_col = "#15803d" if r_obj["net_pnl"] >= 0 else "#b91c1c"
            attr_rows += f"""
            <tr>
                <td><strong>{r_obj['name']}</strong></td>
                <td>{r_obj['count']} 筆</td>
                <td>{r_obj['win_rate']:.1f}%</td>
                <td style='color:{pnl_col};'><strong>${r_obj['net_pnl']:+,.2f}</strong></td>
            </tr>
            """
        for s_k, s_obj in s_attr.items():
            pnl_col = "#15803d" if s_obj["net_pnl"] >= 0 else "#b91c1c"
            attr_rows += f"""
            <tr>
                <td style='color:#475569;'>🕒 {s_k}</td>
                <td>{s_obj['count']} 筆</td>
                <td>{s_obj['win_rate']:.1f}%</td>
                <td style='color:{pnl_col};'><strong>${s_obj['net_pnl']:+,.2f}</strong></td>
            </tr>
            """

        is_m = m.get("in_sample", {})
        details_html += f"""
        <h2 style='margin-top:36px; color:#0f172a; border-bottom:2px solid #2563eb; padding-bottom:6px;'>📈 策略深度剖析：{s_name}</h2>
        <div style='background:#f8fafc; border:1px solid #cbd5e1; border-radius:8px; padding:12px; margin-top:12px; margin-bottom:16px;'>
            <div style='font-size:14px; font-weight:bold; color:#1e293b; margin-bottom:8px;'>🔬 實戰五大防盲點機制與樣本外 (OOS 30%) 過擬合審計</div>
            <div style='display:grid; grid-template-columns:1fr 1fr; gap:16px; font-size:12px; line-height:1.7;'>
                <div>
                    <strong>📊 樣本外測試 (Out-of-Sample 30% 盲測)：</strong><br>
                    • 樣本內 (IS 70%) Sharpe: <strong>{is_m.get('sharpe_ratio', 0):.2f}</strong> (CAGR: {is_m.get('cagr_pct', 0):.2f}%)<br>
                    • 樣本外 (OOS 30%) Sharpe: <strong>{oos.get('sharpe_ratio', 0):.2f}</strong> (CAGR: {oos.get('cagr_pct', 0):.2f}%)<br>
                    • Sharpe 留存率: <strong>{oos_retention:.1f}%</strong> ｜ 退化比率: <strong>{oos.get('degradation_ratio', 0):.2f}</strong><br>
                    • 綜合防過擬合審計評級: <strong>{oos_rating}</strong>
                </div>
                <div>
                    <strong>🛡️ 實戰摩擦與微觀執行審查：</strong><br>
                    • 同柱碰撞最劣判定 (SL First): <strong>{bs.get('collision_count', 0)} 次</strong> (消除偷看TP幻想)<br>
                    • 限價單穿透 1 Tick 成交: <strong>{bs.get('penetration_fills', 0)} 筆</strong> (杜絕排隊不成交)<br>
                    • CME 季度轉倉扣減點差: <strong>{bs.get('roll_count', 0)} 次</strong> (-${bs.get('roll_friction_cost_usd', 0):.2f})<br>
                    • 盤中維持保證金爆倉強平: <strong>{bs.get('margin_liquidations', 0)} 次</strong><br>
                    • 市價預扣開倉滑價: <strong>{m.get('entry_slippage_points', 0.25)} pt</strong>
                </div>
            </div>
        </div>
        <h3 style='margin-top:16px; color:#1e293b;'>🗓️ 月度報酬率熱力圖 (Monthly Return Heatmap %)</h3>
        <table>
            <thead>
                <tr>
                    <th style='width:65px; text-align:center;'>年份</th>
                    <th style='text-align:center;'>1月</th><th style='text-align:center;'>2月</th><th style='text-align:center;'>3月</th><th style='text-align:center;'>4月</th><th style='text-align:center;'>5月</th><th style='text-align:center;'>6月</th>
                    <th style='text-align:center;'>7月</th><th style='text-align:center;'>8月</th><th style='text-align:center;'>9月</th><th style='text-align:center;'>10月</th><th style='text-align:center;'>11月</th><th style='text-align:center;'>12月</th>
                    <th style='width:90px; text-align:center;'>全年 YTD</th>
                </tr>
            </thead>
            <tbody>
                {hm_rows}
            </tbody>
        </table>

        <div style='margin-top:18px;'>
            <h3 style='color:#1e293b;'>📅 逐年績效拆解矩陣 (Annual Breakdown)</h3>
            <table>
                <thead>
                    <tr>
                        <th style='text-align:center;'>年度</th>
                        <th>期初淨值</th>
                        <th>期末淨值</th>
                        <th>年度淨利</th>
                        <th>年度報酬率</th>
                        <th>最大回撤</th>
                        <th>交易筆數 (勝率)</th>
                    </tr>
                </thead>
                <tbody>
                    {ann_rows}
                </tbody>
            </table>
        </div>

        <div style='margin-top:18px;'>
            <h3 style='color:#1e293b;'>🧠 規則進場歸因與時段表現</h3>
            <table>
                <thead>
                    <tr>
                        <th>分析維度</th>
                        <th>成交筆數</th>
                        <th>勝率 (Win%)</th>
                        <th>累計貢獻淨利</th>
                    </tr>
                </thead>
                <tbody>
                    {attr_rows}
                </tbody>
            </table>
        </div>
        """

    html_content = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="UTF-8">
<title>AutoTrade 策略回測對比分析報告</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Microsoft JhengHei", sans-serif; color: #1e293b; max-width: 1200px; margin: 24px auto; padding: 20px; line-height: 1.5; }}
h1 {{ color: #0f172a; border-bottom: 3px solid #2563eb; padding-bottom: 10px; font-size: 22px; }}
h2 {{ color: #0f172a; border-bottom: 2px solid #2563eb; padding-bottom: 6px; margin-top: 36px; font-size: 18px; }}
h3 {{ color: #1e293b; margin-top: 20px; margin-bottom: 8px; font-size: 15px; }}
.meta {{ background: #f8fafc; border-left: 4px solid #2563eb; padding: 12px 16px; margin-bottom: 20px; font-size: 13px; line-height: 1.6; }}
table {{ width: 100%; border-collapse: collapse; margin-top: 10px; margin-bottom: 24px; font-size: 12px; }}
th {{ background: #1e293b; color: #fff; padding: 8px 6px; text-align: left; }}
td {{ padding: 8px 6px; border-bottom: 1px solid #e2e8f0; }}
tr:nth-child(even) {{ background: #f8fafc; }}
</style>
</head>
<body>
<h1>📊 IBKR AutoTrade 多策略歷史回測對比報告</h1>
<div class="meta">
    <strong>回測標的：</strong>{cfg.get('symbol')} (CME 微型期貨) ｜ 
    <strong>K 線週期：</strong>{cfg.get('timeframe', '').upper()} ｜ 
    <strong>回測區間：</strong>{cfg.get('start_date')} 至 {cfg.get('end_date')}<br>
    <strong>IBKR 資金參數：</strong>初始資金 ${cfg.get('initial_capital', 30000):,.2f} USD ｜ 單邊佣金 ${cfg.get('commission_per_side', 0.62):.2f} ｜ 滑價 {cfg.get('slippage_points', 0.25)} pt ｜ 生成時間：{data.get('generated_at')}
</div>
<h2 style="margin-top:10px;">🏆 多策略核心績效指標比較 (含 5 大實戰防盲點與樣本外過擬合審計)</h2>
<table>
    <thead>
        <tr>
            <th>策略名稱</th>
            <th>初始資金</th>
            <th>最終淨值</th>
            <th>總淨利 (總報酬率)</th>
            <th>年化 CAGR</th>
            <th>最大回撤 (MDD)</th>
            <th>Sharpe / Sortino</th>
            <th>樣本外 OOS (30% 盲測)</th>
            <th>防盲點 (碰撞 / 穿透 / 轉倉)</th>
            <th>Calmar</th>
            <th>勝率 (總筆數)</th>
            <th>獲利因子 (PF)</th>
            <th>蒙地卡羅 95% MDD</th>
        </tr>
    </thead>
    <tbody>
        {rows_html}
    </tbody>
</table>
{details_html}
</body>
</html>"""

    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html_content)

    folder_id = _get_gdrive_folder_id()
    folder_url = f"https://drive.google.com/drive/folders/{folder_id}" if folder_id else ""
    parent_flag = f'--parent "{folder_id}" ' if folder_id else ''

    doc_id = ""
    doc_url = ""
    sheet_id = ""
    sheet_url = ""

    upload_doc_cmd = f'gdrive mutate upload "{html_path}" {parent_flag}--mime-type "application/vnd.google-apps.document" --json'
    try:
        p_doc = subprocess.run(upload_doc_cmd, shell=True, capture_output=True, text=True)
        if p_doc.returncode == 0:
            for line in p_doc.stdout.splitlines():
                if "ID:" in line:
                    doc_id = line.split("ID:")[1].strip().rstrip(")")
                elif '"id":' in line:
                    try:
                        doc_id = json.loads(line.strip().rstrip(",")).get("id", doc_id)
                    except Exception:
                        pass
            if not doc_id:
                m = re.search(r"ID:\s*([a-zA-Z0-9_-]+)", p_doc.stdout)
                if m:
                    doc_id = m.group(1)
            if doc_id:
                doc_url = f"https://docs.google.com/document/d/{doc_id}/edit"
    except Exception:
        pass

    if os.path.exists(csv_path):
        upload_sheet_cmd = f'gdrive mutate upload "{csv_path}" {parent_flag}--mime-type "application/vnd.google-apps.spreadsheet" --json'
        try:
            p_sheet = subprocess.run(upload_sheet_cmd, shell=True, capture_output=True, text=True)
            if p_sheet.returncode == 0:
                for line in p_sheet.stdout.splitlines():
                    if "ID:" in line:
                        sheet_id = line.split("ID:")[1].strip().rstrip(")")
                    elif '"id":' in line:
                        try:
                            sheet_id = json.loads(line.strip().rstrip(",")).get("id", sheet_id)
                        except Exception:
                            pass
                if not sheet_id:
                    m = re.search(r"ID:\s*([a-zA-Z0-9_-]+)", p_sheet.stdout)
                    if m:
                        sheet_id = m.group(1)
                if sheet_id:
                    sheet_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"
        except Exception:
            pass

    return {
        "status": "ok",
        "message": "已成功將回測分析報告 (Google Docs) 與交易明細 (Google Sheets) 輸出至 Google Drive！",
        "html_file": html_path,
        "csv_file": csv_path,
        "html_url": f"/reports/gdrive_exports/{html_filename}",
        "csv_url": f"/reports/gdrive_exports/{csv_filename}",
        "doc_id": doc_id,
        "doc_url": doc_url,
        "sheet_id": sheet_id,
        "sheet_url": sheet_url,
        "gdrive_folder_url": folder_url
    }
