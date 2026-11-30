#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_v11_logic.py
================================================================================
Unit tests for AutoTrade V11.0 Production Champion Logic:
1. True compounding sizing & Drawdown Throttle (8% -> 0.75x, 12% -> 0.50x, cap 60 lots).
2. CME ES / MES 10:1 contract auto-upgrade routing (e.g. 24 MES -> 2 ES + 4 MES).
3. Dynamic tranches splitting (25% / 25% / 50%).
4. 5M limit order entry micro-structure (300s timeout, CANCEL_NO_CHASE).
5. MNQ sleeping mode in V11.0 (monitoring only, no new positions).
6. LiveIBKRDualEngine V11 status file and engine integration.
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

from strategies.defense_champion_v11_0.v11_0_official_live import (
    round_tick,
    load_v11_config,
    split_dynamic_tranches,
    route_micro_to_full_contracts,
    compute_drawdown_throttle_mult,
    build_v11_trade_plan
)
from strategies.defense_champion_v11_0.strategy import StrategyEngineV11, CONFIG_V11
from live_ibkr_dual_engine import LiveIBKRDualEngine, Direction


class TestV11CompoundingAndRiskControls(unittest.TestCase):
    """測試 V11.0 真複利注碼、回撤減速閥與口數約束"""

    def setUp(self):
        self.cfg = load_v11_config(CONFIG_V11)

    def test_drawdown_throttle_multipliers(self):
        """測試 8% 與 12% 兩階回撤減速閥"""
        peak = 100000.0

        # 無回撤 (0%) -> 1.0x
        self.assertEqual(compute_drawdown_throttle_mult(100000.0, peak, self.cfg), 1.0)
        # 輕微回撤 (5%) -> 1.0x
        self.assertEqual(compute_drawdown_throttle_mult(95000.0, peak, self.cfg), 1.0)
        # 一階回撤 (8.5% >= 8%) -> 0.75x
        self.assertEqual(compute_drawdown_throttle_mult(91500.0, peak, self.cfg), 0.75)
        # 邊界回撤 (8.0%) -> 0.75x
        self.assertEqual(compute_drawdown_throttle_mult(92000.0, peak, self.cfg), 0.75)
        # 二階回撤 (12.0%) -> 0.50x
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

    def test_strategy_engine_sizing_and_cap(self):
        """測試 StrategyEngineV11 的真複利注碼及 60 口微型合約封頂"""
        engine = StrategyEngineV11(CONFIG_V11, symbol="MES")
        self.assertTrue(engine.is_enabled)

        # 10 萬淨值無回撤
        total_micro, tranches, routed, throttle = engine.determine_sizing(
            current_equity=100000.0,
            entry_price=6000.0,
            sl_dist=10.0,
            peak_equity=100000.0
        )
        self.assertEqual(throttle, 1.0)
        self.assertTrue(1 <= total_micro <= 60)
        self.assertEqual(sum(tranches), total_micro)
        # 驗證合約路由等價口數
        equiv = routed.get("ES", 0) * 10 + routed.get("MES", 0)
        self.assertEqual(equiv, total_micro)

        # 超大淨值 ($2,000,000) 必須受限於 max_micro_contracts_cap (60 口)
        total_micro_large, _, routed_large, _ = engine.determine_sizing(
            current_equity=2000000.0,
            entry_price=6000.0,
            sl_dist=10.0,
            peak_equity=2000000.0
        )
        self.assertEqual(total_micro_large, 60)
        self.assertEqual(routed_large, {"ES": 6})

    def test_trade_plan_construction(self):
        """測試 V11.0 下單計劃構建 (含 5M 原價限價與 300s 逾時撤單參數)"""
        plan = build_v11_trade_plan(
            symbol="MES",
            sig_dir="LONG",
            entry_price=6000.0,
            atr14=12.0,
            equity=150000.0,
            peak_equity=150000.0,
            is_golden_hkt=True,
            cfg=self.cfg
        )
        self.assertEqual(plan["symbol"], "MES")
        self.assertEqual(plan["direction"], "LONG")
        self.assertEqual(plan["order_type"], "LIMIT")
        self.assertEqual(plan["entry_limit_price"], 6000.0)
        self.assertEqual(plan["entry_timeout_seconds"], 300)
        self.assertEqual(plan["on_timeout"], "CANCEL_NO_CHASE")
        self.assertTrue(plan["sl_dist"] >= 7.0)  # 美股黃金窗口最小止損 7.0 點
        self.assertEqual(plan["initial_sl"], 6000.0 - plan["sl_dist"])


