#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from backtest.ibkr_history_downloader import audit_cache_integrity
from backtest.backtest_engine import (
    _determine_integer_lots,
    _simulate_trade_exit_intraday,
)


class TestBacktestAndAuditFixes(unittest.TestCase):
    def test_audit_rejects_zero_wick_synthetic_5m(self):
        idx = pd.date_range("2025-01-02 09:00", periods=100, freq="5min")
        opens = np.full(100, 6000.0)
        closes = np.where(np.arange(100) % 2 == 0, 6001.0, 5999.5)
        df = pd.DataFrame({
            "open": opens,
            "high": np.maximum(opens, closes),
            "low": np.minimum(opens, closes),
            "close": closes,
            "volume": np.arange(100, 200),
        }, index=idx)
        ok, msg = audit_cache_integrity(df, "5m")
        self.assertFalse(ok)
        self.assertIn("零上下影線", msg)

    def test_audit_rejects_flat_rth_eth_synthetic_1h(self):
        idx = pd.date_range("2024-01-01 00:00", periods=600, freq="1h")
        df = pd.DataFrame({
            "open": np.full(600, 5000.0),
            "high": np.full(600, 5005.0),
            "low": np.full(600, 4995.0),
            "close": np.full(600, 5002.0),
            "volume": np.linspace(50000, 51000, 600).astype(int),
        }, index=idx)
        ok, msg = audit_cache_integrity(df, "1h")
        self.assertFalse(ok)
        self.assertIn("RTH/ETH", msg)

    def test_intraday_replay_handles_weekend_gap_and_price_mismatch_guard(self):
        # Friday 16:00 close -> Sunday 18:00 open (50 hours = 180,000s > 7200s), with 72h hold
        idx = pd.date_range("2025-01-12 18:00", periods=20, freq="1min")
        ts_sec = pd.DatetimeIndex(idx).as_unit("s").asi8
        opens = np.full(20, 6000.0)
        highs = np.full(20, 6002.0)
        lows = np.full(20, 5999.0)
        closes = np.full(20, 6001.0)
        lows[3] = 6005.0
        highs[3] = 6020.0
        micro = {
            "tf": "1m",
            "ts_sec": ts_sec,
            "opens": opens,
            "highs": highs,
            "lows": lows,
            "closes": closes,
            "bar_count": 20,
            "start_ts_sec": int(ts_sec[0]) - 200000,
            "end_ts_sec": int(ts_sec[-1]),
        }
        sig_close_sec = int(pd.Timestamp("2025-01-10 16:00").as_unit("s").value // 10**9)
        h1_ts = np.array([sig_close_sec - 3600, sig_close_sec, int(ts_sec[-1])], dtype=np.int64)

        res = _simulate_trade_exit_intraday(
            sig_close_sec=sig_close_sec,
            h1_timestamps_sec=h1_ts,
            h1_i=0,
            h1_n=3,
            micro=micro,
            direction="LONG",
            entry_price=6000.0,
            sl_price=5990.0,
            tp1_price=6010.0,
            tp2_price=6015.0,
            runner_target=6025.0,
            total_lots=2,
            split_lots=(1, 1, 0),
            max_hold_bars=72,
        )
        self.assertIsNotNone(res)
        self.assertIn("TP1/TP2", res[2])

        # Price mismatch guard (> 0.5% divergence -> returns None safely)
        res_mismatch = _simulate_trade_exit_intraday(
            sig_close_sec=sig_close_sec,
            h1_timestamps_sec=h1_ts,
            h1_i=0,
            h1_n=3,
            micro=micro,
            direction="LONG",
            entry_price=5800.0,
            sl_price=5790.0,
            tp1_price=5810.0,
            tp2_price=5815.0,
            runner_target=5825.0,
            total_lots=2,
            split_lots=(1, 1, 0),
        )
        self.assertIsNone(res_mismatch)

    def test_determine_integer_lots_respects_small_cap_and_point_multiplier(self):
        qty_cap, _ = _determine_integer_lots(
            equity=200000.0,
            variant="v14.0",
            rule_type="S1_BOX_REV",
            direction="LONG",
            session_name="美盤",
            margin_per_contract=2400.0,
            max_contracts_cap=5,
            point_multiplier=5.0,
        )
        self.assertEqual(qty_cap, 5)

        qty_es, _ = _determine_integer_lots(
            equity=100000.0,
            variant="v13.0",
            rule_type="S1_BOX",
            direction="LONG",
            session_name="美盤",
            margin_per_contract=24000.0,
            max_contracts_cap=60,
            point_multiplier=50.0,
        )
        qty_mnq, _ = _determine_integer_lots(
            equity=100000.0,
            variant="v13.0",
            rule_type="S1_BOX",
            direction="LONG",
            session_name="美盤",
            margin_per_contract=2000.0,
            max_contracts_cap=60,
            point_multiplier=2.0,
        )
        self.assertLess(qty_es, qty_mnq)

    def test_backtest_lab_html_preserves_all_controls_and_new_ux(self):
        html_path = PROJECT_DIR / "backtest" / "backtest_lab.html"
        content = html_path.read_text(encoding="utf-8")
        for token in (
            "runBacktest()",
            "openAddStrategyModal()",
            "restoreBuiltinStrategies()",
            "switchMainTab(",
            "toggleKpiColumns()",
            "loadCrossValidation()",
            "sticky-run-bar",
            "adv-collapse",
        ):
            self.assertIn(token, content)


if __name__ == "__main__":
    unittest.main()
