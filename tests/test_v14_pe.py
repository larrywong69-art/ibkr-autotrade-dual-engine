import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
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

from v14_autotrade.v14_hub_live_and_shadow_v4 import V14LiveShadowHub


class TestV14ProgressiveExposure(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        cfg_path = Path(__file__).resolve().parent.parent / "v14_autotrade" / "v14_hub_config_v4.json"
        self.cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.cfg["log_file"] = str(self.tmp_path / "v14_hub.log")
        self.cfg["live_v14_0_o"]["state_file"] = str(self.tmp_path / "v14_0_o_state.json")
        self.cfg["live_v14_0_o"]["trade_log_csv"] = str(self.tmp_path / "v14_0_o_live_trades.csv")
        self.cfg["shadow_hub"]["shadow_state_file"] = str(self.tmp_path / "shadow_state.json")
        self.cfg["shadow_hub"]["shadow_trades_csv"] = str(self.tmp_path / "shadow_all_trades.csv")
        self.cfg["shadow_hub"]["leaderboard_json"] = str(self.tmp_path / "shadow_leaderboard.json")

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_config_port_and_pe_defaults(self):
        self.assertEqual(self.cfg["ibkr"]["port"], 4004)
        self.assertEqual(self.cfg["version"], "14.0-O-v4-PE")
        self.assertTrue(self.cfg["live_v14_0_o"]["progressive_exposure"]["enabled"])

    def test_seamless_v3_state_migration(self):
        v3_state = {
            "init_equity": 130000.0,
            "peak_equity": 131600.0,
            "max_dd": 0.016,
            "wins": 1,
            "losses": 4,
        }
        Path(self.cfg["live_v14_0_o"]["state_file"]).write_text(json.dumps(v3_state), encoding="utf-8")
        hub = V14LiveShadowHub(self.cfg)
        self.assertEqual(hub.state["pe_tier"], 2)
        self.assertEqual(hub.state["consec_global_loss"], 0)
        self.assertEqual(hub._pe_tier_label(), "FULL (1.00x)")

    def test_pe_downgrade_and_upgrade_tiers(self):
        hub = V14LiveShadowHub(self.cfg)
        hub._save_state = MagicMock()

        # 1st loss with small DD keeps Tier 2
        hub._update_pe_on_close(-100.0, 0.005)
        self.assertEqual(hub.state["consec_global_loss"], 1)
        self.assertEqual(hub.state["pe_tier"], 2)

        # 2nd consecutive loss triggers PROBE (0.35x)
        hub._update_pe_on_close(-120.0, 0.012)
        self.assertEqual(hub.state["consec_global_loss"], 2)
        self.assertEqual(hub.state["pe_tier"], 0)
        self.assertAlmostEqual(hub._compute_effective_risk_mult(0.012, persist_downgrade=False), 0.35)

        # Win while DD >= 1.0% upgrades 0 -> 1 (VERIFY 0.65x)
        hub._update_pe_on_close(150.0, 0.011)
        self.assertEqual(hub.state["consec_global_loss"], 0)
        self.assertEqual(hub.state["pe_tier"], 1)
        self.assertAlmostEqual(hub._compute_effective_risk_mult(0.011, persist_downgrade=False), 0.65)

        # Next win upgrades 1 -> 2 (FULL 1.00x)
        hub._update_pe_on_close(150.0, 0.011)
        self.assertEqual(hub.state["pe_tier"], 2)
        self.assertAlmostEqual(hub._compute_effective_risk_mult(0.011, persist_downgrade=False), 1.00)

        # DD >= 2.5% auto-downgrades Tier 2 -> 0 on sizing check
        self.assertAlmostEqual(hub._compute_effective_risk_mult(0.026, persist_downgrade=True), 0.35)
        self.assertEqual(hub.state["pe_tier"], 0)

        # Win with DD < 1.0% restores Tier 2 immediately
        hub._update_pe_on_close(200.0, 0.005)
        self.assertEqual(hub.state["pe_tier"], 2)

        # Effective mult respects min(pe_mult, dd_thr):
        # at DD=9% (>=2.5% probe trigger -> 0.35x, dd_thr=0.50 -> 0.35);
        # at DD=13% (>=12% dd_throttle_2 -> 0.25x < 0.35x -> 0.25)
        self.assertAlmostEqual(hub._compute_effective_risk_mult(0.09, persist_downgrade=False), 0.35)
        self.assertAlmostEqual(hub._compute_effective_risk_mult(0.13, persist_downgrade=False), 0.25)


if __name__ == "__main__":
    unittest.main()
