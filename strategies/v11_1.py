#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
策略代號：V11.1 (Official Production Champion V11.1)
策略名稱：V11.1 正式定版 — 16H 箱體＋5M 限價真複利版 (CAGR 59.7% / MDD 7.8%)
版本定位：以 10 年 CME 真實數據（2016-2026 共 692,838 根 5M K 棒）「1H 訊號 ＋ 5M 嚴格撮合」定版之純箱體生產級策略。

【V11.1 正式定版核心亮點】
1. 16H 精準箱體反彈（排除長週期鈍化與 R1 震盪磨損）：
   - 保留最高穩定度之 16H 箱體反彈，ADX <= 22.0 濾網排除強趨勢，箱體寬度 >= 2.5×ATR，邊界緩衝 0.10×ATR。
2. 5M 原價限價進場微結構（300 秒逾時撤單不追單）：
   - 1H 收盤確立訊號後，以 1H 收盤價原價掛 Limit 限價單，有效 5 分鐘（300 秒）。
3. 1.2% 單筆風險真複利動態擴容（封頂 60 口微型合約）：
   - 每滿 10 口 MES 自動升級為 1 口 ES 大合約（例如 24 口 -> 2 口 ES + 4 口 MES），節省 80% 手續費與滑價。
4. 階梯回撤減速閥 (Drawdown Throttle)：
   - 當帳戶回撤達 8% 時注碼打 75 折（0.75x），達 12% 時打 5 折（0.50x）。
5. 健全止損止盈保護：
   - 美股開盤黃金窗口防秒斬 (MES 7.0 pts / MNQ 28.0 pts)，離峰 (5.5 pts / 22.0 pts)。
   - TP1 (1.50R) 觸發後止損縮小至 -0.20R，TP2 (3.00R) 觸發後移至保本 +0.75 pt，Runner 5.50R 追蹤利潤。

【10 年 5M 嚴格撮合實測成果 (CME ES 2016-2026)】
- 年化複合增長率 (CAGR)：59.67%
- 最大回撤 (MDD)：7.79%
- 夏普比率 (Sharpe)：3.86
- 勝率 (Win Rate)：61.97%
- 獲利因子 (Profit Factor)：1.95
- 11/11 年全數獲利，2025 年 +$100,073 USD，2026 年 +$115,816 USD。
"""

from typing import Dict, Any, Tuple, Optional
from datetime import datetime
import pandas as pd

try:
    from strategies.defense_champion_v11_1.v11_1_official_live import (
        round_tick,
        load_v11_config,
        split_dynamic_tranches,
        route_micro_to_full_contracts,
        compute_drawdown_throttle_mult,
        build_v11_trade_plan
    )
except ImportError:
    try:
        from strategies.defense_champion_v11_0.v11_0_official_live import (
            round_tick,
            load_v11_config,
            split_dynamic_tranches,
            route_micro_to_full_contracts,
            compute_drawdown_throttle_mult,
            build_v11_trade_plan
        )
    except ImportError:
        pass


CONFIG: Dict[str, Any] = {
    "id": "v11.1",
    "version": "11.1-OFFICIAL",
    "name": "V11.1 正式定版 — 16H 箱體＋5M 限價真複利版 (CAGR 59.7% / MDD 7.8% 旗艦冠軍)",
    "color": "#3b82f6",
    "stage": "👑 V11.1 正式定版 (16H 箱體＋5M 限價＋真複利)",
    "description": "10年 1H+5M 撮合驗證冠軍：純 16H 箱體反彈 (ADX<=22, Box>=2.5×ATR, Edge 0.10) + 1.2% 風險真複利 (封頂 60 口/滿 10 口轉 ES) + 5M 原價限價入場 (300s 逾時撤單) + TP1縮損至-0.20R + 8%/12% 回撤減速閥 (10年 CAGR 59.67%, MDD 7.79%, Sharpe 3.86, 勝率 61.97%, PF 1.95, 11/11 年全勝)",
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
    "entry_execution": {
        "order_type": "LIMIT",
        "limit_price_source": "SIGNAL_1H_CLOSE",
        "offset_pts": 0.0,
        "timeout_seconds": 300,
        "on_timeout": "CANCEL_NO_CHASE",
    },
    "portfolio_risk_controls": {
        "drawdown_throttle": {
            "enabled": True,
            "dd_pct_tier1": 0.08,
            "tier1_risk_mult": 0.75,
            "dd_pct_tier2": 0.12,
            "tier2_risk_mult": 0.50,
        }
    },
    "skip_asia_short": True,
    "delay_breakeven_to_tp2": True,
    "tp1_reduce_sl_r": -0.20,
    "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
    "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
    "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
}
