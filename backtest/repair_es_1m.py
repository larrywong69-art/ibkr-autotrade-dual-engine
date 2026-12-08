#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ES_1m.csv 換月交錯污染離線清洗與對齊工具
- 自動備份原始檔至 data/ibkr_cache/ES_1m.csv.bak (若尚未備份)
- 清除 8 個季度換月重疊視窗 (3/6/9/12 月 7~24 日) 內因雙合約交錯造成的 ±28~108 點跳價污染
- 以真實 ES_1h.csv (>= 2024-11-17) 校準合約價格層，並剔除殘餘單分鐘雙向反彈毛刺
"""

import os
import shutil
import numpy as np
import pandas as pd

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(THIS_DIR)
CACHE_DIR = os.path.join(PROJECT_DIR, "data", "ibkr_cache")
ES_1M_PATH = os.path.join(CACHE_DIR, "ES_1m.csv")
ES_1M_BAK = os.path.join(CACHE_DIR, "ES_1m.csv.bak")
ES_1H_PATH = os.path.join(CACHE_DIR, "ES_1h.csv")

ROLL_MONTHS = [
    (2024, 12), (2025, 3), (2025, 6), (2025, 9),
    (2025, 12), (2026, 3), (2026, 6), (2026, 9),
]


def _round_tick(arr, tick: float = 0.25):
    return np.round(np.asarray(arr, dtype=np.float64) / tick) * tick


def clean_es_1m_dataframe(m1: pd.DataFrame, h1: pd.DataFrame) -> pd.DataFrame:
    cleaned = m1.sort_index().copy()
    cleaned = cleaned[~cleaned.index.duplicated(keep="last")]

    for y, m in ROLL_MONTHS:
        s_ts = pd.Timestamp(y, m, 7)
        e_ts = pd.Timestamp(y, m, 24)
        in_w = (cleaned.index >= s_ts) & (cleaned.index <= e_ts)
        sub = cleaned.loc[in_w].copy()
        if len(sub) == 0:
            continue

        d = sub["close"].diff().abs()
        spread_est = float(d[d > 20].median()) if (d > 20).sum() >= 10 else 65.0

        sub_hrs = sub.index.floor("1h")
        keep_rows = []
        for hr, grp in sub.groupby(sub_hrs):
            if hr not in h1.index:
                keep_rows.append(grp)
                continue
            h_row = h1.loc[hr]
            h_op = float(h_row["open"])
            h_cl = float(h_row["close"])

            vals = grp["close"].values
            if len(grp) >= 4 and (vals.max() - vals.min()) > max(22.0, spread_est * 0.5):
                c1, c2 = np.percentile(vals, 15), np.percentile(vals, 85)
                for _ in range(5):
                    m_hi = np.abs(vals - c2) < np.abs(vals - c1)
                    if m_hi.any():
                        c2 = vals[m_hi].mean()
                    if (~m_hi).any():
                        c1 = vals[~m_hi].mean()
                if abs(c2 - c1) > 15.0:
                    m_hi = np.abs(vals - c2) < np.abs(vals - c1)
                    g1, g2 = grp.loc[~m_hi], grp.loc[m_hi]

                    def _h_err(g):
                        e_cl = abs(float(g["close"].iloc[-1]) - h_cl)
                        e_op = abs(float(g["open"].iloc[0]) - h_op)
                        return min(e_cl, 0.5 * (e_cl + e_op))

                    e1, e2 = _h_err(g1), _h_err(g2)
                    if min(e1, e2) <= 10.0:
                        keep_rows.append(g1 if e1 <= e2 else g2)
                        continue
                    grp_dom = g1 if g1["volume"].sum() >= g2["volume"].sum() else g2
                    shift = float(_round_tick(h_cl - float(grp_dom["close"].iloc[-1])))
                    grp_dom = grp_dom.copy()
                    for col in ("open", "high", "low", "close"):
                        grp_dom[col] = _round_tick(grp_dom[col] + shift)
                    keep_rows.append(grp_dom)
                    continue

            err_end = abs(float(grp["close"].iloc[-1]) - h_cl)
            if 12.0 < err_end < 150.0:
                shift = float(_round_tick(h_cl - float(grp["close"].iloc[-1])))
                grp = grp.copy()
                for col in ("open", "high", "low", "close"):
                    grp[col] = _round_tick(grp[col] + shift)
            keep_rows.append(grp)

        new_sub = pd.concat(keep_rows).sort_index()
        c_arr = new_sub["close"].values
        ts_arr = new_sub.index
        med = new_sub["close"].rolling(15, center=True, min_periods=3).median().values
        bad_med = np.abs(c_arr - med) > 18.0

        bad_ping = np.zeros(len(new_sub), dtype=bool)
        for k in range(1, len(c_arr) - 1):
            dt_prev = (ts_arr[k] - ts_arr[k - 1]).total_seconds()
            if dt_prev <= 600 and abs(c_arr[k] - c_arr[k - 1]) > 18.0:
                look = c_arr[k + 1:min(len(c_arr), k + 8)]
                if len(look) > 0 and np.min(np.abs(look - c_arr[k - 1])) < 12.0:
                    bad_ping[k] = True

        new_sub = new_sub.loc[~(bad_med | bad_ping)]
        cleaned = pd.concat([cleaned.loc[~in_w], new_sub]).sort_index()

    for col in ("open", "high", "low", "close"):
        cleaned[col] = _round_tick(cleaned[col])
    cleaned["volume"] = cleaned["volume"].fillna(0).astype(int)
    cleaned.index.name = "datetime"
    return cleaned


def main():
    if not os.path.exists(ES_1M_PATH) or not os.path.exists(ES_1H_PATH):
        raise FileNotFoundError("找不到 ES_1m.csv 或 ES_1h.csv")

    if not os.path.exists(ES_1M_BAK):
        shutil.copy2(ES_1M_PATH, ES_1M_BAK)
        print(f"📦 已備份原始 ES_1m.csv 至 {ES_1M_BAK}")

    m1 = pd.read_csv(ES_1M_BAK, parse_dates=["datetime"], index_col="datetime")
    h1 = pd.read_csv(ES_1H_PATH, parse_dates=["datetime"], index_col="datetime").sort_index()

    cleaned = clean_es_1m_dataframe(m1, h1)
    cleaned.to_csv(ES_1M_PATH, encoding="utf-8")

    dt_sec = cleaned.index.to_series().diff().dt.total_seconds().fillna(9999)
    intra_jumps = int(((dt_sec <= 300) & (cleaned["close"].diff().abs() > 25)).sum())
    print(f"✅ ES_1m.csv 清洗完成: {len(m1):,} -> {len(cleaned):,} 根 | 殘餘 <=5分跳價>25pt: {intra_jumps} 次")


if __name__ == "__main__":
    main()
