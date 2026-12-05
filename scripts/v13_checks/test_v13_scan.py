#!/usr/bin/env python3
"""Wider signal scan + bar-dict diagnostics for StrategyEngineV13."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pandas as pd

from strategies.defense_champion_v13_0.strategy import StrategyEngineV13

CFG = os.path.join("strategies", "defense_champion_v13_0", "v13_0_official_config.json")
eng = StrategyEngineV13(CFG, symbol="MES")

df = pd.read_csv("data/ibkr_cache/ES_1h.csv", parse_dates=["datetime"])
df = df.set_index("datetime").sort_index()
df = df[df["volume"] > 1]

# diagnostic: last 5 bars' indicator values
for i in range(len(df) - 5, len(df)):
    bar = eng._build_bar_1h(df, i)
    print("bar", str(df.index[i]), "close", round(bar["close"], 2),
          "atr14", round(bar["atr14"], 2), "adx14", round(bar["adx14"], 2),
          "adx14_prev", round(bar["adx14_prev"], 2),
          "rsi2_prev", round(bar["rsi2_prev"], 2),
          "bull_1d", bar["bull_1d_ema50"],
          "box_w_atr", round((bar["box_high_16"] - bar["box_low_16"]) / bar["atr14"], 2),
          "et_hour", bar["et_hour"], "is_asia", bar["is_asia"])

# wider scan: last 5000 bars (~7 months)
tail = df.iloc[-5000:].copy()
from collections import Counter
counts = Counter()
examples = {}
for i in range(16, len(tail)):
    sig, pending = eng.evaluate_bar(i, tail, current_equity=1_025_250.73, peak_equity=1_025_250.73)
    if sig is not None:
        sub = getattr(sig, "subsystem", "?")
        counts[sub] += 1
        if sub not in examples:
            examples[sub] = (str(tail.index[i]), sig.direction.name, round(sig.entry_price, 2), sig.contracts, getattr(sig, "routed_contracts", None))
    eng.pending_limit_order = None
print("signals in last 5000 1H bars:", dict(counts), "total:", sum(counts.values()))
for k, v in examples.items():
    print("  example", k, v)
print("SCAN DONE")
