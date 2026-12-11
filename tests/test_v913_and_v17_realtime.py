#!/usr/bin/env python3
"""
test_v913_and_v17_realtime.py
==============================
Unit tests for:
  1. V9.13 Champion Dual Live Engine initialization and risk mechanics
  2. V17 Real-Time High-Frequency Shadow Hub:
     - 5s bar Limit Touch Fill
     - 5s bar Pessimistic Stop Loss (SL)
     - 5s bar Break-Even (BE) ratchet
     - 5s bar Multi-Tranche Take Profit (TP1/TP2/TP3)
     - 5s bar Time Stop
     - Non-destructive state persistence and legacy preservation
"""

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "v14_autotrade"))

from v9_13_dual_live import V913DualEngineTrader, OnlineBarIndicators, snap_tick
from v17_shadow_hub_realtime import (
    RealtimeShadowStrategy,
    V17RealtimeShadowHub,
    eval_v11_signal,
    eval_v13_signal,
    eval_v15_signal,
)

ET = ZoneInfo("America/New_York")


class TestV913DualLive(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.cfg = {
            "strategy_name": "TEST_V913",
            "ibkr": {
                "host": "127.0.0.1",
                "port": 4004,
                "client_id": 160,
                "account_id": "DUR340589",
                "timezone": "America/New_York",
                "micro_symbol": "MES",
                "std_symbol": "ES",
                "exchange": "CME",
                "currency": "USD",
                "tick_size": 0.25,
                "point_value_mes": 5.0,
                "point_value_es": 50.0,
                "roll_days_before_expiry": 5,
                "auto_route_10mes_to_1es": True,
            },
            "engine_a_s1box": {
                "enabled": True,
                "name": "S1_16H_BOX_BOUNCE",
                "signal_tf_minutes": 60,
                "risk_pct": 0.025,
                "adx_max": 22.0,
                "min_box_width_atr": 2.5,
                "min_sl_pts_golden": 7.0,
                "min_sl_pts_offpeak": 5.5,
                "tp_r_levels": [1.5, 3.0, 5.5],
                "tp1_sl_r_offset": -0.20,
                "tp2_be_offset_pts": 0.75,
                "time_stop_hours": 36.0,
                "limit_timeout_sec": 300,
            },
            "engine_b_s2panic": {
                "enabled": True,
                "name": "S2_DAILY_BULL_PANIC_BOUNCE",
                "signal_tf_minutes": 60,
                "risk_pct": 0.025,
                "rsi2_max": 6.0,
                "min_adx": 15.0,
                "min_cpos": 0.55,
                "min_sl_pts_golden": 7.0,
                "min_sl_pts_offpeak": 5.5,
                "tp_r_levels": [1.5, 3.0, 5.5],
                "tp1_sl_r_offset": -0.20,
                "tp2_be_offset_pts": 0.75,
                "time_stop_hours": 36.0,
                "limit_timeout_sec": 300,
            },
            "portfolio_risk": {
                "risk_pct": 0.025,
                "consec_loss_threshold": 2,
                "consec_loss_multiplier": 0.50,
                "dd_throttle_1": 0.08,
                "dd_mult_1": 0.75,
                "dd_throttle_2": 0.12,
                "dd_mult_2": 0.50,
                "max_mes_equiv_lots_per_engine": 60,
                "daily_loss_breaker_pct": 0.02,
                "state_file": os.path.join(self.tmpdir, "state.json"),
                "trade_log_csv": os.path.join(self.tmpdir, "trades.csv"),
            },
            "files": {
                "log_file": os.path.join(self.tmpdir, "trader.log"),
                "state_file": os.path.join(self.tmpdir, "state.json"),
                "trade_log_csv": os.path.join(self.tmpdir, "trades.csv"),
            },
        }

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_init_and_state(self):
        trader = V913DualEngineTrader(self.cfg, dry_run=True)
        self.assertEqual(trader.state["peak_equity"], 30000.0)
        self.assertIsNone(trader.state["pos_a"])
        self.assertIsNone(trader.state["pos_b"])

    def test_sizing_logic(self):
        trader = V913DualEngineTrader(self.cfg, dry_run=True)
        # Equity 30,000, risk 2.5% = $750. R = 10 pt = $50 / MES contract -> 15 MES contracts
        total_mes, es_q, mes_q = trader._calc_lots(30000.0, 10.0, "A", 1)
        # auto-route 10 MES to 1 ES: 15 MES -> 1 ES + 5 MES
        self.assertEqual(es_q, 1)
        self.assertEqual(mes_q, 5)

        # Consecutive loss >= 2 halves risk:
        trader.state["consec_loss_a"]["1"] = 2
        total_mes2, es_q2, mes_q2 = trader._calc_lots(30000.0, 10.0, "A", 1)
        # $750 * 0.5 = $375 -> 7 MES contracts -> 0 ES + 7 MES
        self.assertEqual(es_q2, 0)
        self.assertEqual(mes_q2, 7)


class TestV17RealtimeShadow(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.csv_path = os.path.join(self.tmpdir, "shadow_trades.csv")
        self.hub_cfg = {
            "initial_virtual_equity": 30000.0,
            "entry_slip_pts": 0.25,
            "exit_slip_pts": 0.25,
            "max_mes_equiv_lots": 60,
        }
        self.scfg = {
            "id": "V11.1_TEST",
            "name": "V11.1 Test",
            "type": "V11_1H",
            "rank": 2,
            "risk_pct": 0.010,
            "tp_r": [1.5, 3.0, 5.5],
            "tp1_sl_off": -0.20,
            "tp2_be_offset_pts": 0.75,
            "time_stop_hours": 36.0,
            "limit_timeout_sec": 300,
        }

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_realtime_limit_fill(self):
        strat = RealtimeShadowStrategy(self.scfg, self.hub_cfg)
        t0 = datetime(2026, 12, 10, 10, 0, tzinfo=ET)
        # Arm limit order at 5000.0, Long, R=10.0
        strat.arm_setup(t0, "S1_BOX", 1, 10.0, 5000.0, prio=2, csv_path=self.csv_path)
        self.assertIsNotNone(strat.pending_setup)
        self.assertEqual(strat.pending_setup["limit_px"], 5000.0)

        # 5s bar 1: low is 5001.0 -> not touched
        t1 = t0 + timedelta(seconds=5)
        strat.on_realtime_5s_bar(t1, 5002.0, 5003.0, 5001.0, 5002.5, self.csv_path)
        self.assertIsNone(strat.pos)
        self.assertIsNotNone(strat.pending_setup)

        # 5s bar 2: low is 4999.75 -> touched/penetrated!
        t2 = t0 + timedelta(seconds=10)
        strat.on_realtime_5s_bar(t2, 5001.5, 5002.0, 4999.75, 5000.5, self.csv_path)
        self.assertIsNotNone(strat.pos)
        self.assertIsNone(strat.pending_setup)
        self.assertEqual(strat.pos["entry"], 5000.0)
        self.assertEqual(strat.pos["sl"], 4990.0)  # entry - R (10.0)
        self.assertEqual(strat.pos["tp1"], 5015.0)  # entry + 1.5R (15.0)
        self.assertEqual(strat.pos["tp2"], 5030.0)  # entry + 3.0R (30.0)
        self.assertEqual(strat.pos["tp3"], 5055.0)  # entry + 5.5R (55.0)

    def test_realtime_sl_execution(self):
        strat = RealtimeShadowStrategy(self.scfg, self.hub_cfg)
        t0 = datetime(2026, 12, 10, 10, 0, tzinfo=ET)
        strat.arm_setup(t0, "S1_BOX", 1, 10.0, 5000.0, prio=2, csv_path=self.csv_path)
        # Fill at 5000.0
        strat.on_realtime_5s_bar(t0, 5000.0, 5001.0, 4999.0, 5000.0, self.csv_path)

        # Hit SL (low <= 4990.0)
        t1 = t0 + timedelta(seconds=5)
        strat.on_realtime_5s_bar(t1, 4995.0, 4996.0, 4989.5, 4991.0, self.csv_path)
        self.assertIsNone(strat.pos)
        self.assertEqual(strat.losses, 1)
        self.assertGreater(strat.gross_loss, 0)
        self.assertTrue(os.path.exists(self.csv_path))

    def test_realtime_tp1_and_tp2_tranches(self):
        strat = RealtimeShadowStrategy(self.scfg, self.hub_cfg)
        t0 = datetime(2026, 12, 10, 10, 0, tzinfo=ET)
        strat.arm_setup(t0, "S1_BOX", 1, 10.0, 5000.0, prio=2, csv_path=self.csv_path)
        strat.on_realtime_5s_bar(t0, 5000.0, 5001.0, 4999.0, 5000.0, self.csv_path)
        init_lots = strat.pos["init"]

        # Hit TP1 (high >= 5015.0)
        t1 = t0 + timedelta(seconds=5)
        strat.on_realtime_5s_bar(t1, 5010.0, 5016.0, 5009.0, 5014.0, self.csv_path)
        self.assertTrue(strat.pos["tp1_hit"])
        self.assertLess(strat.pos["rem"], init_lots)
        # SL moved to -0.20R = 5000.0 - 2.0 = 4998.0
        self.assertEqual(strat.pos["sl"], 4998.0)

        # Hit TP2 (high >= 5030.0)
        t2 = t0 + timedelta(seconds=10)
        strat.on_realtime_5s_bar(t2, 5025.0, 5031.0, 5024.0, 5028.0, self.csv_path)
        self.assertTrue(strat.pos["tp2_hit"])
        # SL moved to +0.75 pt = 5000.75
        self.assertEqual(strat.pos["sl"], 5000.75)

    def test_realtime_time_stop(self):
        strat = RealtimeShadowStrategy(self.scfg, self.hub_cfg)
        t0 = datetime(2026, 12, 10, 10, 0, tzinfo=ET)
        strat.arm_setup(t0, "S1_BOX", 1, 10.0, 5000.0, prio=2, csv_path=self.csv_path)
        strat.on_realtime_5s_bar(t0, 5000.0, 5001.0, 4999.0, 5000.0, self.csv_path)

        # 36 hours later
        t_late = t0 + timedelta(hours=36, seconds=5)
        strat.on_realtime_5s_bar(t_late, 5005.0, 5006.0, 5004.0, 5005.0, self.csv_path)
        self.assertIsNone(strat.pos)

    def test_zero_reset_persistence(self):
        # Create a mock shadow_state.json with V13.0 holding an active position and unmanaged strategy
        state_file = Path(self.tmpdir) / "shadow_state.json"
        mock_data = {
            "V13.0_OFFICIAL": {
                "id": "V13.0_OFFICIAL",
                "init_eq": 30000.0,
                "eq": 29998.76,
                "day_start_eq": 30000.0,
                "peak": 30000.0,
                "max_dd": 0.0,
                "pos": {
                    "sub": "S1_BOX",
                    "side": -1,
                    "prio": 2,
                    "et": "2026-12-09T10:00:00-05:00",
                    "entry": 7268.75,
                    "init": 2,
                    "rem": 2,
                    "r": 25.5,
                    "pnl": -1.24,
                    "sl": 7294.25,
                    "tp1": 7230.5,
                    "tp2": 7197.25,
                    "tp3": 7166.75,
                    "tp1_hit": False,
                    "tp2_hit": False,
                    "be_hit": False
                }
            },
            "LEGACY_V14": {
                "id": "LEGACY_V14",
                "eq": 30123.45
            }
        }
        state_file.write_text(json.dumps(mock_data), encoding="utf-8")

        # Load hub config pointing to this file
        cfg_path = Path(self.tmpdir) / "hub_config.json"
        cfg_content = {
            "hub_name": "TEST",
            "ibkr": {
                "host": "127.0.0.1", "port": 4004, "client_id": 140, "account_id": "DUR340589",
                "timezone": "America/New_York", "micro_symbol": "MES", "std_symbol": "ES",
                "exchange": "CME", "currency": "USD", "roll_days_before_expiry": 5
            },
            "shadow_hub": {
                "initial_virtual_equity": 30000.0,
                "entry_slip_pts": 0.25,
                "exit_slip_pts": 0.25,
                "max_mes_equiv_lots": 60,
                "shadow_state_file": str(state_file),
                "shadow_trades_csv": str(Path(self.tmpdir) / "trades.csv"),
                "leaderboard_json": str(Path(self.tmpdir) / "lb.json"),
                "strategies": [
                    {"id": "V13.0_OFFICIAL", "type": "V13_1H", "risk_pct": 0.01}
                ]
            }
        }
        cfg_path.write_text(json.dumps(cfg_content), encoding="utf-8")

        hub = V17RealtimeShadowHub(str(cfg_path))
        v13 = next(s for s in hub.shadows if s.id == "V13.0_OFFICIAL")
        self.assertIsNotNone(v13.pos)
        self.assertEqual(v13.pos["entry"], 7268.75)
        self.assertEqual(v13.pos["side"], -1)

        # Save state and ensure LEGACY_V14 is NOT wiped out
        hub._save_state()
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertIn("LEGACY_V14", saved)
        self.assertEqual(saved["LEGACY_V14"]["eq"], 30123.45)
        self.assertEqual(saved["V13.0_OFFICIAL"]["pos"]["entry"], 7268.75)


class TestCmeMaintenance(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        cfg_path = Path(self.tmpdir) / "hub_config.json"
        cfg_content = {
            "hub_name": "TEST",
            "ibkr": {
                "host": "127.0.0.1", "port": 4004, "client_id": 140, "account_id": "DUR340589",
                "timezone": "America/New_York", "micro_symbol": "MES", "std_symbol": "ES",
                "exchange": "CME", "currency": "USD", "roll_days_before_expiry": 5
            },
            "shadow_hub": {
                "initial_virtual_equity": 30000.0,
                "shadow_state_file": str(Path(self.tmpdir) / "state.json"),
                "shadow_trades_csv": str(Path(self.tmpdir) / "trades.csv"),
                "leaderboard_json": str(Path(self.tmpdir) / "lb.json"),
                "strategies": []
            }
        }
        cfg_path.write_text(json.dumps(cfg_content), encoding="utf-8")
        self.hub = V17RealtimeShadowHub(str(cfg_path))

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_cme_daily_maintenance_weekday(self):
        # 2026-12-14 is a Monday
        mon_1659 = datetime(2026, 12, 14, 16, 59, tzinfo=ET)
        maint, _ = self.hub.is_cme_maintenance(mon_1659)
        self.assertFalse(maint)

        mon_1700 = datetime(2026, 12, 14, 17, 0, tzinfo=ET)
        maint, reason = self.hub.is_cme_maintenance(mon_1700)
        self.assertTrue(maint)
        self.assertIn("例行結算維護", reason)

        mon_1745 = datetime(2026, 12, 14, 17, 45, tzinfo=ET)
        maint, _ = self.hub.is_cme_maintenance(mon_1745)
        self.assertTrue(maint)

        mon_1800 = datetime(2026, 12, 14, 18, 0, tzinfo=ET)
        maint, _ = self.hub.is_cme_maintenance(mon_1800)
        self.assertFalse(maint)

    def test_cme_weekend_maintenance(self):
        # 2026-12-18 is Friday
        fri_1659 = datetime(2026, 12, 18, 16, 59, tzinfo=ET)
        maint, _ = self.hub.is_cme_maintenance(fri_1659)
        self.assertFalse(maint)

        fri_1700 = datetime(2026, 12, 18, 17, 0, tzinfo=ET)
        maint, reason = self.hub.is_cme_maintenance(fri_1700)
        self.assertTrue(maint)
        self.assertIn("週末休市", reason)

        # 2026-12-19 is Saturday
        sat_1200 = datetime(2026, 12, 19, 12, 0, tzinfo=ET)
        maint, reason = self.hub.is_cme_maintenance(sat_1200)
        self.assertTrue(maint)
        self.assertIn("週末休市", reason)

        # 2026-12-20 is Sunday
        sun_1759 = datetime(2026, 12, 20, 17, 59, tzinfo=ET)
        maint, _ = self.hub.is_cme_maintenance(sun_1759)
        self.assertTrue(maint)

        sun_1800 = datetime(2026, 12, 20, 18, 0, tzinfo=ET)
        maint, _ = self.hub.is_cme_maintenance(sun_1800)
        self.assertFalse(maint)


if __name__ == "__main__":
    unittest.main()
