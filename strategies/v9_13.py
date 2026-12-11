#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
策略代號：V9.13 (Official Production Champion V9.13)
策略名稱：V9.13 正式定版 — 終極高能複利版 (53% CAGR 演化冠軍)
版本定位：以 2 年 CME 真實 1 分鐘高精度微結構數據（2024-2026 共 551,721 根 1m 細 K 線，0 預視逐根撮合），
         歷經 20 輪演化循環深度優化突破之官方正式定版策略。

【V9.13 正式定版核心亮點】
1. S1+S2 雙引擎實戰架構（剔除高雜訊逆勢規則）：
   - S1：16H 箱體震盪反彈 (ADX <= 22.0, 箱體寬度 >= 2.5×ATR, 亞洲盤禁空)。
   - S2：日線牛市恐慌極值抄底 (日線 Close > EMA50, RSI(2) <= 6.0, 下影線強勁收復 >= 55% Range, Long only)。
2. 1m 微結構防秒斬地板 (Anti-Whipsaw Minimum SL Floor)：
   - 解決低波動期過窄止損被隨機噪聲秒斬問題：黃金開盤時段保證 >= 7.0 pt，離峰保證 >= 5.5 pt。
3. 智能緩衝縮損機制 (Buffer Retest Protection)：
   - TP1 (1.50R) 觸發後止損不急於拉回平水（保本），而是縮緊至 -0.20R，保留二次回踩空間，杜絕優質單被平水秒殺。
   - TP2 (3.00R) 達成後才拉至增強保本線 (Entry + 0.75 pt)；Runner (5.50R) 啟動追蹤止盈。
4. 2.5% 動態真複利擴容 (Dynamic Risk Compounding)：
   - 伴隨淨值由 $30k 成長至 $70k，單筆注碼由 2 口線性增長至 4~6 口 (上限 60 口 MES，每滿 10 口升級 1 口 ES)。
5. 連輸折半風控減速閥 (Consecutive Loss Brake)：
   - 當偵測到連續虧損 >= 2 筆時，次筆交易注碼強制折半 (50% Risk)，直至獲利單出現，成功在高槓桿下保護資金曲線。

【2 年 1M 微結構嚴格撮合實測成果 (CME MES 2024-2026)】
- 年化複合增長率 (CAGR)：53.18% 🎯
- 總回報率 (Total Return)：+134.24%
- 淨利潤 (Net Profit)：+$40,270.61 USD (本金 $30,000 -> $70,270.61)
- 最大回撤 (MDD)：34.49%
- 夏普比率 (Sharpe Ratio)：1.07
- 總交易次數：186 筆 (勝率 41.94%, 盈虧比 1.81)
"""

from typing import Dict, Any

V9_13_CONFIG: Dict[str, Any] = {
    "id": "v9.13",
    "version": "9.13-OFFICIAL-CAGR53",
    "name": "V9.13 正式定版 — 終極高能複利版 (53% CAGR 演化冠軍)",
    "display_name": "V9.13 正式定版 — 終極高能複利版 (CAGR 53.18% / MDD 34.49%)",
    "color": "#10b981",
    "stage": "👑 官方最新旗艦定版 (V9.13 · 2.5% 真複利 · 2年實測 CAGR 53.18%)",
    "description": (
        "2年 CME 1M 微結構 20 輪演化終極定版：16H 震盪箱體下沿支撐與上沿阻力反彈 (ADX<=22, Box>=2.5 ATR) "
        "+ 日線牛市恐慌反彈 (S2 Long Only) + 2.5% 動態真複利注碼 (封頂 60 口 MES) + 連輸折半風控減速閥 "
        "+ 1.20 ATR 防禦止損 + 5.5/7.0 pt 防秒斬地板 + 1.5R/3.0R/5.5R 三階梯收割 "
        "+ TP1縮損至-0.20R防二次回踩洗盤 + 36h 時間止損 (實測 2年 CAGR 53.18%, 總回報 +134.24%, 淨利 +$40,270.61)"
    ),
    "trend_mode": "4H_LOCK",
    "is_custom": True,
    "base_template": "S1_BOX",
    
    # 盈虧比與階梯收割
    "tp1_r": 1.50,
    "tp2_r": 3.00,
    "runner_r": 5.50,
    
    # 止損與微結構防秒斬地板
    "sl_atr": 1.20,
    "r2_sl_atr": 1.20,
    "min_sl_pct": 0.0025,
    "use_min_sl_floor": True,
    "min_sl_golden": {"MES": 7.0, "MNQ": 28.0},
    "min_sl_offpeak": {"MES": 5.5, "MNQ": 22.0},
    
    # 箱體震盪參數
    "r2_max_adx_filter": 22.0,
    "min_box_width_atr": 2.5,
    "r2_box_lookback": 16,
    "r2_edge_atr_buffer": 0.10,
    "allowed_rules": ["R2", "S1_V11_1_BOX", "S2_S2_1_PANIC"],
    "drop_r1": True,
    
    # 防守與保護機制
    "skip_asia_short": True,
    "delay_breakeven_to_tp2": True,
    "tp1_reduce_sl_r": -0.20,
    "use_enhanced_be_buffer": True,
    "be_buffer_pts": {"MES": 0.75, "MNQ": 1.50},
    "trailing_runner": True,
    "max_hold_hours": 36,
    
    # 2.5% 動態真複利與風控煞車
    "risk_pct_per_trade": 0.025,
    "max_micro_contracts_cap": 60,
    "consecutive_loss_brake": True,
    "auto_upgrade_to_full_contract": True,
    "full_contract_ratio": 10,
    "full_contract_symbol": "ES",
    
    # 訂單執行與微結構撮合
    "entry_execution": {
        "order_type": "LIMIT",
        "limit_price_source": "SIGNAL_1H_CLOSE",
        "offset_pts": 0.0,
        "timeout_seconds": 300,
        "on_timeout": "CANCEL_NO_CHASE",
    },
    
    # 回測標定績效
    "metrics_2y_1m": {
        "cagr_pct": 53.18,
        "total_return_pct": 134.24,
        "net_profit_usd": 40270.61,
        "max_drawdown_pct": 34.49,
        "sharpe_ratio": 1.07,
        "win_rate_pct": 41.94,
        "profit_factor": 1.81,
        "total_trades": 186,
    },
}


def get_v9_13_config() -> Dict[str, Any]:
    """取得 V9.13 正式定版配置副本"""
    import copy
    return copy.deepcopy(V9_13_CONFIG)
