#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_v12_logic.py
================================================================================
Unit tests for AutoTrade V12.0 Official Dual-Subsystem Strategy Logic:
1. True compounding sizing, Drawdown Throttle (8% -> 0.75x, 12% -> 0.50x),
   and 60-lot micro contract cap.
2. CME ES / MES 10:1 contract auto-upgrade routing (e.g. 24 MES -> 2 ES + 4 MES).
3. Dynamic tranches splitting (25% / 25% / 50%).
4. Subsystem signal evaluation:
   - S1 (V11.1 16H Box Reversal): Long / Short / Asia Short Skip / ADX & Box Width filters.
   - S2 (S2.1 Daily Bull Panic Rebound): Long / EMA50 / RSI2 / ADX / Candle Close filters.
5. 5M limit order entry microstructure (300s timeout, CANCEL_NO_CHASE).
6. MNQ sleeping mode in V12.0 (monitoring only, no new positions).
7. LiveIBKRDualEngine V12 status file and engine integration.
================================================================================
"""

import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from strategies.defense_champion_v12_0.v12_0_official_live import (
    round_tick,
    load_v12_config,
    split_dynamic_tranches,
    route_micro_to_full_contracts,
    compute_drawdown_throttle_mult,
    evaluate_v12_signals,
    build_v12_trade_plan,
)
from strategies.defense_champion_v12_0.strategy import StrategyEngineV12, CONFIG_V12
from live_ibkr_dual_engine import LiveIBKRDualEngine, Direction


class TestV12CompoundingAndRiskControls(unittest.TestCase):
    """測試 V12.0 真複利注碼、回撤減速閥與口數約束"""

    def setUp(self):
        self.cfg = load_v12_config(CONFIG_V12)

    def test_drawdown_throttle_multipliers(self):
        """測試 8% 與 12% 兩階回撤減速閥"""
        peak = 100000.0

        # 無回撤 (0%) -> 1.0x
        self.assertEqual(compute_drawdown_throttle_mult(100000.0, peak, self.cfg), 1.0)
        # 輕微回撤 (5%) -> 1.0x
        self.assertEqual(compute_drawdown_throttle_mult(95000.0, peak, self.cfg), 1.0)
        # 一階回撤邊界 (8.0%) -> 0.75x
        self.assertEqual(compute_drawdown_throttle_mult(92000.0, peak, self.cfg), 0.75)
        # 一階回撤 (8.5% >= 8%) -> 0.75x
        self.assertEqual(compute_drawdown_throttle_mult(91500.0, peak, self.cfg), 0.75)
        # 二階回撤邊界 (12.0%) -> 0.50x
        self.assertEqual(compute_drawdown_throttle_mult(88000.0, peak, self.cfg), 0.50)
        # 深度回撤 (20.0%) -> 0.50x
        self.assertEqual(compute_drawdown_throttle_mult(80000.0, peak, self.cfg), 0.50)

    def test_dynamic_tranches_split(self):
        """測試 25% / 25% / 50% 尾倉加權拆單邏輯"""
        self.assertEqual(split_dynamic_tranches(1), (0, 0, 1))
        self.assertEqual(split_dynamic_tranches(2), (1, 0, 1))
        self.assertEqual(split_dynamic_tranches(3), (1, 1, 1))

        # 10 口拆單驗證
        a, b, c = split_dynamic_tranches(10)
        self.assertEqual(a + b + c, 10)
        self.assertTrue(c >= a and c >= b)  # 尾倉 Runner 權重最高

        # 24 口拆單驗證
        a, b, c = split_dynamic_tranches(24)
        self.assertEqual(a + b + c, 24)
        self.assertEqual(a, 6)
        self.assertEqual(b, 6)
        self.assertEqual(c, 12)

    def test_contract_routing_upgrade(self):
        """測試每滿 10 口 MES 自動升級為 1 口 ES 大合約"""
        # 未滿 10 口：全數 MES
        self.assertEqual(route_micro_to_full_contracts(8, "ES", "MES", 10), {"MES": 8})
        # 剛好 10 口：1 口 ES
        self.assertEqual(route_micro_to_full_contracts(10, "ES", "MES", 10), {"ES": 1})
        # 24 口：2 口 ES + 4 口 MES
        self.assertEqual(route_micro_to_full_contracts(24, "ES", "MES", 10), {"ES": 2, "MES": 4})
        # 50 口：5 口 ES
        self.assertEqual(route_micro_to_full_contracts(50, "ES", "MES", 10), {"ES": 5})
        # 0 口
        self.assertEqual(route_micro_to_full_contracts(0, "ES", "MES", 10), {})

    def test_trade_plan_generation_s1_and_s2(self):
        """測試 S1 與 S2 下單計畫生成，包含 300s 逾時、價格限價、60 口上限"""
        # 1. 測試 S1 做多計畫
        plan_s1 = build_v12_trade_plan(
            subsystem_id="S1_V11_1_BOX",
            direction="LONG",
            entry_price=6000.0,
            atr14=15.0,
            equity=100000.0,
            peak_equity=100000.0,
            is_golden_hkt=True,
            cfg=self.cfg
        )
        self.assertEqual(plan_s1["subsystem"], "S1_V11_1_BOX")
        self.assertEqual(plan_s1["direction"], "LONG")
        self.assertEqual(plan_s1["order_type"], "LIMIT")
        self.assertEqual(plan_s1["entry_limit_price"], 6000.0)
        self.assertEqual(plan_s1["entry_timeout_seconds"], 300)
        self.assertEqual(plan_s1["on_timeout"], "CANCEL_NO_CHASE")
        self.assertLess(plan_s1["sl_price"], 6000.0)
        self.assertGreater(plan_s1["tp1_price"], 6000.0)
        self.assertGreater(plan_s1["tp2_price"], plan_s1["tp1_price"])
        self.assertGreater(plan_s1["runner_price"], plan_s1["tp2_price"])

        # 2. 測試 S2 做多計畫
        plan_s2 = build_v12_trade_plan(
            subsystem_id="S2_S2_1_PANIC",
            direction="LONG",
            entry_price=6000.0,
            atr14=20.0,
            equity=100000.0,
            peak_equity=100000.0,
            is_golden_hkt=False,
            cfg=self.cfg
        )
        self.assertEqual(plan_s2["subsystem"], "S2_S2_1_PANIC")
        self.assertEqual(plan_s2["direction"], "LONG")
        self.assertEqual(plan_s2["entry_timeout_seconds"], 300)
        self.assertEqual(plan_s2["on_timeout"], "CANCEL_NO_CHASE")

        # 3. 測試超大資金 60 口微型合約封頂限制
        plan_huge = build_v12_trade_plan(
            subsystem_id="S1_V11_1_BOX",
            direction="LONG",
            entry_price=6000.0,
            atr14=10.0,
            equity=5000000.0,  # 500 萬美元
            peak_equity=5000000.0,
            is_golden_hkt=True,
            cfg=self.cfg
        )
        self.assertLessEqual(plan_huge["total_micro_lots"], 60)
        self.assertEqual(plan_huge["total_micro_lots"], 60)
        # 60 口全數路由為 6 口 ES
        self.assertEqual(plan_huge["routed_contracts"], {"ES": 6})

    def test_round_tick(self):
        """測試 tick_size 捨入精度"""
        self.assertEqual(round_tick(6000.12, 0.25), 6000.0)
        self.assertEqual(round_tick(6000.13, 0.25), 6000.25)
        self.assertEqual(round_tick(6000.38, 0.25), 6000.5)


class TestV12SubsystemSignals(unittest.TestCase):
    """測試 S1 與 S2 各子系統訊號與過濾器"""

    def setUp(self):
        self.cfg = load_v12_config(CONFIG_V12)

    def test_s1_box_reversal_long(self):
        """測試 S1 (V11.1 16H Box Reversal) 做多訊號"""
        # Box high=6050, low=5980 (width=70 > 2.5*ATR=45), ATR=18, ADX=18 <= 22
        # buf = 0.10 * 18 = 1.8. blo + buf = 5981.8
        bar = {
            "open": 5981.0, "high": 6000.0, "low": 5981.5, "close": 5990.0,
            "atr14": 18.0, "adx14": 18.0, "box_high_16": 6050.0, "box_low_16": 5980.0,
            "rsi2_prev": 25.0, "bull_1d_ema50": False, "is_asia": False
        }
        sigs = evaluate_v12_signals(bar, self.cfg)
        self.assertIn(("S1_V11_1_BOX", "LONG"), sigs)

    def test_s1_box_reversal_short_and_asia_skip(self):
        """測試 S1 做空訊號與亞洲盤做空抑制"""
        # Box high=6050, low=5980, ATR=18, buf=1.8, bhi - buf = 6048.2
        bar_short = {
            "open": 6049.0, "high": 6049.5, "low": 6020.0, "close": 6030.0,
            "atr14": 18.0, "adx14": 18.0, "box_high_16": 6050.0, "box_low_16": 5980.0,
            "rsi2_prev": 75.0, "bull_1d_ema50": False, "is_asia": False
        }
        # 非亞洲盤：正常產生 SHORT
        sigs = evaluate_v12_signals(bar_short, self.cfg)
        self.assertIn(("S1_V11_1_BOX", "SHORT"), sigs)

        # 亞洲盤 (is_asia=True)：應跳過做空
        bar_short_asia = dict(bar_short)
        bar_short_asia["is_asia"] = True
        sigs_asia = evaluate_v12_signals(bar_short_asia, self.cfg)
        self.assertNotIn(("S1_V11_1_BOX", "SHORT"), sigs_asia)

    def test_s1_filters_adx_and_box_width(self):
        """測試 S1 ADX <= 22 與箱體寬度 >= 2.5*ATR 過濾器"""
        base_bar = {
            "open": 5981.0, "high": 6000.0, "low": 5981.5, "close": 5990.0,
            "atr14": 18.0, "adx14": 18.0, "box_high_16": 6050.0, "box_low_16": 5980.0,
            "rsi2_prev": 25.0, "bull_1d_ema50": False, "is_asia": False
        }
        # 1. ADX > 22 (趨勢行情不逆勢抄底)
        bar_high_adx = dict(base_bar)
        bar_high_adx["adx14"] = 25.0
        self.assertEqual(evaluate_v12_signals(bar_high_adx, self.cfg), [])

        # 2. 箱體過窄 ((box_high - box_low)/atr < 2.5)
        bar_narrow_box = dict(base_bar)
        bar_narrow_box["box_high_16"] = 6000.0
        bar_narrow_box["box_low_16"] = 5980.0  # 寬度 20 / 18 = 1.11 < 2.5
        self.assertEqual(evaluate_v12_signals(bar_narrow_box, self.cfg), [])

    def test_s2_daily_panic_rebound_long(self):
        """測試 S2 (S2.1 Daily Bull Panic Rebound) 極值做多訊號"""
        # bull_1d_ema50=True, rsi2_prev=4.2 <= 6.0, adx14=18.5 >= 15.0
        # close > open, (close - low) >= 0.55 * (high - low)
        bar_panic = {
            "open": 5990.0, "high": 6010.0, "low": 5980.0, "close": 6005.0,
            "atr14": 20.0, "adx14": 18.5, "box_high_16": 6050.0, "box_low_16": 5900.0,
            "rsi2_prev": 4.2, "bull_1d_ema50": True, "is_asia": False
        }
        sigs = evaluate_v12_signals(bar_panic, self.cfg)
        self.assertIn(("S2_S2_1_PANIC", "LONG"), sigs)

    def test_s2_filters(self):
        """測試 S2 的牛市濾網、RSI(2) 閾值、收盤位置濾網"""
        base_panic = {
            "open": 5990.0, "high": 6010.0, "low": 5980.0, "close": 6005.0,
            "atr14": 20.0, "adx14": 18.5, "box_high_16": 6050.0, "box_low_16": 5900.0,
            "rsi2_prev": 4.2, "bull_1d_ema50": True, "is_asia": False
        }

        # 1. 熊市 (bull_1d_ema50=False) -> 不開多
        bar_bear = dict(base_panic)
        bar_bear["bull_1d_ema50"] = False
        self.assertNotIn(("S2_S2_1_PANIC", "LONG"), evaluate_v12_signals(bar_bear, self.cfg))

        # 2. RSI2 未達恐慌極值 (rsi2_prev = 12.0 > 6.0) -> 不開多
        bar_mild_rsi = dict(base_panic)
        bar_mild_rsi["rsi2_prev"] = 12.0
        self.assertNotIn(("S2_S2_1_PANIC", "LONG"), evaluate_v12_signals(bar_mild_rsi, self.cfg))

        # 3. 陰燭 (close <= open) -> 不開多
        bar_red = dict(base_panic)
        bar_red["open"] = 6005.0
        bar_red["close"] = 5990.0
        self.assertNotIn(("S2_S2_1_PANIC", "LONG"), evaluate_v12_signals(bar_red, self.cfg))

        # 4. 下影反彈不足 (close - low < 0.55 * (high - low))
        # high=6010, low=5980 (rng=30), close=5992 (pos=12/30 = 0.40 < 0.55)
        bar_weak_bounce = dict(base_panic)
        bar_weak_bounce["open"] = 5985.0
        bar_weak_bounce["close"] = 5992.0
        self.assertNotIn(("S2_S2_1_PANIC", "LONG"), evaluate_v12_signals(bar_weak_bounce, self.cfg))


class TestV12MNQSleepMode(unittest.TestCase):
    """測試 MNQ 在 V12.0 中處於休眠監控模式 (不開新倉)"""

    def test_mnq_engine_dormant(self):
        """MNQ 實例的 is_enabled 必須為 False，且 evaluate_bar 不發出訊號"""
        engine_mnq = StrategyEngineV12(CONFIG_V12, symbol="MNQ")
        self.assertFalse(engine_mnq.is_enabled)

        # evaluate_bar 應回傳 (None, None)
        dummy_df = MagicMock()
        sig, meta = engine_mnq.evaluate_bar(0, dummy_df, pool_usd=50000.0)
        self.assertIsNone(sig)
        self.assertIsNone(meta)

        # calculate_tranches 應回傳 (0, 0, 0)
        self.assertEqual(engine_mnq.calculate_tranches(10), (0, 0, 0))


class TestV12LiveEngineIntegration(unittest.TestCase):
    """測試 LiveIBKRDualEngine 與 V12.0 整合與狀態輸出"""

    def setUp(self):
        self.eng = object.__new__(LiveIBKRDualEngine)
        self.eng.strategy_version = "v12.0"
        self.eng.is_connected = False
        self.eng.is_reconnecting = False
        self.eng.reconnect_attempts = 0
        self.eng.reconnect_delay = 5.0
        self.eng.account_id = "DUR340589"
        self.eng.currency = "HKD"
        self.eng.usd_hkd_rate = 7.825
        self.eng.status_message = "V12.0 雙系統巡航中"
        self.eng.net_liquidation = 1000000.0
        self.eng.cash_balance = 1000000.0
        self.eng.available_funds = 900000.0
        self.eng.init_margin_req = 100000.0
        self.eng.realized_pnl_hkd = 0.0
        self.eng.realized_pnl_usd = 0.0
        self.eng.realized_pnl = 0.0
        self.eng.futures_pnl_hkd = 0.0
        self.eng.futures_pnl_usd = 0.0
        self.eng.unrealized_pnl = 0.0
        self.eng.equity_usd_total = 127795.5
        self.eng.peak_equity_usd = 130000.0
        self.eng.pool_v43_usd = 127795.5
        self.eng.pool_v50_usd = 0.0
        self.eng.symbol_mes = "MESZ6"
        self.eng.symbol_mnq = "MNQZ6"
        self.eng.symbol_es = "ESZ6"
        self.eng.contract_es = SimpleNamespace(localSymbol="ESZ6", conId=515416632)
        self.eng.price_mes = 6000.0
        self.eng.bid_mes = 5999.75
        self.eng.ask_mes = 6000.25
        self.eng.price_mnq = 21000.0
        self.eng.bid_mnq = 20999.0
        self.eng.ask_mnq = 21001.0
        self.eng.price_es = 6000.0
        self.eng.trading_enabled_global = True
        self.eng.trading_enabled_v43 = True
        self.eng.trading_enabled_v50 = False
        self.eng.market_data_type = 1
        self.eng.market_data_status = "REAL_TIME"
        self.eng.armed_setup = {"MES": None, "MNQ": None}
        self.eng.engine_v12_mes = StrategyEngineV12(CONFIG_V12, symbol="MES")
        self.eng.engine_v12_mnq = StrategyEngineV12(CONFIG_V12, symbol="MNQ")

        self.eng.get_real_positions = MagicMock(return_value=(None, None))
        self.eng.get_real_open_orders = MagicMock(return_value=([], []))
        self.eng.get_real_executions = MagicMock(return_value=([], []))
        self.eng._enrich_pos_with_orders = MagicMock(side_effect=lambda pos, ords, meta: pos)
        self.eng._merge_with_historical_trades = MagicMock(side_effect=lambda x: x)

    def test_active_engine_property(self):
        """確認 active_engine 正確解析至 V12 實例"""
        self.assertIs(self.eng.active_engine_mes, self.eng.engine_v12_mes)
        self.assertIs(self.eng.active_engine_mnq, self.eng.engine_v12_mnq)

    def test_status_file_v12_fields(self):
        """確認 write_status_file 輸出 V12.0 官方雙系統專屬節點"""
        with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".json") as tf:
            tmp_path = tf.name

        try:
            with patch("live_ibkr_dual_engine.STATUS_FILE", tmp_path):
                self.eng.write_status_file()

            with open(tmp_path, "r", encoding="utf-8") as f:
                status = json.load(f)

            self.assertEqual(status["strategy_id"], "v12.1")
            self.assertEqual(status["mode"], "V12_DUAL_SUBSYSTEM_TURBO")
            self.assertIn("v12.1", status["version"])
            self.assertIn("v12", status)
            self.assertEqual(status["v12"]["symbol"], "MES")
            self.assertEqual(status["v12"]["full_symbol"], "ESZ6")
            stats_key = "verified_10y_stats" if "verified_10y_stats" in status["v12"] else "verified_11y_stats"
            self.assertIn(stats_key, status["v12"])
            self.assertEqual(status["v12"][stats_key]["cagr"], "70.08%")
            self.assertEqual(status["v12"][stats_key]["mdd"], "8.52%")
            self.assertEqual(float(status["v12"][stats_key]["sharpe"]), 4.52)
            self.assertIn("subsystems", status["v12"])
            self.assertIn("S1", status["v12"]["subsystems"])
            self.assertIn("S2", status["v12"]["subsystems"])
            self.assertIn("drawdown_throttle_mult", status)
            self.assertEqual(status["contract_es"], "ESZ6")
            self.assertEqual(status["capital_allocation"]["v43_weight_pct"], 100)
            self.assertEqual(status["capital_allocation"]["v50_weight_pct"], 0)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def test_order_timeout_threshold_in_v12(self):
        """驗證 V12 下單逾時撤單設定為 300 秒 (5分鐘)，觸發 CANCEL_NO_CHASE"""
        now = time.time()
        eng = self.eng
        eng._entry_order_first_seen = {101: now - 350.0}  # 已掛單 350 秒
        mock_trade = SimpleNamespace(
            order=SimpleNamespace(orderId=101, parentId=0, totalQuantity=2, orderType="LMT", action="BUY"),
            orderStatus=SimpleNamespace(status="Submitted")
        )
        eng.ib = MagicMock()
        eng.ib.trades = MagicMock(return_value=[mock_trade])
        eng._cancel_trade_safely = MagicMock(return_value=True)

        eng.ensure_position_protection()
        # 350s > 300s，在 V12 模式下必須觸發 CANCEL_NO_CHASE 撤單
        eng._cancel_trade_safely.assert_called()
        call_msg = eng._cancel_trade_safely.call_args[0][3]
        self.assertIn("5 分鐘未成交", call_msg)
        self.assertIn("CANCEL_NO_CHASE", call_msg)


if __name__ == "__main__":
    unittest.main()
