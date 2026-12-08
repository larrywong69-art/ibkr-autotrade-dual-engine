#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
全面連線本機 IBKR Gateway (Port 4002) 更新真實歷史數據：
1. 增量更新 ES_1m.csv 至最新時刻 (保留 2024-09-15 起已清洗實盤數據)
2. 備份舊版 100% 零影線合成 ES_5m.csv / ES_15m.csv，並以真實 ES_1m.csv 精準重採樣取代
3. 增量更新 ES_1h / ES_4h / ES_1d 與 NQ_1h / NQ_4h / NQ_1d 至最新時刻
4. 全面執行 audit_cache_integrity 真實性審計
"""

import os
import shutil
import sys
from datetime import datetime, timezone
import numpy as np
import pandas as pd
from ib_async import IB, Future, util

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(THIS_DIR)
if THIS_DIR not in sys.path:
    sys.path.insert(0, THIS_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from backtest.ibkr_history_downloader import CACHE_DIR, _round_tick, audit_cache_integrity, list_cached_csvs


def _bars_to_df(bars) -> pd.DataFrame:
    df = util.df(bars)
    if df is None or len(df) == 0:
        return pd.DataFrame()
    df["datetime"] = (
        pd.to_datetime(df["date"], utc=True)
        .dt.tz_convert("America/New_York")
        .dt.tz_localize(None)
    )
    df = df[["datetime", "open", "high", "low", "close", "volume"]].set_index("datetime").sort_index()
    for col in ("open", "high", "low", "close"):
        df[col] = df[col].apply(_round_tick)
    df["volume"] = df["volume"].fillna(0).astype(int)
    return df[~df.index.duplicated(keep="last")]


def _merge_incremental(csv_path: str, df_new: pd.DataFrame, backup: bool = True) -> pd.DataFrame:
    if backup and os.path.exists(csv_path) and not os.path.exists(csv_path + ".bak"):
        shutil.copy2(csv_path, csv_path + ".bak")
    if os.path.exists(csv_path):
        df_old = pd.read_csv(csv_path, index_col=0, parse_dates=True).sort_index()
        df_old.index.name = "datetime"
        df_merged = pd.concat([df_old, df_new]).sort_index()
        df_merged = df_merged[~df_merged.index.duplicated(keep="last")]
    else:
        df_merged = df_new.sort_index()
    df_merged.index.name = "datetime"
    df_merged.to_csv(csv_path, encoding="utf-8")
    return df_merged


def main():
    ib = IB()
    ib.connect("127.0.0.1", 4002, clientId=96, timeout=8.0)
    if not ib.isConnected():
        print("❌ 無法連線至 127.0.0.1:4002")
        sys.exit(1)

    try:
        # 1. 增量更新 ES_1m.csv (ESZ6 202612 近 3 天)
        c_es = ib.reqContractDetails(
            Future(symbol="ES", lastTradeDateOrContractMonth="202612", exchange="CME", currency="USD", includeExpired=True)
        )[0].contract
        bars_1m = ib.reqHistoricalData(
            c_es, endDateTime="", durationStr="3 D",
            barSizeSetting="1 min", whatToShow="TRADES", useRTH=False, formatDate=2, timeout=20
        )
        df_1m_new = _bars_to_df(bars_1m)
        es_1m_path = os.path.join(CACHE_DIR, "ES_1m.csv")
        df_1m_full = _merge_incremental(es_1m_path, df_1m_new, backup=False)
        print(f"✅ ES_1m.csv 已增量更新 +{len(df_1m_new):,} 根 -> 總計 {len(df_1m_full):,} 根 ({df_1m_full.index[0]} ~ {df_1m_full.index[-1]})")
        ib.sleep(1.0)

        # 2. 以真實 ES_1m.csv 重建真實含上下影線之 ES_5m.csv 與 ES_15m.csv (取代 100% 零影線假快取)
        for tf_name, rule in (("5m", "5min"), ("15m", "15min")):
            out_p = os.path.join(CACHE_DIR, f"ES_{tf_name}.csv")
            if os.path.exists(out_p) and not os.path.exists(out_p + ".bak"):
                shutil.copy2(out_p, out_p + ".bak")
            df_res = df_1m_full.resample(rule, label="left", closed="left").agg({
                "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
            }).dropna()
            df_res.index.name = "datetime"
            df_res["volume"] = df_res["volume"].astype(int)
            df_res.to_csv(out_p, encoding="utf-8")
            ok_r, msg_r = audit_cache_integrity(df_res, tf_name)
            print(f"✅ ES_{tf_name}.csv 已重建為真實微結構: {len(df_res):,} 根 ({df_res.index[0]} ~ {df_res.index[-1]}) | 審計: {ok_r} ({msg_r})")

        # 3. 增量更新 ES & NQ 之 1h / 4h / 1d 至最新時刻
        for sym, ym in (("ES", "202612"), ("NQ", "202612")):
            details = ib.reqContractDetails(
                Future(symbol=sym, lastTradeDateOrContractMonth=ym, exchange="CME", currency="USD", includeExpired=True)
            )
            if not details:
                continue
            qc = details[0].contract
            for tf_name, bar_sz, dur in (("1h", "1 hour", "35 D"), ("4h", "4 hours", "60 D"), ("1d", "1 day", "90 D")):
                bars = ib.reqHistoricalData(
                    qc, endDateTime="", durationStr=dur,
                    barSizeSetting=bar_sz, whatToShow="TRADES", useRTH=False, formatDate=2, timeout=20
                )
                df_n = _bars_to_df(bars)
                if len(df_n) > 0:
                    p = os.path.join(CACHE_DIR, f"{sym}_{tf_name}.csv")
                    df_m = _merge_incremental(p, df_n, backup=True)
                    print(f"✅ {sym}_{tf_name}.csv 已增量更新 +{len(df_n):,} 根 -> 總計 {len(df_m):,} 根 (至 {df_m.index[-1]})")
                ib.sleep(1.0)

    finally:
        if ib.isConnected():
            ib.disconnect()

    print("\n=== 最新快取審計總表 ===")
    for it in list_cached_csvs():
        print(f"  {it['filename']:34s} | {it['bars']:7,d} 根 | {it['start'][:10]} ~ {it['end'][:10]} | ok={str(it['audit_ok']):5s} | {it['audit_msg']}")


if __name__ == "__main__":
    main()
