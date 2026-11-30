#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
strategy.py - CME MES/MNQ 量化自動交易策略 v11.0 正式定版 (Production Champion)
================================================================================
版本定位：V11.0 正式定版 — 50%+ 年化目標策略模組（1H 訊號 ＋ 5M 原價限價微結構 ＋ 真複利）
核心特性：
1. 純淨 R2 箱體反彈 (排除 R1 震盪磨損)：ADX <= 22.0, Box 寬度 >= 2.5×ATR。
2. 5M 原價限價進場微結構：1H 收盤確立訊號後以 1H 收盤價原價掛 Limit 單（有效 300 秒，逾時撤單不追價）。
3. 1.2% 單筆風險真複利動態擴容：封頂 60 口 MES，每滿 10 口自動升級為 1 口 ES 大標普合約節省佣金。
4. 階梯回撤減速閥 (Drawdown Throttle)：淨值回撤達 8% 時注碼打 0.75 折，達 12% 打 0.50 折。
5. 健全風控與出走梯次：
   - 美股開盤黃金窗口防秒斬 (MES 7.0 pts / MNQ 28.0 pts)，離峰 (5.5 pts / 22.0 pts)。
   - 最小止損百分比 0.25% 與 1.2×ATR 動態止損。
   - TP1 (1.50R) 縮損至 -0.35R，TP2 (3.00R) 保本 +0.75 pt，Runner (5.50R) 追蹤止盈。
