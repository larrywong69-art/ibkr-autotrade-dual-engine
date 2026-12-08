# AutoTrade Quant Platform Overhaul — Concepts Brief

* **Author:** Antigravity Coordinator (User: Larry Wong)
* **Date:** 2026-12-08

## Overview
This brief defines the architectural and data-integrity overhaul for the AutoTrade quantitative backtesting platform (`backtest_engine.py`, `download_es_1m.py`, `ibkr_history_downloader.py`, `strategy_factory.py`, `server.py`, and `backtest_lab.html`). The goal is to establish an honest 2-year real 1-minute (`1m`) out-of-sample blind test cross-validated against the prior 8-year backtest, resolve latent system bugs through a 3-round adversarial sandbox audit, and streamline `backtest_lab.html` usability without removing any existing functionality.

## Critical Baseline Findings (Empirical Audit)
1. **`ES_1m.csv` Dual-Contract Roll-Week Ping-Pong Corruption**: `22,359` single-minute bars across 8 roll months (`2024-12` through `2026-09`) oscillate by `±28 to ±108` points minute-by-minute because `download_es_1m.py` merged 10-day overlapping contract windows with `apply_panama=False` on `step % 5 == 0` and `keep="last"`, plus partial `apply_panama=True` shifts on trailing chunks (`2026-03-17..20`, `2026-06-15..17`).
2. **`ES_5m.csv` 100% Zero-Wick Synthetic Interpolation**: All `692,868` bars in `ES_5m.csv` satisfy `high == max(open, close)` and `low == min(open, close)` (`100.00%` zero-wick ratio), interpolated from `ES_1h.csv`.
3. **`ES_1h.csv` Pre-2024-11-17 Synthetic Hourly Distribution**: From `2016-11-14` to `2024-11-15` (`46,345` bars), `ES_1h.csv` has an `RTH/ETH` hourly volume ratio of `0.99x–1.00x` (uniformly distributed from 1D bars with noise), whereas real IBKR 1H data from `2024-11-17` onward has `RTH/ETH = 9.93x–11.21x`. `audit_cache_integrity()` currently passes both files as real IBKR data.
4. **Engine Logic & Timezone Defects in `backtest_engine.py`**:
   - `_simulate_trade_exit_intraday()` rejects any `1m` replay when `m_ts[start_k] - sig_close_sec > 7200`, causing Friday 16:00 ET trades (49h weekend gap) to silently fall back from `1m` to synthetic `5m` / `1H`.
   - `_simulate_trade_exit_intraday()` compares raw `1m` prices against `1H`-derived `entry_price/sl/tp` with no divergence guard.
   - `_determine_integer_lots()` hardcodes `pt_val = 5.0` (ignoring `MNQ`/`ES`/`NQ`) and ignores `max_contracts_cap <= 12` (`max_contracts_cap if max_contracts_cap > 12 else 60`).
   - `entry_ts.timestamp()` and `cme_roll_dates_ts` use local OS timezone (`UTC+8`), while `timestamps_sec` uses `UTC`-naive `asi8` (8-hour mismatch).

> Note: The external `egm-synthesizer` subagent returned `UNAVAILABLE (503)` on `gemini-4-hydrogen-high` during dispatch; this brief and the subsequent 3-round adversarial sandbox are executed directly by the coordinator with full empirical verification.

## Goals vs. Non-Goals
* **In-Scope Goals**:
  * Back up and clean `ES_1m.csv` of roll-week interleaving/shifts; fix `download_es_1m.py` and upgrade `audit_cache_integrity()`.
  * Fix all identified `backtest_engine.py`, `strategy_factory.py`, and `server.py` bugs via 3-round adversarial sandbox + regression tests.
  * Run a pure `1m`-derived (zero-mismatch, Panama-adjusted and unadjusted) 2-year blind test (`2024-09-15 ~ 2026-12-07`) cross-validated against the prior 8-year (`2016-11-14 ~ 2024-09-14`) backtest for `v14.0`, `v13.0`, `v12.1`, `v11.1`.
  * Static consistency/risk scan of `live_ibkr_dual_engine.py` (report findings only; do not alter live execution behavior without user approval).
  * Optimize `backtest_lab.html` UX (collapsible sidebar panels, sticky Run button, tabbed main analytics + 1m vs 8y comparison view + Show All mode) while preserving 100% of existing features.
* **Out-of-Scope Non-Goals**:
  * Live IBKR Gateway connection (`127.0.0.1:4002` is offline).
  * Modifying `live_ibkr_dual_engine.py` risk/order-routing logic without prior user sign-off.
  * Altering `web/dashboard.html` or `web/mobile.html`.

## Alternatives Weighed
* **Re-download 1m/5m from IB Gateway**: Rejected because Port 4002 is offline and IBKR `includeExpired=True` caps 1m history at ~2 years.
* **Skip cleaning `ES_1m.csv` and exclude roll weeks**: Rejected because roll-week ping-ponging corrupts indicators and `backtest_lab.html` interactive runs.

## Key Decisions & Staging
1. Clean `ES_1m.csv` offline (preserving `ES_1m.csv.bak`), aligned to real `ES_1h.csv` (`>= 2024-11-17`), and provide Panama back-adjustment in the blind-test pipeline.
2. Execute 3-round adversarial sandbox across data, engine, and web/server layers, backed by `unittest` regression tests.
3. Deliver `backtest_lab.html` ergonomic overhaul with full backward compatibility.
