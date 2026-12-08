#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
1m 真實微結構樣本外盲測 vs 前 8 年回測可信度交叉對比腳本
- Window A (Prior 8Y): 2016-11-14 ~ 2024-09-14 (ES_1h 歷史區段)
- Window B1 (Real 1m Unadjusted): 2024-09-15 ~ 2026-12-07 (由清洗後 ES_1m.csv 同源重採樣 1H/4H/1D + 1m 逐分撮合)
- Window B2 (Real 1m Panama-Adjusted): 2024-09-15 ~ 2026-12-07 (消除 8 次換月價差斷層後之同源 1H + 1m 逐分撮合)
"""

import json
import os
import sys
from datetime import datetime
from typing import Any, Dict, List

import numpy as np
import pandas as pd

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(THIS_DIR)
if THIS_DIR not in sys.path:
    sys.path.insert(0, THIS_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from backtest.backtest_engine import (
    _add_indicators,
    _add_multi_timeframe_indicators,
    get_cme_roll_dates,
    run_single_strategy_backtest,
    REPORTS_DIR,
)

CACHE_DIR = os.path.join(PROJECT_DIR, "data", "ibkr_cache")
ES_1M_PATH = os.path.join(CACHE_DIR, "ES_1m.csv")
ES_1H_PATH = os.path.join(CACHE_DIR, "ES_1h.csv")
OUT_JSON = os.path.join(REPORTS_DIR, "1m_vs_8y_cross_validation.json")


def _round_tick(arr, tick: float = 0.25):
    return np.round(np.asarray(arr, dtype=np.float64) / tick) * tick


def build_panama_1m(df_1m: pd.DataFrame) -> pd.DataFrame:
    """從最新季往回做巴拿馬換月價差對齊，消除換月單根跳空對 ATR/EMA 的干擾"""
    df = df_1m.sort_index().copy()
    roll_dates = get_cme_roll_dates(int(df.index[0].year), int(df.index[-1].year))
    # 針對落在 1m 範圍內的 CME 換月日，量測換月前後 15 分鐘中位價差並往回平移
    for rd in reversed(roll_dates):
        if rd <= df.index[0] or rd >= df.index[-1]:
            continue
        pre = df.loc[rd - pd.Timedelta(minutes=90):rd - pd.Timedelta(minutes=1)]
        post = df.loc[rd:rd + pd.Timedelta(minutes=90)]
        if len(pre) >= 3 and len(post) >= 3:
            gap = float(_round_tick(post["open"].iloc[0] - pre["close"].iloc[-1]))
            # 僅當確實存在合約換月級距 (>15 pt 且 <120 pt) 時執行平移
            if 15.0 < abs(gap) < 120.0:
                mask_pre = df.index < rd
                for col in ("open", "high", "low", "close"):
                    df.loc[mask_pre, col] = _round_tick(df.loc[mask_pre, col] + gap)
    return df


def _make_micro_from_df(df_1m: pd.DataFrame) -> Dict[str, Any]:
    ts_sec = pd.DatetimeIndex(df_1m.index).as_unit("s").asi8
    layer = {
        "tf": "1m",
        "ts_sec": ts_sec,
        "opens": df_1m["open"].to_numpy(dtype=np.float64),
        "highs": df_1m["high"].to_numpy(dtype=np.float64),
        "lows": df_1m["low"].to_numpy(dtype=np.float64),
        "closes": df_1m["close"].to_numpy(dtype=np.float64),
        "bar_count": len(df_1m),
        "start_ts_sec": int(ts_sec[0]),
        "end_ts_sec": int(ts_sec[-1]),
    }
    return {"tf": "1M", "bar_count": len(df_1m), "layers": [layer], **layer}


def _resample_1m_to_1h(df_1m: pd.DataFrame) -> pd.DataFrame:
    df_1h = df_1m.resample("1h", label="left", closed="left").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }).dropna()
    df_1h.index.name = "datetime"
    return df_1h


def _enrich_same_source_1h(df_1h: pd.DataFrame) -> pd.DataFrame:
    """確保 4H / 1D 宏觀指標完全由同源 1H 聚合，絕不混用外部未對齊快取"""
    df = _add_indicators(df_1h)
    df_4h = df_1h.resample("4h", label="left", closed="left").agg({
        "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
    }).dropna()
    df_4h = _add_indicators(df_4h)
    df_4h["close_ts"] = df_4h.index + pd.Timedelta(hours=4)

    df_1d = df_1h.resample("1D", label="left", closed="left").agg({
        "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
    }).dropna()
    df_1d = _add_indicators(df_1d)
    df_1d["close_ts"] = df_1d.index.normalize() + pd.Timedelta(hours=16)

    df_4h_sub = df_4h[["close_ts", "ema20", "ema50", "ema200", "close"]].rename(columns={
        "ema20": "ema20_4h", "ema50": "ema50_4h", "ema200": "ema200_4h", "close": "close_4h"
    }).sort_values("close_ts")
    df_1d_sub = df_1d[["close_ts", "ema20", "ema50", "ema200", "close"]].rename(columns={
        "ema20": "ema20_1d", "ema50": "ema50_1d", "ema200": "ema200_1d", "close": "close_1d"
    }).sort_values("close_ts")

    base_reset = df.reset_index()
    base_reset["close_ts"] = base_reset["datetime"] + pd.Timedelta(hours=1)
    merged = pd.merge_asof(base_reset.sort_values("close_ts"), df_4h_sub, on="close_ts", direction="backward")
    merged = pd.merge_asof(merged, df_1d_sub, on="close_ts", direction="backward")
    merged = merged.sort_values("datetime").set_index("datetime").drop(columns=["close_ts"])

    merged["adx_1h"] = merged["adx"]
    merged["ema20_1h"] = merged["ema20"]
    merged["ema50_1h"] = merged["ema50"]
    merged["close_1h"] = merged["close"]
    merged["last_1h_high"] = merged["high"].shift(1)
    merged["last_1h_low"] = merged["low"].shift(1)
    for col in (
        "ema20_4h", "ema50_4h", "ema200_4h", "close_4h",
        "ema20_1d", "ema50_1d", "ema200_1d", "close_1d",
        "adx_1h", "ema20_1h", "ema50_1h", "close_1h", "last_1h_high", "last_1h_low"
    ):
        merged[col] = merged[col].ffill()
    return merged


def _summarize(res: Dict[str, Any], years_span: float) -> Dict[str, Any]:
    m = res["metrics"]
    bs = res.get("blind_spots", {})
    trades = res.get("trades", [])
    return {
        "trades": int(m["total_trades"]),
        "trades_per_year": round(m["total_trades"] / max(0.25, years_span), 1),
        "cagr_pct": float(m["cagr_pct"]),
        "total_return_pct": float(m["total_return_pct"]),
        "max_dd_pct": float(m["max_drawdown_pct"]),
        "sharpe": float(m["sharpe_ratio"]),
        "sortino": float(m["sortino_ratio"]),
        "win_rate_pct": float(m["win_rate_pct"]),
        "profit_factor": float(m["profit_factor"]),
        "expectancy_usd": float(m["expectancy_usd"]),
        "intraday_replay_tf": bs.get("intraday_replay_tf", "1H"),
        "intraday_replay_trades": int(bs.get("intraday_replay_trades", 0)),
        "collisions": int(bs.get("intra_bar_collisions_count", 0)),
        "margin_liqs": int(bs.get("margin_liquidations_count", 0)),
        "final_equity": float(m["final_equity"]),
    }


def run_cross_validation(strategies: List[str] = None) -> Dict[str, Any]:
    if strategies is None:
        strategies = ["v14.0", "v13.0", "v12.1", "v11.1"]

    df_1m_raw = pd.read_csv(ES_1M_PATH, parse_dates=["datetime"], index_col="datetime").sort_index()
    df_1h_hist = pd.read_csv(ES_1H_PATH, parse_dates=["datetime"], index_col="datetime").sort_index()

    # Window A: Prior 8 years (2016-11-14 ~ 2024-09-14)
    df_8y_1h = df_1h_hist.loc[:"2024-09-14 23:59:59"].copy()
    df_8y_enriched = _add_multi_timeframe_indicators(_add_indicators(df_8y_1h), symbol="MES")
    yrs_8y = (df_8y_enriched.index[-1] - df_8y_enriched.index[0]).days / 365.25

    # Window B1: Real 1m (Unadjusted, same-source 1H + 1m replay)
    df_1m_1h = _resample_1m_to_1h(df_1m_raw)
    df_1m_enriched = _enrich_same_source_1h(df_1m_1h)
    micro_raw = _make_micro_from_df(df_1m_raw)
    yrs_1m = (df_1m_raw.index[-1] - df_1m_raw.index[0]).days / 365.25

    # Window B2: Real 1m (Panama-Adjusted, same-source 1H + 1m replay)
    df_1m_pan = build_panama_1m(df_1m_raw)
    df_pan_1h = _resample_1m_to_1h(df_1m_pan)
    df_pan_enriched = _enrich_same_source_1h(df_pan_1h)
    micro_pan = _make_micro_from_df(df_1m_pan)

    base_params = {
        "symbol": "MES",
        "initial_capital": 30000.0,
        "point_multiplier": 5.0,
        "commission_per_side": 0.62,
        "slippage_points": 0.25,
        "entry_slippage_points": 0.25,
        "margin_per_contract": 2400.0,
        "max_contracts_cap": 60,
        "risk_multiplier": 1.0,
        "strict_realistic_mode": True,
        "limit_penetration_fill": True,
        "enable_roll_friction": True,
        "check_margin_liquidation": True,
        "oos_ratio": 0.30,
    }

    report: Dict[str, Any] = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "windows": {
            "prior_8y": {
                "period": f"{df_8y_enriched.index[0].strftime('%Y-%m-%d')} ~ {df_8y_enriched.index[-1].strftime('%Y-%m-%d')}",
                "years": round(yrs_8y, 2),
                "bars_1h": len(df_8y_enriched),
                "data_note": "早期 1H (RTH/ETH≈1.0x 日線均分合成區段，無真實 1m 微結構)",
            },
            "real_1m_blind_unadj": {
                "period": f"{df_1m_raw.index[0].strftime('%Y-%m-%d')} ~ {df_1m_raw.index[-1].strftime('%Y-%m-%d')}",
                "years": round(yrs_1m, 2),
                "bars_1m": len(df_1m_raw),
                "bars_1h": len(df_1m_enriched),
                "data_note": "清洗後真實 ES_1m.csv 同源重採樣 1H + 1m 逐分撮合",
            },
            "real_1m_blind_panama": {
                "period": f"{df_1m_pan.index[0].strftime('%Y-%m-%d')} ~ {df_1m_pan.index[-1].strftime('%Y-%m-%d')}",
                "years": round(yrs_1m, 2),
                "bars_1m": len(df_1m_pan),
                "bars_1h": len(df_pan_enriched),
                "data_note": "清洗後真實 ES_1m.csv 巴拿馬換月對齊 + 同源 1H + 1m 逐分撮合",
            },
        },
        "strategies": {},
    }

    for sid in strategies:
        r_8y = run_single_strategy_backtest(df_8y_enriched, variant=sid, params=base_params, micro=None)
        r_1m_u = run_single_strategy_backtest(df_1m_enriched, variant=sid, params=base_params, micro=micro_raw)
        r_1m_p = run_single_strategy_backtest(df_pan_enriched, variant=sid, params=base_params, micro=micro_pan)

        s_8y = _summarize(r_8y, yrs_8y)
        s_1m_u = _summarize(r_1m_u, yrs_1m)
        s_1m_p = _summarize(r_1m_p, yrs_1m)

        sharpe_ret = round((s_1m_p["sharpe"] / max(0.01, s_8y["sharpe"])) * 100.0, 1) if s_8y["sharpe"] > 0 else 0.0
        cagr_ret = round((s_1m_p["cagr_pct"] / max(0.01, s_8y["cagr_pct"])) * 100.0, 1) if s_8y["cagr_pct"] > 0 else 0.0
        wr_delta = round(s_1m_p["win_rate_pct"] - s_8y["win_rate_pct"], 2)

        if s_1m_p["sharpe"] >= 1.5 and sharpe_ret >= 45.0:
            credibility = "🟢 高可信度 (樣本外 1m 盲測維持強正期望值)"
        elif s_1m_p["sharpe"] >= 0.8 and s_1m_p["cagr_pct"] > 0:
            credibility = "🟡 中等可信度 (1m 真實微結構下有衰減但仍穩健獲利)"
        else:
            credibility = "🔴 可信度警告 (前 8 年受合成數據美化，1m 真實盲測顯著退化)"

        report["strategies"][sid] = {
            "name": r_8y.get("name", sid),
            "prior_8y": s_8y,
            "real_1m_unadjusted": s_1m_u,
            "real_1m_panama": s_1m_p,
            "cross_validation": {
                "sharpe_retention_pct": sharpe_ret,
                "cagr_retention_pct": cagr_ret,
                "win_rate_delta_pct": wr_delta,
                "credibility": credibility,
            },
        }

    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    return report


if __name__ == "__main__":
    rep = run_cross_validation()
    print("=== 1m 真實盲測 vs 前 8 年交叉對比結果 ===")
    for sid, obj in rep["strategies"].items():
        p8 = obj["prior_8y"]
        b1 = obj["real_1m_unadjusted"]
        b2 = obj["real_1m_panama"]
        cv = obj["cross_validation"]
        print(f"\n[{sid}] {obj['name']}")
        print(f"  前8年(1H合成區段): {p8['trades']:4d}筆 ({p8['trades_per_year']}/yr) | CAGR {p8['cagr_pct']:6.2f}% | MDD {p8['max_dd_pct']:5.2f}% | Sharpe {p8['sharpe']:4.2f} | 勝率 {p8['win_rate_pct']:5.2f}% | PF {p8['profit_factor']:.2f}")
        print(f"  近2年1m(未調換月): {b1['trades']:4d}筆 ({b1['trades_per_year']}/yr) | CAGR {b1['cagr_pct']:6.2f}% | MDD {b1['max_dd_pct']:5.2f}% | Sharpe {b1['sharpe']:4.2f} | 勝率 {b1['win_rate_pct']:5.2f}% | PF {b1['profit_factor']:.2f} | 1m撮合 {b1['intraday_replay_trades']}筆")
        print(f"  近2年1m(巴拿馬對齊): {b2['trades']:4d}筆 ({b2['trades_per_year']}/yr) | CAGR {b2['cagr_pct']:6.2f}% | MDD {b2['max_dd_pct']:5.2f}% | Sharpe {b2['sharpe']:4.2f} | 勝率 {b2['win_rate_pct']:5.2f}% | PF {b2['profit_factor']:.2f} | 1m撮合 {b2['intraday_replay_trades']}筆")
        print(f"  交叉評估: Sharpe留存={cv['sharpe_retention_pct']}% | CAGR留存={cv['cagr_retention_pct']}% | 勝率差={cv['win_rate_delta_pct']:+.2f}% -> {cv['credibility']}")
