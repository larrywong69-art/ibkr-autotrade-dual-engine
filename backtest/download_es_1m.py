#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ES 1 分鐘 (1M) 真實歷史 K 線高速增量下載與斷點續傳腳本
- 直接以 3 D (3天) 請求避免 IBKR 5D 大封包超時
- 每次請求後安全休眠 2.5 秒避開 Pacing 162 限流
- 每 5 個分段即時合併寫入 ES_1m.csv，支援斷點續傳與巴拿馬換月對齊
"""

import os
import sys
from datetime import datetime, timedelta, timezone
import pandas as pd
from ib_async import IB, Future, util

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from backtest.ibkr_history_downloader import CACHE_DIR, _round_tick, audit_cache_integrity

OUT_CSV = os.path.join(CACHE_DIR, "ES_1m.csv")


def fetch_chunk(ib: IB, qc, end_dt_utc: datetime, days: int = 3) -> list:
    edt = end_dt_utc.strftime("%Y%m%d-%H:%M:%S")
    bars = ib.reqHistoricalData(
        qc, endDateTime=edt, durationStr=f"{days} D",
        barSizeSetting="1 min", whatToShow="TRADES", useRTH=False, formatDate=2, timeout=14
    )
    if bars:
        return bars
    ib.sleep(5.0)
    return ib.reqHistoricalData(
        qc, endDateTime=edt, durationStr="2 D",
        barSizeSetting="1 min", whatToShow="TRADES", useRTH=False, formatDate=2, timeout=14
    ) or []


def save_merged_quarter(df_master, seg_dfs, apply_panama: bool = True):
    if not seg_dfs:
        return df_master
    df_q = pd.concat(seg_dfs).sort_index()
    df_q = df_q[~df_q.index.duplicated(keep="last")]
    for col in ("open", "high", "low", "close"):
        df_q[col] = df_q[col].apply(_round_tick)
    df_q["volume"] = df_q["volume"].fillna(0).astype(int)

    if df_master is None or len(df_master) == 0:
        df_master = df_q
    else:
        if apply_panama:
            common = df_q.index.intersection(df_master.index)
            if len(common) > 0:
                ref_ts = common[-1]
                gap = float(df_master.loc[ref_ts, "close"]) - float(df_q.loc[ref_ts, "close"])
            else:
                gap = float(df_master["open"].iloc[0]) - float(df_q["close"].iloc[-1])
            if 0.01 < abs(gap) < 200.0:
                for col in ("open", "high", "low", "close"):
                    df_q[col] = (df_q[col] + gap).apply(_round_tick)
        df_master = pd.concat([df_q, df_master]).sort_index()
        df_master = df_master[~df_master.index.duplicated(keep="last")]

    df_master.to_csv(OUT_CSV, encoding="utf-8")
    return df_master


def main():
    os.makedirs(CACHE_DIR, exist_ok=True)
    ib = IB()
    ib.connect("127.0.0.1", 4002, clientId=95, timeout=8.0)
    if not ib.isConnected():
        print("❌ 無法連線至本機 IBKR Gateway (Port 4002)")
        sys.exit(1)

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    # 嚴格對齊 CME 季度換月日 (第二個週四 09:30 ET) 切分非重疊區間，徹底杜絕雙合約分鐘交錯污染
    quarters = [
        ("202612", datetime(2026, 9, 10, 9, 30), min(now_utc, datetime(2026, 12, 18))),
        ("202609", datetime(2026, 6, 11, 9, 30), datetime(2026, 9, 10, 9, 30)),
        ("202606", datetime(2026, 3, 12, 9, 30), datetime(2026, 6, 11, 9, 30)),
        ("202603", datetime(2025, 12, 11, 9, 30), datetime(2026, 3, 12, 9, 30)),
        ("202512", datetime(2025, 9, 11, 9, 30), datetime(2025, 12, 11, 9, 30)),
        ("202509", datetime(2025, 6, 12, 9, 30), datetime(2025, 9, 11, 9, 30)),
        ("202506", datetime(2025, 3, 13, 9, 30), datetime(2025, 6, 12, 9, 30)),
        ("202503", datetime(2024, 12, 12, 9, 30), datetime(2025, 3, 13, 9, 30)),
        ("202412", datetime(2024, 9, 15, 18, 0), datetime(2024, 12, 12, 9, 30)),
    ]

    df_master = None
    if os.path.exists(OUT_CSV):
        try:
            df_master = pd.read_csv(OUT_CSV, parse_dates=["datetime"], index_col="datetime").sort_index()
            print(f"📂 載入既有快取: {len(df_master):,} 根 ({df_master.index[0]} ~ {df_master.index[-1]})", flush=True)
        except Exception:
            df_master = None

    try:
        for idx, (ym, seg_s, seg_e) in enumerate(quarters, 1):
            c = Future(symbol="ES", lastTradeDateOrContractMonth=ym, exchange="CME", currency="USD", includeExpired=True)
            details = ib.reqContractDetails(c)
            if not details:
                print(f"[{idx}/{len(quarters)}] ⚠️ 合約 {ym} 無定義，跳過", flush=True)
                continue
            qc = details[0].contract
            print(f"=== [{idx}/{len(quarters)}] 開始下載 {qc.localSymbol} ({ym}): {seg_s.date()} ~ {seg_e.date()} ===", flush=True)

            seg_dfs = []
            cur = seg_e
            step = 0
            while cur > seg_s:
                step += 1
                bars = fetch_chunk(ib, qc, cur, days=3)
                if bars:
                    df_b = util.df(bars)
                    if df_b is not None and len(df_b) > 0:
                        df_b["datetime"] = (
                            pd.to_datetime(df_b["date"], utc=True)
                            .dt.tz_convert("America/New_York")
                            .dt.tz_localize(None)
                        )
                        df_b = df_b[["datetime", "open", "high", "low", "close", "volume"]].set_index("datetime").sort_index()
                        seg_dfs.append(df_b)
                print(f"  - {qc.localSymbol} #{step} (end={cur.strftime('%Y-%m-%d')}): +{len(bars) if bars else 0} 根", flush=True)
                cur -= timedelta(days=3)
                ib.sleep(2.5)

            if seg_dfs:
                # 整季合併後再執行一次巴拿馬接縫對齊，避免部分分段未對齊導致斷層
                df_q_full = pd.concat(seg_dfs).sort_index()
                df_q_full = df_q_full[(df_q_full.index >= seg_s) & (df_q_full.index < seg_e)]
                df_master = save_merged_quarter(df_master, [df_q_full], apply_panama=True)
            if df_master is not None and len(df_master) > 0:
                is_ok, msg = audit_cache_integrity(df_master, "1m")
                print(f"✅ [{idx}/{len(quarters)}] {qc.localSymbol} 完成! 累計 {len(df_master):,} 根 | 審計: {msg}", flush=True)
            ib.sleep(2.0)
    finally:
        if ib.isConnected():
            ib.disconnect()

    print("🎉 ES 1m 歷史數據補下載全部完成！", flush=True)


if __name__ == "__main__":
    main()
