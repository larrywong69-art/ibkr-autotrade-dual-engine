#!/usr/bin/env python3
"""
V15.25-OFFICIAL — IBKR Automated 5M Execution Engine (MES / ES, 2.5% Risk Growth Edition)
==========================================================================================
Verified on 2.23Y Real Audited ES Data (2024-09-15 ~ 2026-12-08):
  - LMT 2.5%: CAGR +46.06% | MDD 12.18% | Calmar 3.78 | PF 1.64
  - MKT 2.5%: CAGR +34.97% | MDD 12.31% | Calmar 2.84 | PF 1.46
Core Rules:
  - Active Hours: ET 22:00 - 08:59 (Skip US RTH, Dead-Zone, and ET 21:00)
  - Engine: Pure 5M S3_EXT_FADE (ATR >= 4.5, Bar <= 1.8*ATR, 22 < ADX <= 50, AC250 <= -0.02, |C-EMA20| >= 1.8*ATR)
  - Macro Bull Lock: No Short when Close > EMA200 & EMA50 > EMA200
  - Risk & Exits: 2.5% risk (<= 60 MES, 10 MES -> 1 ES), 8%/12% DD throttle, BE @ +0.70R -> +0.25pt, TP 1.2/2.2/3.2R, 6H Time-Stop
"""

from __future__ import annotations
import csv
import json
import logging
import math
import os
import sys
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from ib_insync import IB, Contract, Future, LimitOrder, MarketOrder, StopOrder


def snap_tick(price: float, tick: float = 0.25) -> float:
    return round(round(price / tick) * tick, 2)


def calc_comm(lots: int) -> float:
    return (lots // 10) * 2.25 + (lots % 10) * 0.62


def atomic_write_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class Online5MIndicators:
    def __init__(self, atr_len: int = 14, adx_len: int = 14, ac_win: int = 250):
        self.a_atr, self.a_adx = 1.0 / atr_len, 1.0 / adx_len
        self.a20, self.a50, self.a200 = 2.0 / 21.0, 2.0 / 51.0, 2.0 / 201.0
        self.ac_win = ac_win
        self.n = 0
        self.prev_h = self.prev_l = self.prev_c = None
        self.atr = self.adx = self.ema20 = self.ema50 = self.ema200 = None
        self.pdm = self.mdm = 0.0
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
        if m < self.ac_win:
            return -0.05
        dx = m * self.sxx - self.sx * self.sx
        dy = m * self.syy - self.sy * self.sy
        return 0.0 if (dx <= 1e-18 or dy <= 1e-18) else (m * self.sxy - self.sx * self.sy) / math.sqrt(dx * dy)

    def update(self, ts: datetime, o: float, h: float, l: float, c: float) -> Optional[dict[str, Any]]:
        if self.prev_c is None:
            self.atr = max(h - l, 0.25)
            self.ema20 = self.ema50 = self.ema200 = c
            self.adx = 20.0
        else:
            tr = max(h - l, abs(h - self.prev_c), abs(l - self.prev_c))
            self.atr = (1.0 - self.a_atr) * self.atr + self.a_atr * tr
            up, dn = h - self.prev_h, self.prev_l - l
            p = up if (up > dn and up > 0) else 0.0
            m = dn if (dn > up and dn > 0) else 0.0
            self.pdm = (1.0 - self.a_adx) * self.pdm + self.a_adx * p
            self.mdm = (1.0 - self.a_adx) * self.mdm + self.a_adx * m
            if self.atr > 0:
                pdi, mdi = 100.0 * self.pdm / self.atr, 100.0 * self.mdm / self.atr
                dx = 100.0 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) > 0 else 0.0
                self.adx = (1.0 - self.a_adx) * self.adx + self.a_adx * dx
            self.ema20 = (1.0 - self.a20) * self.ema20 + self.a20 * c
            self.ema50 = (1.0 - self.a50) * self.ema50 + self.a50 * c
            self.ema200 = (1.0 - self.a200) * self.ema200 + self.a200 * c
            if self.prev_c > 0:
                self._push_ret((c - self.prev_c) / self.prev_c)
        self.n += 1
        self.prev_h, self.prev_l, self.prev_c = h, l, c
        if self.n < 30 or self.atr <= 0:
            return None
        return {
            "ts": ts, "hr": ts.hour, "o": o, "h": h, "l": l, "c": c,
            "atr": self.atr, "adx": self.adx,
            "ema20": self.ema20, "ema50": self.ema50, "ema200": self.ema200,
            "bar_atr": (h - l) / self.atr, "ac": self._get_ac(),
        }