================================================================================
"""

from __future__ import annotations

import os
import sys
import json
import math
from dataclasses import dataclass
from typing import List, Optional, Dict, Tuple, Any
from datetime import datetime
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
AUTOTRADE_DIR = os.path.abspath(os.path.join(CURRENT_DIR, "..", "..", "..", "AutoTrade", "AutoTrade"))
WORKSPACE_DIR = os.path.abspath(os.path.join(CURRENT_DIR, "..", ".."))

for p in [AUTOTRADE_DIR, WORKSPACE_DIR, CURRENT_DIR]:
    if p not in sys.path:
        sys.path.insert(0, p)

from mes_strategy.config import StrategyConfig
from mes_strategy.strategy_models import (
    Direction, SignalType, TradeSignal, MomentumSnapshot
)
from mes_strategy.indicators import calculate_adx, calculate_atr

from strategies.defense_champion_v11_0.v11_0_official_live import (
    round_tick,
    load_v11_config,
    split_dynamic_tranches,
    route_micro_to_full_contracts,
    compute_drawdown_throttle_mult,
    build_v11_trade_plan
)


@dataclass
class PendingLimitOrder:
    signal: TradeSignal
    limit_price: float
    created_idx: int
    expiry_bars: int = 1
    timeout_seconds: int = 300
    on_timeout: str = "CANCEL_NO_CHASE"


def is_us_golden_window_hkt(dt: Any = None) -> bool:
    """判斷當前是否處於美股現貨開盤黃金窗口 (22:30–04:00 HKT)"""
    if dt is None:
        try:
            dt = datetime.now(ZoneInfo("Asia/Hong_Kong"))
        except Exception:
            dt = datetime.now()
    elif isinstance(dt, (int, float)):
        try:
            dt = datetime.fromtimestamp(dt, tz=ZoneInfo("Asia/Hong_Kong"))
        except Exception:
            dt = datetime.fromtimestamp(dt)
    elif isinstance(dt, str):
        dt = pd.to_datetime(dt)
    elif isinstance(dt, pd.Timestamp):
        if dt.tz is not None:
            dt = dt.tz_convert("Asia/Hong_Kong")

    h = getattr(dt, "hour", 0)
    m = getattr(dt, "minute", 0)
    hm = h * 60 + m
    return (hm >= 1350 or hm < 240)


def detect_market_session(dt: Any = None) -> str:
    """判斷所處市場交易時段 (美盤 / 歐盤 / 亞盤)"""
    if dt is None:
        try:
            dt = datetime.now(ZoneInfo("America/New_York"))
        except Exception:
            dt = datetime.now()
    elif isinstance(dt, (int, float)):
        try:
            dt = datetime.fromtimestamp(dt, tz=ZoneInfo("America/New_York"))
        except Exception:
            dt = datetime.fromtimestamp(dt)
    elif isinstance(dt, str):
        dt = pd.to_datetime(dt)
    elif isinstance(dt, pd.Timestamp):
        if dt.tz is not None:
            dt = dt.tz_convert("America/New_York")

    h = getattr(dt, "hour", 10)
    m = getattr(dt, "minute", 0)
    hm = h * 60 + m
    if (9 * 60 + 30) <= hm < (16 * 60):
        return "美盤"
    elif (2 * 60) <= hm < (9 * 60 + 30):
        return "歐盤"
    else:
        return "亞盤"


class StrategyEngineV11:
    """
    V11.0 正式定版生產級量化交易引擎 (1H 訊號 ＋ 5M 原價限價 ＋ 真複利)
    """
    def __init__(self, config_path: Optional[Any] = None, symbol: Optional[str] = None):
        if isinstance(config_path, dict):
            self.raw_cfg = config_path
        elif config_path and isinstance(config_path, str) and os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                self.raw_cfg = json.load(f)
        else:
            default_json = os.path.join(CURRENT_DIR, "v11_0_official_config.json")
            if os.path.exists(default_json):
                with open(default_json, "r", encoding="utf-8") as f:
                    self.raw_cfg = json.load(f)
            else:
                self.raw_cfg = load_v11_config()

        self.symbol = (symbol or "MES").upper()
        self.strategy_cfg = StrategyConfig()
        self.pending_limit_order: Optional[PendingLimitOrder] = None

        # 基礎元資訊
        self.id = self.raw_cfg.get("id", "v11.0_official")
        self.version = self.raw_cfg.get("version", "11.0-OFFICIAL")
        self.name = self.raw_cfg.get("name", "V11.0 正式定版")
        self.target_cagr_pct = float(self.raw_cfg.get("target_cagr_pct", 50.0))

        # 提取引擎特定參數
        engines = self.raw_cfg.get("engines", {})
        self.engine_cfg = engines.get(self.symbol, engines.get("MES", {}))
        self.is_enabled = bool(self.engine_cfg.get("enabled", True))

        # 核心合約與點值設定
        self.tick_size = float(self.engine_cfg.get("tick_size", 0.25))
        self.point_multiplier = float(self.engine_cfg.get("point_multiplier", 5.0 if self.symbol == "MES" else 2.0))
        self.margin_per_contract = float(self.engine_cfg.get("margin_per_contract", 2400.0 if self.symbol == "MES" else 2000.0))

        # 自動升級大合約設定 (MES -> ES, MNQ -> NQ)
        up_cfg = self.engine_cfg.get("auto_upgrade_to_full_contract", {})
        self.auto_upgrade_enabled = bool(up_cfg.get("enabled", True))
        self.full_symbol = str(up_cfg.get("full_symbol", "ES" if self.symbol == "MES" else "NQ"))
        self.upgrade_ratio = int(up_cfg.get("ratio", 10))

        # 注碼與複利設定
        self.risk_pct_per_trade = float(self.engine_cfg.get("risk_pct_per_trade", 0.012))
        self.max_micro_contracts_cap = int(self.engine_cfg.get("max_micro_contracts_cap", 60 if self.symbol == "MES" else 25))
        self.margin_usage_cap_pct = float(self.engine_cfg.get("margin_usage_cap_pct", 0.65))

        # R2 純淨箱體過濾參數
        self.allowed_rules = ["R2"]
        self.drop_r1 = True
        self.r2_max_adx_filter = float(self.engine_cfg.get("r2_max_adx_filter", 22.0))
        self.min_box_width_atr = float(self.engine_cfg.get("min_box_width_atr", 2.5))

        # 止損止盈保護
        self.sl_atr_mult = float(self.engine_cfg.get("sl_atr_mult", 1.20))
        self.min_sl_pct_of_price = float(self.engine_cfg.get("min_sl_pct_of_price", 0.0025))
        self.min_sl_golden_pts = float(self.engine_cfg.get("min_sl_golden_pts", 7.0 if self.symbol == "MES" else 28.0))
        self.min_sl_offpeak_pts = float(self.engine_cfg.get("min_sl_offpeak_pts", 5.5 if self.symbol == "MES" else 22.0))
        self.tp1_r = float(self.engine_cfg.get("tp1_r", 1.50))
        self.tp2_r = float(self.engine_cfg.get("tp2_r", 3.00))
        self.runner_r = float(self.engine_cfg.get("runner_r", 5.50))
        self.tp1_reduce_sl_r = float(self.engine_cfg.get("tp1_reduce_sl_r", -0.35))
        self.delay_breakeven_to_tp2 = bool(self.engine_cfg.get("delay_breakeven_to_tp2", True))
        self.breakeven_buffer_pts = float(self.engine_cfg.get("breakeven_buffer_pts", 0.75 if self.symbol == "MES" else 1.50))
        self.skip_asia_short = bool(self.engine_cfg.get("skip_asia_short", True))

        # 5M 原價限價進場微結構
        exec_cfg = self.engine_cfg.get("entry_execution", {})
        self.entry_order_type = exec_cfg.get("order_type", "LIMIT")
        self.limit_price_source = exec_cfg.get("limit_price_source", "SIGNAL_1H_CLOSE")
        self.entry_timeout_seconds = int(exec_cfg.get("timeout_seconds", 300))
        self.on_timeout = exec_cfg.get("on_timeout", "CANCEL_NO_CHASE")

        # 回撤減速閥設定
        dt_cfg = self.raw_cfg.get("portfolio_risk_controls", {}).get("drawdown_throttle", {})
        self.throttle_enabled = bool(dt_cfg.get("enabled", True))
        self.dd_tier1 = float(dt_cfg.get("dd_pct_tier1", 0.08))
        self.tier1_mult = float(dt_cfg.get("tier1_risk_mult", 0.75))
        self.dd_tier2 = float(dt_cfg.get("dd_pct_tier2", 0.12))
        self.tier2_mult = float(dt_cfg.get("tier2_risk_mult", 0.50))

        # 歷史回測驗證數據快照
        self.verified_metrics = self.raw_cfg.get("verified_5m_metrics", {})

    def calculate_tranches(self, total_contracts: int) -> Tuple[int, int, int]:
        """計算 V11.0 任意口數的 25% / 25% / 50% 尾倉加權拆單 (TP1, TP2, Runner)"""
        return split_dynamic_tranches(total_contracts)

    def route_contracts(self, total_micro_lots: int) -> Dict[str, int]:
        """計算是否自動升級為大標普/大那指合約 (每 10 口微型合約轉 1 口大合約)"""
        if not self.auto_upgrade_enabled:
            return {self.symbol: max(1, int(total_micro_lots))}
        return route_micro_to_full_contracts(
            total_micro_lots, self.full_symbol, self.symbol, self.upgrade_ratio
        )

    def get_throttle_mult(self, current_equity: float, peak_equity: float) -> float:
        """計算回撤減速閥係數 (保護真複利曲線)"""
        return compute_drawdown_throttle_mult(current_equity, peak_equity, self.raw_cfg)

    def determine_sizing(
        self,
        current_equity: float,
        entry_price: float,
        sl_dist: float,
        peak_equity: Optional[float] = None,
        is_golden_hkt: bool = True
    ) -> Tuple[int, Tuple[int, int, int], Dict[str, int], float]:
        """
        計算 V11.0 真複利下單口數：
        1. 計算回撤減速閥 (8% 回撤 0.75x，12% 回撤 0.50x)。
        2. 以 effective_risk_pct = 1.2% * throttle 計算風險口數。
        3. 計算 65% 保證金約束口數。
        4. 嚴格封頂 60 口微型合約。
        5. 自動拆單 (25%/25%/50%) 與合約升級 (MES -> ES)。
        """
        eq = max(1000.0, float(current_equity))
        pk_eq = float(peak_equity if peak_equity and peak_equity > eq else eq)
        throttle = self.get_throttle_mult(eq, pk_eq)

        eff_risk_pct = self.risk_pct_per_trade * throttle
        risk_capital = eq * eff_risk_pct
        risk_per_micro = max(1.0, sl_dist * self.point_multiplier + 1.24)
        risk_lots = int(risk_capital // risk_per_micro)

        margin_lots = int((eq * self.margin_usage_cap_pct) // self.margin_per_contract)
        total_micro = max(1, min(risk_lots, margin_lots, self.max_micro_contracts_cap))

        tranches = self.calculate_tranches(total_micro)
        routed = self.route_contracts(total_micro)
        return total_micro, tranches, routed, throttle

    def build_trade_plan(
        self,
        sig_dir: str,
        entry_price: float,
        atr14: float,
        equity: float,
        peak_equity: float,
        is_golden_hkt: bool = True
    ) -> Dict[str, Any]:
        """產生完整 V11.0 真複利交易計畫"""
        return build_v11_trade_plan(
            symbol=self.symbol,
            sig_dir=sig_dir,
            entry_price=entry_price,
            atr14=atr14,
            equity=equity,
            peak_equity=peak_equity,
            is_golden_hkt=is_golden_hkt,
            cfg=self.raw_cfg
        )

    def evaluate_bar(
        self,
        bar_idx: int,
        df: pd.DataFrame,
        current_equity: float = 0.0,
        rolling_sortino: float = 0.5,
        df_4h: Optional[pd.DataFrame] = None,
        df_1h: Optional[pd.DataFrame] = None,
        consecutive_losses: int = 0,
        peak_equity: Optional[float] = None,
        pool_usd: Optional[float] = None,
        **kwargs: Any
    ) -> Tuple[Optional[TradeSignal], Optional[PendingLimitOrder]]:
        if not current_equity and pool_usd:
            current_equity = pool_usd
        """
        評估單根 K 棒（在 1H 週期為 Armed Setup，在 5m 週期為撮合判定）
        嚴格遵循 V11.0 純淨 R2 箱體反彈規則：
        - ADX(14) <= 22.0
        - Box(20) 寬度 >= 2.5×ATR
        - Long: low <= box_low + 0.15*ATR 且 close > open 且 close > box_low
        - Short: high >= box_high - 0.15*ATR 且 close < open 且 close < box_high
        - 亞盤做空禁令
        - 4H 強多頭過濾做空
        """
        if not self.is_enabled:
            return None, None

        if bar_idx < 20 or len(df) < 20:
            return None, None

        # 指標補齊
        if "atr" not in df.columns:
            df["atr"] = calculate_atr(df, 14)
        if "box_high" not in df.columns:
            df["box_high"] = df["high"].shift(1).rolling(20, min_periods=10).max().bfill()
            df["box_low"] = df["low"].shift(1).rolling(20, min_periods=10).min().bfill()

        row = df.iloc[bar_idx]
        close_p = float(row["close"])
        open_p = float(row["open"])
        high_p = float(row["high"])
        low_p = float(row["low"])
        atr = max(1.0, float(row["atr"]))
        bh = float(row["box_high"])
        bl = float(row["box_low"])

        # 1. 檢查是否存在待成交的 5M 原價限價單
        if self.pending_limit_order is not None:
            p_order = self.pending_limit_order
            if bar_idx - p_order.created_idx >= p_order.expiry_bars:
                # 逾時撤單不追市價 (CANCEL_NO_CHASE)
                self.pending_limit_order = None
            else:
                is_filled = False
                if p_order.signal.direction == Direction.LONG:
                    if low_p <= p_order.limit_price:
                        is_filled = True
                else:
                    if high_p >= p_order.limit_price:
                        is_filled = True

                if is_filled:
                    sig = p_order.signal
                    sig.entry_price = p_order.limit_price
                    self.pending_limit_order = None
                    return sig, None

        # 2. ADX 檢查 (ADX <= 22.0 強烈趨勢排除)
        adx_val = 20.0
        if "adx_1h" in df.columns:
            adx_val = float(row.get("adx_1h", 20.0))
        elif "adx14" in df.columns:
            adx_val = float(row.get("adx14", 20.0))
        elif df_1h is not None and len(df_1h) >= 15:
            try:
                adx_s, _, _ = calculate_adx(df_1h["high"], df_1h["low"], df_1h["close"], 14)
                adx_val = float(adx_s.iloc[-2]) if len(adx_s) >= 2 else float(adx_s.iloc[-1])
            except Exception:
                adx_val = 20.0

        if adx_val > self.r2_max_adx_filter:
            return None, None

        # 3. 箱體寬度檢查 (Box Width >= 2.5×ATR)
        box_width = bh - bl
        if box_width < self.min_box_width_atr * atr:
            return None, None

        # 4. 時段識別與黃金窗口
        ts = df.index[bar_idx] if isinstance(df.index, pd.DatetimeIndex) else pd.Timestamp.now()
        session_name = detect_market_session(ts)
        is_golden = is_us_golden_window_hkt(ts)

        # 5. 4H 宏觀趨勢
        macro_long = True
        macro_short = True
        macro_strong_bull = False
        if "ema20_4h" in df.columns and "ema50_4h" in df.columns and "ema200_4h" in df.columns:
            e20_4h = float(row.get("ema20_4h", close_p))
            e50_4h = float(row.get("ema50_4h", close_p))
            e200_4h = float(row.get("ema200_4h", close_p))
            c_4h = float(row.get("close_4h", close_p))
            macro_long = (e20_4h > e50_4h) and (c_4h > e200_4h)
            macro_short = (e20_4h < e50_4h) and (c_4h < e200_4h)
            macro_strong_bull = (e20_4h > e50_4h) and (c_4h > e20_4h)

        direction: Optional[Direction] = None

        # R2 做多：回踩箱體底部 0.15*ATR 內收陽燭
        if low_p <= bl + 0.15 * atr and close_p > open_p and close_p > bl:
            if not macro_short:
                direction = Direction.LONG

        # R2 做空：上探箱體頂部 0.15*ATR 內收陰燭
        elif high_p >= bh - 0.15 * atr and close_p < open_p and close_p < bh:
            if not macro_long and not macro_strong_bull:
                direction = Direction.SHORT

        if direction is None:
            return None, None

        # 亞盤做空禁令
        if session_name == "亞盤" and direction == Direction.SHORT and self.skip_asia_short:
            return None, None

        # 6. 計算止損距離
        min_fixed_sl = self.min_sl_golden_pts if is_golden else self.min_sl_offpeak_pts
        min_pct_sl = close_p * self.min_sl_pct_of_price
        sl_dist = round_tick(max(min_fixed_sl, min_pct_sl, atr * self.sl_atr_mult))

        # 7. 計算真複利注碼
        total_micro, tranches, routed, throttle = self.determine_sizing(
            current_equity=current_equity,
            entry_price=close_p,
            sl_dist=sl_dist,
            peak_equity=peak_equity,
            is_golden_hkt=is_golden
        )
        if total_micro <= 0:
            return None, None

        sign = 1.0 if direction == Direction.LONG else -1.0
        entry_price = round_tick(close_p)
        sl_price = round_tick(entry_price - sign * sl_dist)
        tp1_price = round_tick(entry_price + sign * self.tp1_r * sl_dist)
        tp2_price = round_tick(entry_price + sign * self.tp2_r * sl_dist)
        runner_price = round_tick(entry_price + sign * self.runner_r * sl_dist)

        sig = TradeSignal(
            timestamp=ts if isinstance(ts, pd.Timestamp) else pd.to_datetime(ts),
            signal_type=SignalType.RANGE_BOUNCE,
            direction=direction,
            entry_price=entry_price,
            sl_price=sl_price,
            tp1_price=tp1_price,
            tp2_price=tp2_price,
            weighted_rr=2.5,
            contracts=total_micro,
            momentum=MomentumSnapshot.NORMAL,
            entry_bar_body=abs(close_p - open_p),
            atr=atr,
        )
        sig.runner_price = runner_price
        sig.rule_code = "R2"
        sig.sl_dist = sl_dist
        sig.tp1_dist = round_tick(self.tp1_r * sl_dist)
        sig.tp2_dist = round_tick(self.tp2_r * sl_dist)
        sig.split_lots = tranches

        # 附加 V11 專屬標籤
        setattr(sig, "routed_contracts", routed)
        setattr(sig, "throttle_mult", throttle)
        setattr(sig, "order_type", self.entry_order_type)
        setattr(sig, "timeout_seconds", self.entry_timeout_seconds)
        setattr(sig, "on_timeout", self.on_timeout)

        # 構建 5M 原價限價單
        pending = PendingLimitOrder(
            signal=sig,
            limit_price=entry_price,
            created_idx=bar_idx,
            expiry_bars=1,
            timeout_seconds=self.entry_timeout_seconds,
            on_timeout=self.on_timeout
        )

        return sig, pending


CONFIG = {
    "id": "v11.0",
    "version": "11.0-OFFICIAL",
    "name": "V11.0 正式定版 — 高能真複利＋5M 原價限價版",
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
    "allowed_rules": ["R2"],
    "drop_r1": True,
    "trailing_runner": True,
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

CONFIG_PATH = os.path.join(CURRENT_DIR, "v11_0_official_config.json")
CONFIG_V11 = CONFIG_PATH if os.path.exists(CONFIG_PATH) else CONFIG

