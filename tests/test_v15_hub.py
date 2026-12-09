"""Unit tests for V15.25 Live & V15.2 Shadow Hub logic."""
import unittest
import sys
import os
import json
from pathlib import Path
import types
from unittest.mock import MagicMock

if "ib_insync" not in sys.modules:
    try:
        import ib_insync  # noqa: F401
    except ImportError:
        _stub = types.ModuleType("ib_insync")
        _stub.IB = MagicMock
        _stub.Contract = MagicMock
        _stub.Future = MagicMock
        _stub.LimitOrder = MagicMock
        _stub.MarketOrder = MagicMock
        _stub.StopOrder = MagicMock
        sys.modules["ib_insync"] = _stub

# Ensure v14_autotrade is in path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "v14_autotrade")))

from v15_hub_live_and_shadow import eval_v15_signal, diagnose_v15, ShadowStrategy, V15LiveShadowHub

class TestV15Hub(unittest.TestCase):
    def setUp(self):
        self.sc = {
            "name": "V15.25_OFFICIAL",
            "active_hours_et": [22, 23, 0, 1, 2, 3, 4, 5, 6, 7, 8],
            "min_sl_pts": 4.5,
            "max_bar_atr": 1.8,
            "adx_min": 22.0,
            "adx_max": 50.0,
            "ac_max": -0.02,
            "ext_atr_mult": 1.8,
            "be_trigger_r": 0.70,
            "be_offset_pts": 0.25,
            "tp_r_levels": [1.2, 2.2, 3.2],
            "tp1_sl_r_offset": 0.05,
            "time_stop_hours": 6.0,
        }
        self.feature_base = {
            "hr": 23,
            "atr": 5.0,
            "bar_atr": 1.0,
            "adx": 30.0,
            "ac": -0.05,
            "c": 5000.0,
            "ema20": 5000.0,
            "ema50": 4990.0,
            "ema200": 4980.0,
        }

    def test_eval_v15_signal_inactive_hours(self):
        f = dict(self.feature_base)
        f["hr"] = 12  # outside ET 22-08
        sig = eval_v15_signal(f, self.sc)
        self.assertIsNone(sig)

    def test_eval_v15_signal_long_trigger(self):
        f = dict(self.feature_base)
        # ext_atr_mult=1.8, atr=5.0 -> 1.8*5 = 9.0
        # dist <= -9.0 => c <= ema20 - 9.0 => 4990.0
        f["c"] = 4990.0
        sig = eval_v15_signal(f, self.sc)
        self.assertIsNotNone(sig)
        name, direction, sl_pts = sig
        self.assertEqual(name, "S3_EXT_FADE")
        self.assertEqual(direction, 1)
        self.assertEqual(sl_pts, 5.0)

    def test_eval_v15_signal_short_trigger(self):
        f = dict(self.feature_base)
        # short_ok requires not (c > ema200 and ema50 > ema200)
        # let's make ema50 <= ema200
        f["ema50"] = 4970.0
        f["ema200"] = 4980.0
        f["c"] = 5010.0  # dist = 10.0 >= 9.0
        sig = eval_v15_signal(f, self.sc)
        self.assertIsNotNone(sig)
        name, direction, sl_pts = sig
        self.assertEqual(name, "S3_EXT_FADE")
        self.assertEqual(direction, -1)
        self.assertEqual(sl_pts, 5.0)

    def test_diagnose_v15_structure(self):
        f = dict(self.feature_base)
        diag = diagnose_v15(f, self.sc)
        self.assertIn("s1_long", diag)
        self.assertIn("s3_long", diag)
        self.assertIn("s3_short", diag)
        self.assertIn("signal", diag)
        self.assertIn("reason", diag)
        self.assertIn("subsystems", diag)
        self.assertIn("S3", diag["subsystems"])
        self.assertEqual(diag["subsystems"]["S3"]["id"], "S3")
        self.assertIn("long", diag["subsystems"]["S3"])
        self.assertIn("short", diag["subsystems"]["S3"])

    def test_v15_shadow_strategy_init(self):
        scfg = {
            "id": "V15.2_OFFICIAL",
            "type": "v15_official",
            "risk_pct": 0.02,
            "be_trigger_r": 0.70,
            "be_offset_pts": 0.25,
            "tp_r": [1.2, 2.2, 3.2],
            "tp1_sl_off": 0.05,
            "time_stop_hours": 6.0,
        }
        hub_cfg = {
            "initial_virtual_equity": 100000.0,
            "entry_slip_pts": 0.25,
            "exit_slip_pts": 0.25,
            "max_mes_equiv_lots": 60,
        }
        strat = ShadowStrategy(scfg, hub_cfg)
        self.assertEqual(strat.id, "V15.2_OFFICIAL")
        self.assertEqual(strat.scfg["risk_pct"], 0.02)
        self.assertEqual(strat.scfg["be_trigger_r"], 0.70)
        self.assertEqual(strat.scfg["tp1_sl_off"], 0.05)
        self.assertIsNone(strat.pos)

    def test_v15_hub_config_loading(self):
        cfg_path = Path(__file__).resolve().parent.parent / "v14_autotrade" / "v15_hub_config.json"
        self.assertTrue(cfg_path.exists())
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["version"], "15.25.0-O")
        self.assertEqual(cfg["live_strategy"]["risk_pct"], 0.025)
        self.assertEqual(cfg["live_strategy"]["be_trigger_r"], 0.7)
        self.assertEqual(cfg["live_strategy"]["tp1_sl_r_offset"], 0.05)
        self.assertEqual(cfg["live_strategy"]["entry_order_type"], "LIMIT_1TICK")
        
        # Verify shadow strategies list has V15.2_OFFICIAL and removed v12/stock
        strat_ids = [s["id"] for s in cfg["shadow_hub"]["strategies"]]
        self.assertIn("V15.2_OFFICIAL", strat_ids)
        self.assertNotIn("V12.1_OFFICIAL", strat_ids)
        self.assertNotIn("STOCK_V1_R6H", strat_ids)

if __name__ == "__main__":
    unittest.main()
