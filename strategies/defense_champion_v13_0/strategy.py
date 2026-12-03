#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
strategy.py - CME MES/ES V13.0 正式定版 (V13.0-2A) 接駁層 (Adapter)
公開介面與 StrategyEngineV12_1 完全一致，供 live_ibkr_dual_engine.py 調用。
三引擎 S2 > S1 > S3-F；單倉優先權調度由雙引擎 _v13_arm_preempt（武裝）＋ _v13_poll_pending_preempt（觸價執行）執行；
5M 原價限價 (300s 逾時撤單不追價)；36h 時間止損。
注意：VM 的 strategy_models 只有 RANGE_BOUNCE / FALSE_BREAKOUT_REVERSAL /
TREND_PULLBACK_WAVE3 與 STRONG / WEAK；V12.1 引用的 MOMENTUM_BREAKOUT / NORMAL
並不存在，故對映 S1 -> RANGE_BOUNCE，S2 -> TREND_PULLBACK_WAVE3，
S3-F -> FALSE_BREAKOUT_REVERSAL；動能 S2 -> STRONG，其餘 -> WEAK。
"""

from __future__ import annotations

import os
import sys
import json
import math
import logging
from dataclasses import dataclass
from typing import List, Optional, Dict, Tuple, Any
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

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

from strategies.defense_champion_v13_0.v13_0_official_live import (
    round_tick,
    load_v13_0_config,
    split_dynamic_tranches,
    route_micro_to_full_contracts,
    compute_drawdown_throttle_mult,
    should_time_exit,
    evaluate_v13_0_signals,
    decide_scheduler_action,
    build_v13_0_trade_plan,
    build_dashboard_snapshot,
    get_priority_rank_map,
)


@dataclass
class PendingLimitOrder:
    signal: TradeSignal
    limit_price: float
    created_idx: int
    expiry_bars: int = 1
    timeout_seconds: int = 300
    on_timeout: str = "CANCEL_NO_CHASE"


# 子系統 -> 現有 SignalType 對映（VM 的 strategy_models 沒有 MOMENTUM_BREAKOUT/NORMAL）
_SIGNAL_TYPE_MAP = {
    "S1_V11_1_BOX": SignalType.RANGE_BOUNCE,
    "S2_S2_1_PANIC": SignalType.TREND_PULLBACK_WAVE3,
    "S3_HIGH_ADX_EXHAUSTION": SignalType.FALSE_BREAKOUT_REVERSAL,
}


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


class StrategyEngineV13:
    """
    V13.0-2A 三引擎優先權強制切換單倉正式版量化交易引擎 (MES/ES 專用)
    """
    def __init__(self, config_path: Optional[Any] = None, symbol: Optional[str] = None):
        if isinstance(config_path, dict):
            self.raw_cfg = config_path
        elif config_path and isinstance(config_path, str) and os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                self.raw_cfg = json.load(f)
        else:
            default_json = os.path.join(CURRENT_DIR, "v13_0_official_config.json")
            if os.path.exists(default_json):
                with open(default_json, "r", encoding="utf-8") as f:
                    self.raw_cfg = json.load(f)
            else:
                self.raw_cfg = load_v13_0_config()

        self.symbol = (symbol or "MES").upper()
        self.strategy_cfg = StrategyConfig()
        self.pending_limit_order: Optional[PendingLimitOrder] = None

        # 基礎元資訊
        self.id = self.raw_cfg.get("id", "v13.0_official")
        self.version = self.raw_cfg.get("version", "13.0-OFFICIAL (V13.0-2A)")
        self.name = self.raw_cfg.get("name", "V13.0 正式定版（2A 單倉強制切換版）")

        # 標的與開關設定：V13 核心專注於 MES/ES，MNQ 停用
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
        self.skip_et_hours = set(ex_cfg.get("skip_et_hours", [16, 17, 18, 19]))

        # 持倉管理：36 小時時間止損
        pm_cfg = self.raw_cfg.get("position_management", {})
        self.max_hold_hours = float(pm_cfg.get("max_hold_hours", 36.0))

        # 風險配置與注碼（V13：每子系統獨立風險百分比）
        self.active_risk_profile = self.raw_cfg.get("active_risk_profile", "standard_1_0_single_slot")
        self.risk_profiles = self.raw_cfg.get("risk_profiles", {})
        prof = self.risk_profiles.get(self.active_risk_profile, {})
        self.risk_pct_by_subsystem: Dict[str, float] = {
            k: float(v) for k, v in prof.items() if isinstance(v, (int, float))
        }

        # 回撤減速閥設定
        dt_cfg = self.raw_cfg.get("portfolio_risk_controls", {}).get("drawdown_throttle", {})
        self.throttle_enabled = bool(dt_cfg.get("enabled", True))
        self.dd_tier1 = float(dt_cfg.get("dd_pct_tier1", 0.08))
        self.tier1_mult = float(dt_cfg.get("tier1_risk_mult", 0.75))
        self.dd_tier2 = float(dt_cfg.get("dd_pct_tier2", 0.12))
        self.tier2_mult = float(dt_cfg.get("tier2_risk_mult", 0.50))

        # 三子系統 S2 / S1 / S3-F 與優先權順位
        self.subsystems = self.raw_cfg.get("subsystems", {})
        self.s1_cfg = self.subsystems.get("S1_V11_1_BOX", {})
        self.s2_cfg = self.subsystems.get("S2_S2_1_PANIC", {})
        self.s3_cfg = self.subsystems.get("S3_HIGH_ADX_EXHAUSTION", {})
        self.priority_map = get_priority_rank_map(self.raw_cfg)
        self.priority_order = sorted(self.priority_map, key=lambda k: self.priority_map[k])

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

        # S3-F 參數
        self.s3_adx14_min_exclusive = float(self.s3_cfg.get("adx14_min_exclusive", 22.0))
        self.s3_sl_atr_mult = float(self.s3_cfg.get("sl_atr_mult", 1.30))

        # V13 止損止盈保護參數 (TP1: 1.5R / TP2: 2.8R / Runner: 4.0R)
        self.min_sl_pct_of_price = float(self.s1_cfg.get("min_sl_pct_of_price", 0.0025))
        self.min_sl_golden_pts = float(self.s1_cfg.get("min_sl_golden_pts", 7.0 if self.symbol in ("MES", "ES") else 28.0))
        self.min_sl_offpeak_pts = float(self.s1_cfg.get("min_sl_offpeak_pts", 5.5 if self.symbol in ("MES", "ES") else 22.0))
        self.tp1_r = float(self.s1_cfg.get("tp1_r", 1.50))
        self.tp2_r = float(self.s1_cfg.get("tp2_r", 2.80))
        self.runner_r = float(self.s1_cfg.get("runner_r", 4.00))
        self.tp1_reduce_sl_r = float(self.s1_cfg.get("tp1_reduce_sl_r", -0.20))
        self.delay_breakeven_to_tp2 = bool(self.s1_cfg.get("delay_breakeven_to_tp2", True))
        self.breakeven_buffer_pts = float(self.s1_cfg.get("breakeven_buffer_pts", 0.75 if self.symbol in ("MES", "ES") else 1.50))
        self.trail_after_tp2_coeff = float(self.s1_cfg.get("trail_after_tp2_coeff", 0.55))
        self.trail_min_gap_pts = float(self.s1_cfg.get("trail_min_gap_pts", 2.0))

    def calculate_tranches(self, total_contracts: int) -> Tuple[int, int, int]:
        """計算 V13 任意口數的 25% / 25% / 50% 尾倉加權拆單 (TP1, TP2, Runner)"""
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

    def is_time_exit_due(self, entry_time: datetime, now_time: Optional[datetime] = None) -> bool:
        """檢查持倉是否達到 36 小時時間止損上限"""
        if now_time is None:
            now_time = datetime.now()
        return should_time_exit(entry_time, now_time, self.raw_cfg)

    def determine_sizing(
        self,
        current_equity: float,
        entry_price: float,
        sl_dist: float,
        peak_equity: Optional[float] = None,
        is_golden_hkt: bool = False,
        subsystem_id: str = "S1_V11_1_BOX"
    ) -> Tuple[int, Tuple[int, int, int], Dict[str, int], float]:
        """
        計算單筆真複利注碼（含回撤減速閥與大合約路由）。
        與 build_v13_0_trade_plan 的注碼數學完全一致。
        """
        if not self.is_enabled or current_equity <= 0:
            return (0, (0, 0, 0), {}, 1.0)

        peak_eq = peak_equity if (peak_equity is not None and peak_equity > 0) else current_equity
        throttle = self.get_throttle_mult(current_equity, peak_eq)

        base_risk = float(self.risk_pct_by_subsystem.get(subsystem_id, 0.01))
        eff_risk_pct = base_risk * throttle

        risk_budget = current_equity * eff_risk_pct
        risk_per_micro = max(1.0, sl_dist * self.point_multiplier + 1.24)
        risk_lots = int(risk_budget // risk_per_micro)

        max_margin = current_equity * self.margin_usage_cap_pct
        margin_lots = int(max_margin // self.margin_per_contract)

        total_micro = max(1, min(risk_lots, margin_lots, self.max_micro_contracts_cap))
        tranches = self.calculate_tranches(total_micro)
        routed = self.route_contracts(total_micro)

        return (total_micro, tranches, routed, throttle)

    def build_trade_plan(
        self,
        subsystem_id: str,
        direction: str,
        entry_price: float,
        atr14: float,
        equity: float,
        peak_equity: float,
        is_golden_hkt: bool,
        profile_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """產生完整 V13.0-2A 單倉優先權下單計畫"""
        return build_v13_0_trade_plan(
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

    def dashboard_snapshot(
        self,
        bar_1h: Dict[str, Any],
        equity: float,
        peak_equity: float,
        active_position: Optional[Dict[str, Any]] = None,
        now_time: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """產出供實盤網頁儀表板直接渲染的結構化 JSON 快照（薄封裝）"""
        return build_dashboard_snapshot(
            bar_1h=bar_1h,
            equity=equity,
            peak_equity=peak_equity,
            active_position=active_position,
            now_time=now_time,
            cfg=self.raw_cfg,
        )

    def _resolve_1h_frame(
        self, df: pd.DataFrame, df_1h: Optional[pd.DataFrame], bar_idx: int
    ) -> Tuple[Optional[pd.DataFrame], Optional[int]]:
        """
        取得評估用的 1H K 線框架：
        - MTF 路徑：引擎傳入 df_1h，直接使用。
        - df 本身已是 1H 框架（中位間隔 >= 45 分鐘）：直接使用。
        - 否則（5M 框架）：重採樣為 1H，取最後一根已收盤 1H K 棒。
        """
        if df_1h is not None and isinstance(df_1h, pd.DataFrame) and len(df_1h) >= 17:
            idx = bar_idx if 0 <= bar_idx < len(df_1h) else len(df_1h) - 2
            return df_1h, idx

        try:
            idx_dt = pd.to_datetime(df.index)
            diffs = idx_dt.to_series().diff().dropna()
            med_min = float(diffs.median().total_seconds() / 60.0) if len(diffs) else 0.0
        except Exception:
            med_min = 0.0
        if med_min >= 45.0:
            idx = bar_idx if 0 <= bar_idx < len(df) else len(df) - 2
            return df, idx

        try:
            agg: Dict[str, str] = {}
            for col, fn in (("open", "first"), ("high", "max"), ("low", "min"), ("close", "last"), ("volume", "sum")):
                if col in df.columns:
                    agg[col] = fn
            if "open" not in agg or "close" not in agg:
                return None, None
            rs = df.resample("1h").agg(agg).dropna(subset=["open", "high", "low", "close"])
            if len(rs) < 17:
                return None, None
            now_h = pd.Timestamp.now(tz="UTC").floor("h")
            last_ts = rs.index[-1]
            if last_ts.tz is None:
                last_ts = last_ts.tz_localize("UTC")
            use_idx = len(rs) - 2 if last_ts >= now_h else len(rs) - 1
            if use_idx < 16:
                return None, None
            return rs, use_idx
        except Exception:
            return None, None

    def _build_bar_1h(self, frame: pd.DataFrame, idx: int) -> Optional[Dict[str, Any]]:
        """由 1H 框架補齊指標並組成 v13 模組所需的單根 1H K 線 dict（與 V12.1 相同補齊邏輯）"""
        f = frame
        try:
            if "atr14" not in f.columns and "atr" not in f.columns:
                f["atr14"] = calculate_atr(f["high"], f["low"], f["close"], 14)
            atr_col = "atr14" if "atr14" in f.columns else "atr"

            if "adx14" not in f.columns:
                if "adx_1h" in f.columns:
                    f["adx14"] = f["adx_1h"]
                else:
                    try:
                        adx_s, pdi_s, mdi_s = calculate_adx(f["high"], f["low"], f["close"], 14)
                        f["adx14"] = adx_s.fillna(20.0)
                        f["pdi14"] = pdi_s.fillna(0.0)
                        f["mdi14"] = mdi_s.fillna(0.0)
                    except Exception:
                        f["adx14"] = 20.0
            if "pdi14" not in f.columns or "mdi14" not in f.columns:
                try:
                    _, pdi_s, mdi_s = calculate_adx(f["high"], f["low"], f["close"], 14)
                    if "pdi14" not in f.columns:
                        f["pdi14"] = pdi_s.fillna(0.0)
                    if "mdi14" not in f.columns:
                        f["mdi14"] = mdi_s.fillna(0.0)
                except Exception:
                    if "pdi14" not in f.columns:
                        f["pdi14"] = 0.0
                    if "mdi14" not in f.columns:
                        f["mdi14"] = 0.0

            if "box_high_16" not in f.columns:
                f["box_high_16"] = f["high"].rolling(self.s1_r2_box_lookback, min_periods=8).max().shift(1).bfill()
                f["box_low_16"] = f["low"].rolling(self.s1_r2_box_lookback, min_periods=8).min().shift(1).bfill()

            if "rsi2_prev" not in f.columns:
                chg = f["close"].diff()
                ag = chg.clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
                al = (-chg).clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
                rsi2 = (100.0 - 100.0 / (1.0 + ag / al.replace(0, np.nan))).fillna(50.0)
                f["rsi2_prev"] = rsi2.shift(1).fillna(50.0)

            if "ema20" not in f.columns:
                f["ema20"] = f["close"].ewm(span=20, adjust=False).mean()

            row = f.iloc[idx]
            close_p = float(row["close"])
            open_p = float(row["open"])
            high_p = float(row["high"])
            low_p = float(row["low"])
            atr = max(1.0, float(row[atr_col]))
            adx = float(row["adx14"])
            adx_prev = float(f["adx14"].iloc[idx - 1]) if idx >= 1 else adx
            bh = float(row["box_high_16"])
            bl = float(row["box_low_16"])
            rsi2_prev = float(row["rsi2_prev"])
            ema20 = float(row["ema20"])
            pdi = float(row["pdi14"]) if "pdi14" in f.columns else 0.0
            mdi = float(row["mdi14"]) if "mdi14" in f.columns else 0.0

            # 時段識別與美東時間
            ts = f.index[idx] if isinstance(f.index, pd.DatetimeIndex) else pd.Timestamp.now()
            session_name = detect_market_session(ts)
            is_asia = (session_name == "亞盤")
            try:
                if isinstance(ts, pd.Timestamp) and ts.tz is not None:
                    et_dt = ts.tz_convert("America/New_York")
                elif isinstance(ts, pd.Timestamp):
                    et_dt = ts.tz_localize("UTC").tz_convert("America/New_York")
                else:
                    et_dt = datetime.now(ZoneInfo("America/New_York"))
                et_hour = et_dt.hour
            except Exception:
                et_hour = 12

            # 判斷日線牛市趨勢 (bull_1d_ema50，與 V12.1 相同鏈路)
            bull_1d = False
            if "bull_1d_ema50" in f.columns:
                bull_1d = bool(row["bull_1d_ema50"])
            elif "bull_1d" in f.columns:
                bull_1d = bool(row["bull_1d"])
            elif "ema50_4h" in f.columns and "close_4h" in f.columns:
                bull_1d = float(row["close_4h"]) > float(row["ema50_4h"])
            else:
                ema_long = f["close"].ewm(span=min(len(f), 350), adjust=False).mean().iloc[idx]
                bull_1d = close_p > ema_long

            return {
                "open": open_p, "high": high_p, "low": low_p, "close": close_p,
                "atr14": atr, "adx14": adx, "adx14_prev": adx_prev,
                "pdi14": pdi, "mdi14": mdi, "ema20": ema20,
                "box_high_16": bh, "box_low_16": bl,
                "rsi2_prev": rsi2_prev, "bull_1d_ema50": bull_1d,
                "is_asia": is_asia, "et_hour": et_hour,
                "_ts": ts,
            }
        except Exception as e:
            logger.warning(f"[V13 _build_bar_1h 異常] {e}")
            return None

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
        評估單根 K 棒（在 1H 週期為 Armed Setup，在 5M 週期為撮合判定）。
        嚴格遵循 V13.0-2A 單倉優先權調度規則：
        - 避開美東 ET 16:00–19:59 流動性黑洞（由 v13 模組執行）
        - S2 > S1 > S3-F 優先權排序；本層回傳最高優先權訊號，
          強切決策由雙引擎依據持倉狀態作出（見 _evaluate_symbol_bar）。
        - 5M 原價限價微結構撮合 (300 秒逾時撤單不追價)
        """
        if not self.is_enabled:
            return None, None

        if pool_usd is not None and (current_equity == 100000.0 or not current_equity):
            current_equity = pool_usd

        if df is None or len(df) < 16:
            return None, None
        if bar_idx < 16 or bar_idx >= len(df):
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

        # 2. 取得 1H 框架並組成評估用 K 線
        frame_1h, idx_1h = self._resolve_1h_frame(df, df_1h, bar_idx)
        if frame_1h is None or idx_1h is None:
            return None, None
        bar_1h = self._build_bar_1h(frame_1h, idx_1h)
        if bar_1h is None:
            return None, None

        # 3. V13 三引擎訊號評估（已依優先權 S2 > S1 > S3-F 排序）
        signals = evaluate_v13_0_signals(bar_1h, self.raw_cfg)
        if not signals:
            return None, None
        triggered_sys, direction_str = signals[0]
        direction = Direction.LONG if direction_str == "LONG" else Direction.SHORT

        # 4. 下單計畫（注碼／止損止盈與 V13 官方模組完全一致）
        peak_eq = peak_equity if (peak_equity is not None and peak_equity > 0) else current_equity
        ts = bar_1h.get("_ts", pd.Timestamp.now())
        is_golden = is_us_golden_window_hkt(ts)
        plan = build_v13_0_trade_plan(
            triggered_sys, direction_str, float(bar_1h["close"]), float(bar_1h["atr14"]),
            current_equity, peak_eq, is_golden, self.raw_cfg,
        )
        total_micro = int(plan["total_micro_lots"])
        if total_micro <= 0:
            return None, None

        entry_price = float(plan["entry_limit_price"])
        sl_price = float(plan["sl_price"])
        tp1_price = float(plan["tp1_price"])
        tp2_price = float(plan["tp2_price"])
        runner_price = float(plan["runner_price"])
        sl_dist = float(plan["sl_dist_pts"])
        atr = float(bar_1h["atr14"])

        sig = TradeSignal(
            timestamp=ts if isinstance(ts, pd.Timestamp) else pd.to_datetime(ts),
            signal_type=_SIGNAL_TYPE_MAP.get(triggered_sys, SignalType.RANGE_BOUNCE),
            direction=direction,
            entry_price=entry_price,
            sl_price=sl_price,
            tp1_price=tp1_price,
            tp2_price=tp2_price,
            weighted_rr=float(self.tp2_r),
            contracts=total_micro,
            momentum=MomentumSnapshot.STRONG if triggered_sys == "S2_S2_1_PANIC" else MomentumSnapshot.WEAK,
            entry_bar_body=abs(float(bar_1h["close"]) - float(bar_1h["open"])),
            atr=atr,
        )
        sig.runner_price = runner_price
        sig.rule_code = triggered_sys
        sig.sl_dist = sl_dist
        sig.tp1_dist = round_tick(tp1_price - entry_price if direction == Direction.LONG else entry_price - tp1_price, self.tick_size)
        sig.tp2_dist = round_tick(tp2_price - entry_price if direction == Direction.LONG else entry_price - tp2_price, self.tick_size)
        sig.split_lots = (
            int(plan["tranches_micro"]["tp1"]),
            int(plan["tranches_micro"]["tp2"]),
            int(plan["tranches_micro"]["runner"]),
        )

        # 附加 V13 專屬標籤（雙引擎 armed_setup 與下單流程依賴以下欄位）
        setattr(sig, "subsystem", triggered_sys)
        setattr(sig, "routed_contracts", plan["routed_contracts"])
        setattr(sig, "throttle_mult", float(plan["throttle_mult"]))
        setattr(sig, "order_type", plan["order_type"])
        setattr(sig, "timeout_seconds", int(plan["entry_timeout_seconds"]))
        setattr(sig, "max_hold_hours", float(plan["max_hold_hours"]))

        # 建立 5M 限價單微結構待成交物件
        pending_order = PendingLimitOrder(
            signal=sig,
            limit_price=entry_price,
            created_idx=bar_idx,
            expiry_bars=1,
            timeout_seconds=self.entry_timeout_seconds,
            on_timeout=self.on_timeout
        )
        self.pending_limit_order = pending_order

        return sig, pending_order


