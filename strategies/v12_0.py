#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
策略代號：V12.0 (Official Production Champion)
策略名稱：V12.0 全天候雙系統正式版 — V11.1 (16H 箱體反彈) ＋ S2.1 (恐慌極值反彈)
版本定位：以 10 年 CME 真實數據（2016-2026 共 692,838 根 5M K 棒）「1H 訊號 ＋ 5M 嚴格撮合」定版之最強生產級全天候雙系統策略。

【V12.0 全天候雙系統核心亮點】
1. 雙系統獨立訊號 (MES/ES 雙引擎獨立運行)：
   - S1 (V11.1 16H 箱體反彈)：16H 箱體邊界反彈，ADX <= 22.0, Box 寬度 >= 2.5×ATR，邊界緩衝 0.10×ATR。
   - S2 (S2.1 S2-R2 恐慌極值反彈)：日線牛市多頭確認 (Daily Close > EMA50)，前根 1H RSI(2) <= 6.0，ADX >= 15.0，長下影陽燭收高 >= 55%（純做多）。
2. 全程 5M 原價限價進場微結構（300 秒逾時撤單不追價）：
   - 1H 收盤確立訊號後，以 1H 收盤價原價掛 Limit 限價單，有效 5 分鐘（300 秒），逾時主動撤單不追價。
3. 共享真複利資金池與動態合約路由：
   - 預設「穩健合體 (S1 1.0% + S2 1.0%)」或「標準合體 (S1 1.2% + S2 1.0%)」，總封頂 60 口 MES。
   - 每滿 10 口 MES 自動升級為 1 口 ES 大合約（例如 24 口 -> 2 口 ES + 4 口 MES），節省 80% 手續費與滑價。
   - 總保證金佔用嚴格約束在 65% 以下。
4. 階梯回撤減速閥 (Drawdown Throttle)：
   - 當帳戶回撤達 8% 時注碼打 75 折（0.75x），達 12% 時打 5 折（0.50x），完美保護複利淨值曲線。
5. 健全止損止盈保護與出走梯次：
   - 美股開盤黃金窗口防秒斬 (MES 7.0 pts / MNQ 28.0 pts)，離峰 (5.5 pts / 22.0 pts)。
   - TP1 (1.50R) 觸發後止損縮小至 -0.20R，大幅降低剩餘持倉曝險。
   - TP2 (3.00R) 觸發後移至保本 +0.75 pt，鎖定核心獲利。
   - Runner (5.50R) 啟動 55% 追蹤係數，最小間隔 2.0 點追蹤利潤。

【10 年 5M 嚴格撮合實測成果 (CME ES 2016-2026, 692,838 根真實 5M K 線)】
- 穩健合體 (1.0% + 1.0%)：期末 $4,575,639 | CAGR 65.79% | MDD 10.19% | Sharpe 3.79 | 勝率 61.26% | PF 1.92
- 標準合體 (1.2% + 1.0%)：期末 $4,656,422 | CAGR 66.08% | MDD 10.75% | Sharpe 3.71 | 勝率 61.26% | PF 1.92
- 11/11 連續 11 年全正回報 (2016-2026)，2025 年 +$127,086 USD，2026 年 +$167,421 USD。
"""

from typing import Dict, Any, Tuple, Optional
from datetime import datetime
import pandas as pd

try:
    from strategies.defense_champion_v12_0.v12_0_official_live import (
        round_tick,
        load_v12_config,
        split_dynamic_tranches,
        route_micro_to_full_contracts,
        compute_drawdown_throttle_mult,
        evaluate_v12_signals,
        build_v12_trade_plan
    )
except ImportError:
    from v12_0_official_live import (
        round_tick,
        load_v12_config,
        split_dynamic_tranches,
        route_micro_to_full_contracts,
        compute_drawdown_throttle_mult,
        evaluate_v12_signals,
        build_v12_trade_plan
    )


CONFIG: Dict[str, Any] = {
    "id": "v12.0",
    "version": "12.0-OFFICIAL",
    "name": "V12.0 全天候雙系統正式版 — V11.1 (16H 箱體) ＋ S2.1 (恐慌極值反彈) (CAGR 65.8% 旗艦冠軍)",
    "color": "#10b981",
    "stage": "👑 V12.0 正式定版 (全天候雙系統＋5M 原價限價＋真複利)",
    "description": "10年 1H+5M 撮合驗證旗艦冠軍：雙系統獨立訊號 (V11.1 16H 箱體反彈 + S2.1 日線牛市恐慌極值反彈) + 共享真複利資金池 (1.0%+1.0%/1.2%+1.0%, 封頂 60 口/滿 10 口轉 ES) + 5M 原價限價入場微結構 (300s 逾時撤單) + 8%/12% 回撤減速閥 (10年 5M 撮合 CAGR 65.79%, MDD 10.19%, Sharpe 3.79, 勝率 61.26%, PF 1.92, 11/11 年全勝)",
    "trend_mode": "4H_LOCK",
    "active_risk_profile": "conservative_1_0_1_0",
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
    "breakeven_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
    "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
    "trail_after_tp2_coeff": 0.55,
    "trail_min_gap_pts": 2.0,
}
