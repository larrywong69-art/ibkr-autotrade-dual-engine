import unittest
import json
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
import sys
import os

# Add staging directory to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "new_strategy_staging" / "VM 運行版"))
from v16_0_dual_live import DualEngineTrader

class TestV16EngineBUpgrade(unittest.TestCase):
    def setUp(self):
        config_path = Path(__file__).resolve().parent.parent / "new_strategy_staging" / "VM 運行版" / "v16_0_dual_config.json"
        with open(config_path) as f:
            self.cfg = json.load(f)
        self.trader = DualEngineTrader(self.cfg, dry_run=True)
        self.trader.state_path = Path("/tmp/test_v16_engine_b_state.json")
        if self.trader.state_path.exists():
            self.trader.state_path.unlink()
        self.trader.state["active_setup_b"] = None
        self.trader.state["pos_b"] = None
        self.trader.state["pos_a"] = None
        self.tz = ZoneInfo(self.cfg["ibkr"]["timezone"])

    def test_engine_b_1h_break_and_5m_confirmation(self):
        # Create an artificial 1H sequence:
        # Low at bar 10: 7200.0, Fast impulse up to High at bar 12: 7240.0 (Impulse = 40 pts in 2 bars)
        # Pullback bars 13..17 (slower pullback, vel_ratio >= 1.5)
        # Bar 17 (prev completed 1H): O=7226, H=7228, L=7222, C=7224
        base_dt = datetime(2026, 12, 9, 0, 0, tzinfo=self.tz)
        bars = [
            (7210, 7215, 7205, 7210), (7210, 7215, 7205, 7210), (7210, 7215, 7205, 7210),
            (7210, 7215, 7205, 7210), (7210, 7215, 7205, 7210), (7210, 7215, 7205, 7210),
            (7210, 7215, 7205, 7210), (7210, 7215, 7205, 7210), (7210, 7215, 7205, 7210),
            (7210, 7215, 7205, 7210),
            # 10: Pivot Low (7200.0)
            (7205, 7208, 7200, 7205),
            # 11..12: Fast impulse to 7240.0
            (7205, 7225, 7204, 7224),
            (7224, 7240, 7220, 7238), # 12: Pivot High
            # 13..17: Grinding pullback confirming Pivot High (R=3)
            (7236, 7238, 7230, 7232), # 13
            (7232, 7234, 7228, 7230), # 14
            (7230, 7232, 7226, 7228), # 15: Confirms Pivot High 12
            (7228, 7230, 7224, 7226), # 16
            (7226, 7228, 7222, 7224), # 17: Prev completed 1H (low = 7222.0)
        ]

        for i, (o, h, l, c) in enumerate(bars):
            ts = base_dt.replace(hour=i % 24)
            self.trader._append_1h_bar(ts, float(o), float(h), float(l), float(c), 100.0)

        # Check pivots are populated
        self.assertTrue(len(self.trader.pivot_h) >= 1)
        self.assertTrue(len(self.trader.pivot_l) >= 1)

        # Test Case 1: 5M candle is ABOVE prev 1H Low (7222.0) -> Should NOT arm
        ts_5m = base_dt.replace(hour=18, minute=5)
        self.trader._check_engine_b_setup_5m(ts_5m, c_5m=7223.0)
        self.assertIsNone(self.trader.state.get("active_setup_b"))

        # Test Case 2: 5M candle breaks below prev 1H Low (7222.0) to 7216.0 (60% retracement of 40 pt wave)
        self.trader._check_engine_b_setup_5m(ts_5m, c_5m=7216.0)
        setup = self.trader.state.get("active_setup_b")
        self.assertIsNotNone(setup)
        self.assertEqual(setup["dir"], 1) # LONG
        # Edge = 7240 - 0.618 * 40 = 7215.28 -> snap_tick = 7215.25
        self.assertEqual(setup["edge"], 7215.25)
        self.assertEqual(setup["extreme_high"], 7240.0)

        # Test Case 3: Dynamic Cancel on New Extreme High
        # Price spikes to 7241.0 (> extreme_high 7240.0) -> must cancel setup
        self.trader.on_1m_bar(ts_5m, o=7220.0, h=7241.0, l=7218.0, c=7235.0, equity=130000.0)
        self.assertIsNone(self.trader.state.get("active_setup_b"))

    def test_engine_b_diagnostics(self):
        base_dt = datetime(2026, 12, 9, 0, 0, tzinfo=self.tz)
        for i in range(20):
            ts = base_dt.replace(hour=i % 24)
            o, h, l, c = 7200.0 + i, 7205.0 + i, 7195.0 + i, 7200.0 + i
            self.trader._append_1h_bar(ts, o, h, l, c, 50.0)

        diag = self.trader.get_engine_b_diagnostics(c_5m=7210.0)
        self.assertIn("status", diag)
        self.assertIn("prev_1h_low", diag)
        self.assertIn("prev_1h_high", diag)

if __name__ == "__main__":
    unittest.main()
