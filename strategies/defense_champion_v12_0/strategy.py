#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
strategy.py - CME MES/ES 量化自動交易策略 v12.0 全天候雙系統正式版 (Production Champion)
================================================================================
版本定位：V12.0 全天候雙系統正式定版 — V11.1 (16H 箱體反彈) ＋ S2.1 (恐慌極值反彈)
核心特性：
1. 雙系統獨立訊號 (Dual Subsystems on MES/ES):
   - S1 (V11.1 16H Box Reversal): 16H 箱體邊界反彈 (ADX <= 22.0, Box 寬度 >= 2.5×ATR, Edge 0.10×ATR)。
   - S2 (S2.1 S2-R2 Panic Reversal): 日線牛市恐慌極值反彈 (Daily Close > EMA50, RSI(2) <= 6.0, ADX >= 15.0, 綠棒收高 >= 55%)。
2. 全程 5M 原價限價進場微結構 (300 秒逾時撤單不追價，杜絕滑價損耗)。
3. 共享真複利資金池與合約路由：
   - 預設穩健合體 (S1 1.0% + S2 1.0%) 或標準合體 (S1 1.2% + S2 1.0%)。
   - 封頂 60 口 MES，每滿 10 口自動升級為 1 口 ES 大合約節省佣金與滑價。
   - 總保證金佔用嚴格 <= 65%。
4. 階梯回撤減速閥 (Drawdown Throttle):
   - 帳戶回撤達 8% 時注碼打 0.75 折，達 12% 時打 0.50 折。
5. 三段動態停利與保護出走機制：
   - 美股開盤黃金窗口防秒斬 (MES 7.0 pts / MNQ 28.0 pts)，離峰 (5.5 pts / 22.0 pts)。
   - TP1 (1.50R) 觸及後縮損至 -0.20R (大幅減少持倉風險)。
   - TP2 (3.00R) 觸及後移至保本 +0.75 pt。
   - Runner (5.50R) 追蹤止盈 (55% 追蹤係數，最小間隔 2.0 點)。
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

