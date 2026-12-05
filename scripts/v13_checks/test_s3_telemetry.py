#!/usr/bin/env python3
"""Dry-run S3 telemetry: build cache from cached 1H bars exactly as the patched
sync block does, call _build_live_telemetry, cross-check the S3 trigger against
the v13 module's evaluate_v13_0_signals on the same bar. No orders, no Gateway."""
import os, sys, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["STRATEGY_VERSION"] = "v13"
import pandas as pd
import live_ibkr_dual_engine as eng_mod
from strategies.defense_champion_v13_0.v13_0_official_live import evaluate_v13_0_signals

E = eng_mod.LiveIBKRDualEngine()
print("engine:", E.strategy_version, "| v13_mes:", type(E.engine_v13_mes).__name__, flush=True)
df = pd.read_csv("data/ibkr_cache/ES_1h.csv", parse_dates=["datetime"])
df = df.set_index("datetime").sort_index()
df = df[df["volume"] > 1]
tail = df.iloc[-500:].copy()
print(f"bars: {len(tail)}, range {tail.index[0]} -> {tail.index[-1]}", flush=True)
eng = E.engine_v13_mes

n_checked = 0
n_s3_tele = 0
n_s3_mod = 0
mismatch = []
s3_examples = []
for i in range(30, len(tail) - 1):
    sig, pending = eng.evaluate_bar(i, tail, current_equity=1_025_250.73, peak_equity=1_025_250.73)
    eng.pending_limit_order = None
    # --- replicate the patched sync block (exact column reads) ---
    idx = i
    bar = eng._build_bar_1h(tail, idx)
    E.latest_telemetry_mes = {
        "market_price": float(tail["close"].iloc[idx]),
        "atr_1h": float(tail["atr14"].iloc[idx]) if "atr14" in tail.columns else 15.0,
        "adx_1h": float(tail["adx14"].iloc[idx]),
        "rsi2_1h": float(tail["rsi2_prev"].iloc[idx]),
        "box_16h_high": float(tail["box_high_16"].iloc[idx]) if "box_high_16" in tail.columns else float(tail["close"].iloc[idx]),
        "box_16h_low": float(tail["box_low_16"].iloc[idx]) if "box_low_16" in tail.columns else float(tail["close"].iloc[idx]),
        "adx14_prev": float(tail["adx14"].iloc[idx - 1]),
        "pdi14": float(tail["pdi14"].iloc[idx]),
        "mdi14": float(tail["mdi14"].iloc[idx]),
        "ema20_1h": float(tail["ema20"].iloc[idx]),
        "bar_1h_open": float(tail["open"].iloc[idx]),
        "bar_1h_high": float(tail["high"].iloc[idx]),
        "bar_1h_low": float(tail["low"].iloc[idx]),
        "bar_1h_close": float(tail["close"].iloc[idx]),
        # bull_1d: use the bar dict itself (ground truth of what evaluate used);
        # the live engine sets close_4h/ema50_4h from macro before evaluate_bar,
        # so the live sync block reads the same source the bar dict used.
        "bull_1d_ema50": bool(bar["bull_1d_ema50"]),
    }
    E.latest_telemetry_mes["bar_1h_et_hour"] = int(bar["et_hour"])
    E.latest_telemetry_mes["bar_1h_is_asia"] = bool(bar["is_asia"])
    E.price_mes = float(tail["close"].iloc[idx])
    tele = E._build_live_telemetry()
    s3 = tele["s3_exhaustion"]
    assert "s3_exhaustion" in tele and s3["name"].startswith("S3-F"), "s3 key missing"
    # cross-check vs module evaluate on the same bar dict
    sigs = evaluate_v13_0_signals(bar, eng.raw_cfg)
    mod_s3 = dict(sigs).get("S3_HIGH_ADX_EXHAUSTION")
    tele_s3 = s3["trigger_direction"]
    n_checked += 1
    if tele_s3:
        n_s3_tele += 1
    if mod_s3:
        n_s3_mod += 1
    if (mod_s3 is None) != (tele_s3 is None) or (mod_s3 and mod_s3 != tele_s3):
        mismatch.append((str(tail.index[idx]), "module:", mod_s3, "telemetry:", tele_s3,
                         "adx:", round(float(bar["adx14"]), 2), "et:", bar["et_hour"], "asia:", bar["is_asia"]))
    if tele_s3 and len(s3_examples) < 3:
        s3_examples.append((str(tail.index[idx]), tele_s3, json.dumps(s3, ensure_ascii=False)))

print(f"checked {n_checked} bars | S3 triggered: telemetry={n_s3_tele} module={n_s3_mod} | mismatches={len(mismatch)}")
for m in mismatch[:5]:
    print("  MISMATCH:", m)
for ex in s3_examples:
    print("  S3 EXAMPLE bar:", ex[0], "dir:", ex[1])
    print("   ", ex[2][:800])
# last bar full dump
tele = E._build_live_telemetry()
print("LAST BAR s3_exhaustion:")
print(json.dumps(tele["s3_exhaustion"], ensure_ascii=False, indent=2))
print("s1 ready:", tele["s1_box"]["ready"], "| s2 ready:", tele["s2_panic"]["ready"])
print("S3 TELEMETRY DRY-RUN DONE")