class TestV11MNQSleepMode(unittest.TestCase):
    """測試 V11.0 MNQ 預設休眠 (enabled=false) 行為"""

    def test_mnq_sleep_state(self):
        engine_mnq = StrategyEngineV11(CONFIG_V11, symbol="MNQ")
        self.assertFalse(engine_mnq.is_enabled)

        # 傳入虛擬 K 棒評估，休眠狀態下應直接返回 None
        import pandas as pd
        dates = pd.date_range("2026-11-20 00:00:00", periods=50, freq="1h", tz="UTC")
        df = pd.DataFrame({
            "open": [5500.0] * 50,
            "high": [5510.0] * 50,
            "low": [5490.0] * 50,
            "close": [5505.0] * 50,
            "volume": [100.0] * 50,
        }, index=dates)

        sig, pending = engine_mnq.evaluate_bar(len(df) - 1, df, pool_usd=50000.0)
        self.assertIsNone(sig)
        self.assertIsNone(pending)


class TestV11LiveEngineIntegration(unittest.TestCase):
    """測試 LiveIBKRDualEngine 與 V11.0 整合與狀態輸出"""

    def setUp(self):
        self.eng = object.__new__(LiveIBKRDualEngine)
        self.eng.strategy_version = "v11.0"
        self.eng.is_connected = False
        self.eng.is_reconnecting = False
        self.eng.reconnect_attempts = 0
        self.eng.reconnect_delay = 5.0
        self.eng.account_id = "DUR340589"
        self.eng.currency = "HKD"
        self.eng.usd_hkd_rate = 7.825
        self.eng.status_message = "V11.0 巡航中"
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
        self.eng.engine_v11_mes = StrategyEngineV11(CONFIG_V11, symbol="MES")
        self.eng.engine_v11_mnq = StrategyEngineV11(CONFIG_V11, symbol="MNQ")

        self.eng.get_real_positions = MagicMock(return_value=(None, None))
        self.eng.get_real_open_orders = MagicMock(return_value=([], []))
        self.eng.get_real_executions = MagicMock(return_value=([], []))
        self.eng._enrich_pos_with_orders = MagicMock(side_effect=lambda pos, ords, meta: pos)
        self.eng._merge_with_historical_trades = MagicMock(side_effect=lambda x: x)

    def test_active_engine_property(self):
        """確認 active_engine 正確解析至 V11 實例"""
        self.assertIs(self.eng.active_engine_mes, self.eng.engine_v11_mes)
        self.assertIs(self.eng.active_engine_mnq, self.eng.engine_v11_mnq)

    def test_status_file_v11_fields(self):
        """確認 write_status_file 輸出 V11.0 旗艦專屬節點"""
        with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".json") as tf:
            tmp_path = tf.name

        try:
            with patch("live_ibkr_dual_engine.STATUS_FILE", tmp_path):
                self.eng.write_status_file()

            with open(tmp_path, "r", encoding="utf-8") as f:
                status = json.load(f)

            self.assertEqual(status["strategy_id"], "v11.0")
            self.assertEqual(status["mode"], "V11_SINGLE_CORE_TURBO")
            self.assertIn("v11.0", status["version"])
            self.assertIn("v11", status)
            self.assertEqual(status["v11"]["symbol"], "MES")
            self.assertEqual(status["v11"]["full_symbol"], "ESZ6")
            self.assertIn("verified_10y_stats", status["v11"])
            self.assertEqual(status["v11"]["verified_10y_stats"]["cagr"], "57.33%")
            self.assertEqual(status["v11"]["verified_10y_stats"]["mdd"], "11.28%")
            self.assertIn("drawdown_throttle_mult", status)
            self.assertEqual(status["contract_es"], "ESZ6")
            self.assertEqual(status["capital_allocation"]["v43_weight_pct"], 100)
            self.assertEqual(status["capital_allocation"]["v50_weight_pct"], 0)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def test_order_timeout_threshold_in_v11(self):
        """驗證 V11 下單逾時撤單設定為 300 秒 (5分鐘)，而非舊版的 900 秒"""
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
        # 350s > 300s，在 V11 模式下必須觸發 CANCEL_NO_CHASE 撤單
        eng._cancel_trade_safely.assert_called()
        call_msg = eng._cancel_trade_safely.call_args[0][3]
        self.assertIn("5 分鐘未成交", call_msg)
        self.assertIn("CANCEL_NO_CHASE", call_msg)


if __name__ == "__main__":
    unittest.main()