# 兼容別名
StrategyEngineV13Official = StrategyEngineV13

CONFIG: Dict[str, Any] = {
    "id": "v13.0",
    "version": "13.0-OFFICIAL",
    "name": "V13.0 正式定版 (V13.0-2A) — 三引擎優先權強制切換單倉 (S2 > S1 > S3-F) ＋ 36h時間止損 ＋ 避 ET 16-19 黑洞",
    "color": "#8b5cf6",
    "stage": "V13.0 正式定版 (單倉強制切換 S2 > S1 > S3-F ＋ 60 口硬鎖 ＋ 36h 時間止損)",
    "description": "10年 5M 嚴格撮合實證：S2 日線牛市恐慌反彈 ＋ S1 16H 箱體反轉 ＋ S3-F 高 ADX 衰竭回歸 ＋ 單倉優先權強制切換 ＋ 5M 原價限價入場 (300s 逾時撤單) ＋ 高周轉停利階梯 (1.5R/2.8R/4.0R) ＋ 36h 時間止損 ＋ 避開美東 16:00–19:59 流動性黑洞 ＋ CME ES 10:1 自動升級 ＋ 8%/12% 回撤減速閥 (10年 5M 撮合 CAGR 71.96%, MDD 7.51%, Sharpe 4.34, 勝率 61.42%, PF 2.00, 11/11 年全勝)",
    "trend_mode": "4H_LOCK",
    "active_risk_profile": "standard_1_0_single_slot",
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
    "allowed_rules": ["S2_S2_1_PANIC", "S1_V11_1_BOX", "S3_HIGH_ADX_EXHAUSTION"],
    "trailing_runner": True,
    "edge_mult": 0.0,
    "risk_pct_per_trade": 0.01,
    "max_micro_contracts_cap": 60,
    "auto_upgrade_to_full_contract": True,
    "full_contract_ratio": 10,
    "full_contract_symbol": "ES",
    "skip_et_hours": [16, 17, 18, 19],
    "max_hold_hours": 36.0,
    "entry_execution": {
        "order_type": "LIMIT",
        "limit_price_source": "SIGNAL_1H_CLOSE",
        "offset_pts": 0.25,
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
