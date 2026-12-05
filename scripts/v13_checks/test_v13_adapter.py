#!/usr/bin/env python3
"""Dry-run tests for StrategyEngineV13 — read-only, no orders, no Gateway connection."""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pandas as pd
import numpy as np

from strategies.defense_champion_v13_0.strategy import StrategyEngineV13
from strategies.defense_champion_v13_0.v13_0_official_live import (
    evaluate_v13_0_signals, decide_scheduler_action, build_v13_0_trade_plan,
)

CFG = os.path.join("strategies", "defense_champion_v13_0", "v13_0_official_config.json")
eng = StrategyEngineV13(CFG, symbol="MES")
eng_mnq = StrategyEngineV13(CFG, symbol="MNQ")
print("is_enabled(MES):", eng.is_enabled)
print("is_enabled(MNQ):", eng_mnq.is_enabled)
print("is_enabled(ES):", StrategyEngineV13(CFG, symbol="ES").is_enabled)
print("priority_order:", eng.priority_order)
print("risk_pct_by_subsystem:", eng.risk_pct_by_subsystem)
print("tranches(1):", eng.calculate_tranches(1))
print("tranches(7):", eng.calculate_tranches(7))
print("tranches(60):", eng.calculate_tranches(60))
print("route(9):", eng.route_contracts(9))
print("route(10):", eng.route_contracts(10))
print("route(25):", eng.route_contracts(25))
print("route(60):", eng.route_contracts(60))
print("throttle(1.00M/1.00M):", eng.get_throttle_mult(1_000_000, 1_000_000))
print("throttle(0.90M/1.00M):", eng.get_throttle_mult(900_000, 1_000_000))
print("throttle(0.85M/1.00M):", eng.get_throttle_mult(850_000, 1_000_000))
t0 = datetime(2026, 12, 1, 10, 0, 0)
print("time_exit 35h:", eng.is_time_exit_due(t0, t0 + timedelta(hours=35)))
print("time_exit 37h:", eng.is_time_exit_due(t0, t0 + timedelta(hours=37)))
print("sizing S1 eq=1.025M sl=12pts:", eng.determine_sizing(1_025_250, 7000.0, 12.0, peak_equity=1_025_250, subsystem_id="S1_V11_1_BOX"))
print("sizing S2 eq=1.025M sl=15pts:", eng.determine_sizing(1_025_250, 7000.0, 15.0, peak_equity=1_025_250, subsystem_id="S2_S2_1_PANIC"))
print("sizing S1 eq=1.025M sl=12pts via plan:", build_v13_0_trade_plan("S1_V11_1_BOX", "LONG", 7000.0, 10.0, 1_025_250, 1_025_250, True, eng.raw_cfg)["total_micro_lots"])

# --- scheduler decisions (pure function, dict return) ---
print("sched S1->S2:", decide_scheduler_action([("S2_S2_1_PANIC", "LONG")], "S1_V11_1_BOX", cfg=eng.raw_cfg)["action"])
print("sched S2->S1:", decide_scheduler_action([("S1_V11_1_BOX", "LONG")], "S2_S2_1_PANIC", cfg=eng.raw_cfg)["action"])
print("sched S1->S3:", decide_scheduler_action([("S3_HIGH_ADX_EXHAUSTION", "SHORT")], "S1_V11_1_BOX", cfg=eng.raw_cfg)["action"])
print("sched S2->S3:", decide_scheduler_action([("S3_HIGH_ADX_EXHAUSTION", "SHORT")], "S2_S2_1_PANIC", cfg=eng.raw_cfg)["action"])
print("sched none->S1:", decide_scheduler_action([("S1_V11_1_BOX", "LONG")], None, cfg=eng.raw_cfg)["action"])
print("sched empty:", decide_scheduler_action([], "S1_V11_1_BOX", cfg=eng.raw_cfg)["action"])


# --- dry run on real 1H bars (ES_1h.csv, MES proxy; same index) ---
df = pd.read_csv("data/ibkr_cache/ES_1h.csv", parse_dates=["datetime"])
df = df.set_index("datetime").sort_index()
df = df[df["volume"] > 1]  # drop the 1-volume stub bar
print(f"bars: {len(df)}, range {df.index[0]} -> {df.index[-1]}")
tail = df.iloc[-500:].copy()
n_sig = 0
first_sigs = []
pending_fill_test = None
for i in range(16, len(tail)):
    sig, pending = eng.evaluate_bar(i, tail, current_equity=1_025_250.73, peak_equity=1_025_250.73)
    if sig is not None:
        n_sig += 1
        if len(first_sigs) < 5:
            first_sigs.append((
                str(tail.index[i]), getattr(sig, "rule_code", "?"),
                getattr(sig, "subsystem", "?"), sig.direction.name,
                round(sig.entry_price, 2), sig.contracts,
                getattr(sig, "routed_contracts", None),
                getattr(sig, "sl_dist", None),
                getattr(sig, "split_lots", None),
                getattr(sig, "timeout_seconds", None),
            ))
        # pending-limit fill check: re-evaluate the SAME bar (engine dedup path);
        # expiry_bars=1 means the order only lives for its creation bar.
        if pending_fill_test is None and pending is not None:
            sig2, pend2 = eng.evaluate_bar(i, tail, current_equity=1_025_250.73, peak_equity=1_025_250.73)
            pending_fill_test = (
                "FILLED_SAME_BAR" if sig2 is not None else "NOT_FILLED",
                str(tail.index[i]),
                round(float(tail["low"].iloc[i]), 2),
                round(float(tail["high"].iloc[i]), 2),
                round(pending.limit_price, 2),
                "pending_cleared" if eng.pending_limit_order is None else "pending_kept",
            )
        eng.pending_limit_order = None  # reset so each bar is evaluated fresh
print(f"signals in last 500 1H bars: {n_sig}")
for s in first_sigs:
    print("  sig:", s)
print("pending-limit same-bar check (result, bar, low, high, limit, pending):", pending_fill_test)

# --- MTF-style call: df_1h passed as kwarg ---
sig_m, _ = eng.evaluate_bar(len(tail) - 2, tail, 1_025_250.73, 0.5, df_1h=tail, consecutive_losses=0, peak_equity=1_025_250.73)
print("MTF kwarg call ok:", sig_m is None or getattr(sig_m, "rule_code", None))
eng.pending_limit_order = None

# --- 5M-frame path: synthetic 5M bars resampled to 1H ---
rng = pd.date_range("2026-11-10 00:00", periods=400, freq="5min", tz="UTC")
np.random.seed(7)
walk = np.cumsum(np.random.randn(400) * 2.0) + 7500.0
df5 = pd.DataFrame({
    "open": walk,
    "high": walk + np.abs(np.random.randn(400)) * 1.5,
    "low": walk - np.abs(np.random.randn(400)) * 1.5,
    "close": walk + np.random.randn(400),
    "volume": 1000,
}, index=rng)
frame_1h, idx_1h = eng._resolve_1h_frame(df5, None, len(df5) - 2)
print("5M->1H resample: frame len", None if frame_1h is None else len(frame_1h), "idx", idx_1h)
sig5, _ = eng.evaluate_bar(len(df5) - 2, df5, current_equity=1_025_250.73, peak_equity=1_025_250.73)
print("5M-frame evaluate_bar ok:", sig5 is None or getattr(sig5, "rule_code", None))
print("ADAPTER DRY-RUN DONE")
