#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
import json
from pathlib import Path
import pandas as pd

THIS_DIR = Path(__file__).resolve().parent
PROJECT_DIR = THIS_DIR.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from tools.backtest_engine_a_standalone import run_engine_a_backtest

def test_variant(name: str, overrides: dict):
    with open("new_strategy_staging/VM 運行版/v16_0_dual_config.json") as f:
        cfg = json.load(f)
    for k, v in overrides.items():
        cfg["engine_a_v1525"][k] = v
    tmp_path = f"/tmp/test_ea_{name}.json"
    with open(tmp_path, "w") as f:
        json.dump(cfg, f)
    res = run_engine_a_backtest(config_path=tmp_path)
    trades = pd.DataFrame(res["trades"])
    print(f"\n==================== {name} ====================")
    print(f"Total trades: {len(trades)}")
    if len(trades) == 0:
        return
    wins = trades[trades["pnl"] > 0]
    losses = trades[trades["pnl"] < 0]
    be = trades[trades["pnl"] == 0]
    win_rate = len(wins) / len(trades) * 100
    gp = wins["pnl"].sum()
    gl = abs(losses["pnl"].sum())
    pf = gp / gl if gl > 0 else 999.0
    net_pnl = trades["pnl"].sum()
    
    # max drawdown
    eq_curve = [res["initial_equity"]]
    for p in trades["pnl"]:
        eq_curve.append(eq_curve[-1] + p)
    eq_s = pd.Series(eq_curve)
    peak = eq_s.cummax()
    mdd = ((peak - eq_s) / peak).max() * 100

    print(f"Win Rate:      {win_rate:.1f}% ({len(wins)}W / {len(losses)}L / {len(be)}BE)")
    print(f"Profit Factor: {pf:.2f}")
    print(f"Net PnL:       ${net_pnl:,.2f}")
    print(f"Final Equity:  ${res['final_equity']:,.2f}")
    print(f"Max Drawdown:  {mdd:.1f}%")

if __name__ == "__main__":
    # Baseline
    test_variant("BASELINE (Current Live)", {})
    # Variant 1: Asian hours only [22, 23, 0, 1]
    test_variant("Asian Hours Only [22, 23, 0, 1]", {"active_hours_et": [22, 23, 0, 1]})
    # Variant 2: Asian hours [22, 23, 0, 1] + slightly deeper extension 2.0 ATR
    test_variant("Asian Hours [22, 23, 0, 1] + 2.0 ATR Extension", {"active_hours_et": [22, 23, 0, 1], "ema20_ext_atr": 2.0})
    for hrs in [[22, 23, 0, 1], [22, 23, 0], [0, 1], [22, 23, 0, 1, 2]]:
        test_variant(f"Hours {hrs}", {"active_hours_et": hrs})
