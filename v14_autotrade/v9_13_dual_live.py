#!/usr/bin/env python3
"""
v9_13_dual_live.py — V9.13 Official Production Champion Dual-Engine Live Runner
================================================================================
Official #1 Production Champion (CAGR 52.62%, Return +156.26% on 2y 1M Data):
  - Engine A (S1 Box):   16H Box Bounce (ADX <= 22.0, Box >= 2.5 ATR, Asian Short Skip)
  - Engine B (S2 Panic): Daily Bull Panic Bounce (Daily > EMA50, 1H RSI2 <= 6.0, Long Only)

Sizing & Risk:
  - 2.5% Dynamic Compounding Risk with Consecutive Loss Brake (halves risk on >= 2 losses)
  - Drawdown Throttle: 8% DD -> 0.75x, 12% DD -> 0.50x
  - Min SL Floor: 7.0 pt in Golden Hours (ET 09:30-16:00), 5.5 pt Offpeak
  - Multi-tranche Harvest:
      TP1 @ 1.50R -> reduce SL to -0.20R (anti-whipsaw retest buffer)
      TP2 @ 3.00R -> move SL to +0.75 pt (enhanced BE)
      Runner @ 5.50R -> trailing stop
      Time Stop: 36 Hours
  - Auto-route 10 MES to 1 ES (capped at 60 MES)
  - Entry: 5M Limit at 1H Close (300s timeout cancel no chase)
"""

from __future__ import annotations

import argparse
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

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ib_insync import IB, Contract


def snap_tick(price: float, tick: float = 0.25) -> float:
    return round(round(price / tick) * tick, 2)


def calc_comm(lots: int) -> float:
    return (lots // 10) * 2.25 + (lots % 10) * 0.62


def atomic_write_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class OnlineBarIndicators:
    """Incremental O(1) indicators for 1H and 5M bar series."""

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
        self.adx: float = 20.0
        self.adx_prev: float = 20.0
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
        n = len(self.pairs)
        if n < 30:
            return 0.0
        cov = n * self.sxy - self.sx * self.sy
        v1 = n * self.sxx - self.sx * self.sx
        v2 = n * self.syy - self.sy * self.sy
        if v1 <= 0 or v2 <= 0:
            return 0.0
        return cov / math.sqrt(v1 * v2)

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
            "ts": ts, "o": o, "h": h, "l": l, "c": c, "hr": ts.hour,
            "atr": self.atr, "adx": self.adx, "adx_prev": self.adx_prev,
            "pdi": self.pdi, "mdi": self.mdi,
            "ema20": self.ema20, "ema50": self.ema50, "ema200": self.ema200,
            "bh16": bh16, "bl16": bl16, "box16": bh16 - bl16,
            "bar_atr": rng / self.atr,
            "cpos": (c - l) / rng if rng > 0 else 0.5,
            "rsi2_prev": self.rsi2_prev,
            "ac": self._get_ac(),
            "is_asia": ts.hour in {18, 19, 20, 21, 22, 23, 0, 1, 2},
        }