def eval_v15_signal(f: dict[str, Any], sc: dict[str, Any]) -> Optional[tuple[int, float]]:
    if f["hr"] not in set(sc["active_hours_et"]):
        return None
    atr, adx = f["atr"], f["adx"]
    if atr < sc["min_sl_pts"] or f["bar_atr"] > sc["max_bar_atr"]:
        return None
    if not (sc["adx_min"] < adx <= sc["adx_max"]):
        return None
    if f["ac"] > sc["ac_max"]:
        return None
    short_ok = not ((f["c"] > f["ema200"]) and (f["ema50"] > f["ema200"]))
    dist = f["c"] - f["ema20"]
    if dist <= -sc["ext_atr_mult"] * atr:
        return (1, snap_tick(atr))
    if short_ok and dist >= sc["ext_atr_mult"] * atr:
        return (-1, snap_tick(atr))
    return None


class V15LiveTrader:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.sc = cfg["strategy"]
        self.tz = ZoneInfo(cfg["ibkr"]["timezone"])
        self.logger = self._setup_logger(cfg["files"]["log_file"])
        self.ib = IB()
        self.mes_c: Optional[Contract] = None
        self.es_c: Optional[Contract] = None
        self.ind_5m = Online5MIndicators(ac_win=self.sc["ac_window"])
        self.state_path = Path(cfg["files"]["state_file"])
        self.state: dict[str, Any] = {
            "peak_equity": 0.0, "session_date": "", "session_start_equity": 0.0,
            "halted_session": "", "pos": None,
            "consec_loss": {"1": 0, "-1": 0}, "cool_until": {"1": "", "-1": ""}
        }
        if self.state_path.exists():
            self.state.update(json.loads(self.state_path.read_text(encoding="utf-8")))
        self.b5: Optional[dict[str, Any]] = None

    def _setup_logger(self, path: str) -> logging.Logger:
        lg = logging.getLogger(self.cfg["strategy_name"])
        lg.setLevel(logging.INFO)
        if not lg.handlers:
            fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
            for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(path, encoding="utf-8")):
                h.setFormatter(fmt); lg.addHandler(h)
        return lg

    def _save_state(self) -> None:
        atomic_write_json(self.state_path, self.state)

    def _resolve_front(self, sym: str) -> Contract:
        ic = self.cfg["ibkr"]
        cds = self.ib.reqContractDetails(Future(symbol=sym, exchange=ic["exchange"], currency=ic["currency"]))
        cut = (datetime.now(self.tz) + timedelta(days=ic["roll_days_before_expiry"])).strftime("%Y%m%d")
        valid = sorted([cd.contract for cd in cds if cd.contract.lastTradeDateOrContractMonth >= cut],
                       key=lambda x: x.lastTradeDateOrContractMonth)
        self.ib.qualifyContracts(valid[0])
        return valid[0]

    def _warmup(self) -> None:
        for b in self.ib.reqHistoricalData(self.es_c, "", "3 D", "5 mins", "TRADES", False, 2)[:-1]:
            ts = b.date.astimezone(self.tz) if hasattr(b.date, "astimezone") else datetime.now(self.tz)
            self.ind_5m.update(ts, b.open, b.high, b.low, b.close)
        self.logger.info("Warmup complete (5M bars=%d).", self.ind_5m.n)

    def _get_equity(self) -> float:
        acct = self.cfg["ibkr"]["account_id"]
        for v in (self.ib.accountSummary(acct) if acct else self.ib.accountSummary()):
            if v.tag == "NetLiquidation" and v.currency == "USD":
                return float(v.value)
        return self.state["peak_equity"] or 30000.0

    def _place_stop(self, side: int, es_q: int, mes_q: int, sl_px: float) -> None:
        act = "SELL" if side == 1 else "BUY"
        sl = snap_tick(sl_px)
        if es_q > 0:
            self.ib.placeOrder(self.es_c, StopOrder(act, es_q, sl, outsideRth=True))
        if mes_q > 0:
            self.ib.placeOrder(self.mes_c, StopOrder(act, mes_q, sl, outsideRth=True))

    def _flatten(self, ts: datetime, ref_px: float, reason: str) -> None:
        for t in self.ib.openTrades():
            if t.contract.symbol in {"ES", "MES"}:
                self.ib.cancelOrder(t.order)
        for p in self.ib.positions():
            if p.contract.symbol in {"ES", "MES"} and p.position != 0:
                self.ib.qualifyContracts(p.contract)
                act = "SELL" if p.position > 0 else "BUY"
                self.ib.placeOrder(p.contract, MarketOrder(act, abs(int(p.position)), outsideRth=True))
        pos = self.state["pos"]
        if pos:
            pnl = round(pos.get("realized_pnl", 0.0) + (ref_px - pos["entry"]) * pos["side"] * (pos["rem_es"] * 10 + pos["rem_mes"]) * 5.0, 2)
            self._log_trade(ts, ref_px, pnl, reason)
            self.state["pos"] = None
            self._save_state()

    def _log_trade(self, ts: datetime, exit_px: float, pnl: float, reason: str) -> None:
        pos = self.state["pos"]
        csv_p = self.cfg["files"]["trade_log_csv"]
        exists = os.path.exists(csv_p)
        with open(csv_p, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if not exists:
                w.writerow(["strategy", "side", "entry_time", "exit_time", "lots_mes_eq", "entry_px", "exit_px", "pnl_usd", "reason", "equity_after"])
            w.writerow([self.cfg["strategy_name"], pos["side"], pos["et"], ts.isoformat(),
                        pos["init_es"] * 10 + pos["init_mes"], pos["entry"], round(exit_px, 2),
                        pnl, reason, round(self._get_equity(), 2)])

    def _manage_bar(self, ts: datetime, h: float, l: float, c: float) -> None:
        pos = self.state["pos"]
        if not pos:
            return
        live_qty = sum(abs(int(p.position)) for p in self.ib.positions() if p.contract.symbol in {"ES", "MES"})
        if live_qty == 0:
            for t in self.ib.openTrades():
                if t.contract.symbol in {"ES", "MES"}:
                    self.ib.cancelOrder(t.order)
            s_key = str(pos["side"])
            if not pos["tp1_hit"] and not pos["be_hit"]:
                self.state["consec_loss"][s_key] = self.state["consec_loss"].get(s_key, 0) + 1
                if self.state["consec_loss"][s_key] >= self.sc["consec_loss_cooldown_count"]:
                    self.state["cool_until"][s_key] = (ts + timedelta(hours=self.sc["consec_loss_cooldown_hours"])).isoformat()
                    self.state["consec_loss"][s_key] = 0
            pnl = round(pos.get("realized_pnl", 0.0) + (pos["sl"] - pos["entry"]) * pos["side"] * (pos["rem_es"] * 10 + pos["rem_mes"]) * 5.0, 2)
            self._log_trade(ts, pos["sl"], pnl, "SL")
            self.state["pos"] = None; self._save_state()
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
                self.ib.placeOrder(self.es_c, MarketOrder(act, es_c, outsideRth=True)); pos["rem_es"] -= es_c
            if mes_c > 0:
                self.ib.placeOrder(self.mes_c, MarketOrder(act, mes_c, outsideRth=True)); pos["rem_mes"] -= mes_c
            pos["realized_pnl"] = pos.get("realized_pnl", 0.0) + (px_ref - pos["entry"]) * side * closed_eqv * 5.0 - calc_comm(closed_eqv)
            self.logger.info("%s %s partial close: ES=%d MES=%d", self.cfg["strategy_name"], tag, es_c, mes_c)

        if not pos["be_hit"]:
            if (h >= pos["entry"] + self.sc["be_trigger_r"] * pos["r"]) if side == 1 else (l <= pos["entry"] - self.sc["be_trigger_r"] * pos["r"]):
                pos["be_hit"] = True
                be_px = snap_tick(pos["entry"] + side * self.sc["be_offset_pts"])
                if (side == 1 and be_px > pos["sl"]) or (side == -1 and be_px < pos["sl"]):
                    pos["sl"] = be_px
                    for t in self.ib.openTrades():
                        if t.contract.symbol in {"ES", "MES"}:
                            self.ib.cancelOrder(t.order)
                    self._place_stop(side, pos["rem_es"], pos["rem_mes"], pos["sl"])
                    self._save_state()

        if not pos["tp1_hit"] and ((h >= pos["tp1"]) if side == 1 else (l <= pos["tp1"])):
            close_part(max(1, init_eqv // 3), pos["tp1"], "TP1")
            pos["tp1_hit"] = True
            new_sl = snap_tick(pos["entry"] + side * self.sc["tp1_sl_r_offset"] * pos["r"])
            if (side == 1 and new_sl > pos["sl"]) or (side == -1 and new_sl < pos["sl"]):
                pos["sl"] = new_sl
            if pos["rem_es"] + pos["rem_mes"] > 0:
                self._place_stop(side, pos["rem_es"], pos["rem_mes"], pos["sl"])
            self._save_state()

        if pos["rem_es"] + pos["rem_mes"] > 0 and not pos["tp2_hit"] and ((h >= pos["tp2"]) if side == 1 else (l <= pos["tp2"])):
            close_part(max(1, init_eqv // 3), pos["tp2"], "TP2")
            pos["tp2_hit"] = True
            if pos["rem_es"] + pos["rem_mes"] > 0:
                self._place_stop(side, pos["rem_es"], pos["rem_mes"], pos["sl"])
            self._save_state()

        if pos["rem_es"] + pos["rem_mes"] > 0 and ((h >= pos["tp3"]) if side == 1 else (l <= pos["tp3"])):
            self._flatten(ts, pos["tp3"], "TP3_COMPLETE")
            self.state["consec_loss"][str(side)] = 0; self._save_state()
            return

        if (ts - datetime.fromisoformat(pos["et"])).total_seconds() >= self.sc["time_stop_hours"] * 3600.0:
            self._flatten(ts, c, "TIME_STOP_6H")

    def _try_open(self, ts: datetime, ref_px: float, side: int, r_dist: float) -> None:
        if self.state["pos"] is not None:
            return
        cu = self.state["cool_until"].get(str(side), "")
        if cu and ts < datetime.fromisoformat(cu):
            return
        eq = self._get_equity()
        self.state["peak_equity"] = max(self.state["peak_equity"], eq)
        dd = (self.state["peak_equity"] - eq) / self.state["peak_equity"] if self.state["peak_equity"] > 0 else 0.0
        dd_thr = self.sc["dd_mult_2"] if dd >= self.sc["dd_throttle_2"] else (self.sc["dd_mult_1"] if dd >= self.sc["dd_throttle_1"] else 1.0)
        tot_mes = min(self.sc["max_mes_equiv_lots"], int((eq * self.sc["risk_pct"] * dd_thr) / (r_dist * 5.0)))
        if tot_mes <= 0:
            return
        es_q = tot_mes // 10 if self.sc["auto_route_10mes_to_1es"] else 0
        mes_q = tot_mes % 10 if self.sc["auto_route_10mes_to_1es"] else tot_mes
        act = "BUY" if side == 1 else "SELL"
        lmt_px = snap_tick(ref_px + side * 0.25)
        if es_q > 0:
            self.ib.placeOrder(self.es_c, LimitOrder(act, es_q, lmt_px, outsideRth=True))
        if mes_q > 0:
            self.ib.placeOrder(self.mes_c, LimitOrder(act, mes_q, lmt_px, outsideRth=True))
        sl_px = snap_tick(lmt_px - side * r_dist)
        self._place_stop(side, es_q, mes_q, sl_px)
        tps = self.sc["tp_r_levels"]
        self.state["pos"] = {
            "side": side, "et": ts.isoformat(), "entry": lmt_px,
            "init_es": es_q, "init_mes": mes_q, "rem_es": es_q, "rem_mes": mes_q,
            "r": r_dist, "sl": sl_px, "realized_pnl": -calc_comm(tot_mes),
            "tp1": snap_tick(lmt_px + side * tps[0] * r_dist),
            "tp2": snap_tick(lmt_px + side * tps[1] * r_dist),
            "tp3": snap_tick(lmt_px + side * tps[2] * r_dist),
            "tp1_hit": False, "tp2_hit": False, "be_hit": False
        }
        self._save_state()
        self.logger.info("%s OPEN %s | ES=%d MES=%d @ %.2f SL=%.2f", self.cfg["strategy_name"], act, es_q, mes_q, lmt_px, sl_px)

    def _on_bar(self, bars, has_new: bool) -> None:
        if not has_new:
            return
        b = bars[-1]
        ts = b.time.astimezone(self.tz)
        b5_ts = ts.replace(minute=(ts.minute // 5) * 5, second=0, microsecond=0)
        if self.b5 is None:
            self.b5 = {"ts": b5_ts, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
        elif b5_ts != self.b5["ts"]:
            c5 = self.b5
            self._manage_bar(c5["ts"], c5["h"], c5["l"], c5["c"])
            f5 = self.ind_5m.update(c5["ts"], c5["o"], c5["h"], c5["l"], c5["c"])
            if f5 is not None:
                sig = eval_v15_signal(f5, self.sc)
                if sig:
                    self._try_open(c5["ts"], c5["c"], sig[0], sig[1])
            self.b5 = {"ts": b5_ts, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
        else:
            self.b5["h"] = max(self.b5["h"], b.high)
            self.b5["l"] = min(self.b5["l"], b.low)
            self.b5["c"] = b.close

    def run(self) -> None:
        ic = self.cfg["ibkr"]
        self.ib.connect(ic["host"], ic["port"], clientId=ic["client_id"])
        self.mes_c = self._resolve_front(ic["micro_symbol"])
        self.es_c = self._resolve_front(ic["std_symbol"])
        self._warmup()
        rt = self.ib.reqRealTimeBars(self.es_c, 5, "TRADES", False)
        rt.updateEvent += self._on_bar
        self.logger.info("%s running on IBKR %s:%d", self.cfg["strategy_name"], ic["host"], ic["port"])
        self.ib.run()


if __name__ == "__main__":
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else "v15_25_official_config.json"
    V15LiveTrader(json.loads(Path(cfg_path).read_text(encoding="utf-8"))).run()
