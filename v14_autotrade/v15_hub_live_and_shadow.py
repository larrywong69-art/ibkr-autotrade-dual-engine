#!/usr/bin/env python3
"""
V15_SingleProcess_Live_And_Shadow_Hub (Zero-Pandas < 60MB RAM | V15.25 Live + V15.2 Shadow Hub)
==============================================================================================
Upgrades in V15:
  1. V15.25 Official Live Strategy (2.5% risk, 5M S3_EXT_FADE, ET 22:00-08:59, SL >= 4.5pt,
     BE @ +0.70R -> +0.25pt, TP 1.2/2.2/3.2R, TP1 moves SL to +0.05R, 6h time stop, LIMIT_1TICK).
  2. V15.2 Official Shadow Strategy (2.0% risk, identical 5M S3_EXT_FADE logic + BE & TP rules).
  3. Preserves all production fixes: socket port 4004, accountValues() HKD->USD equity cache,
     real IBKR fill tracking, non-blocking Drive export thread, and bidirectional telemetry.
"""

from __future__ import annotations
import csv
import json
import logging
import math
import os
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from ib_insync import IB, Contract, Future, LimitOrder, MarketOrder, StopOrder
# Telegram trade notifications (v14_telegram.py, same dir). Import is
# optional: if the module is missing, self._tg stays None in __init__.


# ==========================================
# 1. Pure-Python Online Causal Indicators
# ==========================================
def snap_tick(price: float, tick: float = 0.25) -> float:
    return round(round(price / tick) * tick, 2)