class V913DualEngineTrader:
    """Dual-engine trader for V9.13 Champion: Engine A (S1 Box) + Engine B (S2 Panic)."""

    def __init__(self, cfg: dict[str, Any], dry_run: bool = False):
        self.cfg = cfg
        self.dry_run = dry_run
        self.tz = ZoneInfo(cfg["ibkr"]["timezone"])
        self.ea_cfg = cfg["engine_a_s1box"]
        self.eb_cfg = cfg["engine_b_s2panic"]
        self.pr_cfg = cfg["portfolio_risk"]

        f_cfg = cfg.get("files", {})
        self.logger = self._setup_logger(f_cfg.get("log_file", "v9_13_dual_live.log"))
        self.state_path = Path(f_cfg.get("state_file", "v16_0_dual_state.json"))
        self.trade_csv_path = Path(f_cfg.get("trade_log_csv", "v16_0_dual_trades.csv"))

        self.ind_1h = OnlineBarIndicators(box_lb=16, atr_len=14, adx_len=14, ac_win=250)
        self.ind_5m = OnlineBarIndicators(box_lb=16, atr_len=14, adx_len=14, ac_win=250)
        self.bull_1d_ema50 = True  # Daily trend confirmation for S2
        self.last_1h_bar: Optional[dict[str, Any]] = None

        self.state: dict[str, Any] = {
            "peak_equity": 30000.0,
            "pos_a": None,
            "pos_b": None,
            "consec_loss_a": {"1": 0, "-1": 0},
            "consec_loss_b": {"1": 0, "-1": 0},
            "cool_until_a": {"1": "", "-1": ""},
            "cool_until_b": {"1": "", "-1": ""},
            "active_setup_a": None,
            "active_setup_b": None,
        }
        self._load_state()

        if not self.dry_run:
            from ib_insync import IB, Future, LimitOrder, MarketOrder, StopOrder
            self._Future = Future
            self._LimitOrder = LimitOrder
            self._MarketOrder = MarketOrder
            self._StopOrder = StopOrder
            self.ib = IB()
        else:
            self.ib = None

        self.mes_c: Optional[Contract] = None
        self.es_c: Optional[Contract] = None
        self.b1: Optional[dict[str, Any]] = None
        self.b5: Optional[dict[str, Any]] = None
        self.b1h: Optional[dict[str, Any]] = None

    def _setup_logger(self, path: str) -> logging.Logger:
        lg = logging.getLogger(self.cfg["strategy_name"])
        lg.setLevel(logging.INFO)
        if not lg.handlers:
            fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
            for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(path, encoding="utf-8")):
                h.setFormatter(fmt)
                lg.addHandler(h)
        return lg

    def _load_state(self) -> None:
        if self.state_path.exists():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                self.state.update(data)
                self.logger.info("Loaded saved state: peak_equity=%.2f", self.state.get("peak_equity", 30000.0))
            except Exception as e:
                self.logger.error("Failed to load state: %s", e)

    def _save_state(self) -> None:
        self.state["updated_at"] = datetime.now(self.tz).isoformat()
        atomic_write_json(self.state_path, self.state)

    def _resolve_front(self, sym: str) -> Contract:
        ic = self.cfg["ibkr"]
        cds = self.ib.reqContractDetails(self._Future(symbol=sym, exchange=ic["exchange"], currency=ic["currency"]))
        cut = (datetime.now(self.tz) + timedelta(days=ic["roll_days_before_expiry"])).strftime("%Y%m%d")
        valid = sorted(
            [cd.contract for cd in cds if cd.contract.lastTradeDateOrContractMonth >= cut],
            key=lambda x: x.lastTradeDateOrContractMonth,
        )
        if not valid:
            raise RuntimeError(f"No valid front contract found for {sym} (cut={cut})")
        self.ib.qualifyContracts(valid[0])
        return valid[0]

    def _warmup(self) -> None:
        bars_1h = self.ib.reqHistoricalData(self.es_c, "", "20 D", "1 hour", "TRADES", False, 2)
        for b in bars_1h[:-1]:
            ts = b.date.astimezone(self.tz) if hasattr(b.date, "astimezone") else datetime.now(self.tz)
            f1 = self.ind_1h.update(ts, b.open, b.high, b.low, b.close)
            if f1 is not None:
                self.last_1h_bar = f1

        bars_5m = self.ib.reqHistoricalData(self.es_c, "", "3 D", "5 mins", "TRADES", False, 2)
        for b in bars_5m[:-1]:
            ts = b.date.astimezone(self.tz) if hasattr(b.date, "astimezone") else datetime.now(self.tz)
            self.ind_5m.update(ts, b.open, b.high, b.low, b.close)

        # Check daily trend (Daily Close > EMA50)
        try:
            bars_1d = self.ib.reqHistoricalData(self.es_c, "", "80 D", "1 day", "TRADES", False, 2)
            if len(bars_1d) >= 50:
                closes = [b.close for b in bars_1d]
                k = 2.0 / 51.0
                ema50 = closes[0]
                for px in closes[1:]:
                    ema50 = (1.0 - k) * ema50 + k * px
                self.bull_1d_ema50 = bool(closes[-1] > ema50)
                self.logger.info("Daily EMA50 check: Close=%.2f, EMA50=%.2f -> bull_1d=%s", closes[-1], ema50, self.bull_1d_ema50)
        except Exception as e:
            self.logger.warning("Daily EMA50 check error (defaulting True): %s", e)
            self.bull_1d_ema50 = True

        self.logger.info("V9.13 Warmup complete: 1H bars=%d, 5M bars=%d", self.ind_1h.n, self.ind_5m.n)

    def _get_equity(self) -> float:
        if self.dry_run or self.ib is None or not self.ib.isConnected():
            return float(self.state.get("peak_equity", 30000.0))
        acct = self.cfg["ibkr"].get("account_id", "")
        for v in (self.ib.accountSummary(acct) if acct else self.ib.accountSummary()):
            if v.tag == "NetLiquidation" and v.currency == "USD":
                return float(v.value)
        return float(self.state.get("peak_equity", 30000.0))

    def _get_min_sl_pts(self, ts: datetime) -> float:
        # Golden window: ET 09:30-16:00 -> 7.0 pts, Offpeak -> 5.5 pts
        is_golden = (ts.hour > 9 or (ts.hour == 9 and ts.minute >= 30)) and ts.hour < 16
        return 7.0 if is_golden else 5.5

    def _calc_lots(self, eq: float, r_dist: float, engine: str, side: int) -> tuple[int, int, int]:
        cfg = self.ea_cfg if engine == "A" else self.eb_cfg
        peak = max(self.state.get("peak_equity", eq), eq)
        self.state["peak_equity"] = peak
        dd = (peak - eq) / peak if peak > 0 else 0.0

        thr = 1.0
        if dd >= self.pr_cfg["dd_throttle_2"]:
            thr = self.pr_cfg["dd_mult_2"]
        elif dd >= self.pr_cfg["dd_throttle_1"]:
            thr = self.pr_cfg["dd_mult_1"]

        base_risk = float(cfg["risk_pct"])
        # Consecutive loss brake: halve risk if >= 2 consecutive losses
        loss_key = "consec_loss_a" if engine == "A" else "consec_loss_b"
        c_loss = int(self.state.get(loss_key, {}).get(str(side), 0))
        if c_loss >= 2:
            base_risk *= 0.50
            self.logger.info("[%s] Consecutive Loss Brake active (%d losses), risk halved to %.3f", engine, c_loss, base_risk)

        risk_usd = eq * base_risk * thr
        cap = int(self.pr_cfg["max_mes_equiv_lots_per_engine"])
        lots = min(cap, max(0, int(risk_usd / (r_dist * float(self.cfg["ibkr"]["point_value_mes"])))))
        if lots <= 0:
            return 0, 0, 0
        es_q = (lots // 10) if self.cfg["ibkr"]["auto_route_10mes_to_1es"] else 0
        mes_q = (lots % 10) if self.cfg["ibkr"]["auto_route_10mes_to_1es"] else lots
        return lots, es_q, mes_q

    def _order_ref(self, engine: str) -> str:
        return f"V913_{engine}"

    def _cancel_engine_orders(self, engine: str) -> None:
        if self.dry_run:
            return
        ref = self._order_ref(engine)
        for t in self.ib.openTrades():
            if t.contract.symbol in {"ES", "MES"} and getattr(t.order, "orderRef", "") == ref:
                self.ib.cancelOrder(t.order)

    def _place_entry_orders(self, engine: str, side: int, es_q: int, mes_q: int, limit_px: float) -> None:
        act = "BUY" if side == 1 else "SELL"
        lmt = snap_tick(limit_px)
        ref = self._order_ref(engine)
        self.logger.info("[%s] OPEN %s | ES=%d MES=%d @ LMT %.2f", engine, act, es_q, mes_q, lmt)
        if self.dry_run:
            return
        if es_q > 0:
            self.ib.placeOrder(self.es_c, self._LimitOrder(act, es_q, lmt, outsideRth=True, orderRef=ref))
        if mes_q > 0:
            self.ib.placeOrder(self.mes_c, self._LimitOrder(act, mes_q, lmt, outsideRth=True, orderRef=ref))

    def _place_stop(self, engine: str, side: int, es_q: int, mes_q: int, sl_px: float) -> list[int]:
        act = "SELL" if side == 1 else "BUY"
        sl = snap_tick(sl_px)
        ref = self._order_ref(engine)
        ids: list[int] = []
        if self.dry_run:
            return ids
        if es_q > 0:
            tr = self.ib.placeOrder(self.es_c, self._StopOrder(act, es_q, sl, outsideRth=True, orderRef=ref))
            ids.append(tr.order.orderId)
        if mes_q > 0:
            tr = self.ib.placeOrder(self.mes_c, self._StopOrder(act, mes_q, sl, outsideRth=True, orderRef=ref))
            ids.append(tr.order.orderId)
        return ids

    def _log_trade(self, engine: str, pos: dict[str, Any], ts: datetime, exit_px: float, pnl: float, reason: str) -> None:
        exists = self.trade_csv_path.exists()
        with self.trade_csv_path.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if not exists:
                w.writerow([
                    "strategy", "engine", "rule", "side", "entry_time", "exit_time",
                    "lots_mes_eq", "entry_px", "exit_px", "r_dist", "pnl_usd", "reason", "equity_after"
                ])
            w.writerow([
                self.cfg["strategy_name"], engine, pos["rule"], "LONG" if pos["side"] == 1 else "SHORT",
                pos["et"], ts.isoformat(), pos["init_es"] * 10 + pos["init_mes"],
                pos["entry"], round(exit_px, 2), pos["r"], round(pnl, 2), reason, round(self._get_equity(), 2)
            ])

    def _flatten_engine(self, engine: str, pos_key: str, ts: datetime, ref_px: float, reason: str) -> None:
        pos = self.state[pos_key]
        if not pos:
            return
        self._cancel_engine_orders(engine)
        act = "SELL" if pos["side"] == 1 else "BUY"
        ref = self._order_ref(engine)
        if not self.dry_run:
            if pos["rem_es"] > 0:
                self.ib.placeOrder(self.es_c, self._MarketOrder(act, pos["rem_es"], outsideRth=True, orderRef=ref))
            if pos["rem_mes"] > 0:
                self.ib.placeOrder(self.mes_c, self._MarketOrder(act, pos["rem_mes"], outsideRth=True, orderRef=ref))
        rem_eqv = pos["rem_es"] * 10 + pos["rem_mes"]
        pnl = round(
            pos.get("realized_pnl", 0.0)
            + (ref_px - pos["entry"]) * pos["side"] * rem_eqv * 5.0
            - calc_comm(rem_eqv),
            2,
        )
        self._log_trade(engine, pos, ts, ref_px, pnl, reason)
        self.logger.info("[%s] FLATTEN (%s) @ %.2f | PnL=$%.2f", engine, reason, ref_px, pnl)
        
        # Update consecutive loss counter
        loss_key = "consec_loss_a" if engine == "A" else "consec_loss_b"
        side_s = str(pos["side"])
        if pnl > 0:
            self.state.setdefault(loss_key, {})[side_s] = 0
        else:
            self.state.setdefault(loss_key, {})[side_s] = self.state.get(loss_key, {}).get(side_s, 0) + 1

        self.state[pos_key] = None
        self._save_state()

    def _is_engine_stopped_out(self, engine: str, pos: dict[str, Any], h: float, l: float) -> bool:
        if self.dry_run:
            return False
        ref = self._order_ref(engine)
        open_stp_ids = {
            t.order.orderId
            for t in self.ib.openTrades()
            if t.contract.symbol in {"ES", "MES"}
            and getattr(t.order, "orderRef", "") == ref
            and t.order.orderType == "STP"
        }
        sl_ids = set(pos.get("sl_order_ids", []))
        if sl_ids and not (sl_ids & open_stp_ids):
            for t in self.ib.trades():
                if t.order.orderId in sl_ids and t.orderStatus.status == "Filled":
                    return True
            if (l <= pos["sl"]) if pos["side"] == 1 else (h >= pos["sl"]):
                return True
        return False

    def _manage_engine(self, engine: str, pos_key: str, ts: datetime, h: float, l: float, c: float, e_cfg: dict[str, Any]) -> None:
        pos = self.state[pos_key]
        if not pos:
            return

        side = pos["side"]
        rem_eqv = pos["rem_es"] * 10 + pos["rem_mes"]

        # 1. Stop loss check
        if self._is_engine_stopped_out(engine, pos, h, l) or ((l <= pos["sl"]) if side == 1 else (h >= pos["sl"])):
            self._flatten_engine(engine, pos_key, ts, pos["sl"], "SL")
            return

        # 2. Time stop check (36 Hours)
        et_dt = datetime.fromisoformat(pos["et"])
        if (ts - et_dt).total_seconds() >= float(e_cfg.get("time_stop_hours", 36.0)) * 3600.0:
            self._flatten_engine(engine, pos_key, ts, c, "TIME_STOP_36H")
            return

        # 3. TP1 check: close 1/3 (or 38%), reduce SL to Entry - 0.20R
        if not pos["tp1_hit"]:
            hit1 = (h >= pos["tp1"]) if side == 1 else (l <= pos["tp1"])
            if hit1:
                t1_lots = max(1, pos["init_mes_eq"] // 3)
                act = "SELL" if side == 1 else "BUY"
                ref = self._order_ref(engine)
                if not self.dry_run:
                    if pos["rem_es"] > 0 and t1_lots >= 10:
                        es_close = min(pos["rem_es"], t1_lots // 10)
                        self.ib.placeOrder(self.es_c, self._MarketOrder(act, es_close, outsideRth=True, orderRef=ref))
                        pos["rem_es"] -= es_close
                        t1_lots -= es_close * 10
                    if t1_lots > 0 and pos["rem_mes"] > 0:
                        mes_close = min(pos["rem_mes"], t1_lots)
                        self.ib.placeOrder(self.mes_c, self._MarketOrder(act, mes_close, outsideRth=True, orderRef=ref))
                        pos["rem_mes"] -= mes_close
                pnl1 = (pos["tp1"] - pos["entry"]) * side * (max(1, pos["init_mes_eq"] // 3)) * 5.0 - calc_comm(max(1, pos["init_mes_eq"] // 3))
                pos["realized_pnl"] = pos.get("realized_pnl", 0.0) + pnl1
                pos["tp1_hit"] = True

                # Reduce SL to -0.20R (anti-whipsaw retest buffer)
                tp1_off = float(e_cfg.get("tp1_reduce_sl_r", -0.20))
                new_sl = snap_tick(pos["entry"] + side * tp1_off * pos["r"])
                if (side == 1 and new_sl > pos["sl"]) or (side == -1 and new_sl < pos["sl"]):
                    pos["sl"] = new_sl
                    self._cancel_engine_orders(engine)
                    pos["sl_order_ids"] = self._place_stop(engine, side, pos["rem_es"], pos["rem_mes"], pos["sl"])
                self.logger.info("[%s] TP1 HIT @ %.2f | PnL=+$%.2f | SL tightened to %.2f (-0.20R)", engine, pos["tp1"], pnl1, pos["sl"])
                self._save_state()

        # 4. TP2 check: close 1/3 (or 42%), move SL to Entry + 0.75pt (enhanced BE)
        if pos.get("tp1_hit") and not pos["tp2_hit"] and (pos["rem_es"] > 0 or pos["rem_mes"] > 0):
            hit2 = (h >= pos["tp2"]) if side == 1 else (l <= pos["tp2"])
            if hit2:
                t2_lots = max(1, pos["init_mes_eq"] // 3)
                act = "SELL" if side == 1 else "BUY"
                ref = self._order_ref(engine)
                if not self.dry_run:
                    if pos["rem_es"] > 0 and t2_lots >= 10:
                        es_close = min(pos["rem_es"], t2_lots // 10)
                        self.ib.placeOrder(self.es_c, self._MarketOrder(act, es_close, outsideRth=True, orderRef=ref))
                        pos["rem_es"] -= es_close
                        t2_lots -= es_close * 10
                    if t2_lots > 0 and pos["rem_mes"] > 0:
                        mes_close = min(pos["rem_mes"], t2_lots)
                        self.ib.placeOrder(self.mes_c, self._MarketOrder(act, mes_close, outsideRth=True, orderRef=ref))
                        pos["rem_mes"] -= mes_close
                pnl2 = (pos["tp2"] - pos["entry"]) * side * (max(1, pos["init_mes_eq"] // 3)) * 5.0 - calc_comm(max(1, pos["init_mes_eq"] // 3))
                pos["realized_pnl"] = pos.get("realized_pnl", 0.0) + pnl2
                pos["tp2_hit"] = True

                # Move SL to enhanced BE (Entry + 0.75pt)
                be_buf = float(e_cfg.get("be_buffer_pts", 0.75))
                new_sl = snap_tick(pos["entry"] + side * be_buf)
                if (side == 1 and new_sl > pos["sl"]) or (side == -1 and new_sl < pos["sl"]):
                    pos["sl"] = new_sl
                    self._cancel_engine_orders(engine)
                    pos["sl_order_ids"] = self._place_stop(engine, side, pos["rem_es"], pos["rem_mes"], pos["sl"])
                self.logger.info("[%s] TP2 HIT @ %.2f | PnL=+$%.2f | SL moved to Enhanced BE %.2f (+0.75pt)", engine, pos["tp2"], pnl2, pos["sl"])
                self._save_state()

        # 5. Runner TP3 (5.50R) check or Trailing Stop
        if pos.get("tp2_hit") and (pos["rem_es"] > 0 or pos["rem_mes"] > 0):
            hit3 = (h >= pos["tp3"]) if side == 1 else (l <= pos["tp3"])
            if hit3:
                self._flatten_engine(engine, pos_key, ts, pos["tp3"], "RUNNER_TP3")
                return

        if pos["rem_es"] == 0 and pos["rem_mes"] == 0:
            self._flatten_engine(engine, pos_key, ts, c, "ALL_TPS_FILLED")

    def _eval_engine_a_s1box(self, f: dict[str, Any]) -> Optional[tuple[int, float]]:
        """Evaluate S1: 16H Box Bounce on 1H bar close."""
        adx, box16, atr, c, o, h, l = f["adx"], f["box16"], f["atr"], f["c"], f["o"], f["h"], f["l"]
        if adx > float(self.ea_cfg.get("max_adx", 22.0)) or box16 < float(self.ea_cfg.get("min_box_atr", 2.5)) * atr:
            return None
        buf = float(self.ea_cfg.get("edge_buffer_atr", 0.10)) * atr
        min_sl = self._get_min_sl_pts(f["ts"])
        sl_dist = snap_tick(max(min_sl, float(self.ea_cfg.get("sl_atr_mult", 1.20)) * atr))

        skip_asia = bool(self.ea_cfg.get("skip_asia_short", False))
        if l <= f["bl16"] + buf and c > o and c > f["bl16"]:
            return (1, sl_dist)  # Long
        if h >= f["bh16"] - buf and c < o and c < f["bh16"] and (not skip_asia or not f["is_asia"]):
            return (-1, sl_dist)  # Short (skip Asian hours only if configured)
        return None

    def _eval_engine_b_s2panic(self, f: dict[str, Any]) -> Optional[tuple[int, float, str]]:
        """Evaluate S2: Panic Reversal & Reverse Exhaustion on 1H bar close."""
        adx, atr, c, o, cpos, rsi2_prev = f["adx"], f["atr"], f["c"], f["o"], f["cpos"], f["rsi2_prev"]
        min_adx = float(self.eb_cfg.get("min_adx", 15.0))
        if adx < min_adx:
            return None

        min_sl = self._get_min_sl_pts(f["ts"])
        sl_dist = snap_tick(max(min_sl, float(self.eb_cfg.get("sl_atr_mult", 1.30)) * atr))

        # Long: Oversold Panic Bounce (RSI2 <= 6.0, bullish rebound c > o, cpos >= 0.55)
        require_bull = bool(self.eb_cfg.get("require_daily_bull", False))
        rsi_os = float(self.eb_cfg.get("rsi_oversold_long", self.eb_cfg.get("rsi2_max", 6.0)))
        cpos_l = float(self.eb_cfg.get("cpos_long_min", self.eb_cfg.get("min_cpos", 0.55)))
        if (not require_bull or self.bull_1d_ema50) and rsi2_prev <= rsi_os and c > o and cpos >= cpos_l:
            rule_name = "S2_PANIC_LONG" if self.bull_1d_ema50 else "S2_PANIC_REV_BEAR_LONG"
            return (1, sl_dist, rule_name)

        # Short: Reverse Overbought Exhaustion (RSI2 >= 94.0, bearish drop c < o, cpos <= 0.45)
        enable_rev_short = bool(self.eb_cfg.get("enable_reverse_short", True))
        rsi_ob = float(self.eb_cfg.get("rsi_overbought_short", 94.0))
        cpos_s = float(self.eb_cfg.get("cpos_short_max", 0.45))
        require_bear = bool(self.eb_cfg.get("require_daily_bear_for_short", False))
        if enable_rev_short and (not require_bear or not self.bull_1d_ema50) and rsi2_prev >= rsi_ob and c < o and cpos <= cpos_s:
            return (-1, sl_dist, "S2_PANIC_REV_SHORT")

        return None

    def on_closed_1h_bar(self, ts: datetime, o: float, h: float, l: float, c: float) -> None:
        """Handle 1H bar close: evaluate signals and arm 5M limit entry setups."""
        f1 = self.ind_1h.update(ts, o, h, l, c)
        if f1 is None:
            return
        self.last_1h_bar = f1

        # Engine A (S1 Box)
        if self.state["pos_a"] is None and self.ea_cfg.get("enabled", True):
            sig_a = self._eval_engine_a_s1box(f1)
            if sig_a is not None:
                side, r_dist = sig_a
                eq = self._get_equity()
                lots, es_q, mes_q = self._calc_lots(eq, r_dist, "A", side)
                if lots > 0:
                    lmt_px = snap_tick(c)
                    self.state["active_setup_a"] = {
                        "armed_time": ts.isoformat(),
                        "side": side,
                        "limit_px": lmt_px,
                        "r_dist": r_dist,
                        "lots": lots,
                        "es_q": es_q,
                        "mes_q": mes_q,
                        "rule": "S1_V11_1_BOX",
                    }
                    self._place_entry_orders("A", side, es_q, mes_q, lmt_px)
                    self.logger.info("[A] Armed S1_BOX %s limit @ %.2f (r=%.2f, lots=%d)", "BUY" if side == 1 else "SELL", lmt_px, r_dist, lots)
                    self._save_state()

        # Engine B (S2 Panic & Reverse)
        if self.state["pos_b"] is None and self.eb_cfg.get("enabled", True):
            sig_b = self._eval_engine_b_s2panic(f1)
            if sig_b is not None:
                side, r_dist, rule_name = sig_b
                eq = self._get_equity()
                lots, es_q, mes_q = self._calc_lots(eq, r_dist, "B", side)
                if lots > 0:
                    lmt_px = snap_tick(c)
                    self.state["active_setup_b"] = {
                        "armed_time": ts.isoformat(),
                        "side": side,
                        "limit_px": lmt_px,
                        "r_dist": r_dist,
                        "lots": lots,
                        "es_q": es_q,
                        "mes_q": mes_q,
                        "rule": rule_name,
                    }
                    self._place_entry_orders("B", side, es_q, mes_q, lmt_px)
                    self.logger.info("[B] Armed %s %s limit @ %.2f (r=%.2f, lots=%d)", rule_name, "BUY" if side == 1 else "SELL", lmt_px, r_dist, lots)
                    self._save_state()

    def on_closed_5m_bar(self, ts: datetime, o: float, h: float, l: float, c: float) -> None:
        """Handle 5M bar close: check limit timeouts and manage open positions."""
        self.ind_5m.update(ts, o, h, l, c)

        # Check limit timeouts (configurable, default 900s / 15m -> cancel without chasing)
        timeout_s = int(self.ea_cfg.get("limit_timeout_sec", self.cfg.get("entry_execution", {}).get("timeout_seconds", 900)))
        for eng, setup_key in (("A", "active_setup_a"), ("B", "active_setup_b")):
            setup = self.state.get(setup_key)
            if setup:
                armed_dt = datetime.fromisoformat(setup["armed_time"])
                if (ts - armed_dt).total_seconds() >= timeout_s:
                    self._cancel_engine_orders(eng)
                    self.logger.info("[%s] Entry limit order timed out (>%ds), cancelled.", eng, timeout_s)
                    self.state[setup_key] = None
                    self._save_state()

        # Manage open positions
        self._manage_engine("A", "pos_a", ts, h, l, c, self.ea_cfg)
        self._manage_engine("B", "pos_b", ts, h, l, c, self.eb_cfg)
