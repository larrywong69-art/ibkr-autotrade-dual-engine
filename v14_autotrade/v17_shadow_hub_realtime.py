#!/usr/bin/env python3
"""
v17_shadow_hub_realtime.py — Real-Time High-Frequency Shadow Hub
================================================================
Runs top #2 - #5 strategies from the official 2y 1M backtest ranking:
  🥈 #2: V11.1_OFFICIAL (16H Box + 5M Limit Entry, 1.0% Risk, 1.55R/3.1R/5.5R, 36h Time Stop)
  🥉 #3: V13.0_OFFICIAL (S2 > S1 > S3-F Priority Dispatch, 1.0% Risk, 36h Time Stop)
  🏅 #4: V12.1_OFFICIAL (S1 + S2 Dual Engines, 1.0% Risk, Avoid ET 16-19, 36h Time Stop)
  🏅 #5: V15.2_OFFICIAL (5M S3_EXT_FADE, 2.0% Risk, ET 22-08, BE@0.7R, 6h Time Stop)

High-Frequency Real-Time Features:
  - Subscribes to IBKR 5-second RealTimeBars (port 4004, clientId 140)
  - Real-time 5s tick execution: Limit Touch Fill, SL, BE, TP1/2/3, and Time Stop
    are evaluated EVERY 5 SECONDS without waiting for 5M candle close
  - Zero-lag floating PnL and real-time state & leaderboard updates
  - Zero-reset principle: seamlessly loads and preserves existing shadow_state.json history
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

try:
    from ib_insync import IB, Contract, Future
except ImportError:
    IB = Contract = Future = None  # type: ignore


def snap_tick(price: float, tick: float = 0.25) -> float:
    return round(round(price / tick) * tick, 2)


def calc_comm(lots: int) -> float:
    return (lots // 10) * 2.25 + (lots % 10) * 0.62


def atomic_write_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ==========================================
# 1. Pure-Python Online Indicators
# ==========================================
class OnlineBarIndicators:
    def __init__(self, box_lb: int = 16, atr_len: int = 14, adx_len: int = 14, ac_win: int = 250):
        self.box_lb = box_lb
        self.a_atr = 1.0 / atr_len
        self.a_adx = 1.0 / adx_len
        self.a20, self.a50, self.a200 = 2.0 / 21.0, 2.0 / 51.0, 2.0 / 201.0
        self.ac_win = ac_win
        self.n = 0
        self.prev_h = self.prev_l = self.prev_c = None
        self.atr: Optional[float] = None
        self.pdm = self.mdm = self.pdi = self.mdi = 0.0
        self.adx = self.adx_prev = 20.0
        self.ema20 = self.ema50 = self.ema200 = None
        self.rsi2_up = self.rsi2_dn = 0.0
        self.rsi2 = self.rsi2_prev = 50.0

        self.hist_h: deque[float] = deque(maxlen=box_lb)
        self.hist_l: deque[float] = deque(maxlen=box_lb)
        self.prev_ret = None
        self.pairs: deque[tuple[float, float]] = deque(maxlen=ac_win)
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
        if m < 30:
            return -0.05
        num = m * self.sxy - self.sx * self.sy
        dx = m * self.sxx - self.sx * self.sx
        dy = m * self.syy - self.sy * self.sy
        return 0.0 if (dx <= 1e-18 or dy <= 1e-18) else num / math.sqrt(dx * dy)

    def update(self, ts: datetime, o: float, h: float, l: float, c: float) -> Optional[dict[str, Any]]:
        self.hist_h.append(h)
        self.hist_l.append(l)
        bh16 = max(self.hist_h) if len(self.hist_h) >= self.box_lb else None
        bl16 = min(self.hist_l) if len(self.hist_l) >= self.box_lb else None

        self.rsi2_prev = self.rsi2
        self.adx_prev = self.adx

        if self.prev_c is None:
            self.atr = max(h - l, 0.25)
            self.ema20 = self.ema50 = self.ema200 = c
            self.prev_h, self.prev_l, self.prev_c = h, l, c
            self.n += 1
            return None

        tr = max(h - l, abs(h - self.prev_c), abs(l - self.prev_c))
        up, dn = h - self.prev_h, self.prev_l - l
        pdm = up if (up > dn and up > 0) else 0.0
        mdm = dn if (dn > up and dn > 0) else 0.0

        self.atr = (1.0 - self.a_atr) * self.atr + self.a_atr * tr
        self.pdm = (1.0 - self.a_atr) * self.pdm + self.a_atr * pdm
        self.mdm = (1.0 - self.a_atr) * self.mdm + self.a_atr * mdm
        self.pdi = (100.0 * self.pdm / self.atr) if self.atr > 0 else 0.0
        self.mdi = (100.0 * self.mdm / self.atr) if self.atr > 0 else 0.0
        dx_denom = self.pdi + self.mdi
        dx = (100.0 * abs(self.pdi - self.mdi) / dx_denom) if dx_denom > 0 else 0.0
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

        if bh16 is None or bl16 is None or self.atr is None:
            return None

        rng = max(h - l, 0.25)
        return {
            "ts": ts, "hr": ts.hour, "o": o, "h": h, "l": l, "c": c,
            "atr": self.atr, "adx": self.adx, "adx_prev": self.adx_prev,
            "pdi": self.pdi, "mdi": self.mdi,
            "ema20": self.ema20, "ema50": self.ema50, "ema200": self.ema200,
            "bh16": bh16, "bl16": bl16, "box16": bh16 - bl16,
            "bar_atr": rng / self.atr, "cpos": (c - l) / rng if rng > 0 else 0.5,
            "rsi2_prev": self.rsi2_prev, "ac": self._get_ac(),
            "is_asia": ts.hour in {18, 19, 20, 21, 22, 23, 0, 1, 2},
        }


# ==========================================
# 2. Strategy Signal Evaluators
# ==========================================
def eval_v11_signal(f: dict[str, Any]) -> Optional[tuple[str, int, float, float]]:
    """V11.1 16H Box Bounce signal generator (all-weather, only CME break ET 17 skipped)."""
    if f["hr"] == 17:
        return None
    atr, adx, c, o, h, l = f["atr"], f["adx"], f["c"], f["o"], f["h"], f["l"]
    min_sl = 7.0 if (9 <= f["hr"] <= 16) else 5.5
    sl_dist = snap_tick(max(min_sl, 1.2 * atr))

    if adx <= 22.0 and f["box16"] >= 2.5 * atr:
        buf = 0.10 * atr
        # Long Box Bounce
        if l <= f["bl16"] + buf and c > o and c > f["bl16"]:
            return ("S1_BOX", 1, sl_dist, c)
        # Short Box Bounce (Asian hours restriction lifted)
        if h >= f["bh16"] - buf and c < o and c < f["bh16"]:
            return ("S1_BOX", -1, sl_dist, c)
    return None


def eval_v13_signal(f: dict[str, Any], bull_1d: bool, allow_s3f: bool = True) -> Optional[tuple[str, int, float, int, float]]:
    """V13.0 S2 > S1 > S3-F Priority Dispatch signal generator (all-weather, only CME break ET 17 skipped)."""
    if f["hr"] == 17:
        return None
    atr, adx, c, o, h, l = f["atr"], f["adx"], f["c"], f["o"], f["h"], f["l"]
    min_sl = max(5.5, snap_tick(c * 0.0025))

    # Prio 1: S2 Panic / Reverse Exhaustion (Long & Short)
    if f["rsi2_prev"] <= 6.0 and adx >= 15.0 and c > o and f["cpos"] >= 0.55:
        return ("S2_PANIC", 1, snap_tick(max(min_sl, 1.3 * atr)), 1, c)
    if f["rsi2_prev"] >= 94.0 and adx >= 15.0 and c < o and f["cpos"] <= 0.45:
        return ("S2_PANIC_REV", -1, snap_tick(max(min_sl, 1.3 * atr)), 1, c)

    # Prio 2: S1 16H Box Bounce
    if adx <= 22.0 and f["box16"] >= 2.5 * atr:
        buf = 0.10 * atr
        if l <= f["bl16"] + buf and c > o and c > f["bl16"]:
            return ("S1_BOX", 1, snap_tick(max(min_sl, 1.2 * atr)), 2, c)
        if h >= f["bh16"] - buf and c < o and c < f["bh16"]:
            return ("S1_BOX", -1, snap_tick(max(min_sl, 1.2 * atr)), 2, c)

    # Prio 3: S3-F Fade
    if allow_s3f and adx > 22.0:
        if f["mdi"] > f["pdi"] and adx > f["adx_prev"] and 6.0 < f["rsi2_prev"] <= 20.0 and c > o and f["cpos"] >= 0.55:
            return ("S3F_EXH", 1, snap_tick(max(min_sl, 1.3 * atr)), 3, c)
        if adx > 25.0:
            dist = c - f["ema20"]
            if dist <= -1.8 * atr and f["cpos"] >= 0.55:
                return ("S3F_EXT", 1, snap_tick(max(min_sl, 1.3 * atr)), 3, c)
            if dist >= 1.8 * atr and f["cpos"] <= 0.45:
                return ("S3F_EXT", -1, snap_tick(max(min_sl, 1.3 * atr)), 3, c)
    return None


def eval_v15_signal(f: dict[str, Any], sc: dict[str, Any]) -> Optional[tuple[str, int, float, float]]:
    """V15.2 5M S3_EXT_FADE signal generator (all-weather, only CME break ET 17 skipped)."""
    if f["hr"] == 17:
        return None
    active_hrs = set(sc.get("active_hours_et", list(range(24))))
    if f["hr"] not in active_hrs:
        return None
    atr, adx, ac = f["atr"], f["adx"], f["ac"]
    min_sl = float(sc.get("min_sl_pts", 4.5))
    if atr < min_sl or f["bar_atr"] > float(sc.get("max_bar_atr", 1.8)):
        return None
    if not (float(sc.get("adx_min", 22.0)) <= adx <= float(sc.get("adx_max", 50.0))):
        return None
    if ac > float(sc.get("ac_max", -0.02)):
        return None

    short_ok = not ((f["c"] > f["ema200"]) and (f["ema50"] > f["ema200"]))
    dist = f["c"] - f["ema20"]
    thresh = float(sc.get("ext_atr_mult", 1.8)) * atr

    if dist <= -thresh:
        return ("S3_EXT_FADE", 1, snap_tick(atr), f["c"])
    if short_ok and dist >= thresh:
        return ("S3_EXT_FADE", -1, snap_tick(atr), f["c"])
    return None


def eval_v91_signal(f: dict[str, Any]) -> Optional[tuple[str, int, float, float]]:
    """V9.1 Master Hybrid Plus signal generator (R1 Wave3 Trend + R2 Box Bounce + R3 False Breakout)."""
    if f["hr"] == 17:
        return None
    atr, c, o, h, l = f["atr"], f["c"], f["o"], f["h"], f["l"]
    e20, e50 = f["ema20"], f["ema50"]
    bh, bl = f["bh16"], f["bl16"]
    box_height = f["box16"]

    # 4H macro trend proxy: Close vs EMA200
    macro_long = (e20 > e50) and (c > f["ema200"])
    macro_short = (e20 < e50) and (c < f["ema200"])

    # R1: Wave3 Trend Pullback (0.82 ATR SL)
    if (e20 > e50) and macro_long and (l <= e20 + 0.25 * atr) and (c > o) and (c > e20):
        return ("R1_WAVE3", 1, snap_tick(max(1.0, 0.82 * atr)), c)
    if (e20 < e50) and macro_short and (h >= e20 - 0.25 * atr) and (c < o) and (c < e20):
        return ("R1_WAVE3", -1, snap_tick(max(1.0, 0.82 * atr)), c)

    # R2: Range Bounce (0.85 ATR SL)
    if box_height >= 2.8 * atr:
        if l <= bl + 0.35 * atr and c > bl + 0.2 * atr and c > o and not macro_short:
            return ("R2_BOUNCE", 1, snap_tick(max(1.0, 0.85 * atr)), c)
        if h >= bh - 0.35 * atr and c < bh - 0.2 * atr and c < o and not macro_long:
            return ("R2_BOUNCE", -1, snap_tick(max(1.0, 0.85 * atr)), c)

    # R3: False Breakout Reversal (0.75 ATR SL)
    if box_height >= 2.5 * atr:
        if h > bh + 0.15 * atr and c < bh - 0.1 * atr and c < o:
            return ("R3_FAKEOUT", -1, snap_tick(max(1.0, 0.75 * atr)), c)
        if l < bl - 0.15 * atr and c > bl + 0.1 * atr and c > o:
            return ("R3_FAKEOUT", 1, snap_tick(max(1.0, 0.75 * atr)), c)

    return None


# ==========================================
# 3. Trade Logger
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
# 4. High-Frequency Real-Time Shadow Strategy
# ==========================================
class RealtimeShadowStrategy:
    """Virtual strategy executing and valuing on every 5-second tick."""

    def __init__(self, scfg: dict[str, Any], hub_cfg: dict[str, Any]):
        self.id = scfg["id"]
        self.name = scfg.get("name", self.id)
        self.type = scfg["type"]
        self.rank = scfg.get("rank", 99)
        self.scfg = scfg
        self.init_eq = float(hub_cfg.get("initial_virtual_equity", 30000.0))
        self.eq = self.init_eq
        self.day_start_eq = self.init_eq
        self.peak = self.eq
        self.max_dd = 0.0
        self.entry_slip = float(hub_cfg.get("entry_slip_pts", 0.25))
        self.exit_slip = float(hub_cfg.get("exit_slip_pts", 0.25))
        self.max_lots = int(scfg.get("max_lots", hub_cfg.get("max_mes_equiv_lots", 60)))

        self.pos: Optional[dict[str, Any]] = None
        self.pending_setup: Optional[dict[str, Any]] = None

        self.consec_loss = {"1": 0, "-1": 0}
        self.cool_until = {"1": "", "-1": ""}
        self.wins = self.losses = 0
        self.gross_win = self.gross_loss = 0.0
        self.last_bar_ts = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "rank": self.rank,
            "init_eq": self.init_eq,
            "eq": round(self.eq, 2),
            "day_start_eq": round(self.day_start_eq, 2),
            "peak": round(self.peak, 2),
            "max_dd": round(self.max_dd, 4),
            "pos": self.pos,
            "pending_setup": self.pending_setup,
            "consec_loss": self.consec_loss,
            "cool_until": self.cool_until,
            "wins": self.wins,
            "losses": self.losses,
            "gross_win": round(self.gross_win, 2),
            "gross_loss": round(self.gross_loss, 2),
            "last_bar_ts": self.last_bar_ts,
        }

    def load_dict(self, d: dict[str, Any]) -> None:
        self.init_eq = float(d.get("init_eq", self.init_eq))
        self.eq = float(d.get("eq", self.eq))
        self.day_start_eq = float(d.get("day_start_eq", self.day_start_eq))
        self.peak = float(d.get("peak", self.peak))
        self.max_dd = float(d.get("max_dd", self.max_dd))
        self.pos = d.get("pos", None)
        if self.pos and isinstance(self.pos, dict):
            self.pos.setdefault("realized_pnl", 0.0)
            self.pos.setdefault("unreal_usd", 0.0)
            self.pos.setdefault("pnl", 0.0)
        self.pending_setup = d.get("pending_setup", None)
        self.consec_loss = dict(d.get("consec_loss", {"1": 0, "-1": 0}))
        self.cool_until = dict(d.get("cool_until", {"1": "", "-1": ""}))
        self.wins = int(d.get("wins", 0))
        self.losses = int(d.get("losses", 0))
        self.gross_win = float(d.get("gross_win", 0.0))
        self.gross_loss = float(d.get("gross_loss", 0.0))
        self.last_bar_ts = str(d.get("last_bar_ts", ""))

    def arm_setup(self, ts: datetime, sub: str, side: int, r_dist: float, limit_px: float, prio: int = 2, csv_path: str = "") -> None:
        """Place a pending limit order to be filled on upcoming 5s bars."""
        cu = self.cool_until.get(str(side), "")
        if cu and ts < datetime.fromisoformat(cu):
            return

        # Preemption check for V13.0
        if self.pos is not None:
            if self.type == "V13_1H" and prio < self.pos["prio"] and not self.pos.get("tp1_hit", False):
                self._close(ts, limit_px - self.pos["side"] * self.exit_slip, "PREEMPT", csv_path)
            else:
                return

        dd = (self.peak - self.eq) / self.peak if self.peak > 0 else 0.0
        thr = 0.50 if dd >= 0.12 else (0.75 if dd >= 0.08 else 1.0)
        risk_pct = float(self.scfg.get("risk_pct", 0.01))
        lots = min(self.max_lots, int((self.eq * risk_pct * thr) / (r_dist * 5.0)))
        if lots <= 0:
            return

        self.pending_setup = {
            "sub": sub,
            "side": side,
            "prio": prio,
            "r_dist": r_dist,
            "limit_px": snap_tick(limit_px),
            "lots": lots,
            "setup_ts": ts.isoformat(),
        }

    def on_realtime_5s_bar(self, ts: datetime, o: float, h: float, l: float, c: float, csv_path: str) -> None:
        """Executed EVERY 5 SECONDS when real-time bar arrives."""
        self.last_bar_ts = ts.isoformat()

        # 1. Check Pending Setup (Limit order fill)
        if self.pending_setup is not None:
            s = self.pending_setup
            side = s["side"]
            limit_px = s["limit_px"]

            # Fill check (touch/penetration)
            filled = (l <= limit_px) if side == 1 else (h >= limit_px)
            if filled:
                epx = limit_px
                r = s["r_dist"]
                tp_r = self.scfg.get("tp_r", [1.5, 3.0, 5.5])
                sl_px = snap_tick(epx - side * r)
                tp1_px = snap_tick(epx + side * tp_r[0] * r)
                tp2_px = snap_tick(epx + side * tp_r[1] * r)
                tp3_px = snap_tick(epx + side * tp_r[2] * r)

                self.pos = {
                    "sub": s["sub"],
                    "side": side,
                    "prio": s["prio"],
                    "et": ts.isoformat(),
                    "entry": epx,
                    "init": s["lots"],
                    "rem": s["lots"],
                    "r": r,
                    "pnl": 0.0,
                    "realized_pnl": 0.0,
                    "unreal_usd": 0.0,
                    "sl": sl_px,
                    "tp1": tp1_px,
                    "tp2": tp2_px,
                    "tp3": tp3_px,
                    "tp1_hit": False,
                    "tp2_hit": False,
                    "be_hit": False,
                }
                self.pending_setup = None
            else:
                # Check timeout (default 900 seconds)
                st_dt = datetime.fromisoformat(s["setup_ts"])
                timeout_s = float(self.scfg.get("limit_timeout_sec", 900))
                if (ts - st_dt).total_seconds() > timeout_s:
                    self.pending_setup = None

        # 2. Check Open Position Risk Management
        if self.pos is not None:
            p = self.pos
            side = p["side"]

            # (A) Stop Loss (SL) — pessimistic check
            if (l <= p["sl"]) if side == 1 else (h >= p["sl"]):
                self._close(ts, p["sl"] - side * self.exit_slip, "SL", csv_path)
                return

            # (B) Break-Even (BE)
            be_trig = float(self.scfg.get("be_trigger_r", 0.0))
            if be_trig > 0 and not p.get("be_hit", False):
                if (h >= p["entry"] + be_trig * p["r"]) if side == 1 else (l <= p["entry"] - be_trig * p["r"]):
                    p["be_hit"] = True
                    be_off = float(self.scfg.get("be_offset_pts", 0.25))
                    be_px = snap_tick(p["entry"] + side * be_off)
                    if (side == 1 and be_px > p["sl"]) or (side == -1 and be_px < p["sl"]):
                        p["sl"] = be_px

            # (C) TP1 Tranche
            if not p["tp1_hit"] and ((h >= p["tp1"]) if side == 1 else (l <= p["tp1"])):
                qty = min(p["rem"], max(1, p["init"] // 3))
                pnl = (p["tp1"] - p["entry"]) * side * qty * 5.0 - calc_comm(qty)
                self.eq += pnl
                p["realized_pnl"] = p.get("realized_pnl", 0.0) + pnl
                p["rem"] -= qty
                p["tp1_hit"] = True

                if self.type == "V91_1H":
                    be_off = float(self.scfg.get("tp1_be_offset_pts", 0.25))
                    new_sl = snap_tick(p["entry"] + side * be_off)
                else:
                    tp1_off = float(self.scfg.get("tp1_sl_off", -0.20))
                    new_sl = snap_tick(p["entry"] + side * tp1_off * p["r"])
                if (side == 1 and new_sl > p["sl"]) or (side == -1 and new_sl < p["sl"]):
                    p["sl"] = new_sl

            # (D) TP2 Tranche
            if p["rem"] > 0 and not p["tp2_hit"] and ((h >= p["tp2"]) if side == 1 else (l <= p["tp2"])):
                qty = min(p["rem"], max(1, p["init"] // 3))
                pnl = (p["tp2"] - p["entry"]) * side * qty * 5.0 - calc_comm(qty)
                self.eq += pnl
                p["realized_pnl"] = p.get("realized_pnl", 0.0) + pnl
                p["rem"] -= qty
                p["tp2_hit"] = True

                tp2_off = float(self.scfg.get("tp2_be_offset_pts", 0.75))
                new_sl = snap_tick(p["entry"] + side * tp2_off)
                if (side == 1 and new_sl > p["sl"]) or (side == -1 and new_sl < p["sl"]):
                    p["sl"] = new_sl

            # (E) TP3 / Runner Tranche
            if p["rem"] > 0 and ((h >= p["tp3"]) if side == 1 else (l <= p["tp3"])):
                pnl = (p["tp3"] - p["entry"]) * side * p["rem"] * 5.0 - calc_comm(p["rem"])
                self.eq += pnl
                p["realized_pnl"] = p.get("realized_pnl", 0.0) + pnl
                p["rem"] = 0
                self._finalize(ts, p["tp3"], "TP3", csv_path)
                return

            if p["rem"] == 0:
                self._finalize(ts, c, "TP", csv_path)
                return

            # (F) Time Stop
            et_dt = datetime.fromisoformat(p["et"])
            time_stop_hrs = float(self.scfg.get("time_stop_hours", 36.0))
            if (ts - et_dt).total_seconds() >= time_stop_hrs * 3600.0:
                self._close(ts, c - side * self.exit_slip, "TSTOP", csv_path)
                return

            # (G) Real-time floating valuation
            float_pnl = (c - p["entry"]) * side * p["rem"] * 5.0
            p["unreal_usd"] = round(float_pnl, 2)
            p["pnl"] = round(p.get("realized_pnl", 0.0) + float_pnl, 2)

    def _close(self, ts: datetime, exit_px: float, reason: str, csv_path: str) -> None:
        p = self.pos
        pnl = (exit_px - p["entry"]) * p["side"] * p["rem"] * 5.0 - calc_comm(p["rem"])
        self.eq += pnl
        p["realized_pnl"] = p.get("realized_pnl", 0.0) + pnl
        p["pnl"] = p["realized_pnl"]
        p["rem"] = 0
        self._finalize(ts, exit_px, reason, csv_path)

    def _finalize(self, ts: datetime, exit_px: float, reason: str, csv_path: str) -> None:
        p = self.pos
        tot_pnl = p["pnl"]
        if tot_pnl > 0:
            self.wins += 1
            self.gross_win += tot_pnl
            self.consec_loss[str(p["side"])] = 0
        else:
            self.losses += 1
            self.gross_loss += abs(tot_pnl)
            self.consec_loss[str(p["side"])] = self.consec_loss.get(str(p["side"]), 0) + 1

        if self.eq > self.peak:
            self.peak = self.eq
        dd = (self.peak - self.eq) / self.peak if self.peak > 0 else 0.0
        if dd > self.max_dd:
            self.max_dd = dd

        append_trade_csv(csv_path, {
            "strategy": self.id,
            "mode": "SHADOW",
            "sub": p["sub"],
            "side": p["side"],
            "entry_time": p["et"],
            "exit_time": ts.isoformat(),
            "lots_mes_eq": p["init"],
            "entry_px": p["entry"],
            "exit_px": round(exit_px, 2),
            "pnl_usd": round(tot_pnl, 2),
            "reason": reason,
            "equity_after": round(self.eq, 2)
        })
        self.pos = None


# ==========================================
# 5. Real-Time Production Shadow Hub
# ==========================================
class V17RealtimeShadowHub:
    """Production Real-Time Shadow Hub running top 2-5 ranked strategies."""

    def __init__(self, cfg_path: str):
        self.cfg_path = Path(cfg_path)
        self.cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.tz = ZoneInfo(self.cfg["ibkr"]["timezone"])

        f_cfg = self.cfg["shadow_hub"]
        base_dir = self.cfg_path.resolve().parent
        self.state_file = (base_dir / f_cfg["shadow_state_file"]).resolve()
        self.trades_csv = (base_dir / f_cfg["shadow_trades_csv"]).resolve()
        self.lb_file = (base_dir / f_cfg["leaderboard_json"]).resolve()

        self.logger = self._setup_logger(str(base_dir / self.cfg.get("log_file", "v17_shadow_hub.log")))

        self.ind_1h = OnlineBarIndicators(box_lb=16, atr_len=14, adx_len=14, ac_win=250)
        self.ind_5m = OnlineBarIndicators(box_lb=16, atr_len=14, adx_len=14, ac_win=250)
        self.bull_1d_ema50 = True

        self.shadows: list[RealtimeShadowStrategy] = []
        for sc in f_cfg["strategies"]:
            if sc.get("enabled", True):
                self.shadows.append(RealtimeShadowStrategy(sc, f_cfg))

        self.raw_unmanaged_state: dict[str, Any] = {}
        self._load_state()

        self.ib = IB() if IB is not None else None
        self.mes_c: Optional[Contract] = None
        self.b5: Optional[dict[str, Any]] = None
        self.b1h: Optional[dict[str, Any]] = None
        self._last_save_ts = 0.0
        self._last_bar_ts = time.time()

        self._conn = {
            "connected": False,
            "connected_since": None,
            "last_disconnect_at": None,
            "disconnect_count": 0,
            "last_error": None,
            "cme_maintenance": False,
            "cme_maintenance_reason": "",
            "last_heartbeat_at": None,
        }
        self.conn_file = (base_dir / "v17_shadow_connection_status.json").resolve()
        self._rt_bars: Any = None

    def _setup_logger(self, path: str) -> logging.Logger:
        lg = logging.getLogger("V17_SHADOW_HUB")
        lg.setLevel(logging.INFO)
        if not lg.handlers:
            fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
            for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(path, encoding="utf-8")):
                h.setFormatter(fmt)
                lg.addHandler(h)
        return lg

    def _load_state(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            s_map = {sh.id: sh for sh in self.shadows}
            for k, v in data.items():
                if k in s_map:
                    s_map[k].load_dict(v)
                    self.logger.info("Loaded shadow state for %s: eq=%.2f", k, s_map[k].eq)
                else:
                    self.raw_unmanaged_state[k] = v
        except Exception as e:
            self.logger.error("Failed to load shadow state: %s", e)

    def _save_state(self) -> None:
        data = dict(self.raw_unmanaged_state)
        for sh in self.shadows:
            data[sh.id] = sh.to_dict()
        atomic_write_json(self.state_file, data)

    def _save_connection_status(self) -> None:
        try:
            atomic_write_json(self.conn_file, self._conn)
        except Exception as e:
            self.logger.warning("Failed to save connection status: %s", e)

    def _save_leaderboard(self) -> None:
        entries = []
        for sh in self.shadows:
            tot_ret = round((sh.eq / sh.init_eq - 1.0) * 100, 2) if sh.init_eq > 0 else 0.0
            pos_desc = None
            if sh.pos:
                pos_desc = f"{sh.pos.get('sub')}({sh.pos.get('side')}) rem={sh.pos.get('rem')}"

            entries.append({
                "strategy": sh.id,
                "name": sh.name,
                "rank": sh.rank,
                "mode": "SHADOW",
                "equity": round(sh.eq, 2),
                "unrealized_pnl": sh.pos.get("unreal_usd", 0.0) if sh.pos else 0.0,
                "init_equity": sh.init_eq,
                "total_ret_pct": tot_ret,
                "max_dd_pct": round(sh.max_dd * 100, 2),
                "wins": sh.wins,
                "losses": sh.losses,
                "trades": sh.wins + sh.losses,
                "win_rate_pct": round(sh.wins / (sh.wins + sh.losses) * 100, 1) if (sh.wins + sh.losses) > 0 else 0.0,
                "open_pos": pos_desc,
                "updated_at": datetime.now(self.tz).isoformat(),
            })

        entries.sort(key=lambda x: x["rank"])
        atomic_write_json(self.lb_file, {"leaderboard": entries, "updated_at": datetime.now(self.tz).isoformat()})

    def _resolve_front(self, sym: str) -> Contract:
        ic = self.cfg["ibkr"]
        cds = self.ib.reqContractDetails(Future(symbol=sym, exchange=ic["exchange"], currency=ic["currency"]))
        cut = (datetime.now(self.tz) + timedelta(days=ic["roll_days_before_expiry"])).strftime("%Y%m%d")
        valid = sorted(
            [cd.contract for cd in cds if cd.contract.lastTradeDateOrContractMonth >= cut],
            key=lambda x: x.lastTradeDateOrContractMonth,
        )
        if not valid:
            raise RuntimeError(f"No valid front contract found for {sym}")
        self.ib.qualifyContracts(valid[0])
        return valid[0]

    def _on_rt_5sec_bar(self, bars: Any, has_new_bar: bool) -> None:
        """Core real-time handler invoked every 5 seconds."""
        if not has_new_bar or not bars:
            return
        self._last_bar_ts = time.time()
        b = bars[-1]
        ts = b.time.astimezone(self.tz)

        # 1. High-Frequency Real-Time Tick evaluation for all shadows
        csv_p = str(self.trades_csv)
        for sh in self.shadows:
            try:
                sh.on_realtime_5s_bar(ts, b.open_, b.high, b.low, b.close, csv_p)
            except Exception as e:
                self.logger.error("Error evaluating shadow %s on 5s bar: %s", sh.id, e)

        # 2. Maintain 5M aggregation
        b5_key = ts.replace(minute=(ts.minute // 5) * 5, second=0, microsecond=0)
        if self.b5 is None:
            self.b5 = {"k": b5_key, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
        elif b5_key != self.b5["k"]:
            old = self.b5
            self.b5 = {"k": b5_key, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
            self._on_closed_5m_bar(old["k"], old["o"], old["h"], old["l"], old["c"])
        else:
            self.b5["h"] = max(self.b5["h"], b.high)
            self.b5["l"] = min(self.b5["l"], b.low)
            self.b5["c"] = b.close

        # 3. Maintain 1H aggregation
        b1h_key = ts.replace(minute=0, second=0, microsecond=0)
        if self.b1h is None:
            self.b1h = {"k": b1h_key, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
        elif b1h_key != self.b1h["k"]:
            old = self.b1h
            self.b1h = {"k": b1h_key, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
            self._on_closed_1h_bar(old["k"], old["o"], old["h"], old["l"], old["c"])
        else:
            self.b1h["h"] = max(self.b1h["h"], b.high)
            self.b1h["l"] = min(self.b1h["l"], b.low)
            self.b1h["c"] = b.close

        # 4. Periodic persistence (every 5-10s)
        now_m = time.monotonic()
        if now_m - self._last_save_ts >= 5.0:
            self._last_save_ts = now_m
            self._save_state()
            self._save_leaderboard()

    def _on_closed_5m_bar(self, ts: datetime, o: float, h: float, l: float, c: float) -> None:
        f5 = self.ind_5m.update(ts, o, h, l, c)
        if f5 is None:
            return

        csv_p = str(self.trades_csv)
        # Evaluate V15.2 (5M S3_EXT_FADE)
        for sh in self.shadows:
            if sh.type == "V15_5M":
                sig = eval_v15_signal(f5, sh.scfg)
                if sig is not None and sh.pos is None and sh.pending_setup is None:
                    sub, side, r_dist, limit_px = sig
                    sh.arm_setup(ts, sub, side, r_dist, limit_px, prio=1, csv_path=csv_p)

    def _on_closed_1h_bar(self, ts: datetime, o: float, h: float, l: float, c: float) -> None:
        f1h = self.ind_1h.update(ts, o, h, l, c)
        if f1h is None:
            return

        csv_p = str(self.trades_csv)
        for sh in self.shadows:
            if sh.type == "V11_1H":
                sig = eval_v11_signal(f1h)
                if sig is not None and sh.pos is None and sh.pending_setup is None:
                    sub, side, r_dist, limit_px = sig
                    sh.arm_setup(ts, sub, side, r_dist, limit_px, prio=2, csv_path=csv_p)

            elif sh.type == "V13_1H":
                sig = eval_v13_signal(f1h, self.bull_1d_ema50, allow_s3f=True)
                if sig is not None:
                    sub, side, r_dist, prio, limit_px = sig
                    sh.arm_setup(ts, sub, side, r_dist, limit_px, prio=prio, csv_path=csv_p)

            elif sh.type == "V12_1H":
                sig = eval_v13_signal(f1h, self.bull_1d_ema50, allow_s3f=False)
                if sig is not None and sh.pos is None and sh.pending_setup is None:
                    sub, side, r_dist, prio, limit_px = sig
                    sh.arm_setup(ts, sub, side, r_dist, limit_px, prio=prio, csv_path=csv_p)

            elif sh.type == "V91_1H":
                sig = eval_v91_signal(f1h)
                if sig is not None and sh.pos is None and sh.pending_setup is None:
                    sub, side, r_dist, limit_px = sig
                    sh.arm_setup(ts, sub, side, r_dist, limit_px, prio=1, csv_path=csv_p)

    def is_cme_maintenance(self, now_et: Optional[datetime] = None) -> tuple[bool, str]:
        """
        判斷 CME Globex (MES / MNQ / ES / NQ) 是否處於例行維護休市時段 (美東時間 ET)。
        例行結算休市：週一至週四 17:00–18:00 ET (60分鐘)
        週末休市：美東週五 17:00 至 週日 18:00 ET
        其餘時段皆為正常交易時段。
        """
        if now_et is None:
            now_et = datetime.now(self.tz)
        wd = now_et.weekday()  # 0=Mon ... 4=Fri, 5=Sat, 6=Sun
        hm = now_et.hour * 60 + now_et.minute
        if wd == 5:
            return True, "CME 週末休市 (美東週日 18:00 開市)"
        if wd == 6 and hm < 18 * 60:
            return True, "CME 週末休市 (美東今日 18:00 開市)"
        if wd == 4 and hm >= 17 * 60:
            return True, "CME 週末休市 (美東週日 18:00 開市)"
        if wd in (0, 1, 2, 3) and (17 * 60 <= hm < 18 * 60):
            return True, "CME 每日例行結算維護 (美東 17:00–18:00)"
        return False, "CME 開市交易中"

    def _resubscribe_bars(self) -> None:
        try:
            if hasattr(self, "_rt_bars") and self._rt_bars:
                try:
                    self.ib.cancelRealTimeBars(self._rt_bars)
                except Exception:
                    pass
            self._rt_bars = self.ib.reqRealTimeBars(self.mes_c, 5, "TRADES", False)
            self._rt_bars.updateEvent += self._on_rt_5sec_bar
            self._last_bar_ts = time.time()
            self.logger.info("Successfully re-subscribed to 5s real-time bars on %s.", getattr(self.mes_c, "localSymbol", "MES"))
        except Exception as e:
            self.logger.warning("Failed to re-subscribe 5s real-time bars: %s", e)

    def _on_ib_connected(self) -> None:
        self.logger.info("Connected to IB Gateway.")
        self._conn["connected"] = True
        self._conn["connected_since"] = datetime.now(self.tz).isoformat()
        self._conn["last_error"] = None
        self._save_connection_status()

    def _on_ib_disconnected(self) -> None:
        self.logger.warning("Disconnected from IB Gateway.")
        self._conn["connected"] = False
        self._conn["last_disconnect_at"] = datetime.now(self.tz).isoformat()
        self._conn["disconnect_count"] = int(self._conn.get("disconnect_count", 0)) + 1
        self._save_connection_status()

    def _on_ib_error(self, reqId: int, errorCode: int, errorString: str, contract: Any) -> None:
        if errorCode in {2104, 2106, 2158}:
            return
        if errorCode in {1101, 1102}:
            self.logger.info("IBKR connection restored (%d): %s", errorCode, errorString)
            self._conn["connected"] = True
            self._conn["last_error"] = None
            self._save_connection_status()
            self._resubscribe_bars()
            return
        if errorCode in {1100, 2110, 504}:
            self.logger.warning("IBKR connection lost (%d): %s", errorCode, errorString)
            self._conn["connected"] = False
            self._conn["last_disconnect_at"] = datetime.now(self.tz).isoformat()
            self._conn["last_error"] = f"[{errorCode}] {errorString}"
            self._save_connection_status()
            return
        self.logger.warning("IBKR error %d: %s", errorCode, errorString)
        self._conn["last_error"] = f"[{errorCode}] {errorString}"
        self._save_connection_status()

    def _warmup(self) -> None:
        self.logger.info("Starting historical data warmup for V17 Shadow Hub...")
        try:
            bars_1h = self.ib.reqHistoricalData(self.mes_c, "", "20 D", "1 hour", "TRADES", False, 2)
            for b in bars_1h[:-1]:
                if hasattr(b.date, "astimezone"):
                    ts = b.date.astimezone(self.tz)
                elif isinstance(b.date, datetime):
                    ts = b.date.replace(tzinfo=ZoneInfo("UTC")).astimezone(self.tz)
                else:
                    ts = datetime.combine(b.date, datetime.min.time(), tzinfo=self.tz)
                self.ind_1h.update(ts, float(b.open), float(b.high), float(b.low), float(b.close))

            bars_5m = self.ib.reqHistoricalData(self.mes_c, "", "3 D", "5 mins", "TRADES", False, 2)
            for b in bars_5m[:-1]:
                if hasattr(b.date, "astimezone"):
                    ts = b.date.astimezone(self.tz)
                elif isinstance(b.date, datetime):
                    ts = b.date.replace(tzinfo=ZoneInfo("UTC")).astimezone(self.tz)
                else:
                    ts = datetime.combine(b.date, datetime.min.time(), tzinfo=self.tz)
                self.ind_5m.update(ts, float(b.open), float(b.high), float(b.low), float(b.close))

            try:
                bars_1d = self.ib.reqHistoricalData(self.mes_c, "", "80 D", "1 day", "TRADES", False, 2)
                if len(bars_1d) >= 50:
                    closes = [float(b.close) for b in bars_1d]
                    k = 2.0 / 51.0
                    ema50 = closes[0]
                    for px in closes[1:]:
                        ema50 = (1.0 - k) * ema50 + k * px
                    self.bull_1d_ema50 = bool(closes[-1] > ema50)
                    self.logger.info("Daily EMA50 check: Close=%.2f, EMA50=%.2f -> bull_1d=%s", closes[-1], ema50, self.bull_1d_ema50)
            except Exception as e:
                self.logger.warning("Daily EMA50 check error (defaulting True): %s", e)
                self.bull_1d_ema50 = True
        except Exception as e:
            self.logger.warning("Historical data warmup failed (will build dynamically): %s", e)

    def _connect_and_init(self, is_reconnect: bool = False) -> bool:
        ic = self.cfg["ibkr"]
        try:
            if self.ib.isConnected():
                try:
                    self.ib.disconnect()
                except Exception:
                    pass
                time.sleep(1.5)

            self.logger.info("%s連線 IB Gateway (%s:%d, client_id=%d)...",
                             "正在重新" if is_reconnect else "正在",
                             ic["host"], ic["port"], ic["client_id"])
            self.ib.connect(ic["host"], ic["port"], clientId=ic["client_id"], timeout=15)

            try:
                self.ib.connectedEvent -= self._on_ib_connected
                self.ib.disconnectedEvent -= self._on_ib_disconnected
                self.ib.errorEvent -= self._on_ib_error
            except Exception:
                pass
            self.ib.connectedEvent += self._on_ib_connected
            self.ib.disconnectedEvent += self._on_ib_disconnected
            self.ib.errorEvent += self._on_ib_error

            self.mes_c = self._resolve_front(ic["micro_symbol"])
            self.logger.info("Contract qualified: MES=%s", self.mes_c.localSymbol)

            self._warmup()
            self._resubscribe_bars()

            now_et = datetime.now(self.tz)
            self._conn["connected"] = True
            self._conn["connected_since"] = now_et.isoformat()
            self._conn["last_error"] = None
            self._save_connection_status()
            self._save_state()
            self._save_leaderboard()

            if is_reconnect:
                self.logger.info("✅ V17 影子引擎自動重連成功！MES 5s 即時行情已恢復。")
            return True
        except Exception as e:
            self.logger.warning("連線 IB Gateway 失敗: %s", e)
            self._conn["connected"] = False
            self._conn["last_error"] = str(e)
            self._save_connection_status()
            return False

    def run(self) -> None:
        ic = self.cfg["ibkr"]
        self.logger.info("Starting V17 Real-Time Shadow Hub (port %d, client_id %d)...", ic["port"], ic["client_id"])

        self._connect_and_init(is_reconnect=False)
        self.logger.info("V17 Real-Time Shadow Hub RUNNING with CME Settlement Auto-Recovery watchdog.")

        was_maintenance = False
        last_reconnect_ts = 0.0
        last_watchdog_ts = 0.0

        while True:
            try:
                now_et = datetime.now(self.tz)
                in_maint, maint_reason = self.is_cme_maintenance(now_et)

                # 1. CME 結算維護時段狀態流轉檢查
                if in_maint:
                    if not was_maintenance:
                        was_maintenance = True
                        self.logger.info("⏸️ [CME 結算休市] %s，影子系統暫停行情報警與常規重連，靜待 18:00 ET 開市自愈連線。", maint_reason)
                        self._conn["cme_maintenance"] = True
                        self._conn["cme_maintenance_reason"] = maint_reason
                        self._save_connection_status()
                else:
                    if was_maintenance:
                        was_maintenance = False
                        self.logger.info("🔔 [CME 開市排程] 美東 18:00 CME 結算維護結束，影子系統啟動自動恢復連線與行情重新訂閱！")
                        self._conn["cme_maintenance"] = False
                        self._conn["cme_maintenance_reason"] = ""
                        self._save_connection_status()
                        if not (self.ib and self.ib.isConnected()):
                            self.logger.info("CME 開市發現連線未通，影子系統執行開市即時重連...")
                            self._connect_and_init(is_reconnect=True)
                        else:
                            self.logger.info("CME 開市連線存活，影子系統刷新 5s 即時行情訂閱...")
                            self._resubscribe_bars()
                            try:
                                self._warmup()
                            except Exception as we:
                                self.logger.warning("開市刷新歷史 K 線警告: %s", we)

                # 2. 檢查連線狀態與自動重連機制
                is_conn = bool(self.ib and self.ib.isConnected())

                if not is_conn:
                    self._conn["connected"] = False
                    now_mono = time.monotonic()
                    reconnect_interval = 60.0 if in_maint else 10.0
                    if now_mono - last_reconnect_ts >= reconnect_interval:
                        last_reconnect_ts = now_mono
                        self.logger.info("🔄 嘗試自動重新連線 IB Gateway (%s)...",
                                         "CME休市巡檢" if in_maint else "常規重連")
                        success = self._connect_and_init(is_reconnect=True)
                        if success:
                            self.logger.info("✅ 影子系統自動重新連線 IB Gateway 成功！")

                    time.sleep(1.0)
                    continue

                # 3. 若連線正常，透過 ib.sleep(1.0) 驅動事件循環
                self.ib.sleep(1.0)

                # 4. 定期看門狗邏輯 (每 5 秒執行一次)
                now_mono = time.monotonic()
                if now_mono - last_watchdog_ts >= 5.0:
                    last_watchdog_ts = now_mono
                    try:
                        now_dt = datetime.now(self.tz)
                        self._conn["connected"] = True
                        self._conn["last_heartbeat_at"] = now_dt.isoformat()
                        self._save_leaderboard()
                        self._save_connection_status()

                        # 數據新鮮度看門狗：僅在非維護休市時段檢查
                        if not in_maint:
                            bar_age = time.time() - getattr(self, "_last_bar_ts", 0.0)
                            if bar_age > 30.0:
                                self.logger.info("開市時段 5s K 線停滯 (>%.1fs)，自動重新訂閱...", bar_age)
                                self._resubscribe_bars()
                    except Exception as ex:
                        self.logger.warning("Watchdog cycle error: %s", ex)

            except Exception as e:
                self.logger.error("V17 Shadow Hub main loop error: %s", e, exc_info=True)
                time.sleep(2.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="V17 Real-Time High-Frequency Shadow Hub")
    parser.add_argument("config", nargs="?", default="v17_shadow_config.json")
    args = parser.parse_args()

    hub = V17RealtimeShadowHub(args.config)
    hub.run()


if __name__ == "__main__":
    main()