def calc_comm(lots: int) -> float:
    return (lots // 10) * 2.25 + (lots % 10) * 0.62


def atomic_write_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class OnlineBarIndicators:
    def __init__(self, box_lb: int = 16, box_lb_alt: int = 20, atr_len: int = 14, adx_len: int = 14, ac_win: int = 250):
        self.box_lb = box_lb
        self.box_lb_alt = box_lb_alt
        self.a_atr = 1.0 / atr_len
        self.a_adx = 1.0 / adx_len
        self.a20, self.a50, self.a200 = 2.0 / 21.0, 2.0 / 51.0, 2.0 / 201.0
        self.ac_win = ac_win

        self.n = 0
        self.prev_h = self.prev_l = self.prev_c = None
        self.atr = None
        self.pdm = self.mdm = self.pdi = self.mdi = 0.0
        self.adx = self.adx_prev = None
        self.ema20 = self.ema50 = self.ema200 = None
        self.rsi2_up = self.rsi2_dn = 0.0
        self.rsi2 = self.rsi2_prev = 50.0

        self.hist_h = deque(maxlen=max(box_lb, box_lb_alt))
        self.hist_l = deque(maxlen=max(box_lb, box_lb_alt))
        self.prev_ret = None
        self.pairs = deque(maxlen=ac_win)
        self.sx = self.sy = self.sxx = self.syy = self.sxy = 0.0

    def _push_ret(self, r: float) -> None:
        if self.prev_ret is not None:
            x, y = r, self.prev_ret
            if len(self.pairs) == self.ac_win:
                ox, oy = self.pairs[0]
                self.sx -= ox; self.sy -= oy
                self.sxx -= ox * ox; self.syy -= oy * oy; self.sxy -= ox * oy
            self.pairs.append((x, y))
            self.sx += x; self.sy += y
            self.sxx += x * x; self.syy += y * y; self.sxy += x * y
        self.prev_ret = r

    def _get_ac(self) -> float:
        m = len(self.pairs)
        if m < self.ac_win:
            return -0.05
        num = m * self.sxy - self.sx * self.sy
        dx = m * self.sxx - self.sx * self.sx
        dy = m * self.syy - self.sy * self.sy
        return 0.0 if (dx <= 1e-18 or dy <= 1e-18) else num / math.sqrt(dx * dy)

    def update(self, ts: datetime, o: float, h: float, l: float, c: float) -> Optional[dict[str, Any]]:
        bh16 = max(list(self.hist_h)[-self.box_lb:]) if len(self.hist_h) >= self.box_lb else None
        bl16 = min(list(self.hist_l)[-self.box_lb:]) if len(self.hist_l) >= self.box_lb else None
        bh20 = max(self.hist_h) if len(self.hist_h) >= self.box_lb_alt else None
        bl20 = min(self.hist_l) if len(self.hist_l) >= self.box_lb_alt else None

        self.rsi2_prev = self.rsi2
        self.adx_prev = self.adx

        if self.prev_c is None:
            self.atr = max(h - l, 0.25)
            self.ema20 = self.ema50 = self.ema200 = c
            self.adx = self.adx_prev = 20.0
        else:
            tr = max(h - l, abs(h - self.prev_c), abs(l - self.prev_c))
            self.atr = (1.0 - self.a_atr) * self.atr + self.a_atr * tr
            up, dn = h - self.prev_h, self.prev_l - l
            p = up if (up > dn and up > 0) else 0.0
            m = dn if (dn > up and dn > 0) else 0.0
            self.pdm = (1.0 - self.a_adx) * self.pdm + self.a_adx * p
            self.mdm = (1.0 - self.a_adx) * self.mdm + self.a_adx * m
            if self.atr > 0:
                self.pdi = 100.0 * self.pdm / self.atr
                self.mdi = 100.0 * self.mdm / self.atr
                dx = 100.0 * abs(self.pdi - self.mdi) / (self.pdi + self.mdi) if (self.pdi + self.mdi) > 0 else 0.0
                self.adx = (1.0 - self.a_adx) * self.adx + self.a_adx * dx

            self.ema20 = (1.0 - self.a20) * self.ema20 + self.a20 * c
            self.ema50 = (1.0 - self.a50) * self.ema50 + self.a50 * c
            self.ema200 = (1.0 - self.a200) * self.ema200 + self.a200 * c

            chg = c - self.prev_c
            self.rsi2_up = 0.5 * self.rsi2_up + 0.5 * (chg if chg > 0 else 0.0)
            self.rsi2_dn = 0.5 * self.rsi2_dn + 0.5 * (-chg if chg < 0 else 0.0)
            self.rsi2 = 100.0 if self.rsi2_dn == 0 else 100.0 - (100.0 / (1.0 + self.rsi2_up / self.rsi2_dn))
            if self.prev_c > 0:
                self._push_ret(chg / self.prev_c)

        self.n += 1
        self.prev_h, self.prev_l, self.prev_c = h, l, c
        self.hist_h.append(h); self.hist_l.append(l)

        if self.n < 30 or bh16 is None or self.atr <= 0:
            return None
        rng = h - l
        return {
            "ts": ts, "hr": ts.hour, "o": o, "h": h, "l": l, "c": c,
            "atr": self.atr, "adx": self.adx, "adx_prev": self.adx_prev or self.adx,
            "pdi": self.pdi, "mdi": self.mdi,
            "ema20": self.ema20, "ema50": self.ema50, "ema200": self.ema200,
            "bh16": bh16, "bl16": bl16, "box16": bh16 - bl16,
            "bh20": bh20 or bh16, "bl20": bl20 or bl16, "box20": (bh20 - bl20) if bh20 else (bh16 - bl16),
            "bar_atr": rng / self.atr, "cpos": (c - l) / rng if rng > 0 else 0.5,
            "rsi2_prev": self.rsi2_prev, "ac": self._get_ac(),
            "is_asia": ts.hour in {18, 19, 20, 21, 22, 23, 0, 1, 2},
        }


# ==========================================
# 2. Signal Evaluators (V15, V14, V13, V9.3)
# ==========================================
def eval_v15_signal(f: dict[str, Any], sc: dict[str, Any]) -> Optional[tuple[str, int, float]]:
    active_hours = set(sc.get("active_hours_et", [22, 23, 0, 1, 2, 3, 4, 5, 6, 7, 8]))
    if f["hr"] not in active_hours:
        return None
    atr, adx = f["atr"], f["adx"]
    min_sl_pts = float(sc.get("min_sl_pts", 4.5))
    max_bar_atr = float(sc.get("max_bar_atr", 1.8))
    adx_min = float(sc.get("adx_min", 22.0))
    adx_max = float(sc.get("adx_max", 50.0))
    ac_max = float(sc.get("ac_max", -0.02))
    ext_atr_mult = float(sc.get("ext_atr_mult", 1.8))

    if atr < min_sl_pts or f["bar_atr"] > max_bar_atr:
        return None
    if not (adx_min < adx <= adx_max):
        return None
    if f["ac"] > ac_max:
        return None
    short_ok = not ((f["c"] > f["ema200"]) and (f["ema50"] > f["ema200"]))
    dist = f["c"] - f["ema20"]
    if dist <= -ext_atr_mult * atr:
        return ("S3_EXT_FADE", 1, snap_tick(atr))
    if short_ok and dist >= ext_atr_mult * atr:
        return ("S3_EXT_FADE", -1, snap_tick(atr))
    return None


def diagnose_v15(f: dict[str, Any], sc: dict[str, Any]) -> dict[str, Any]:
    """Return a per-condition breakdown for the V15 decision display."""
    atr, adx, ac = f["atr"], f["adx"], f["ac"]
    active_hours = set(sc.get("active_hours_et", [22, 23, 0, 1, 2, 3, 4, 5, 6, 7, 8]))
    in_active_hours = f["hr"] in active_hours
    min_sl_pts = float(sc.get("min_sl_pts", 4.5))
    max_bar_atr = float(sc.get("max_bar_atr", 1.8))
    adx_min = float(sc.get("adx_min", 22.0))
    adx_max = float(sc.get("adx_max", 50.0))
    ac_max = float(sc.get("ac_max", -0.02))
    ext_atr_mult = float(sc.get("ext_atr_mult", 1.8))

    g_hr = in_active_hours
    g_atr = atr >= min_sl_pts
    g_bar = f["bar_atr"] <= max_bar_atr
    g_adx = (adx_min < adx <= adx_max)
    g_ac = ac <= ac_max
    short_ok = not ((f["c"] > f["ema200"]) and (f["ema50"] > f["ema200"]))
    dist = f["c"] - f["ema20"]

    common = [
        ("活躍時段 (ET 22–08)", g_hr),
        ("ATR ≥ %.1f pt" % min_sl_pts, g_atr),
        ("單根 ≤ %.1f×ATR" % max_bar_atr, g_bar),
        ("%.0f < ADX ≤ %.0f" % (adx_min, adx_max), g_adx),
        ("自相關 ≤ %.2f" % ac_max, g_ac),
    ]

    s3_long = common + [
        ("低於 EMA20 %.1f×ATR" % ext_atr_mult, dist <= -ext_atr_mult * atr),
    ]
    s3_short = common + [
        ("上升趨勢未禁空", short_ok),
        ("高於 EMA20 %.1f×ATR" % ext_atr_mult, dist >= ext_atr_mult * atr),
    ]

    s1_long = [("S1 箱體反轉已停用 (V15 專注 S3)", False)]
    s1_short = [("S1 箱體反轉已停用 (V15 專注 S3)", False)]

    sig = eval_v15_signal(f, sc)
    if not in_active_hours:
        reason = "非交易時段 (僅 ET 22:00–08:59 活躍)，不開倉"
    elif sig is not None:
        reason = "%s %s訊號 (SL=%.2f pt)" % (sig[0], "多頭" if sig[1] == 1 else "空頭", sig[2])
    else:
        cands = s3_long + s3_short
        miss = next((lbl for lbl, ok in cands if not ok), None)
        reason = ("未達條件：" + miss) if miss else "條件齊備，等待 5M 收盤確認"

    subsystems = {
        "S3": {
            "id": "S3",
            "name": "S3 · 5M 乖離回歸",
            "icon": "📉",
            "active": True,
            "badge": bool(sig and sig[0] == "S3_EXT_FADE"),
            "badge_text": ("S3 觸發" if sig and sig[0] == "S3_EXT_FADE" else "等待條件"),
            "long_title": "多頭 (超跌回歸)",
            "short_title": "空頭 (超漲回歸)",
            "long": s3_long,
            "short": s3_short,
        }
    }

    return {
        "signal": ({"sub": sig[0], "side": sig[1], "r": sig[2]} if sig else None),
        "reason": reason,
        "subsystems": subsystems,
        "s1_long": s1_long, "s1_short": s1_short,
        "s3_long": s3_long, "s3_short": s3_short,
        "short_ok": short_ok,
    }

def eval_v14_signal(f: dict[str, Any], use_s1: bool, use_s3: bool, min_sl_pts: float) -> Optional[tuple[str, int, float]]:
    if f["hr"] in {16, 17, 18, 19, 20}:
        return None
    atr, adx = f["atr"], f["adx"]
    if atr < min_sl_pts or f["bar_atr"] > 1.8 or adx > 50.0 or f["ac"] > -0.01:
        return None
    short_ok = not ((f["c"] > f["ema200"]) and (f["ema50"] > f["ema200"]))
    if use_s1 and adx <= 22.0 and f["box16"] >= 2.5 * atr:
        if f["l"] <= f["bl16"] + 0.10 * atr and f["c"] >= f["bl16"] - 0.30 * atr:
            return ("S1_BOX_REV", 1, snap_tick(atr))
        if short_ok and f["h"] >= f["bh16"] - 0.10 * atr and f["c"] <= f["bh16"] + 0.30 * atr:
            return ("S1_BOX_REV", -1, snap_tick(atr))
    if use_s3 and adx > 22.0 and f["ac"] <= -0.02:
        dist = f["c"] - f["ema20"]
        if dist <= -1.8 * atr:
            return ("S3_EXT_FADE", 1, snap_tick(atr))
        if short_ok and dist >= 1.8 * atr:
            return ("S3_EXT_FADE", -1, snap_tick(atr))
    return None


def diagnose_v14(f: dict[str, Any], min_sl_pts: float = 3.0) -> dict[str, Any]:
    """Mirror eval_v14_signal but return a per-condition breakdown for the
    V14 decision display. The actual signal is still decided by
    eval_v14_signal itself (single source of truth)."""
    atr, adx, ac = f["atr"], f["adx"], f["ac"]
    deadzone = f["hr"] in {16, 17, 18, 19, 20}
    g_atr = atr >= min_sl_pts
    g_bar = f["bar_atr"] <= 1.8
    g_adx_hi = adx <= 50.0
    g_ac = ac <= -0.01
    short_ok = not ((f["c"] > f["ema200"]) and (f["ema50"] > f["ema200"]))
    box_ok = f["box16"] >= 2.5 * atr
    dist = f["c"] - f["ema20"]
    common = [
        ("\u6b7b\u5340\u5916", not deadzone),
        ("ATR \u2265 %.1f" % min_sl_pts, g_atr),
        ("\u55ae\u6839 \u2264 1.8\u00d7ATR", g_bar),
        ("ADX \u2264 50", g_adx_hi),
        ("\u81ea\u76f8\u95dc \u2264 \u22120.01", g_ac),
    ]
    s1_long = common + [
        ("ADX \u2264 22 (S1 \u5340)", adx <= 22.0),
        ("\u7bb1\u9ad4 \u2265 2.5\u00d7ATR", box_ok),
        ("\u89f8\u53ca\u7bb1\u5e95", f["l"] <= f["bl16"] + 0.10 * atr),
        ("\u6536\u5e02\u5b88\u4f4f\u7bb1\u5e95", f["c"] >= f["bl16"] - 0.30 * atr),
    ]
    s1_short = common + [
        ("ADX \u2264 22 (S1 \u5340)", adx <= 22.0),
        ("\u7bb1\u9ad4 \u2265 2.5\u00d7ATR", box_ok),
        ("\u4e0a\u5347\u8da8\u52e2\u672a\u7981\u7a7a", short_ok),
        ("\u89f8\u53ca\u7bb1\u9802", f["h"] >= f["bh16"] - 0.10 * atr),
        ("\u6536\u5e02\u5b88\u4f4f\u7bb1\u9802", f["c"] <= f["bh16"] + 0.30 * atr),
    ]
    s3_long = common + [
        ("ADX > 22 (S3 \u5340)", adx > 22.0),
        ("\u81ea\u76f8\u95dc \u2264 \u22120.02", ac <= -0.02),
        ("\u4f4e\u65bc EMA20 1.8\u00d7ATR", dist <= -1.8 * atr),
    ]
    s3_short = common + [
        ("ADX > 22 (S3 \u5340)", adx > 22.0),
        ("\u81ea\u76f8\u95dc \u2264 \u22120.02", ac <= -0.02),
        ("\u4e0a\u5347\u8da8\u52e2\u672a\u7981\u7a7a", short_ok),
        ("\u9ad8\u65bc EMA20 1.8\u00d7ATR", dist >= 1.8 * atr),
    ]
    sig = eval_v14_signal(f, True, True, min_sl_pts)
    if deadzone:
        reason = "\u6b7b\u5340\u6642\u6bb5 (\u7f8e\u6771 16\u201320 \u6642)\uff0c\u5514\u958b\u5009"
    elif sig is not None:
        reason = "%s %s\u8a0a\u865f" % (sig[0], "\u591a\u982d" if sig[1] == 1 else "\u7a7a\u982d")
    else:
        cands = (s1_long + s1_short) if adx <= 22.0 else (s3_long + s3_short)
        miss = next((lbl for lbl, ok in cands if not ok), None)
        reason = ("\u672a\u9054\u689d\u4ef6\uff1a" + miss) if miss else "\u689d\u4ef6\u9f4a\u5099\uff0c\u7b49\u5f85 5M \u6536\u76e4\u78ba\u8a8d"

    subsystems = {
        "S1": {
            "id": "S1",
            "name": "S1 · 5M 箱體反轉",
            "icon": "📦",
            "active": True,
            "badge": bool(sig and sig[0] == "S1_BOX_REV"),
            "badge_text": ("S1 觸發" if sig and sig[0] == "S1_BOX_REV" else ("S1 監測中" if adx <= 22.0 else "ADX>22 停用")),
            "long_title": "多頭 (箱底反彈)",
            "short_title": "空頭 (箱頂回落)",
            "long": s1_long,
            "short": s1_short,
        },
        "S3": {
            "id": "S3",
            "name": "S3 · 5M 乖離回歸",
            "icon": "📉",
            "active": True,
            "badge": bool(sig and sig[0] == "S3_EXT_FADE"),
            "badge_text": ("S3 觸發" if sig and sig[0] == "S3_EXT_FADE" else ("S3 監測中" if adx > 22.0 else "ADX≤22 停用")),
            "long_title": "多頭 (超跌回歸)",
            "short_title": "空頭 (超漲回歸)",
            "long": s3_long,
            "short": s3_short,
        }
    }

    return {
        "signal": ({"sub": sig[0], "side": sig[1], "r": sig[2]} if sig else None),
        "reason": reason,
        "subsystems": subsystems,
        "s1_long": s1_long, "s1_short": s1_short,
        "s3_long": s3_long, "s3_short": s3_short,
        "short_ok": short_ok,
    }



def eval_v13_signal(f: dict[str, Any], bull_1d: bool, allow_s3f: bool = True) -> Optional[tuple[str, int, float, int]]:
    if f["hr"] in {16, 17, 18, 19}:
        return None
    atr, adx, c, o, h, l = f["atr"], f["adx"], f["c"], f["o"], f["h"], f["l"]
    min_sl = max(5.5, snap_tick(c * 0.0025))
    if bull_1d and f["rsi2_prev"] <= 6.0 and adx >= 15.0 and c > o and f["cpos"] >= 0.55:
        return ("S2_PANIC", 1, snap_tick(max(min_sl, 1.3 * atr)), 1)
    if adx <= 22.0 and f["box16"] >= 2.5 * atr:
        buf = 0.10 * atr
        if l <= f["bl16"] + buf and c > o and c > f["bl16"]:
            return ("S1_BOX", 1, snap_tick(max(min_sl, 1.2 * atr)), 2)
        if h >= f["bh16"] - buf and c < o and c < f["bh16"] and not f["is_asia"]:
            return ("S1_BOX", -1, snap_tick(max(min_sl, 1.2 * atr)), 2)
    if allow_s3f and adx > 22.0:
        if f["mdi"] > f["pdi"] and adx > f["adx_prev"] and 6.0 < f["rsi2_prev"] <= 20.0 and c > o and f["cpos"] >= 0.55:
            return ("S3F_EXH", 1, snap_tick(max(min_sl, 1.3 * atr)), 3)
        if adx > 25.0:
            dist = c - f["ema20"]
            if dist <= -1.8 * atr and f["cpos"] >= 0.55:
                return ("S3F_EXT", 1, snap_tick(max(min_sl, 1.3 * atr)), 3)
            if dist >= 1.8 * atr and f["cpos"] <= 0.45 and not f["is_asia"]:
                return ("S3F_EXT", -1, snap_tick(max(min_sl, 1.3 * atr)), 3)
    return None


def eval_v93_signal(f: dict[str, Any]) -> Optional[tuple[str, int, float]]:
    atr, adx, c, o, h, l = f["atr"], f["adx"], f["c"], f["o"], f["h"], f["l"]
    if adx <= 22.0 and f["box20"] >= 2.5 * atr:
        buf = 0.15 * atr
        sl_dist = snap_tick(max(5.5, c * 0.0025, 1.2 * atr))
        if l <= f["bl20"] + buf and c > o and c > f["bl20"]:
            return ("V93_R2", 1, sl_dist)
        if h >= f["bh20"] - buf and c < o and c < f["bh20"] and not f["is_asia"]:
            return ("V93_R2", -1, sl_dist)
    return None


# ==========================================
# 3. Unified Trade CSV Writer
# ==========================================
TRADE_FIELDS = [
    "strategy", "mode", "sub", "side", "entry_time", "exit_time",
    "lots_mes_eq", "entry_px", "exit_px", "pnl_usd", "reason", "equity_after"
]


def append_trade_csv(csv_path: str, row: dict[str, Any]) -> None:
    exists = os.path.exists(csv_path)
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
        if not exists:
            w.writeheader()
        w.writerow(row)


# ==========================================
# 4. Persistent Shadow Strategy Simulator
# ==========================================
class ShadowStrategy:
    """Self-contained virtual strategy with 5M bar-by-bar management and JSON state persistence."""

    def __init__(self, scfg: dict[str, Any], hub_cfg: dict[str, Any]):
        self.id = scfg["id"]
        self.type = scfg["type"]
        self.scfg = scfg
        self.init_eq = float(hub_cfg["initial_virtual_equity"])
        self.eq = self.init_eq
        self.day_start_eq = self.init_eq
        self.peak = self.eq
        self.max_dd = 0.0
        self.entry_slip = float(hub_cfg["entry_slip_pts"])
        self.exit_slip = float(hub_cfg["exit_slip_pts"])
        self.max_lots = int(scfg.get("max_lots", hub_cfg["max_mes_equiv_lots"]))
        self.pos: Optional[dict[str, Any]] = None
        self.consec_loss = {"1": 0, "-1": 0}
        self.cool_until = {"1": "", "-1": ""}
        self.wins = self.losses = 0
        self.gross_win = self.gross_loss = 0.0
        self.last_5m_ts = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "init_eq": self.init_eq,
            "eq": round(self.eq, 4),
            "day_start_eq": round(self.day_start_eq, 4),
            "peak": round(self.peak, 4),
            "max_dd": round(self.max_dd, 6),
            "pos": self.pos,
            "consec_loss": self.consec_loss,
            "cool_until": self.cool_until,
            "wins": self.wins,
            "losses": self.losses,
            "gross_win": round(self.gross_win, 4),
            "gross_loss": round(self.gross_loss, 4),
            "last_5m_ts": self.last_5m_ts,
        }

    def load_dict(self, d: dict[str, Any]) -> None:
        self.init_eq = float(d.get("init_eq", self.init_eq))
        self.eq = float(d.get("eq", self.eq))
        self.day_start_eq = float(d.get("day_start_eq", self.day_start_eq))
        self.peak = float(d.get("peak", self.peak))
        self.max_dd = float(d.get("max_dd", self.max_dd))
        self.pos = d.get("pos", None)
        self.consec_loss = dict(d.get("consec_loss", {"1": 0, "-1": 0}))
        self.cool_until = dict(d.get("cool_until", {"1": "", "-1": ""}))
        self.wins = int(d.get("wins", 0))
        self.losses = int(d.get("losses", 0))
        self.gross_win = float(d.get("gross_win", 0.0))
        self.gross_loss = float(d.get("gross_loss", 0.0))
        self.last_5m_ts = str(d.get("last_5m_ts", ""))

    def on_5m_bar_manage(self, ts: datetime, h: float, l: float, c: float, csv_path: str) -> None:
        self.last_5m_ts = ts.isoformat()
        if self.pos is None:
            return
        p = self.pos
        side = p["side"]
        # Pessimistic SL check first on every 5M candle
        if (l <= p["sl"]) if side == 1 else (h >= p["sl"]):
            self._close(ts, p["sl"] - side * self.exit_slip, "SL", csv_path)
            return

        # Break-Even check (e.g. V15.2: BE @ +0.70R -> +0.25pt)
        be_trig = float(self.scfg.get("be_trigger_r", 0.0))
        if be_trig > 0 and not p.get("be_hit", False):
            if (h >= p["entry"] + be_trig * p["r"]) if side == 1 else (l <= p["entry"] - be_trig * p["r"]):
                p["be_hit"] = True
                be_off = float(self.scfg.get("be_offset_pts", 0.25))
                be_px = snap_tick(p["entry"] + side * be_off)
                if (side == 1 and be_px > p["sl"]) or (side == -1 and be_px < p["sl"]):
                    p["sl"] = be_px

        if not p["tp1_hit"] and ((h >= p["tp1"]) if side == 1 else (l <= p["tp1"])):
            qty = min(p["rem"], max(1, p["init"] // 3))
            pnl = (p["tp1"] - p["entry"]) * side * qty * 5.0 - calc_comm(qty)
            self.eq += pnl; p["pnl"] += pnl; p["rem"] -= qty; p["tp1_hit"] = True
            tp1_off = float(self.scfg.get("tp1_sl_off", -0.2))
            new_sl = snap_tick(p["entry"] + side * tp1_off * p["r"])
            if (side == 1 and new_sl > p["sl"]) or (side == -1 and new_sl < p["sl"]):
                p["sl"] = new_sl
        if p["rem"] > 0 and not p["tp2_hit"] and ((h >= p["tp2"]) if side == 1 else (l <= p["tp2"])):
            qty = min(p["rem"], max(1, p["init"] // 3))
            pnl = (p["tp2"] - p["entry"]) * side * qty * 5.0 - calc_comm(qty)
            self.eq += pnl; p["pnl"] += pnl; p["rem"] -= qty; p["tp2_hit"] = True
        if p["rem"] > 0 and ((h >= p["tp3"]) if side == 1 else (l <= p["tp3"])):
            pnl = (p["tp3"] - p["entry"]) * side * p["rem"] * 5.0 - calc_comm(p["rem"])
            self.eq += pnl; p["pnl"] += pnl; p["rem"] = 0
            self._finalize(ts, p["tp3"], "TP3", csv_path)
            return
        if p["rem"] == 0:
            self._finalize(ts, c, "TP", csv_path)
            return
        et_dt = datetime.fromisoformat(p["et"])
        if (ts - et_dt).total_seconds() >= float(self.scfg["time_stop_hours"]) * 3600.0:
            self._close(ts, c - side * self.exit_slip, "TSTOP", csv_path)

    def _close(self, ts: datetime, exit_px: float, reason: str, csv_path: str) -> None:
        p = self.pos
        pnl = (exit_px - p["entry"]) * p["side"] * p["rem"] * 5.0 - calc_comm(p["rem"])
        self.eq += pnl; p["pnl"] += pnl; p["rem"] = 0
        self._finalize(ts, exit_px, reason, csv_path)

    def _finalize(self, ts: datetime, exit_px: float, reason: str, csv_path: str) -> None:
        p = self.pos
        self.peak = max(self.peak, self.eq)
        self.max_dd = max(self.max_dd, (self.peak - self.eq) / self.peak)
        s_key = str(p["side"])
        if p["pnl"] > 0:
            self.wins += 1; self.gross_win += p["pnl"]; self.consec_loss[s_key] = 0
        else:
            self.losses += 1; self.gross_loss += (-p["pnl"])
            if not p.get("tp1_hit", False) and not p.get("be_hit", False):
                self.consec_loss[s_key] = self.consec_loss.get(s_key, 0) + 1
                if self.consec_loss[s_key] >= int(self.scfg.get("consec_loss_cooldown_count", 2)):
                    cool_hrs = float(self.scfg.get("consec_loss_cooldown_hours", 4))
                    self.cool_until[s_key] = (ts + timedelta(hours=cool_hrs)).isoformat()
                    self.consec_loss[s_key] = 0
        append_trade_csv(csv_path, {
            "strategy": self.id, "mode": "SHADOW", "sub": p["sub"], "side": p["side"],
            "entry_time": p["et"], "exit_time": ts.isoformat(), "lots_mes_eq": p["init"],
            "entry_px": p["entry"], "exit_px": round(exit_px, 2), "pnl_usd": round(p["pnl"], 2),
            "reason": reason, "equity_after": round(self.eq, 2)
        })
        self.pos = None

    def try_open(self, ts: datetime, market_px: float, sub: str, side: int, r_dist: float, prio: int = 1, csv_path: str = "") -> None:
        cu = self.cool_until.get(str(side), "")
        if cu and ts < datetime.fromisoformat(cu):
            return
        if self.pos is not None:
            if self.type == "V13_1H" and prio < self.pos["prio"] and not self.pos["tp1_hit"]:
                self._close(ts, market_px - self.pos["side"] * self.exit_slip, "PREEMPT", csv_path)
            else:
                return
        dd = (self.peak - self.eq) / self.peak if self.peak > 0 else 0.0
        thr = 0.25 if dd >= 0.12 else (0.50 if dd >= 0.08 else 1.0)
        lots = min(self.max_lots, int((self.eq * float(self.scfg["risk_pct"]) * thr) / (r_dist * 5.0)))
        if lots <= 0:
            return
        epx = snap_tick(market_px + side * self.entry_slip)
        ec = calc_comm(lots); self.eq -= ec
        tps = self.scfg["tp_r"]
        self.pos = {
            "sub": sub, "side": side, "prio": prio, "et": ts.isoformat(), "entry": epx,
            "init": lots, "rem": lots, "r": r_dist, "pnl": -ec,
            "sl": snap_tick(epx - side * r_dist),
            "tp1": snap_tick(epx + side * tps[0] * r_dist),
            "tp2": snap_tick(epx + side * tps[1] * r_dist),
            "tp3": snap_tick(epx + side * tps[2] * r_dist),
            "tp1_hit": False, "tp2_hit": False, "be_hit": False,
        }

    def snapshot(self) -> dict[str, Any]:
        tot = self.wins + self.losses
        pf = round(self.gross_win / self.gross_loss, 2) if self.gross_loss > 0 else (99.0 if self.gross_win > 0 else 0.0)
        return {
            "strategy": self.id, "mode": "SHADOW", "equity": round(self.eq, 2),
            "total_ret_pct": round((self.eq / self.init_eq - 1.0) * 100, 2),
            "daily_pnl": round(self.eq - self.day_start_eq, 2),
            "mdd_pct": round(self.max_dd * 100, 2), "trades": tot,
            "wr_pct": round(self.wins / tot * 100, 2) if tot > 0 else 0.0,
            "pf": pf, "open_pos": "FLAT" if self.pos is None else f"{self.pos['sub']}({self.pos['side']})",
            "last_5m_ts": self.last_5m_ts,
        }


# ==========================================
# 5. Unified Single-Process Live + Shadow Hub v4
# ==========================================
class V15LiveShadowHub:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.tz = ZoneInfo(cfg["ibkr"]["timezone"])
        self.logger = self._setup_logger(cfg.get("log_file", "v15_hub.log"))
        self.ib = IB()
        self.mes_c: Optional[Contract] = None
        self.es_c: Optional[Contract] = None

        self.ind_5m = OnlineBarIndicators(box_lb=16, atr_len=14, adx_len=14, ac_win=250)
        self.ind_1h = OnlineBarIndicators(box_lb=16, box_lb_alt=20, atr_len=14, adx_len=14, ac_win=250)
        self.bull_1d_ema50 = True

        # Live Strategy config (supports live_strategy or live_v14_0_o)
        self.live_cfg = cfg.get("live_strategy") or cfg.get("live_v14_0_o", {})
        self.cfg["live_strategy"] = self.live_cfg
        self.cfg["live_v14_0_o"] = self.live_cfg
        self.live_type = self.live_cfg.get("type", "V15_5M")
        self.state_path = Path(self.live_cfg.get("state_file", "v15_25_state.json"))
        self.state: dict[str, Any] = {
            "init_equity": 0.0, "peak_equity": 0.0, "max_dd": 0.0,
            "session_date": "", "session_start_equity": 0.0, "halted_session": "",
            "last_export_date": "", "pos": None,
            "consec_loss": {"1": 0, "-1": 0}, "cool_until": {"1": "", "-1": ""},
            "wins": 0, "losses": 0, "gross_win": 0.0, "gross_loss": 0.0,
            "pe_tier": 2, "consec_global_loss": 0
        }
        if self.state_path.exists():
            try:
                self.state.update(json.loads(self.state_path.read_text(encoding="utf-8")))
            except Exception as e:
                self.logger.error("Error loading state from %s: %s", self.state_path, e)
        else:
            # Fallback to check v14_0_o_state.json for seamless upgrade
            fb = self.state_path.with_name("v14_0_o_state.json")
            if fb.exists():
                try:
                    loaded = json.loads(fb.read_text(encoding="utf-8"))
                    self.state.update(loaded)
                    self.state["pos"] = None  # Clean slate for V15.25 live
                    self.logger.info("Imported starting state from %s (clean pos)", fb)
                except Exception as e:
                    self.logger.error("Error migrating state from %s: %s", fb, e)
        self._save_state()

        # Live fill tracking: real execution prices for accurate records.
        # orderId -> "ENTRY"/"EXIT", fills for the current/just-closed
        # trade, and the model numbers of the last close (for amendment).
        # Persisted to v14_live_fills.json so a restart mid-trade does
        # not lose the fills already received.
        self._fills_path = self.state_path.parent / "v14_live_fills.json"
        self._live_order_roles: dict[int, str] = {}
        # orderId -> trade et the order belongs to. Recorded at
        # placement time: a fill can arrive AFTER the position
        # flipped to a new trade (Dec 7 2026: the short's final
        # exit fill arrived 1s after the new long opened and was
        # wrongly tagged with the long's et, corrupting the long's
        # amended PnL to -$728,698.75).
        self._live_order_trade_et: dict[int, str] = {}
        self._live_fills: list[dict[str, Any]] = []
        # Closes awaiting fill amendment (usually 0 or 1; a list,
        # not a single slot, so a pending amend is never lost when
        # the next trade closes first).
        self._pending_amends: list[dict[str, Any]] = []
        self._load_live_fills()

        # Telegram trade notifications (optional). Token/ChatID come from
        # ~/ibkr_paper_trading/.env (same file the V13 notifier uses), so a
        # Hub version change never needs Telegram settings changed. If the
        # module or the credentials are missing, notifications stay off
        # and trading is unaffected.
        self._tg = None
        try:
            from v14_telegram import TelegramHubNotifier
            _tg_candidate = TelegramHubNotifier(log=self.logger)
            if _tg_candidate.is_configured:
                self._tg = _tg_candidate
                self.logger.info("Telegram notifications enabled (trades=%s open=%s close=%s).",
                                 _tg_candidate.notify_trades_enabled, _tg_candidate.notify_open_enabled,
                                 _tg_candidate.notify_close_enabled)
            else:
                self.logger.info("Telegram notifications disabled (no Token/ChatID in shared .env).")
        except Exception as e:
            self.logger.warning("Telegram notifier init failed: %s", e)

        # Live connection status for the dashboard (see _save_connection_status).
        # Events fill in the history; ib.isConnected() is the live truth at
        # every write. Never raised into trading code.
        self._conn: dict[str, Any] = {
            "connected": False,
            "connected_since": None,
            "last_disconnect_at": None,
            "disconnect_count": 0,
            "last_error": None,
            "last_account_ok_at": None,
            "last_equity_usd": None,
        }
        self._conn_path = Path(self.cfg["shadow_hub"]["leaderboard_json"]).with_name("v14_connection_status.json")

        # Auto-reconnect (supervised restart, see _connection_watchdog).
        _ar = self.cfg.get("ibkr", {}).get("auto_reconnect", {}) or {}
        self._auto_reconnect_enabled = bool(_ar.get("enabled", True))
        self._reconnect_grace_s = float(_ar.get("grace_s", 10))
        self._watchdog_interval_s = 5.0

        # Shadow engines + persistent shadow_state.json restore
        self.shadow_state_path = Path(cfg["shadow_hub"].get("shadow_state_file", "shadow_state.json"))
        self.shadows = [ShadowStrategy(s, cfg["shadow_hub"]) for s in cfg["shadow_hub"]["strategies"] if s.get("enabled", True)]
        self._load_shadow_state()

        self.b5: Optional[dict[str, Any]] = None
        self.b1h: Optional[dict[str, Any]] = None

    def _setup_logger(self, path: str) -> logging.Logger:
        lg = logging.getLogger("V14HubV4")
        lg.setLevel(logging.INFO)
        if not lg.handlers:
            fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
            for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(path, encoding="utf-8")):
                h.setFormatter(fmt); lg.addHandler(h)
        return lg

    def _save_state(self) -> None:
        atomic_write_json(self.state_path, self.state)
        if self.state_path.name != "v14_0_o_state.json":
            try:
                atomic_write_json(self.state_path.with_name("v14_0_o_state.json"), self.state)
            except Exception:
                pass

    def _load_shadow_state(self) -> None:
        if not self.shadow_state_path.exists():
            return
        try:
            saved = json.loads(self.shadow_state_path.read_text(encoding="utf-8"))
            for sh in self.shadows:
                if sh.id in saved:
                    sh.load_dict(saved[sh.id])
            self.logger.info("Restored persistent shadow state from %s (%d engines).", self.shadow_state_path, len(saved))
        except Exception as e:
            self.logger.error("Failed to load shadow_state.json: %s", e)

    def _save_shadow_state_and_leaderboard(self) -> None:
        payload = {sh.id: sh.to_dict() for sh in self.shadows}
        atomic_write_json(self.shadow_state_path, payload)
        lb = [self._live_snapshot()] + [sh.snapshot() for sh in self.shadows]
        atomic_write_json(Path(self.cfg["shadow_hub"]["leaderboard_json"]), lb)

    def _resolve_front(self, sym: str) -> Contract:
        ic = self.cfg["ibkr"]
        cds = self.ib.reqContractDetails(Future(symbol=sym, exchange=ic["exchange"], currency=ic["currency"]))
        cut = (datetime.now(self.tz) + timedelta(days=ic["roll_days_before_expiry"])).strftime("%Y%m%d")
        valid = sorted([cd.contract for cd in cds if cd.contract.lastTradeDateOrContractMonth >= cut], key=lambda x: x.lastTradeDateOrContractMonth)
        self.ib.qualifyContracts(valid[0])
        return valid[0]

    def _warmup_indicators(self) -> None:
        d_bars = self.ib.reqHistoricalData(self.es_c, "", "90 D", "1 day", "TRADES", False, 2)
        ema50 = None
        for b in d_bars[:-1]:
            ema50 = b.close if ema50 is None else (ema50 * (49 / 51) + b.close * (2 / 51))
        if d_bars and ema50:
            self.bull_1d_ema50 = d_bars[-1].close > ema50
        for b in self.ib.reqHistoricalData(self.es_c, "", "20 D", "1 hour", "TRADES", False, 2)[:-1]:
            ts = b.date.astimezone(self.tz) if hasattr(b.date, "astimezone") else datetime.now(self.tz)
            self.ind_1h.update(ts, b.open, b.high, b.low, b.close)
        f5 = None
        last_c = 0.0
        for b in self.ib.reqHistoricalData(self.es_c, "", "3 D", "5 mins", "TRADES", False, 2)[:-1]:
            ts = b.date.astimezone(self.tz) if hasattr(b.date, "astimezone") else datetime.now(self.tz)
            f5 = self.ind_5m.update(ts, b.open, b.high, b.low, b.close)
            last_c = b.close
        self.logger.info("Warmup complete (5M=%d, 1H=%d, Bull1D=%s).", self.ind_5m.n, self.ind_1h.n, self.bull_1d_ema50)
        try:
            now = datetime.now(self.tz)
            self._save_state()
            self._save_shadow_state_and_leaderboard()
            if last_c > 0 and f5 is not None:
                self.last_f5 = f5
                self._write_telemetry(now, f5, last_c)
                self._write_v14_trades(last_c)
        except Exception as e:
            self.logger.error("Warmup initial telemetry/state export error: %s", e)

    def _get_equity(self) -> float:
        # NOTE: ib_insync sync calls (accountSummary, qualifyContracts, ...) use
        # loop.run_until_complete() and raise "event loop is already running" when
        # called from inside a real-time-bar callback. Equity is therefore read
        # from the streaming account-summary cache populated by reqAccountSummary()
        # in start(). The paper account is HKD-based: NetLiquidation arrives in HKD
        # and is converted with the $LEDGER-ExchangeRate USD rate (same pattern as
        # the V13 engine).
        acct = self.cfg["ibkr"]["account_id"]
        nl = None
        nl_ccy = ""
        fx = None
        for v in self.ib.accountValues():
            if acct and v.account != acct:
                continue
            if v.tag == "NetLiquidation":
                nl = float(v.value)
                nl_ccy = v.currency
            elif v.tag in ("$LEDGER-ExchangeRate", "ExchangeRate") and v.currency == "USD":
                fx = float(v.value)
        if nl is None:
            return self.state["peak_equity"] or 30000.0
        if nl_ccy == "USD":
            eq = nl
        elif fx:
            eq = nl / fx
        else:
            eq = nl / 7.8341
        # A real NetLiquidation just arrived: the paper-account data path is
        # live right now (socket up alone does not prove this).
        try:
            self._conn["last_account_ok_at"] = datetime.now(self.tz).isoformat()
            self._conn["last_equity_usd"] = round(eq, 2)
        except Exception:
            pass
        return eq

    def _load_live_fills(self) -> None:
        if not self._fills_path.exists():
            return
        try:
            data = json.loads(self._fills_path.read_text(encoding="utf-8"))
            self._live_order_roles = {int(k): v for k, v in data.get("order_roles", {}).items()}
            self._live_order_trade_et = {int(k): v for k, v in data.get("order_trade_et", {}).items()}
            self._live_fills = data.get("fills", [])
            pend = data.get("pending_amends")
            if pend is None and data.get("last_closed"):
                pend = [data["last_closed"]]  # pre-list format
            self._pending_amends = pend or []
            if self._live_fills or self._pending_amends:
                self.logger.info("Restored %d live fills (%d pending amend).",
                                 len(self._live_fills), len(self._pending_amends))
        except Exception as e:
            self.logger.error("Failed to load live fills: %s", e)

    def _save_live_fills(self) -> None:
        try:
            atomic_write_json(self._fills_path, {
                "order_roles": {str(k): v for k, v in self._live_order_roles.items()},
                "order_trade_et": {str(k): v for k, v in self._live_order_trade_et.items()},
                "fills": self._live_fills,
                "pending_amends": self._pending_amends,
                # last_closed kept for backward compat (most recent pending).
                "last_closed": self._pending_amends[-1] if self._pending_amends else None,
            })
        except Exception as e:
            self.logger.error("Failed to save live fills: %s", e)

    def _place_live_order(self, contract: Any, order: Any, role: str, trade_et: str = "") -> Any:
        """Place a live order and remember its role + trade for fill tracking.

        trade_et must be the et of the trade this order belongs to (the
        caller knows it). When omitted, the current position's et is used
        (correct for EXIT orders placed while the position is open; ENTRY
        orders must pass it explicitly because the position is not set
        yet at placement time).
        """
        trade = self.ib.placeOrder(contract, order)
        try:
            oid = int(trade.order.orderId)
            self._live_order_roles[oid] = role
            et = trade_et
            if not et:
                pos = self.state.get("pos")
                et = pos["et"] if pos else ""
            self._live_order_trade_et[oid] = et
        except Exception:
            pass
        self._save_live_fills()
        return trade

    def _on_exec_details(self, trade: Any, fill: Any) -> None:
        """Record every real fill for live orders (ib_insync execDetailsEvent).
        Fills are the source of truth for the trade record: entry/exit VWAP
        and PnL are recomputed from them when a trade closes."""
        try:
            oid = int(trade.order.orderId)
        except Exception:
            return
        role = self._live_order_roles.get(oid)
        if role is None:
            return  # not one of the hub's tracked live orders
        ex = fill.execution
        comm = 0.0
        try:
            if fill.commissionReport is not None:
                comm = float(fill.commissionReport.commission)
        except Exception:
            pass
        sym = ""
        try:
            sym = trade.contract.symbol
        except Exception:
            pass
        mult = 10 if sym == "ES" else 1  # MES-equivalent qty
        t = ex.time
        # IBKR exec times arrive in UTC; the trade record (live CSV /
        # dashboard / Telegram) is in ET, so convert at the source.
        # Without this, _amend_trade_csv_row overwrites an ET exit_time
        # with a UTC one and live/shadow closes show 5h apart.
        if hasattr(t, "astimezone"):
            try:
                t = t.astimezone(self.tz)
            except Exception:
                pass
        tstr = t.isoformat() if hasattr(t, "isoformat") else str(t)
        # Tag the fill by the ORDER it belongs to (recorded at placement).
        # Never by the current position: a fill can arrive after the
        # position flipped to a new trade, and tagging it with the new
        # trade's et corrupts that trade's amendment (Dec 7 2026).
        trade_et = self._live_order_trade_et.get(oid, "")
        if not trade_et:
            # Order placed before this fix (or restored without the map):
            # fall back to the current position, as before.
            pos = self.state.get("pos")
            trade_et = pos["et"] if pos else (self._pending_amends[-1]["et"] if self._pending_amends else "")
        rec = {
            "execId": str(ex.execId), "orderId": oid, "role": role,
            "symbol": sym, "side": ex.side, "qty": int(ex.shares),
            "qty_mes_eq": int(ex.shares) * mult, "price": float(ex.price),
            "time": tstr, "commission": comm, "trade_et": trade_et,
        }
        if any(f["execId"] == rec["execId"] for f in self._live_fills):
            return  # duplicate delivery guard
        self._live_fills.append(rec)
        self._save_live_fills()
        self.logger.info("LIVE fill: %s %s %d @ %.2f (%s, order %d)",
                         rec["side"], sym, rec["qty"], rec["price"], role, oid)
        self._maybe_amend_last_close()

    def _amend_trade_csv_row(self, et: str, entry_vwap: float, exit_vwap: float,
                             real_pnl: float, fills: list) -> bool:
        """Rewrite one live CSV row with real fill prices/PnL. Same schema."""
        path = self.cfg["live_v14_0_o"]["trade_log_csv"]
        if not os.path.exists(path):
            return False
        rows = list(csv.DictReader(open(path, encoding="utf-8")))
        last_exit = ""
        for f in fills:
            if f["role"] == "EXIT" and f["time"] > last_exit:
                last_exit = f["time"]
        found = False
        for r in rows:
            if r.get("entry_time") == et and r.get("strategy") == "V14.0_O":
                r["entry_px"] = f"{entry_vwap:.2f}"
                r["exit_px"] = f"{exit_vwap:.2f}"
                r["pnl_usd"] = f"{real_pnl:.2f}"
                if last_exit:
                    r["exit_time"] = last_exit
                found = True
                break
        if not found:
            return False
        tmp = path + ".tmp"
        with open(tmp, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=TRADE_FIELDS)
            w.writeheader()
            w.writerows(rows)
        os.replace(tmp, path)
        return True

    def _compute_effective_risk_mult(self, dd: float, persist_downgrade: bool = True) -> float:
        """Compute effective sizing multiplier combining PE-A tier and DD throttle."""
        lc = self.live_cfg
        pe_cfg = lc.get("progressive_exposure", {})
        if pe_cfg.get("enabled", True):
            if dd >= float(pe_cfg.get("dd_probe_trigger", 0.025)) and self.state.get("pe_tier", 2) == 2:
                self.state["pe_tier"] = 0
                if persist_downgrade:
                    self._save_state()
            tier_str = str(self.state.get("pe_tier", 2))
            pe_mult = float(pe_cfg.get("tier_mults", {"0": 0.35, "1": 0.65, "2": 1.0}).get(tier_str, 1.0))
        else:
            pe_mult = 1.0
        dd_thr = lc["dd_mult_2"] if dd >= lc["dd_throttle_2"] else (lc["dd_mult_1"] if dd >= lc["dd_throttle_1"] else 1.0)
        return min(pe_mult, dd_thr)

    def _pe_tier_label(self) -> str:
        pe_cfg = self.cfg["live_v14_0_o"].get("progressive_exposure", {})
        tier_str = str(self.state.get("pe_tier", 2))
        return str(pe_cfg.get("tier_labels", {}).get(tier_str, "FULL (1.00x)"))

    def _update_pe_on_close(self, pnl_val: float, dd: float) -> None:
        """Update PE-A Progressive Exposure tier and consecutive global loss count."""
        pe_cfg = self.cfg["live_v14_0_o"].get("progressive_exposure", {})
        if pnl_val > 0:
            self.state["consec_global_loss"] = 0
            if pe_cfg.get("enabled", True):
                if dd < float(pe_cfg.get("dd_full_restore", 0.010)):
                    self.state["pe_tier"] = 2
                elif self.state.get("pe_tier", 2) < 2:
                    self.state["pe_tier"] = self.state.get("pe_tier", 0) + 1
                    self.logger.info("PE-A UPGRADE -> Tier %d", self.state["pe_tier"])
        else:
            self.state["consec_global_loss"] = self.state.get("consec_global_loss", 0) + 1
            if pe_cfg.get("enabled", True):
                if dd >= float(pe_cfg.get("dd_probe_trigger", 0.025)) or self.state["consec_global_loss"] >= int(pe_cfg.get("global_loss_probe_trigger", 2)):
                    self.state["pe_tier"] = 0
                    self.logger.warning("PE-A DOWNGRADE -> PROBE (0.35x) | DD=%.2f%% ConsecLoss=%d", dd * 100, self.state["consec_global_loss"])

    def _maybe_amend_last_close(self) -> None:
        """If a closed trade's fills are complete, rewrite its CSV row
        with real fill prices/PnL and fix the state win/loss counters.

        Amends are scoped by trade_et, so this may run while a NEW
        position is already open (fills for the two trades never mix).
        Pending closes are kept in a list so one is never lost when the
        next trade closes first.
        """
        if not self._pending_amends:
            return
        for lc in list(self._pending_amends):
            et = lc["et"]
            fills = [f for f in self._live_fills if f.get("trade_et") == et]
            init_qty = int(lc["init_mes_eq"])
            ent = [f for f in fills if f["role"] == "ENTRY"]
            ext = [f for f in fills if f["role"] == "EXIT"]
            ent_qty = sum(f["qty_mes_eq"] for f in ent)
            ext_qty = sum(f["qty_mes_eq"] for f in ext)
            if ent_qty < init_qty or ext_qty < init_qty:
                continue  # fills still arriving; wait
            entry_vwap = sum(f["qty_mes_eq"] * f["price"] for f in ent) / ent_qty
            exit_vwap = sum(f["qty_mes_eq"] * f["price"] for f in ext) / ext_qty
            comm = sum(f["commission"] for f in fills)
            pnl = 0.0
            for f in fills:
                sign = 1 if f["side"] == "BOT" else -1
                pnl += -sign * f["qty_mes_eq"] * f["price"] * 5.0
            real_pnl = round(pnl - comm, 2)
            if not self._amend_trade_csv_row(et, entry_vwap, exit_vwap, real_pnl, fills):
                self.logger.warning("LIVE amend: CSV row not found for %s", et)
                continue
            model_pnl = float(lc["model_pnl"])
            if model_pnl > 0:
                self.state["wins"] -= 1; self.state["gross_win"] -= model_pnl
            else:
                self.state["losses"] -= 1; self.state["gross_loss"] -= (-model_pnl)
            if real_pnl > 0:
                self.state["wins"] += 1; self.state["gross_win"] += real_pnl
            else:
                self.state["losses"] += 1; self.state["gross_loss"] += (-real_pnl)
            if (real_pnl > 0) != (model_pnl > 0) and "pre_pe_tier" in lc:
                self.state["pe_tier"] = lc["pre_pe_tier"]
                self.state["consec_global_loss"] = lc["pre_consec_global_loss"]
                self._update_pe_on_close(real_pnl, float(lc.get("close_dd", 0.0)))
            self._save_state()
            self.logger.info("LIVE amend %s: entry %.2f exit %.2f pnl %.2f (model %.2f, comm %.2f)",
                             et, entry_vwap, exit_vwap, real_pnl, model_pnl, comm)
            # Telegram close notification with REAL fill prices (dynamic text:
            # version/strategy come from config at runtime, never hardcoded).
            # If a model-price notice already went out (stale-close fallback),
            # only send a correction when the real PnL differs by > $5.
            try:
                tg = getattr(self, "_tg", None)
                if tg is not None:
                    _base = dict(version=str(self.cfg.get("version", "")),
                                 live_name=str(self.cfg.get("live_v14_0_o", {}).get("name", "V14.0_O")),
                                 sub=lc["sub"], side=int(lc["side"]),
                                 mes_eq_qty=int(init_qty),
                                 entry_px=float(entry_vwap), exit_px=float(exit_vwap),
                                 pnl=float(real_pnl), commission=float(comm),
                                 reason=str(lc["reason"]), exit_time=str(lc["exit_time"]),
                                 equity=float(self._get_equity()))
                    if lc.get("tg_notified"):
                        if abs(real_pnl - float(lc.get("model_pnl", real_pnl))) > 5.0:
                            tg.notify_close_correction(model_pnl=float(lc["model_pnl"]), **_base)
                    else:
                        tg.notify_close(price_source="fill", **_base)
            except Exception as e:
                self.logger.warning("Telegram close notify failed: %s", e)
            self._pending_amends.remove(lc)
            self._live_fills = [f for f in self._live_fills if f.get("trade_et") != et]
        self._save_live_fills()
    def _record_live_close(self, ts: datetime, exit_px: float, reason: str) -> None:
        pos = self.state["pos"]
        if not pos:
            return
        eq = self._get_equity()
        if self.state["init_equity"] <= 0:
            self.state["init_equity"] = eq
        self.state["peak_equity"] = max(self.state["peak_equity"], eq)
        dd = (self.state["peak_equity"] - eq) / self.state["peak_equity"] if self.state["peak_equity"] > 0 else 0.0
        self.state["max_dd"] = max(self.state["max_dd"], dd)

        est_pnl = round(pos.get("realized_pnl", 0.0) + (exit_px - pos["entry"]) * pos["side"] * (pos["rem_es"] * 10 + pos["rem_mes"]) * 5.0, 2)
        pre_pe_tier = self.state.get("pe_tier", 2)
        pre_consec_global_loss = self.state.get("consec_global_loss", 0)
        if est_pnl > 0:
            self.state["wins"] += 1; self.state["gross_win"] += est_pnl
        else:
            self.state["losses"] += 1; self.state["gross_loss"] += (-est_pnl)
        self._update_pe_on_close(est_pnl, dd)

        append_trade_csv(self.cfg["live_v14_0_o"]["trade_log_csv"], {
            "strategy": "V14.0_O", "mode": "LIVE", "sub": pos["sub"], "side": pos["side"],
            "entry_time": pos["et"], "exit_time": ts.isoformat(),
            "lots_mes_eq": pos["init_es"] * 10 + pos["init_mes"],
            "entry_px": pos["entry"], "exit_px": round(exit_px, 2),
            "pnl_usd": est_pnl, "reason": reason, "equity_after": round(eq, 2)
        })
        self.state["pos"] = None
        self._save_state()
        # Stash the model close for amendment once the real fills land.
        # (SL closes: fills already arrived, so the amend runs at once;
        #  Hub-initiated closes: exit fills arrive seconds after the
        #  orders are placed, the amend lands in _on_exec_details.)
        self._pending_amends.append({
            "et": pos["et"], "sub": pos["sub"], "side": pos["side"],
            "init_mes_eq": pos["init_es"] * 10 + pos["init_mes"],
            "model_pnl": est_pnl, "model_entry": pos["entry"],
            "model_exit": round(exit_px, 2), "reason": reason,
            "exit_time": ts.isoformat(),
            "pre_pe_tier": pre_pe_tier,
            "pre_consec_global_loss": pre_consec_global_loss,
            "close_dd": dd,
        })
        self._save_live_fills()
        self._maybe_amend_last_close()

    # ---- Live connection status (dashboard) ----
    def _watchdog_check(self, now: datetime) -> bool:
        """Return True when the process should exit for a supervised restart:
        the API socket has been down for longer than the reconnect grace.
        Never raises. Pure check (no exit, no Telegram) so tests can call it."""
        try:
            if not self._auto_reconnect_enabled:
                return False
            try:
                connected = bool(self.ib.isConnected())
            except Exception:
                connected = False
            if connected:
                return False
            last = self._conn.get("last_disconnect_at")
            if not last:
                # Socket down but no disconnect event fired: stamp it and
                # wait out the grace before deciding.
                self._conn["last_disconnect_at"] = now.isoformat()
                try:
                    self._save_connection_status()
                except Exception:
                    pass
                return False
            try:
                down_s = (now - datetime.fromisoformat(str(last))).total_seconds()
            except Exception:
                return False
            return down_s >= self._reconnect_grace_s
        except Exception as e:
            self.logger.warning("Watchdog check failed: %s", e)
            return False

    def _connection_watchdog(self) -> None:
        """Daemon thread: if the API socket stays down past the grace, exit
        so systemd restarts the Hub (proven startup path). The async
        disconnect Telegram gets the grace period to send before we exit."""
        while True:
            try:
                time.sleep(self._watchdog_interval_s)
                if self._watchdog_check(datetime.now(self.tz)):
                    self.logger.warning(
                        "IBKR API down for >= %.0fs; exiting for supervised restart "
                        "(systemd restarts in 15s).", self._reconnect_grace_s)
                    try:
                        self._save_connection_status()
                    except Exception:
                        pass
                    time.sleep(1.0)  # last chance for the async Telegram send
                    os._exit(3)
            except Exception as e:
                self.logger.warning("Connection watchdog error: %s", e)

    def _on_ib_connected(self) -> None:
        """ib_insync connectedEvent: socket (re)connected."""
        try:
            now = datetime.now(self.tz)
            self._conn["connected"] = True
            self._conn["connected_since"] = now.isoformat()
            self.logger.info("IBKR API connected (Gateway %s:%s).",
                             self.cfg["ibkr"].get("host"), self.cfg["ibkr"].get("port"))
            self._save_connection_status()
        except Exception as e:
            self.logger.warning("Connect handler failed: %s", e)

    def _on_ib_disconnected(self) -> None:
        """ib_insync disconnectedEvent: API socket dropped. The dashboard
        shows this immediately, the disconnect Telegram is queued, and the
        connection watchdog exits the process after the grace so systemd
        restarts the Hub (supervised auto-reconnect)."""
        try:
            now = datetime.now(self.tz)
            self._conn["connected"] = False
            self._conn["last_disconnect_at"] = now.isoformat()
            self._conn["disconnect_count"] = int(self._conn.get("disconnect_count") or 0) + 1
            self.logger.warning("IBKR API disconnected (count=%d).", self._conn["disconnect_count"])
            self._tg_notify_connection("disconnected", f"斷線第 {self._conn['disconnect_count']} 次")
            self._save_connection_status()
        except Exception as e:
            self.logger.warning("Disconnect handler failed: %s", e)

    def _on_ib_error(self, reqId: int, errorCode: int, errorString: str, contract: Any) -> None:
        """ib_insync errorEvent. Only connectivity codes (100/101/102/1100/
        1101/1102) touch the status; everything else is ignored here (the
        hub already logs it elsewhere)."""
        try:
            now = datetime.now(self.tz)
            if errorCode in (100, 101, 102, 1100, 1101, 1102):
                self._conn["last_error"] = {
                    "code": int(errorCode),
                    "msg": str(errorString)[:200],
                    "at": now.isoformat(),
                }
            if errorCode in (1101, 1102):
                self._conn["connected"] = True
                if not self._conn.get("connected_since"):
                    self._conn["connected_since"] = now.isoformat()
                self.logger.info("IBKR connectivity restored (error %d).", errorCode)
                self._tg_notify_connection("restored", f"錯誤 {errorCode} • 斷線第 {int(self._conn.get('disconnect_count') or 0)} 次後恢復")
            if errorCode == 1100:
                self._conn["connected"] = False
                if not self._conn.get("last_disconnect_at"):
                    self._conn["last_disconnect_at"] = now.isoformat()
            if errorCode in (1100, 1101, 1102):
                self._save_connection_status()
        except Exception as e:
            self.logger.warning("IB error handler failed: %s", e)

    def _connection_status(self) -> dict[str, Any]:
        """Build the dashboard connection-status payload. The live socket
        check is the truth for 'connected'; the event cache supplies the
        history (since / last disconnect / count)."""
        ic = self.cfg["ibkr"]
        now = datetime.now(self.tz)
        try:
            live_connected = bool(self.ib.isConnected())
        except Exception:
            live_connected = False
        connected = live_connected
        if connected and not self._conn.get("connected_since"):
            self._conn["connected_since"] = now.isoformat()
        if not connected and self._conn.get("connected") and not self._conn.get("last_disconnect_at"):
            self._conn["last_disconnect_at"] = now.isoformat()
        self._conn["connected"] = connected
        last_ok = self._conn.get("last_account_ok_at")
        acct_ok = False
        acct_age_s = None
        if last_ok:
            try:
                acct_age_s = (now - datetime.fromisoformat(str(last_ok))).total_seconds()
                acct_ok = bool(connected and acct_age_s is not None and acct_age_s <= 600)
            except Exception:
                acct_ok = False
        last_bar = None
        try:
            b5 = getattr(self, "b5", None)
            if isinstance(b5, dict) and b5.get("k") is not None:
                last_bar = b5["k"].isoformat()
        except Exception:
            last_bar = None
        return {
            "updated_at_et": now.isoformat(),
            "hub_version": str(self.cfg.get("version", "")),
            "gateway": {
                "host": str(ic.get("host", "127.0.0.1")),
                "port": int(ic.get("port", 4004)),
                "connected": connected,
                "connected_since_et": self._conn.get("connected_since"),
                "last_disconnect_at_et": self._conn.get("last_disconnect_at"),
                "disconnect_count": int(self._conn.get("disconnect_count") or 0),
                "last_error": self._conn.get("last_error"),
            },
            "paper_account": {
                "account_id": str(ic.get("account_id", "")),
                "connected": acct_ok,
                "equity_usd": self._conn.get("last_equity_usd"),
                "last_update_at_et": last_ok,
                "last_update_age_s": (round(acct_age_s) if acct_age_s is not None else None),
            },
            "data_feed": {
                "last_5m_bar_et": last_bar,
            },
        }

    def _tg_notify_connection(self, event: str, detail: str = "") -> None:
        """Telegram 連線事件通知 (never raises, never blocks trading).
        Only fires on real transitions: disconnect / restore / startup connect."""
        try:
            tg = getattr(self, "_tg", None)
            if tg is None:
                return
            now_et = datetime.now(self.tz)
            now_hkt = now_et.astimezone(ZoneInfo("Asia/Hong_Kong"))
            tg.notify_connection(
                event=event,
                version=str(self.cfg.get("version", "")),
                live_name=str(self.cfg.get("live_v14_0_o", {}).get("name", "")),
                when_et=now_et.strftime("%m-%d %H:%M"),
                when_hkt=now_hkt.strftime("%m-%d %H:%M"),
                detail=detail,
            )
        except Exception as e:
            self.logger.warning("Telegram connection notify failed: %s", e)

    def _save_connection_status(self) -> None:
        try:
            atomic_write_json(self._conn_path, self._connection_status())
        except Exception as e:
            self.logger.warning("Failed to save connection status: %s", e)

    def _write_telemetry(self, ts: datetime, f5: Optional[dict[str, Any]], price: float) -> None:
        """Display-only V14 decision telemetry (5M features, S1/S3 diagnosis,
        gates, live position). Written every 5M bar + every 1H bar."""
        lc = self.live_cfg
        eq = self._get_equity()
        sess = (ts + timedelta(days=1) if ts.hour >= 18 else ts).strftime("%Y-%m-%d")
        halted = self.state.get("halted_session") == sess
        peak = max(self.state.get("peak_equity", 0.0), eq)
        dd = (peak - eq) / peak if peak > 0 else 0.0
        thr = self._compute_effective_risk_mult(dd, persist_downgrade=False)

        def _cool(side: int) -> Optional[str]:
            cu = self.state.get("cool_until", {}).get(str(side), "")
            if cu:
                try:
                    if ts < datetime.fromisoformat(cu):
                        return cu
                except ValueError:
                    pass
            return None

        pos = self.state.get("pos")
        live_pos = None
        if pos:
            et = datetime.fromisoformat(pos["et"])
            remain_min = max(0, int(lc["time_stop_hours"] * 60 - (ts - et).total_seconds() // 60))
            q = pos["rem_es"] * 10 + pos["rem_mes"]
            live_pos = {
                "sub": pos["sub"], "side": pos["side"], "entry": pos["entry"],
                "qty_es": pos["rem_es"], "qty_mes": pos["rem_mes"],
                "sl": pos["sl"], "tp1": pos["tp1"], "tp2": pos["tp2"], "tp3": pos["tp3"],
                "tp1_hit": pos["tp1_hit"], "tp2_hit": pos["tp2_hit"],
                "entry_time": pos["et"], "time_stop_in_min": remain_min,
                "unreal_usd": round(pos.get("realized_pnl", 0.0) + (price - pos["entry"]) * pos["side"] * q * 5.0, 2),
            }
        f5sub = None
        if f5:
            f5sub = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in f5.items()
                     if k in ("atr", "adx", "adx_prev", "rsi2_prev", "ema20", "ema50", "ema200",
                              "bh16", "bl16", "box16", "bar_atr", "cpos", "ac", "hr")}
        if f5 and self.live_type == "V15_5M":
            diag = diagnose_v15(f5, lc)
            in_active = f5["hr"] in set(lc.get("active_hours_et", [22, 23, 0, 1, 2, 3, 4, 5, 6, 7, 8]))
            is_deadzone = not in_active
        elif f5:
            diag = diagnose_v14(f5, lc.get("min_sl_pts", 3.0))
            is_deadzone = (f5["hr"] in {16, 17, 18, 19, 20})
        else:
            diag = None
            is_deadzone = None

        strat_id = "v15.25" if "15.25" in str(lc.get("name", "")) else ("v15.2" if "15.2" in str(lc.get("name", "")) else "v15")
        strat_name = lc.get("name") or ("V15.25-OFFICIAL-MES-ES" if self.live_type == "V15_5M" else "V14.0_O")
        tele = {
            "strategy": {
                "id": strat_id,
                "name": strat_name,
                "version": lc.get("version", "15.25.0" if self.live_type == "V15_5M" else "14.0.0"),
                "type": self.live_type,
                "timeframe": "5M",
                "description": lc.get("description", ("V15.25 官方鎖定版 · 專注 S3 乖離回歸 (ET 22–08) · 1-Tick 限價" if self.live_type == "V15_5M" else "V14.0_O 官方版 · S1 箱體反轉 + S3 乖離回歸")),
                "entry_order_type": lc.get("entry_order_type", "LIMIT_1TICK" if self.live_type == "V15_5M" else "MKT"),
                "risk_pct": lc.get("risk_pct", 0.025),
                "active_subsystems": ["S3"] if self.live_type == "V15_5M" else ["S1", "S3"],
                "active_hours": lc.get("active_hours_et", [22, 23, 0, 1, 2, 3, 4, 5, 6, 7, 8]) if self.live_type == "V15_5M" else None,
                "deadzone_hours": [16, 17, 18, 19, 20] if self.live_type != "V15_5M" else [h for h in range(24) if h not in set(lc.get("active_hours_et", [22, 23, 0, 1, 2, 3, 4, 5, 6, 7, 8]))],
                "be_trigger_r": lc.get("be_trigger_r", 0.7 if self.live_type == "V15_5M" else 1.0),
                "be_offset_pts": lc.get("be_offset_pts", 0.25 if self.live_type == "V15_5M" else 0.0),
                "tp_multipliers": lc.get("tp_multipliers", [1.2, 2.2, 3.2] if self.live_type == "V15_5M" else [1.0, 2.0, 3.0]),
                "time_stop_hours": lc.get("time_stop_hours", 6.0),
            },
            "updated_at_et": ts.isoformat(),
            "price": round(price, 2),
            "bar_5m": f5["ts"].isoformat() if f5 else None,
            "f5": f5sub,
            "diag": diag,
            "gates": {
                "deadzone": is_deadzone,
                "breaker_halted": halted,
                "dd_pct": round(dd * 100, 2),
                "throttle": thr,
                "cool_long_until": _cool(1),
                "cool_short_until": _cool(-1),
                "consec_loss": self.state.get("consec_loss", {}),
                "pe_tier": self.state.get("pe_tier", 2),
                "pe_label": self._pe_tier_label(),
                "consec_global_loss": self.state.get("consec_global_loss", 0),
            },
            "live": {"pos": live_pos, "equity": round(eq, 2)},
        }
        lb_base = Path(self.cfg["shadow_hub"]["leaderboard_json"])
        atomic_write_json(lb_base.with_name("v14_telemetry.json"), tele)
        atomic_write_json(lb_base.with_name("v15_telemetry.json"), tele)
        atomic_write_json(lb_base.with_name("telemetry.json"), tele)
        # Keep the dashboard connection file fresh on the same 5M cadence.
        self._save_connection_status()

    def _write_v14_trades(self, price: float) -> None:
        """Display-only latest 10 V14 pairs (live + shadows): closed pairs from
        the trade CSVs plus currently open positions as OPEN rows."""
        rows: list[dict[str, Any]] = []
        for src in (self.cfg["live_v14_0_o"]["trade_log_csv"], self.cfg["shadow_hub"]["shadow_trades_csv"]):
            if os.path.exists(src):
                with open(src, newline="", encoding="utf-8") as fh:
                    for r in csv.DictReader(fh):
                        rows.append({
                            "strategy": r["strategy"], "mode": r["mode"], "sub": r["sub"],
                            "side": int(r["side"]), "open_time": r["entry_time"], "close_time": r["exit_time"],
                            "qty_mes_eq": int(float(r["lots_mes_eq"])),
                            "entry_px": float(r["entry_px"]), "exit_px": float(r["exit_px"]),
                            "pnl_usd": round(float(r["pnl_usd"]), 2), "reason": r["reason"],
                            "status": "CLOSED",
                        })
        strat_name = self.live_cfg.get("name") or ("V15.25-OFFICIAL-MES-ES" if self.live_type == "V15_5M" else "V14.0_O")
        p = self.state.get("pos")
        if p:
            q = p["rem_es"] * 10 + p["rem_mes"]
            rows.append({
                "strategy": strat_name, "mode": "LIVE", "sub": p["sub"], "side": p["side"],
                "open_time": p["et"], "close_time": None,
                "qty_mes_eq": q, "entry_px": p["entry"], "exit_px": None,
                "pnl_usd": round(p.get("realized_pnl", 0.0) + (price - p["entry"]) * p["side"] * q * 5.0, 2),
                "reason": "OPEN", "status": "OPEN",
            })
        for sh in self.shadows:
            sp = sh.pos
            if sp is not None:
                rows.append({
                    "strategy": sh.id, "mode": "SHADOW", "sub": sp["sub"], "side": sp["side"],
                    "open_time": sp["et"] if isinstance(sp["et"], str) else sp["et"].isoformat(), "close_time": None,
                    "qty_mes_eq": sp["rem"], "entry_px": sp["entry"], "exit_px": None,
                    "pnl_usd": round(sp.get("pnl", 0.0) + (price - sp["entry"]) * sp["side"] * sp["rem"] * 5.0, 2),
                    "reason": "OPEN", "status": "OPEN",
                })
        rows.sort(key=lambda r: r["close_time"] or r["open_time"], reverse=True)
        trades_top10 = rows[:10]
        out_base = Path(str(Path(self.cfg["shadow_hub"]["leaderboard_json"])))
        atomic_write_json(out_base.with_name("v14_trades.json"), trades_top10)
        atomic_write_json(out_base.with_name("v15_trades.json"), trades_top10)
        atomic_write_json(out_base.with_name("trades_recent.json"), trades_top10)

    def _live_snapshot(self) -> dict[str, Any]:
        eq = self._get_equity() if self.ib.isConnected() else (self.state["peak_equity"] or 30000.0)
        init_eq = self.state["init_equity"] or eq
        st_eq = self.state["session_start_equity"] or eq
        tot = self.state["wins"] + self.state["losses"]
        pf = round(self.state["gross_win"] / self.state["gross_loss"], 2) if self.state["gross_loss"] > 0 else (99.0 if self.state["gross_win"] > 0 else 0.0)
        p = self.state["pos"]
        strat_name = self.live_cfg.get("name") or self.live_cfg.get("id") or "V15.25-OFFICIAL-MES-ES"
        return {
            "strategy": strat_name, "mode": "LIVE", "equity": round(eq, 2),
            "total_ret_pct": round((eq / init_eq - 1.0) * 100, 2) if init_eq > 0 else 0.0,
            "daily_pnl": round(eq - st_eq, 2),
            "mdd_pct": round(self.state["max_dd"] * 100, 2), "trades": tot,
            "wr_pct": round(self.state["wins"] / tot * 100, 2) if tot > 0 else 0.0,
            "pf": pf, "pe_tier": self._pe_tier_label(), "open_pos": "FLAT" if p is None else f"{p['sub']}({p['side']})"
        }

    def _daily_export_loop(self) -> None:
        """Timer-based daily export (ET 17:00+). Wakes every 60s; once the ET
        hour reaches 17 on a weekday for a day that has not been exported
        yet, run the export. Weekdays only: futures do not trade on
        Saturday, and Sunday 17:00 ET is before the Sunday 18:00 open, so
        there is nothing to export on weekends (Sunday evening trades belong
        to Monday's session and are included in Monday's export). The
        last_export_date guard inside export_daily_report_to_drive keeps it
        to once per day. Runs in a daemon thread so it never blocks the
        real-time bar loop; the export itself only reads the account cache
        and writes files (atomic writes)."""
        while True:
            try:
                time.sleep(60)
                now_et = datetime.now(self.tz)
                if (now_et.weekday() < 5 and now_et.hour >= 17
                        and self.state.get("last_export_date") != now_et.strftime("%Y-%m-%d")):
                    self.export_daily_report_to_drive(now_et)
                self._tg_maybe_notify_stale_close(now_et)
            except Exception as e:
                self.logger.error("Daily export timer error: %s", e)

    def _tg_maybe_notify_stale_close(self, now_et: datetime) -> None:
        """Fallback: if a close's fills never complete, notify once with
        model prices (flagged as such) instead of staying silent forever.
        Runs on the existing 60s timer tick; never raises."""
        try:
            tg = getattr(self, "_tg", None)
            if tg is None:
                return
            for lc in list(self._pending_amends):
                if lc.get("tg_notified"):
                    continue
                try:
                    exit_dt = datetime.fromisoformat(str(lc["exit_time"]))
                except Exception:
                    continue
                if exit_dt.tzinfo is None:
                    exit_dt = exit_dt.replace(tzinfo=self.tz)
                if (now_et - exit_dt).total_seconds() < 180:
                    continue
                tg.notify_close(version=str(self.cfg.get("version", "")),
                                live_name=str(self.cfg.get("live_v14_0_o", {}).get("name", "V14.0_O")),
                                sub=lc["sub"], side=int(lc["side"]),
                                mes_eq_qty=int(lc["init_mes_eq"]),
                                entry_px=float(lc["model_entry"]), exit_px=float(lc["model_exit"]),
                                pnl=float(lc["model_pnl"]), commission=0.0,
                                reason=str(lc["reason"]), exit_time=str(lc["exit_time"]),
                                equity=float(self._get_equity()), price_source="model")
                lc["tg_notified"] = True
            self._save_live_fills()
        except Exception as e:
            self.logger.warning("Telegram stale-close check failed: %s", e)
    def export_daily_report_to_drive(self, now_et: datetime) -> None:
        dc = self.cfg.get("daily_drive_export", {})
        if not dc.get("enabled", False):
            return
        day_str = now_et.strftime("%Y-%m-%d")
        if self.state.get("last_export_date") == day_str:
            return

        out_dir = Path(dc["local_reports_dir"]) / day_str
        out_dir.mkdir(parents=True, exist_ok=True)

        rows = [self._live_snapshot()] + [sh.snapshot() for sh in self.shadows]
        sum_csv = out_dir / f"V14_6策略每日對照總表_{day_str}.csv"
        fields = ["strategy", "mode", "equity", "total_ret_pct", "daily_pnl", "mdd_pct", "trades", "wr_pct", "pf", "open_pos"]
        with open(sum_csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader(); w.writerows(rows)

        det_csv = out_dir / f"V14_6策略交易明細_{day_str}.csv"
        with open(det_csv, "w", newline="", encoding="utf-8-sig") as out_f:
            w = csv.writer(out_f)
            w.writerow(TRADE_FIELDS)
            for src in (self.cfg["live_v14_0_o"]["trade_log_csv"], self.cfg["shadow_hub"]["shadow_trades_csv"]):
                if os.path.exists(src):
                    with open(src, "r", encoding="utf-8") as in_f:
                        r = csv.reader(in_f)
                        next(r, None)
                        for line in r:
                            w.writerow(line)

        md_path = out_dir / f"V14_每日簡報_{day_str}.md"
        lines = [
            f"# V14 六策略每日實盤與影子對照簡報 ({day_str})",
            "",
            "| 策略 | 模式 | 淨值 (USD) | 累計回報 | 當日損益 | MDD | 交易數 | 勝率 | PF | 當前持倉 |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
        for r in rows:
            lines.append(f"| **{r['strategy']}** | {r['mode']} | ${r['equity']:,.2f} | {r['total_ret_pct']:+.2f}% | ${r['daily_pnl']:+,.2f} | {r['mdd_pct']:.2f}% | {r['trades']} | {r['wr_pct']:.1f}% | {r['pf']:.2f} | {r['open_pos']} |")
        md_path.write_text("\n".join(lines), encoding="utf-8")

        for sh in self.shadows:
            sh.day_start_eq = sh.eq
        self.state["last_export_date"] = day_str
        self._save_state()
        self._save_shadow_state_and_leaderboard()

        if dc.get("rclone_enabled", False):
            target = f"{dc['rclone_remote_dir']}/{day_str}"
            try:
                subprocess.Popen(["rclone", "copy", str(out_dir), target, "--quiet"])
                self.logger.info("Triggered background rclone sync -> %s", target)
            except Exception as e:
                self.logger.error("rclone sync trigger failed: %s", e)

    # --- Live V14.0_O Execution ---
    def _check_daily_breaker(self, eq: float, now_et: datetime) -> bool:
        sess = (now_et + timedelta(days=1) if now_et.hour >= 18 else now_et).strftime("%Y-%m-%d")
        if self.state["init_equity"] <= 0:
            self.state["init_equity"] = eq
        if self.state["session_date"] != sess:
            self.state["session_date"] = sess; self.state["session_start_equity"] = eq; self.state["halted_session"] = ""
        if eq > self.state["peak_equity"]:
            self.state["peak_equity"] = eq
        self._save_state()
        if self.state["halted_session"] == sess:
            return True
        st_eq = self.state["session_start_equity"]
        if st_eq > 0 and (st_eq - eq) / st_eq >= self.cfg["live_v14_0_o"]["daily_loss_breaker_pct"]:
            self.logger.error("DAILY 2%% LOSS BREAKER HIT! Flattening V14.0_O.")
            self._live_flatten(now_et, 0.0, "DAILY_BREAKER")
            self.state["halted_session"] = sess; self._save_state()
            return True
        return False

    def _live_flatten(self, ts: datetime, ref_px: float, reason: str) -> None:
        for t in self.ib.openTrades():
            if t.contract.symbol in {"ES", "MES"}:
                self.ib.cancelOrder(t.order)
        for p in self.ib.positions():
            if p.contract.symbol in {"ES", "MES"} and p.position != 0:
                # NOTE: contracts from positions() are already qualified; do NOT call
                # qualifyContracts() here (blocking call, throws inside callbacks).
                act = "SELL" if p.position > 0 else "BUY"
                self._place_live_order(p.contract, MarketOrder(act, abs(int(p.position)), outsideRth=True, tif="DAY"), "EXIT",
                                      trade_et=(self.state["pos"]["et"] if self.state.get("pos") else ""))
        self._record_live_close(ts, ref_px or (self.state["pos"]["entry"] if self.state["pos"] else 0.0), reason)

    def _live_place_stop(self, side: int, es_q: int, mes_q: int, sl_px: float, trade_et: str = "") -> None:
        act = "SELL" if side == 1 else "BUY"
        sl = snap_tick(sl_px)
        if es_q > 0:
            self._place_live_order(self.es_c, StopOrder(act, es_q, sl, outsideRth=True, tif="DAY"), "EXIT", trade_et=trade_et)
        if mes_q > 0:
            self._place_live_order(self.mes_c, StopOrder(act, mes_q, sl, outsideRth=True, tif="DAY"), "EXIT", trade_et=trade_et)

    def _live_manage_bar(self, ts: datetime, h: float, l: float, c: float) -> None:
        pos = self.state["pos"]
        if not pos:
            return
        live_qty = sum(abs(int(p.position)) for p in self.ib.positions() if p.contract.symbol in {"ES", "MES"})
        if live_qty == 0:
            for t in self.ib.openTrades():
                if t.contract.symbol in {"ES", "MES"}:
                    self.ib.cancelOrder(t.order)
            s_key = str(pos["side"])
            if not pos.get("tp1_hit", False) and not pos.get("be_hit", False):
                self.state["consec_loss"][s_key] = self.state["consec_loss"].get(s_key, 0) + 1
                if self.state["consec_loss"][s_key] >= self.cfg["live_v14_0_o"]["consec_loss_cooldown_count"]:
                    self.state["cool_until"][s_key] = (ts + timedelta(hours=self.cfg["live_v14_0_o"]["consec_loss_cooldown_hours"])).isoformat()
                    self.state["consec_loss"][s_key] = 0
            self._record_live_close(ts, pos["sl"], "SL")
            return

        side = pos["side"]
        init_eqv = pos["init_es"] * 10 + pos["init_mes"]

        def close_part(eqv_qty: int, px_ref: float, tag: str) -> None:
            for t in self.ib.openTrades():
                if t.contract.symbol in {"ES", "MES"}:
                    self.ib.cancelOrder(t.order)
            act = "SELL" if side == 1 else "BUY"
            es_c = min(pos["rem_es"], eqv_qty // 10)
            mes_c = min(pos["rem_mes"], eqv_qty - es_c * 10)
            if es_c == 0 and mes_c == 0 and pos["rem_es"] > 0:
                es_c = 1
            closed_eqv = es_c * 10 + mes_c
            if es_c > 0:
                self._place_live_order(self.es_c, MarketOrder(act, es_c, outsideRth=True, tif="DAY"), "EXIT", trade_et=pos["et"]); pos["rem_es"] -= es_c
            if mes_c > 0:
                self._place_live_order(self.mes_c, MarketOrder(act, mes_c, outsideRth=True, tif="DAY"), "EXIT", trade_et=pos["et"]); pos["rem_mes"] -= mes_c
            pos["realized_pnl"] = pos.get("realized_pnl", 0.0) + (px_ref - pos["entry"]) * side * closed_eqv * 5.0 - calc_comm(closed_eqv)
            self.logger.info("V14.0_O %s partial close: ES=%d MES=%d", tag, es_c, mes_c)

        # Break-Even check (e.g. V15.25: BE @ +0.70R -> +0.25pt)
        be_trig = float(lc.get("be_trigger_r", 0.0))
        if be_trig > 0 and not pos.get("be_hit", False):
            if (h >= pos["entry"] + be_trig * pos["r"]) if side == 1 else (l <= pos["entry"] - be_trig * pos["r"]):
                pos["be_hit"] = True
                be_off = float(lc.get("be_offset_pts", 0.25))
                be_px = snap_tick(pos["entry"] + side * be_off)
                if (side == 1 and be_px > pos["sl"]) or (side == -1 and be_px < pos["sl"]):
                    pos["sl"] = be_px
                    for t in self.ib.openTrades():
                        if t.contract.symbol in {"ES", "MES"}:
                            self.ib.cancelOrder(t.order)
                    self._live_place_stop(side, pos["rem_es"], pos["rem_mes"], pos["sl"], pos["et"])
                    self._save_state()
                    self.logger.info("LIVE BE Triggered: moved SL to %.2f", pos["sl"])

        if not pos["tp1_hit"] and ((h >= pos["tp1"]) if side == 1 else (l <= pos["tp1"])):
            close_part(max(1, init_eqv // 3), pos["tp1"], "TP1")
            pos["tp1_hit"] = True
            tp1_off = float(lc.get("tp1_sl_r_offset", 0.05))
            new_sl = snap_tick(pos["entry"] + side * tp1_off * pos["r"])
            if (side == 1 and new_sl > pos["sl"]) or (side == -1 and new_sl < pos["sl"]):
                pos["sl"] = new_sl
            if pos["rem_es"] + pos["rem_mes"] > 0:
                self._live_place_stop(side, pos["rem_es"], pos["rem_mes"], pos["sl"], pos["et"])
            self._save_state()
        if pos["rem_es"] + pos["rem_mes"] > 0 and not pos["tp2_hit"] and ((h >= pos["tp2"]) if side == 1 else (l <= pos["tp2"])):
            close_part(max(1, init_eqv // 3), pos["tp2"], "TP2")
            pos["tp2_hit"] = True
            if pos["rem_es"] + pos["rem_mes"] > 0:
                self._live_place_stop(side, pos["rem_es"], pos["rem_mes"], pos["sl"], pos["et"])
            self._save_state()
        if pos["rem_es"] + pos["rem_mes"] > 0 and ((h >= pos["tp3"]) if side == 1 else (l <= pos["tp3"])):
            self._live_flatten(ts, pos["tp3"], "TP3_COMPLETE")
            self.state["consec_loss"][str(side)] = 0; self._save_state()
            return
        if (ts - datetime.fromisoformat(pos["et"])).total_seconds() >= self.cfg["live_v14_0_o"]["time_stop_hours"] * 3600.0:
            self._live_flatten(ts, c, "TIME_STOP_6H")

    def _live_try_open(self, ts: datetime, mkt_px: float, sub: str, side: int, r_dist: float) -> None:
        lc = self.live_cfg
        if not lc["enabled"] or self.state["pos"] is not None:
            return
        cu = self.state["cool_until"].get(str(side), "")
        if cu and ts < datetime.fromisoformat(cu):
            return
        eq = self._get_equity()
        if self._check_daily_breaker(eq, ts):
            return
        peak = max(self.state["peak_equity"], eq)
        dd = (peak - eq) / peak if peak > 0 else 0.0
        # Sizing multiplier
        pe_cfg = lc.get("progressive_exposure", {})
        if pe_cfg.get("enabled", False):
            eff_mult = self._compute_effective_risk_mult(dd, persist_downgrade=True)
        else:
            dd_thr1 = float(lc.get("dd_throttle_1", 0.08))
            dd_mult1 = float(lc.get("dd_mult_1", 0.50))
            dd_thr2 = float(lc.get("dd_throttle_2", 0.12))
            dd_mult2 = float(lc.get("dd_mult_2", 0.25))
            if dd >= dd_thr2:
                eff_mult = dd_mult2
            elif dd >= dd_thr1:
                eff_mult = dd_mult1
            else:
                eff_mult = 1.0

        risk_pct = float(lc.get("risk_pct", 0.025))
        max_lots = int(lc.get("max_mes_equiv_lots", 20))
        tot_mes = min(max_lots, int((eq * risk_pct * eff_mult) / (r_dist * 5.0)))
        if tot_mes <= 0:
            return
        auto_route = bool(lc.get("auto_route_10mes_to_1es", True))
        max_es = int(lc.get("max_es_lots", 2))
        raw_es = tot_mes // 10 if auto_route else 0
        es_q = min(max_es, raw_es) if auto_route else 0
        mes_q = (tot_mes - es_q * 10) if auto_route else tot_mes
        act = "BUY" if side == 1 else "SELL"

        order_type = str(lc.get("entry_order_type", "LIMIT_1TICK")).upper()
        if order_type == "LIMIT_1TICK":
            lmt_px = snap_tick(mkt_px + side * 0.25)
            if es_q > 0:
                self._place_live_order(self.es_c, LimitOrder(act, es_q, lmt_px, outsideRth=True, tif="DAY"), "ENTRY", trade_et=ts.isoformat())
            if mes_q > 0:
                self._place_live_order(self.mes_c, LimitOrder(act, mes_q, lmt_px, outsideRth=True, tif="DAY"), "ENTRY", trade_et=ts.isoformat())
            entry_px = lmt_px
        else:
            if es_q > 0:
                self._place_live_order(self.es_c, MarketOrder(act, es_q, outsideRth=True, tif="DAY"), "ENTRY", trade_et=ts.isoformat())
            if mes_q > 0:
                self._place_live_order(self.mes_c, MarketOrder(act, mes_q, outsideRth=True, tif="DAY"), "ENTRY", trade_et=ts.isoformat())
            entry_px = mkt_px

        sl_px = snap_tick(entry_px - side * r_dist)
        self._live_place_stop(side, es_q, mes_q, sl_px, ts.isoformat())
        tps = lc.get("tp_r_levels", [1.2, 2.2, 3.2])
        keep_et = {ts.isoformat()}
        keep_et.update(c_item["et"] for c_item in self._pending_amends)
        self._live_fills = [f for f in self._live_fills if f.get("trade_et") in keep_et]
        self._save_live_fills()
        self.state["pos"] = {
            "sub": sub, "side": side, "et": ts.isoformat(), "entry": entry_px,
            "init_es": es_q, "init_mes": mes_q, "rem_es": es_q, "rem_mes": mes_q,
            "r": r_dist, "sl": sl_px, "realized_pnl": -calc_comm(tot_mes),
            "tp1": snap_tick(entry_px + side * tps[0] * r_dist),
            "tp2": snap_tick(entry_px + side * tps[1] * r_dist),
            "tp3": snap_tick(entry_px + side * tps[2] * r_dist),
            "tp1_hit": False, "tp2_hit": False, "be_hit": False,
        }
        self._save_state()
        # Telegram open notification (dynamic text from config at runtime).
        try:
            tg = getattr(self, "_tg", None)
            if tg is not None:
                _pos = self.state["pos"]
                tg.notify_open(version=str(self.cfg.get("version", "")),
                               live_name=str(self.cfg.get("live_v14_0_o", {}).get("name", "V14.0_O")),
                               sub=sub, side=int(side), es_q=int(es_q), mes_q=int(mes_q),
                               entry_px=float(mkt_px), sl_px=float(sl_px),
                               tp1=float(_pos["tp1"]), tp2=float(_pos["tp2"]), tp3=float(_pos["tp3"]),
                               pe_tier=self._pe_tier_label(), equity=float(eq),
                               time_str=ts.isoformat())
        except Exception as e:
            self.logger.warning("Telegram open notify failed: %s", e)
        self.logger.info("LIVE V14.0_O OPEN %s %s | ES=%d MES=%d @ ~%.2f SL=%.2f", sub, act, es_q, mes_q, mkt_px, sl_px)

    def _on_closed_5m_bar(self, ts: datetime, o: float, h: float, l: float, c: float) -> None:
        # NOTE: the daily export is driven by the timer thread started in
        # start() (_daily_export_loop). The old trigger waited for a 17:00 ET
        # 5M bar, but CME futures halt 17:00-18:00 ET every day, so no 17:xx
        # bar ever arrives and the export could never fire.

        # 1. LIVE runs first
        try:
            self._live_manage_bar(ts, h, l, c)
            f5 = self.ind_5m.update(ts, o, h, l, c)
            if f5 is not None:
                if self.live_type == "V15_5M":
                    sig_live = eval_v15_signal(f5, self.live_cfg)
                    if sig_live is not None:
                        self._live_try_open(ts, c, sig_live[0], sig_live[1], sig_live[2])
                else:
                    sig_live = eval_v14_signal(f5, True, True, self.live_cfg.get("min_sl_pts", 4.5))
                    if sig_live is not None:
                        self._live_try_open(ts, c, sig_live[0], sig_live[1], sig_live[2])
        except Exception as e:
            self.logger.exception("LIVE strategy error: %s", e)
            f5 = None

        # 2. Shadows receive EVERY closed 5M candle for 5M SL/TP/Time-Stop + state persistence
        csv_p = self.cfg["shadow_hub"]["shadow_trades_csv"]
        for sh in self.shadows:
            try:
                sh.on_5m_bar_manage(ts, h, l, c, csv_p)
                if sh.type == "V15_5M" and f5 is not None:
                    s = eval_v15_signal(f5, sh.scfg)
                    if s is not None:
                        sh.try_open(ts, c, s[0], s[1], s[2], 1, csv_p)
                elif sh.type == "V14_5M" and f5 is not None:
                    s = eval_v14_signal(f5, sh.scfg.get("use_s1", True), sh.scfg.get("use_s3", True), float(sh.scfg.get("min_sl_pts", 4.0)))
                    if s is not None:
                        sh.try_open(ts, c, s[0], s[1], s[2], 1, csv_p)
            except Exception as e:
                self.logger.error("Shadow %s 5M error: %s", sh.id, e)

        # Persist shadow_state.json + shadow_leaderboard.json on EVERY 5M candle close
        try:
            self._save_shadow_state_and_leaderboard()
        except Exception as e:
            self.logger.error("Shadow persistence error: %s", e)
        # V14 decision telemetry + latest-10 trades JSON (display only; never affects trading)
        try:
            if f5 is not None:
                self.last_f5 = f5
            self._write_telemetry(ts, getattr(self, "last_f5", None), c)
            self._write_v14_trades(c)
        except Exception as e:
            self.logger.error("V14 telemetry/trades write error: %s", e)


    def _on_closed_1h_bar(self, ts: datetime, o: float, h: float, l: float, c: float) -> None:
        f1h = self.ind_1h.update(ts, o, h, l, c)
        if f1h is None:
            return
        csv_p = self.cfg["shadow_hub"]["shadow_trades_csv"]
        for sh in self.shadows:
            try:
                if sh.type == "V13_1H":
                    s = eval_v13_signal(f1h, self.bull_1d_ema50, allow_s3f=True)
                    if s: sh.try_open(ts, c, s[0], s[1], s[2], s[3], csv_p)
                elif sh.type == "V12_1H":
                    s = eval_v13_signal(f1h, self.bull_1d_ema50, allow_s3f=False)
                    if s: sh.try_open(ts, c, s[0], s[1], s[2], s[3], csv_p)
                elif sh.type == "R6H_1H":
                    s = eval_v14_signal(f1h, True, True, 4.0)
                    if s: sh.try_open(ts, c, s[0], s[1], s[2], 1, csv_p)
                elif sh.type == "V93_1H":
                    s = eval_v93_signal(f1h)
                    if s: sh.try_open(ts, c, s[0], s[1], s[2], 1, csv_p)
            except Exception as e:
                self.logger.error("Shadow %s 1H error: %s", sh.id, e)
        try:
            self._save_shadow_state_and_leaderboard()
        except Exception as e:
            self.logger.error("Shadow 1H persistence error: %s", e)
        # V14 decision telemetry + latest-10 trades JSON (display only; never affects trading)
        try:
            self._write_telemetry(ts, getattr(self, "last_f5", None), c)
            self._write_v14_trades(c)
        except Exception as e:
            self.logger.error("V14 telemetry/trades write error: %s", e)


    def _on_rt_5sec_bar(self, bars: Any, has_new_bar: bool) -> None:
        if not has_new_bar or not bars:
            return
        b = bars[-1]
        ts = b.time.astimezone(self.tz)
        b5_key = ts.replace(minute=(ts.minute // 5) * 5, second=0, microsecond=0)
        if self.b5 is None:
            self.b5 = {"k": b5_key, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
        elif b5_key != self.b5["k"]:
            old = self.b5
            self.b5 = {"k": b5_key, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
            self._on_closed_5m_bar(old["k"], old["o"], old["h"], old["l"], old["c"])
        else:
            self.b5["h"] = max(self.b5["h"], b.high); self.b5["l"] = min(self.b5["l"], b.low); self.b5["c"] = b.close

        b1h_key = ts.replace(minute=0, second=0, microsecond=0)
        if self.b1h is None:
            self.b1h = {"k": b1h_key, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
        elif b1h_key != self.b1h["k"]:
            old = self.b1h
            self.b1h = {"k": b1h_key, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
            self._on_closed_1h_bar(old["k"], old["o"], old["h"], old["l"], old["c"])
        else:
            self.b1h["h"] = max(self.b1h["h"], b.high); self.b1h["l"] = min(self.b1h["l"], b.low); self.b1h["c"] = b.close

    def start(self) -> None:
        ic = self.cfg["ibkr"]
        self.ib.connect(ic["host"], ic["port"], clientId=ic["client_id"])
        # Connection-status events for the dashboard (no trading impact).
        self.ib.connectedEvent += self._on_ib_connected
        self.ib.disconnectedEvent += self._on_ib_disconnected
        self.ib.errorEvent += self._on_ib_error
        self._conn["connected"] = True
        self._conn["connected_since"] = datetime.now(self.tz).isoformat()
        self._save_connection_status()
        self._tg_notify_connection("connected", "Hub 啟動並已連線 Gateway")
        # Subscribe to the streaming account summary so _get_equity() can read
        # the local accountValues() cache inside event callbacks without a
        # blocking call (see _get_equity note).
        self.ib.reqAccountSummary()
        self.mes_c = self._resolve_front(ic["micro_symbol"])
        self.es_c = self._resolve_front(ic["std_symbol"])
        self.logger.info("Connected! MES=%s | ES=%s | 1 Live + %d Persistent Shadows", self.mes_c.localSymbol, self.es_c.localSymbol, len(self.shadows))
        self._warmup_indicators()
        rt_bars = self.ib.reqRealTimeBars(self.es_c, 5, "TRADES", False)
        rt_bars.updateEvent += self._on_rt_5sec_bar
        # Real fill prices for the trade record (see _on_exec_details).
        self.ib.execDetailsEvent += self._on_exec_details
        self.logger.info("Subscribed to execution details (live fill tracking).")
        try:
            self._maybe_amend_last_close()  # pending amend across a restart
        except Exception as e:
            self.logger.error("Pending fill amend failed: %s", e)
        threading.Thread(target=self._daily_export_loop, daemon=True).start()
        threading.Thread(target=self._connection_watchdog, daemon=True).start()
        self.logger.info("Connection watchdog started (auto-reconnect %s, grace %.0fs).",
                         "enabled" if self._auto_reconnect_enabled else "disabled",
                         self._reconnect_grace_s)
        self.logger.info("V15 Hub ACTIVE (V15.25 Live + 4 Shadow Strategies + Daily ET 17:00 Drive Export).")
        self.ib.run()


# Backwards compatibility alias
V14LiveShadowHub = V15LiveShadowHub


if __name__ == "__main__":
    cfg_file = sys.argv[1] if len(sys.argv) > 1 else "v15_hub_config.json"
    hub = V15LiveShadowHub(json.loads(Path(cfg_file).read_text(encoding="utf-8")))
    hub.start()