from strategies.defense_champion_v12_0.v12_0_official_live import (
    round_tick,
    load_v12_config,
    split_dynamic_tranches,
    route_micro_to_full_contracts,
    compute_drawdown_throttle_mult,
    evaluate_v12_signals,
    build_v12_trade_plan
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


class StrategyEngineV12:
    """
    V12.0 全天候雙系統生產級量化交易引擎 (V11.1 箱體 ＋ S2.1 恐慌反彈 ＋ 5M 原價限價 ＋ 真複利)
    """
    def __init__(self, config_path: Optional[Any] = None, symbol: Optional[str] = None):
        if isinstance(config_path, dict):
            self.raw_cfg = config_path
        elif config_path and isinstance(config_path, str) and os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                self.raw_cfg = json.load(f)
        else:
            default_json = os.path.join(CURRENT_DIR, "v12_0_official_config.json")
            if os.path.exists(default_json):
                with open(default_json, "r", encoding="utf-8") as f:
                    self.raw_cfg = json.load(f)
            else:
                self.raw_cfg = load_v12_config()

        self.symbol = (symbol or "MES").upper()
        self.strategy_cfg = StrategyConfig()
        self.pending_limit_order: Optional[PendingLimitOrder] = None

        # 基礎元資訊
        self.id = self.raw_cfg.get("id", "v12.0_official")
        self.version = self.raw_cfg.get("version", "12.0-OFFICIAL")
        self.name = self.raw_cfg.get("name", "V12.0 全天候雙系統正式版")

        # 標的與開關設定：V12 核心專注於 MES/ES 雙引擎，MNQ 預設休眠監控
        self.is_enabled = (self.symbol in ("MES", "ES"))

        # 合約規格
        inst = self.raw_cfg.get("instrument", {})
        self.instrument = inst
        self.tick_size = float(inst.get("tick_size", 0.25))
        self.point_multiplier = float(inst.get("point_multiplier", 5.0 if self.symbol in ("MES", "ES") else 2.0))
        self.margin_per_contract = float(inst.get("margin_per_micro", 2400.0 if self.symbol in ("MES", "ES") else 2000.0))
        self.max_micro_contracts_cap = int(inst.get("max_micro_contracts_cap", 60))
        self.margin_usage_cap_pct = float(inst.get("margin_usage_cap_pct", 0.65))

        # 自動升級大合約設定 (MES -> ES)
        up_cfg = inst.get("auto_upgrade_to_full_contract", {})
        self.auto_upgrade_enabled = bool(up_cfg.get("enabled", True))
        self.full_symbol = str(up_cfg.get("full_symbol", "ES" if self.symbol == "MES" else "NQ"))
        self.upgrade_ratio = int(up_cfg.get("ratio", 10))

        # 5M 原價限價進場微結構
        ex_cfg = self.raw_cfg.get("entry_execution", {})
        self.entry_order_type = ex_cfg.get("order_type", "LIMIT")
        self.limit_price_source = ex_cfg.get("limit_price_source", "SIGNAL_1H_CLOSE")
        self.entry_timeout_seconds = int(ex_cfg.get("timeout_seconds", 300))
        self.on_timeout = ex_cfg.get("on_timeout", "CANCEL_NO_CHASE")

        # 風險配置與注碼
        self.active_risk_profile = self.raw_cfg.get("active_risk_profile", "conservative_1_0_1_0")
        self.risk_profiles = self.raw_cfg.get("risk_profiles", {})
        prof = self.risk_profiles.get(self.active_risk_profile, {})
        self.s1_risk_pct = float(prof.get("s1_risk_pct", 0.01))
        self.s2_risk_pct = float(prof.get("s2_risk_pct", 0.01))

        # 回撤減速閥設定
        dt_cfg = self.raw_cfg.get("portfolio_risk_controls", {}).get("drawdown_throttle", {})
        self.throttle_enabled = bool(dt_cfg.get("enabled", True))
        self.dd_tier1 = float(dt_cfg.get("dd_pct_tier1", 0.08))
        self.tier1_mult = float(dt_cfg.get("tier1_risk_mult", 0.75))
        self.dd_tier2 = float(dt_cfg.get("dd_pct_tier2", 0.12))
        self.tier2_mult = float(dt_cfg.get("tier2_risk_mult", 0.50))

        # 雙子系統 S1 與 S2
        self.subsystems = self.raw_cfg.get("subsystems", {})
        self.s1_cfg = self.subsystems.get("S1_V11_1_BOX", {})
        self.s2_cfg = self.subsystems.get("S2_S2_1_PANIC", {})

        # S1 參數
        self.s1_r2_box_lookback = int(self.s1_cfg.get("r2_box_lookback", 16))
        self.s1_r2_edge_atr_buffer = float(self.s1_cfg.get("r2_edge_atr_buffer", 0.10))
        self.s1_r2_max_adx_filter = float(self.s1_cfg.get("r2_max_adx_filter", 22.0))
        self.s1_min_box_width_atr = float(self.s1_cfg.get("min_box_width_atr", 2.5))
        self.s1_sl_atr_mult = float(self.s1_cfg.get("sl_atr_mult", 1.20))
        self.skip_asia_short = bool(self.s1_cfg.get("skip_asia_short", True))

        # S2 參數
        self.s2_daily_trend_ema_span = int(self.s2_cfg.get("daily_trend_ema_span", 50))
        self.s2_rsi2_prev_max = float(self.s2_cfg.get("rsi2_prev_max", 6.0))
        self.s2_adx14_min = float(self.s2_cfg.get("adx14_min", 15.0))
        self.s2_min_close_pos_in_bar = float(self.s2_cfg.get("min_close_pos_in_bar", 0.55))
        self.s2_sl_atr_mult = float(self.s2_cfg.get("sl_atr_mult", 1.30))

        # 共通止損止盈保護參數
        self.min_sl_pct_of_price = float(self.s1_cfg.get("min_sl_pct_of_price", 0.0025))
        self.min_sl_golden_pts = float(self.s1_cfg.get("min_sl_golden_pts", 7.0 if self.symbol in ("MES", "ES") else 28.0))
        self.min_sl_offpeak_pts = float(self.s1_cfg.get("min_sl_offpeak_pts", 5.5 if self.symbol in ("MES", "ES") else 22.0))
        self.tp1_r = float(self.s1_cfg.get("tp1_r", 1.50))
        self.tp2_r = float(self.s1_cfg.get("tp2_r", 3.00))
        self.runner_r = float(self.s1_cfg.get("runner_r", 5.50))
        self.tp1_reduce_sl_r = float(self.s1_cfg.get("tp1_reduce_sl_r", -0.20))
        self.delay_breakeven_to_tp2 = bool(self.s1_cfg.get("delay_breakeven_to_tp2", True))
        self.breakeven_buffer_pts = float(self.s1_cfg.get("breakeven_buffer_pts", 0.75 if self.symbol in ("MES", "ES") else 1.50))
        self.trail_after_tp2_coeff = float(self.s1_cfg.get("trail_after_tp2_coeff", 0.55))
        self.trail_min_gap_pts = float(self.s1_cfg.get("trail_min_gap_pts", 2.0))

    def calculate_tranches(self, total_contracts: int) -> Tuple[int, int, int]:
        """計算 V12.0 任意口數的 25% / 25% / 50% 尾倉加權拆單 (TP1, TP2, Runner)"""
        if not self.is_enabled or total_contracts <= 0:
            return (0, 0, 0)
        return split_dynamic_tranches(total_contracts)

    def route_contracts(self, total_micro_lots: int) -> Dict[str, int]:
        """計算是否自動升級為大標普合約 (每 10 口 MES 轉 1 口 ES)"""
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
        is_golden_hkt: bool = True,
        subsystem_id: str = "S1_V11_1_BOX"
    ) -> Tuple[int, Tuple[int, int, int], Dict[str, int], float]:
        """
        計算 V12.0 真複利下單口數：
        1. 依據子系統 (S1 或 S2) 獲取基準風險比率 (1.0% 或 1.2%)。
        2. 依帳戶回撤計算回撤減速閥係數 (8% 回撤 0.75x，12% 回撤 0.50x)。
        3. 計算 65% 總保證金約束口數。
        4. 嚴格封頂 60 口微型合約。
        5. 自動拆單 (25%/25%/50%) 與合約升級 (MES -> ES)。
        """
        eq = max(1000.0, float(current_equity))
        pk_eq = float(peak_equity if peak_equity and peak_equity > eq else eq)
        throttle = self.get_throttle_mult(eq, pk_eq)

        base_risk = self.s1_risk_pct if subsystem_id == "S1_V11_1_BOX" else self.s2_risk_pct
        eff_risk_pct = base_risk * throttle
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
        subsystem_id: str,
        direction: str,
        entry_price: float,
        atr14: float,
        equity: float,
        peak_equity: float,
        is_golden_hkt: bool = True,
        profile_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """產生完整 V12.0 雙系統統一下單計畫"""
        return build_v12_trade_plan(
            subsystem_id=subsystem_id,
            direction=direction,
            entry_price=entry_price,
            atr14=atr14,
            equity=equity,
            peak_equity=peak_equity,
            is_golden_hkt=is_golden_hkt,
            cfg=self.raw_cfg,
            profile_override=profile_override
        )

    def evaluate_bar(
        self,
        bar_idx: int,
        df: pd.DataFrame,
        current_equity: float = 100000.0,
        rolling_sortino: float = 0.5,
        df_4h: Optional[pd.DataFrame] = None,
        df_1h: Optional[pd.DataFrame] = None,
        consecutive_losses: int = 0,
        peak_equity: Optional[float] = None,
        pool_usd: Optional[float] = None,
        **kwargs: Any
    ) -> Tuple[Optional[TradeSignal], Optional[PendingLimitOrder]]:
        """
        評估單根 K 棒（在 1H 週期為 Armed Setup，在 5M 週期為撮合判定）
        嚴格遵循 V12.0 全天候雙系統規則：
        - S1: V11.1 16H 箱體反彈 (ADX<=22.0, Box寬度>=2.5×ATR, Edge 0.10×ATR)
        - S2: S2.1 (S2-R2) 日線牛市恐慌反彈 (Daily Close>EMA50, RSI(2)<=6.0, ADX>=15.0, 陽燭收高>=55%)
        - 5M 原價限價微結構撮合 (300 秒逾時撤單不追價)
        """
        if not self.is_enabled:
            return None, None

        if pool_usd is not None and (current_equity == 100000.0 or not current_equity):
            current_equity = pool_usd

        if bar_idx < 16 or len(df) < 16:
            return None, None

        # 1. 檢查是否存在待成交的 5M 原價限價單
        if self.pending_limit_order is not None:
            p_order = self.pending_limit_order
            if bar_idx - p_order.created_idx >= p_order.expiry_bars:
                # 逾時撤單不追市價 (CANCEL_NO_CHASE)
                self.pending_limit_order = None
            else:
                row_cur = df.iloc[bar_idx]
                lo_p = float(row_cur["low"])
                hi_p = float(row_cur["high"])
                is_filled = False
                if p_order.signal.direction == Direction.LONG:
                    if lo_p <= p_order.limit_price:
                        is_filled = True
                else:
                    if hi_p >= p_order.limit_price:
                        is_filled = True

                if is_filled:
                    sig = p_order.signal
                    sig.entry_price = p_order.limit_price
                    self.pending_limit_order = None
                    return sig, None

        # 2. 補齊指標特徵
        if "atr14" not in df.columns and "atr" not in df.columns:
            df["atr14"] = calculate_atr(df, 14)
        atr_col = "atr14" if "atr14" in df.columns else "atr"

        if "adx14" not in df.columns:
            if "adx_1h" in df.columns:
                df["adx14"] = df["adx_1h"]
            else:
                try:
                    adx_s, _, _ = calculate_adx(df["high"], df["low"], df["close"], 14)
                    df["adx14"] = adx_s.fillna(20.0)
                except Exception:
                    df["adx14"] = 20.0

        if "box_high_16" not in df.columns:
            df["box_high_16"] = df["high"].rolling(self.s1_r2_box_lookback, min_periods=8).max().shift(1).bfill()
            df["box_low_16"] = df["low"].rolling(self.s1_r2_box_lookback, min_periods=8).min().shift(1).bfill()

        if "rsi2_prev" not in df.columns:
            chg = df["close"].diff()
            ag = chg.clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
            al = (-chg).clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
            rsi2 = (100.0 - 100.0 / (1.0 + ag / al.replace(0, np.nan))).fillna(50.0)
            df["rsi2_prev"] = rsi2.shift(1).fillna(50.0)

        row = df.iloc[bar_idx]
        close_p = float(row["close"])
        open_p = float(row["open"])
        high_p = float(row["high"])
        low_p = float(row["low"])
        atr = max(1.0, float(row[atr_col]))
        adx = float(row["adx14"])
        bh = float(row["box_high_16"])
        bl = float(row["box_low_16"])
        rsi2_prev = float(row["rsi2_prev"])

        # 時段識別與黃金窗口
        ts = df.index[bar_idx] if isinstance(df.index, pd.DatetimeIndex) else pd.Timestamp.now()
        session_name = detect_market_session(ts)
        is_golden = is_us_golden_window_hkt(ts)
        is_asia = (session_name == "亞盤")

        # 判斷日線牛市趨勢 (bull_1d_ema50)
        bull_1d = False
        if "bull_1d_ema50" in df.columns:
            bull_1d = bool(row["bull_1d_ema50"])
        elif "bull_1d" in df.columns:
            bull_1d = bool(row["bull_1d"])
        elif "ema50_4h" in df.columns and "close_4h" in df.columns:
            bull_1d = float(row["close_4h"]) > float(row["ema50_4h"])
        else:
            # 以 1H 長天期 EMA 近似日線 EMA50 (50 * 7 = 350 bars)
            ema_long = df["close"].ewm(span=min(len(df), 350), adjust=False).mean().iloc[bar_idx]
            bull_1d = close_p > ema_long

        # 4H 宏觀趨勢濾網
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

        # 3. 雙子系統訊號評估
        triggered_sys: Optional[str] = None
        direction: Optional[Direction] = None

        # -------------------------------------------------------------
        # S2: S2.1 (S2-R2) 日線牛市恐慌反彈 (優先捕捉急殺反轉，Long only)
        # -------------------------------------------------------------
        rng = high_p - low_p
        s2_cond = (
            self.s2_cfg.get("enabled", True)
            and bull_1d
            and (rsi2_prev <= self.s2_rsi2_prev_max)
            and (adx >= self.s2_adx14_min)
            and (close_p > open_p)
            and (rng > 0)
            and ((close_p - low_p) >= self.s2_min_close_pos_in_bar * rng)
        )
        if s2_cond and not macro_short:
            triggered_sys = "S2_S2_1_PANIC"
            direction = Direction.LONG

        # -------------------------------------------------------------
        # S1: V11.1 16H 箱體反彈 (震盪盤主力)
        # -------------------------------------------------------------
        if triggered_sys is None and self.s1_cfg.get("enabled", True):
            box_w = bh - bl
            bw_atr = box_w / atr
            buf = self.s1_r2_edge_atr_buffer * atr
            if (adx <= self.s1_r2_max_adx_filter) and (bw_atr >= self.s1_min_box_width_atr):
                # S1 做多：回踩箱底 0.10*ATR 內收陽燭
                if low_p <= bl + buf and close_p > open_p and close_p > bl:
                    if not macro_short:
                        triggered_sys = "S1_V11_1_BOX"
                        direction = Direction.LONG
                # S1 做空：上探箱頂 0.10*ATR 內收陰燭
                elif high_p >= bh - buf and close_p < open_p and close_p < bh:
                    if not (self.skip_asia_short and is_asia) and not macro_long and not macro_strong_bull:
                        triggered_sys = "S1_V11_1_BOX"
                        direction = Direction.SHORT

        if triggered_sys is None or direction is None:
            return None, None

        # 4. 計算止損距離
        sl_mult = self.s2_sl_atr_mult if triggered_sys == "S2_S2_1_PANIC" else self.s1_sl_atr_mult
        min_fixed_sl = self.min_sl_golden_pts if is_golden else self.min_sl_offpeak_pts
        min_pct_sl = close_p * self.min_sl_pct_of_price
        sl_dist = round_tick(max(min_fixed_sl, min_pct_sl, atr * sl_mult), self.tick_size)

        # 5. 計算真複利注碼
        total_micro, tranches, routed, throttle = self.determine_sizing(
            current_equity=current_equity,
            entry_price=close_p,
            sl_dist=sl_dist,
            peak_equity=peak_equity,
            is_golden_hkt=is_golden,
            subsystem_id=triggered_sys
        )
        if total_micro <= 0:
            return None, None

        # 6. 計算止盈與停損目標
        sign = 1.0 if direction == Direction.LONG else -1.0
        entry_price = round_tick(close_p, self.tick_size)
        sl_price = round_tick(entry_price - sign * sl_dist, self.tick_size)
        tp1_price = round_tick(entry_price + sign * self.tp1_r * sl_dist, self.tick_size)
        tp2_price = round_tick(entry_price + sign * self.tp2_r * sl_dist, self.tick_size)
        runner_price = round_tick(entry_price + sign * self.runner_r * sl_dist, self.tick_size)

        sig = TradeSignal(
            timestamp=ts if isinstance(ts, pd.Timestamp) else pd.to_datetime(ts),
            signal_type=SignalType.MOMENTUM_BREAKOUT if triggered_sys == "S2_S2_1_PANIC" else SignalType.RANGE_BOUNCE,
            direction=direction,
            entry_price=entry_price,
            sl_price=sl_price,
            tp1_price=tp1_price,
            tp2_price=tp2_price,
            weighted_rr=2.5,
            contracts=total_micro,
            momentum=MomentumSnapshot.STRONG if triggered_sys == "S2_S2_1_PANIC" else MomentumSnapshot.NORMAL,
            entry_bar_body=abs(close_p - open_p),
            atr=atr,
        )
        sig.runner_price = runner_price
        sig.rule_code = triggered_sys
        sig.sl_dist = sl_dist
        sig.tp1_dist = round_tick(self.tp1_r * sl_dist, self.tick_size)
        sig.tp2_dist = round_tick(self.tp2_r * sl_dist, self.tick_size)
        sig.split_lots = tranches

        # 附加 V12 專屬標籤
        setattr(sig, "subsystem", triggered_sys)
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

CONFIG_PATH = os.path.join(CURRENT_DIR, "v12_0_official_config.json")
CONFIG_V12 = CONFIG_PATH if os.path.exists(CONFIG_PATH) else CONFIG

