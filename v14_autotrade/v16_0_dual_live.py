#!/usr/bin/env python3
"""
V16.0-OFFICIAL — IBKR Automated Dual-Engine Live Runner (VM Production Edition)
================================================================================
Combines two 1M-verified uncorrelated CME ES/MES engines:
  - Engine A (V15.25): 5M S3_EXT_FADE (ET 22:00-08:59, TP 1.2/2.2/3.2R, BE@0.70R, 6H)
  - Engine B (PA1H):   1H R1_FIB618 Trend Pullback + Limit Edge (ET 18:00-08:59, TP 1.8/3.2/5.5R, BE@1.00R, 48H)

Verified on 1M ES Data (2024-09-15 ~ 2026-12-08, $30,000 init):
  - Eq=$107,815.10 | CAGR +77.54% | PF 1.74 | AvgR +0.272 | Monthly WR 80.8%

Usage:
  python3 v16_0_dual_live.py v16_0_dual_config.json
  python3 v16_0_dual_live.py --config v16_0_dual_config.json
  python3 v16_0_dual_live.py --config v16_0_dual_config.json --dry-run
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
    def __init__(self, box_lb: int = 16, atr_len: int = 14, adx_len: int = 14, ac_win: int = 250):
        self.box_lb = box_lb
        self.a_atr = 1.0 / atr_len
        self.a_adx = 1.0 / adx_len
        self.a20, self.a50, self.a200 = 2.0 / 21.0, 2.0 / 51.0, 2.0 / 201.0
        self.ac_win = ac_win
        self.n = 0
        self.prev_h = self.prev_l = self.prev_c = None
        self.atr = None
        self.pdm = self.mdm = 0.0
        self.adx = 20.0
        self.ema20 = self.ema50 = self.ema200 = None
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
                self.sx -= ox
                self.sy -= oy
                self.sxx -= ox * ox
                self.syy -= oy * oy
                self.sxy -= ox * oy
            self.pairs.append((x, y))
            self.sx += x
            self.sy += y
            self.sxx += x * x
            self.syy += y * y
            self.sxy += x * y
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
        bh16 = max(self.hist_h) if len(self.hist_h) >= self.box_lb else None
        if self.prev_c is None:
            self.atr = max(h - l, 0.25)
            self.ema20 = self.ema50 = self.ema200 = c
        else:
            tr = max(h - l, abs(h - self.prev_c), abs(l - self.prev_c))
            self.atr = (1.0 - self.a_atr) * self.atr + self.a_atr * tr
            up, dn = h - self.prev_h, self.prev_l - l
            p = up if (up > dn and up > 0) else 0.0
            m = dn if (dn > up and dn > 0) else 0.0
            self.pdm = (1.0 - self.a_adx) * self.pdm + self.a_adx * p
            self.mdm = (1.0 - self.a_adx) * self.mdm + self.a_adx * m
            if self.atr > 0:
                pdi = 100.0 * self.pdm / self.atr
                mdi = 100.0 * self.mdm / self.atr
                dx = 100.0 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) > 0 else 0.0
                self.adx = (1.0 - self.a_adx) * self.adx + self.a_adx * dx
            self.ema20 = (1.0 - self.a20) * self.ema20 + self.a20 * c
            self.ema50 = (1.0 - self.a50) * self.ema50 + self.a50 * c
            self.ema200 = (1.0 - self.a200) * self.ema200 + self.a200 * c
            if self.prev_c > 0:
                self._push_ret((c - self.prev_c) / self.prev_c)
        self.n += 1
        self.prev_h, self.prev_l, self.prev_c = h, l, c
        self.hist_h.append(h)
        self.hist_l.append(l)
        if self.n < 30 or bh16 is None or self.atr <= 0:
            return None
        rng = h - l
        return {
            "ts": ts,
            "hr": ts.hour,
            "o": o,
            "h": h,
            "l": l,
            "c": c,
            "atr": self.atr,
            "adx": self.adx,
            "ema20": self.ema20,
            "ema50": self.ema50,
            "ema200": self.ema200,
            "bar_atr": rng / self.atr,
            "ac": self._get_ac(),
        }


class DualEngineTrader:
    def __init__(self, cfg: dict[str, Any], dry_run: bool = False):
        self.cfg = cfg
        self.dry_run = dry_run
        self.tz = ZoneInfo(cfg["ibkr"]["timezone"])
        self.ea_cfg = cfg["engine_a_v1525"]
        self.eb_cfg = cfg["engine_b_pa1h"]
        self.pr_cfg = cfg["portfolio_risk"]
        self.files_cfg = cfg.get("files", {})

        log_file = self.files_cfg.get("log_file", "v16_0_dual_live.log")
        self.logger = self._setup_logger(log_file)

        self.ind_5m = OnlineBarIndicators(16, self.ea_cfg["atr_len"], self.ea_cfg["adx_len"], self.ea_cfg["ac_win"])
        self.ind_1h = OnlineBarIndicators(16, 14, 14, 250)
        self.hist_1h: deque[tuple[datetime, float, float, float, float, float]] = deque(maxlen=500)
        self.hist_1h_offset = 0
        self.pivot_h: list[tuple[int, float]] = []
        self.pivot_l: list[tuple[int, float]] = []

        state_file = self.files_cfg.get("state_file") or self.pr_cfg.get("state_file", "v16_0_dual_state.json")
        self.state_path = Path(state_file)
        self.trade_csv_path = Path(
            self.files_cfg.get("trade_log_csv") or self.pr_cfg.get("trade_log_csv", "v16_0_dual_trades.csv")
        )

        self.state: dict[str, Any] = {
            "peak_equity": 30000.0,
            "pos_a": None,
            "pos_b": None,
            "consec_loss_a": {"1": 0, "-1": 0},
            "cool_until_a": {"1": "", "-1": ""},
            "last_r1_pivot": None,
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
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.state.update(data)
            self.logger.info("Loaded saved state: peak_equity=%.2f", self.state["peak_equity"])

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
        bars_5m = self.ib.reqHistoricalData(self.es_c, "", "3 D", "5 mins", "TRADES", False, 2)
        for b in bars_5m[:-1]:
            ts = b.date.astimezone(self.tz) if hasattr(b.date, "astimezone") else datetime.now(self.tz)
            self.ind_5m.update(ts, b.open, b.high, b.low, b.close)

        bars_1h = self.ib.reqHistoricalData(self.es_c, "", "20 D", "1 hour", "TRADES", False, 2)
        for b in bars_1h[:-1]:
            ts = b.date.astimezone(self.tz) if hasattr(b.date, "astimezone") else datetime.now(self.tz)
            self._append_1h_bar(ts, b.open, b.high, b.low, b.close, getattr(b, "volume", 0.0))

        self.logger.info(
            "Warmup complete (5M bars=%d, 1H bars=%d, pivots=%d/%d).",
            self.ind_5m.n, self.ind_1h.n, len(self.pivot_h), len(self.pivot_l)
        )

    def _append_1h_bar(self, ts: datetime, o: float, h: float, l: float, c: float, v: float) -> Optional[dict[str, Any]]:
        if len(self.hist_1h) == self.hist_1h.maxlen:
            self.hist_1h_offset += 1
        self.hist_1h.append((ts, o, h, l, c, v))
        idx_1h = self.hist_1h_offset + len(self.hist_1h) - 1
        f1 = self.ind_1h.update(ts, o, h, l, c)
        self._check_1h_pivots(idx_1h)
        return f1

    def _get_1h_bar(self, abs_idx: int) -> tuple[datetime, float, float, float, float, float]:
        return self.hist_1h[abs_idx - self.hist_1h_offset]

    def _check_1h_pivots(self, idx: int) -> None:
        lr = self.eb_cfg["pivot_lr"]
        if idx - self.hist_1h_offset < 2 * lr:
            return
        p_idx = idx - lr
        win_h = [self._get_1h_bar(k)[2] for k in range(idx - 2 * lr, idx + 1)]
        win_l = [self._get_1h_bar(k)[3] for k in range(idx - 2 * lr, idx + 1)]
        if self._get_1h_bar(p_idx)[2] == max(win_h) and (not self.pivot_h or self.pivot_h[-1][0] != p_idx):
            self.pivot_h.append((p_idx, self._get_1h_bar(p_idx)[2]))
        if self._get_1h_bar(p_idx)[3] == min(win_l) and (not self.pivot_l or self.pivot_l[-1][0] != p_idx):
            self.pivot_l.append((p_idx, self._get_1h_bar(p_idx)[3]))
        if len(self.pivot_h) > 50:
            self.pivot_h = self.pivot_h[-50:]
        if len(self.pivot_l) > 50:
            self.pivot_l = self.pivot_l[-50:]

    def _get_equity(self) -> float:
        if self.dry_run or self.ib is None or not self.ib.isConnected():
            return self.state["peak_equity"] or 30000.0
        acct = self.cfg["ibkr"].get("account_id", "")
        for v in (self.ib.accountSummary(acct) if acct else self.ib.accountSummary()):
            if v.tag == "NetLiquidation" and v.currency == "USD":
                return float(v.value)
        return self.state["peak_equity"] or 30000.0

    def calc_lots(self, equity: float, risk_pct: float, r_dist: float) -> int:
        self.state["peak_equity"] = max(self.state["peak_equity"], equity)
        peak = self.state["peak_equity"]
        dd = (peak - equity) / peak if peak > 0 else 0.0
        dd_thr = (
            self.pr_cfg["dd_mult_2"] if dd >= self.pr_cfg["dd_throttle_2"]
            else (self.pr_cfg["dd_mult_1"] if dd >= self.pr_cfg["dd_throttle_1"] else 1.0)
        )
        raw = int((equity * risk_pct * dd_thr) / (r_dist * self.cfg["ibkr"]["point_value_mes"]))
        return min(self.pr_cfg["max_mes_equiv_lots_per_engine"], max(0, raw))

    def split_es_mes(self, mes_lots: int) -> tuple[int, int]:
        if self.cfg["ibkr"].get("auto_route_10mes_to_1es", True) and mes_lots >= 10:
            return mes_lots // 10, mes_lots % 10
        return 0, mes_lots

    def _order_ref(self, engine: str) -> str:
        return f"V16_{engine}"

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

        if self._is_engine_stopped_out(engine, pos, h, l):
            self._cancel_engine_orders(engine)
            if engine == "A" and not pos["tp1_hit"] and not pos["be_hit"]:
                s_key = str(pos["side"])
                self.state["consec_loss_a"][s_key] = self.state["consec_loss_a"].get(s_key, 0) + 1
                if self.state["consec_loss_a"][s_key] >= e_cfg["consec_loss_cooldown_count"]:
                    self.state["cool_until_a"][s_key] = (
                        ts + timedelta(hours=e_cfg["consec_loss_cooldown_hours"])
                    ).isoformat()
                    self.state["consec_loss_a"][s_key] = 0
            rem_eqv = pos["rem_es"] * 10 + pos["rem_mes"]
            pnl = round(
                pos.get("realized_pnl", 0.0)
                + (pos["sl"] - pos["entry"]) * pos["side"] * rem_eqv * 5.0
                - calc_comm(rem_eqv),
                2,
            )
            self._log_trade(engine, pos, ts, pos["sl"], pnl, "SL")
            self.logger.info("[%s] SL HIT @ %.2f | PnL=$%.2f", engine, pos["sl"], pnl)
            self.state[pos_key] = None
            self._save_state()
            return

        side = pos["side"]
        init_eqv = pos["init_es"] * 10 + pos["init_mes"]
        ref = self._order_ref(engine)

        def close_part(eqv_qty: int, px_ref: float, tag: str) -> None:
            self._cancel_engine_orders(engine)
            act = "SELL" if side == 1 else "BUY"
            es_c = min(pos["rem_es"], eqv_qty // 10)
            mes_c = min(pos["rem_mes"], eqv_qty - es_c * 10)
            if es_c == 0 and mes_c == 0 and pos["rem_es"] > 0:
                es_c = 1
            closed_eqv = es_c * 10 + mes_c
            if not self.dry_run:
                if es_c > 0:
                    self.ib.placeOrder(self.es_c, self._MarketOrder(act, es_c, outsideRth=True, orderRef=ref))
                if mes_c > 0:
                    self.ib.placeOrder(self.mes_c, self._MarketOrder(act, mes_c, outsideRth=True, orderRef=ref))
            pos["rem_es"] -= es_c
            pos["rem_mes"] -= mes_c
            pos["realized_pnl"] = (
                pos.get("realized_pnl", 0.0)
                + (px_ref - pos["entry"]) * side * closed_eqv * 5.0
                - calc_comm(closed_eqv)
            )
            self.logger.info("[%s] %s partial close: ES=%d MES=%d", engine, tag, es_c, mes_c)

        if not pos["be_hit"]:
            if (h >= pos["entry"] + e_cfg["be_trigger_r"] * pos["r"]) if side == 1 else (l <= pos["entry"] - e_cfg["be_trigger_r"] * pos["r"]):
                pos["be_hit"] = True
                be_px = snap_tick(pos["entry"] + side * e_cfg["be_offset_pts"])
                if (side == 1 and be_px > pos["sl"]) or (side == -1 and be_px < pos["sl"]):
                    pos["sl"] = be_px
                    self._cancel_engine_orders(engine)
                    pos["sl_order_ids"] = self._place_stop(engine, side, pos["rem_es"], pos["rem_mes"], pos["sl"])
                    self._save_state()
                    self.logger.info("[%s] BE triggered -> SL=%.2f", engine, pos["sl"])

        if not pos["tp1_hit"] and ((h >= pos["tp1"]) if side == 1 else (l <= pos["tp1"])):
            close_part(max(1, init_eqv // 3), pos["tp1"], "TP1")
            pos["tp1_hit"] = True
            new_sl = snap_tick(pos["entry"] + side * e_cfg["tp1_sl_r_offset"] * pos["r"])
            if (side == 1 and new_sl > pos["sl"]) or (side == -1 and new_sl < pos["sl"]):
                pos["sl"] = new_sl
            if pos["rem_es"] + pos["rem_mes"] > 0:
                pos["sl_order_ids"] = self._place_stop(engine, side, pos["rem_es"], pos["rem_mes"], pos["sl"])
            else:
                self._log_trade(engine, pos, ts, pos["tp1"], pos["realized_pnl"], "TP1_COMPLETE")
                self.state[pos_key] = None
            self._save_state()
            if self.state[pos_key] is None:
                return

        if pos["rem_es"] + pos["rem_mes"] > 0 and not pos["tp2_hit"] and ((h >= pos["tp2"]) if side == 1 else (l <= pos["tp2"])):
            close_part(max(1, init_eqv // 3), pos["tp2"], "TP2")
            pos["tp2_hit"] = True
            if pos["rem_es"] + pos["rem_mes"] > 0:
                pos["sl_order_ids"] = self._place_stop(engine, side, pos["rem_es"], pos["rem_mes"], pos["sl"])
            else:
                self._log_trade(engine, pos, ts, pos["tp2"], pos["realized_pnl"], "TP2_COMPLETE")
                self.state[pos_key] = None
            self._save_state()
            if self.state[pos_key] is None:
                return

        if pos["rem_es"] + pos["rem_mes"] > 0 and ((h >= pos["tp3"]) if side == 1 else (l <= pos["tp3"])):
            self._flatten_engine(engine, pos_key, ts, pos["tp3"], "TP3_COMPLETE")
            if engine == "A":
                self.state["consec_loss_a"][str(side)] = 0
                self._save_state()
            return

        if (ts - datetime.fromisoformat(pos["et"])).total_seconds() >= e_cfg["time_stop_hours"] * 3600.0:
            self._flatten_engine(engine, pos_key, ts, c, f"TIME_STOP_{int(e_cfg['time_stop_hours'])}H")

    def on_5m_bar_close(self, ts: datetime, o: float, h: float, l: float, c: float, equity: float) -> None:
        f5 = self.ind_5m.update(ts, o, h, l, c)
        self._check_engine_b_setup_5m(ts, c)

        if not self.ea_cfg["enabled"] or f5 is None or self.state["pos_a"] is not None:
            return
        if f5["hr"] not in set(self.ea_cfg["active_hours_et"]):
            return
        if not (
            f5["atr"] >= self.ea_cfg["min_sl_pts"]
            and f5["bar_atr"] <= self.ea_cfg["max_bar_atr"]
            and self.ea_cfg["adx_min"] < f5["adx"] <= self.ea_cfg["adx_max"]
            and f5["ac"] <= self.ea_cfg["ac_max"]
        ):
            return
        short_ok = not ((f5["c"] > f5["ema200"]) and (f5["ema50"] > f5["ema200"]))
        dist = f5["c"] - f5["ema20"]
        side = 1 if dist <= -self.ea_cfg["ema20_ext_atr"] * f5["atr"] else (
            -1 if (short_ok and dist >= self.ea_cfg["ema20_ext_atr"] * f5["atr"]) else 0
        )
        if side == 0:
            return
        cu = self.state["cool_until_a"].get(str(side), "")
        if cu and ts < datetime.fromisoformat(cu):
            return
        r_dist = snap_tick(f5["atr"])
        lots = self.calc_lots(equity, self.ea_cfg["risk_pct"], r_dist)
        if lots <= 0:
            return
        es_q, mes_q = self.split_es_mes(lots)
        lmt_px = snap_tick(c + side * 0.25)
        self._place_entry_orders("A", side, es_q, mes_q, lmt_px)
        sl_px = snap_tick(lmt_px - side * r_dist)
        sl_ids = self._place_stop("A", side, es_q, mes_q, sl_px)
        tp_r = self.ea_cfg["tp_r_levels"]
        self.state["pos_a"] = {
            "rule": "S3_EXT_FADE",
            "side": side,
            "et": ts.isoformat(),
            "entry": lmt_px,
            "init_es": es_q,
            "init_mes": mes_q,
            "rem_es": es_q,
            "rem_mes": mes_q,
            "r": r_dist,
            "sl": sl_px,
            "sl_order_ids": sl_ids,
            "realized_pnl": -calc_comm(lots),
            "tp1": snap_tick(lmt_px + side * tp_r[0] * r_dist),
            "tp2": snap_tick(lmt_px + side * tp_r[1] * r_dist),
            "tp3": snap_tick(lmt_px + side * tp_r[2] * r_dist),
            "tp1_hit": False,
            "tp2_hit": False,
            "be_hit": False,
        }
        self._save_state()

    def on_1h_bar_close(self, ts: datetime, o: float, h: float, l: float, c: float, v: float) -> None:
        f1 = self._append_1h_bar(ts, o, h, l, c, v)
        self._check_engine_b_setup_5m(ts, c)

    def _check_engine_b_setup_5m(self, ts: datetime, c_5m: float) -> None:
        if not self.eb_cfg["enabled"]:
            return
        if ts.hour not in set(self.eb_cfg["active_hours_et"]):
            return
        if self.state.get("pos_b") is not None:
            return
        if len(self.hist_1h) < 3 or self.ind_1h.atr is None or len(self.pivot_h) < 1 or len(self.pivot_l) < 1:
            return

        atr_1h = self.ind_1h.atr
        last_ph_idx, last_ph_px = self.pivot_h[-1]
        last_pl_idx, last_pl_px = self.pivot_l[-1]
        if last_ph_idx < self.hist_1h_offset or last_pl_idx < self.hist_1h_offset:
            return

        # Previous completed 1H bar: hist_1h[-1]
        prev_1h_l = self.hist_1h[-1][3]
        prev_1h_h = self.hist_1h[-1][2]
        idx_1h = self.hist_1h_offset + len(self.hist_1h) - 1

        # --- LONG SETUP ---
        if last_ph_idx > last_pl_idx:
            imp_pts = last_ph_px - last_pl_px
            if imp_pts >= self.eb_cfg["min_impulse_atr"] * atr_1h:
                # Key User Condition: price must break below previous completed 1H candle's LOW
                if c_5m < prev_1h_l:
                    t_imp = max(2, last_ph_idx - last_pl_idx)
                    pb_depth = last_ph_px - c_5m
                    ret = pb_depth / imp_pts
                    t_pb = max(1, idx_1h - last_ph_idx)
                    imp_vel = imp_pts / t_imp
                    pb_vel = max(0.01, pb_depth / t_pb)

                    if (
                        self.eb_cfg["ret_min"] <= ret <= self.eb_cfg["ret_max"]
                        and imp_vel >= self.eb_cfg["vel_ratio"] * pb_vel
                    ):
                        edge_px = snap_tick(last_ph_px - self.eb_cfg["fib_entry_level"] * imp_pts)
                        sl_px = snap_tick(last_ph_px - 0.786 * imp_pts - 0.25 * atr_1h)
                        current_setup = self.state.get("active_setup_b")
                        if current_setup is None or current_setup.get("edge") != edge_px:
                            self.state["active_setup_b"] = {
                                "dir": 1,
                                "edge": edge_px,
                                "sl_ref": sl_px,
                                "atr_1h": atr_1h,
                                "extreme_high": last_ph_px,
                                "exp_ts": (ts + timedelta(minutes=self.eb_cfg["setup_ttl_minutes"])).isoformat(),
                            }
                            self._save_state()
                            self.logger.info(
                                "[B] Armed R1_FIB618 LONG limit @ %.2f (SL ref %.2f, ExtremeHigh %.2f, 1H Low Break < %.2f)",
                                edge_px, sl_px, last_ph_px, prev_1h_l
                            )

        # --- SHORT SETUP ---
        elif last_pl_idx > last_ph_idx:
            imp_pts = last_ph_px - last_pl_px
            if imp_pts >= self.eb_cfg["min_impulse_atr"] * atr_1h:
                # Key User Condition: price must break above previous completed 1H candle's HIGH
                if c_5m > prev_1h_h:
                    t_imp = max(2, last_pl_idx - last_ph_idx)
                    pb_depth = c_5m - last_pl_px
                    ret = pb_depth / imp_pts
                    t_pb = max(1, idx_1h - last_pl_idx)
                    imp_vel = imp_pts / t_imp
                    pb_vel = max(0.01, pb_depth / t_pb)

                    if (
                        self.eb_cfg["ret_min"] <= ret <= self.eb_cfg["ret_max"]
                        and imp_vel >= self.eb_cfg["vel_ratio"] * pb_vel
                    ):
                        edge_px = snap_tick(last_pl_px + self.eb_cfg["fib_entry_level"] * imp_pts)
                        sl_px = snap_tick(last_pl_px + 0.786 * imp_pts + 0.25 * atr_1h)
                        current_setup = self.state.get("active_setup_b")
                        if current_setup is None or current_setup.get("edge") != edge_px:
                            self.state["active_setup_b"] = {
                                "dir": -1,
                                "edge": edge_px,
                                "sl_ref": sl_px,
                                "atr_1h": atr_1h,
                                "extreme_low": last_pl_px,
                                "exp_ts": (ts + timedelta(minutes=self.eb_cfg["setup_ttl_minutes"])).isoformat(),
                            }
                            self._save_state()
                            self.logger.info(
                                "[B] Armed R1_FIB618 SHORT limit @ %.2f (SL ref %.2f, ExtremeLow %.2f, 1H High Break > %.2f)",
                                edge_px, sl_px, last_pl_px, prev_1h_h
                            )

    def get_engine_b_diagnostics(self, c_5m: float) -> dict[str, Any]:
        setup_b = self.state.get("active_setup_b")
        diag: dict[str, Any] = {
            "status": "armed" if setup_b else "scanning",
            "pivot_high": None,
            "pivot_low": None,
            "prev_1h_low": None,
            "prev_1h_high": None,
            "swing_pts": None,
            "retracement_pct": None,
            "vel_ratio_live": None,
            "break_1h_ok": None,
            "extreme": None,
        }
        if len(self.hist_1h) >= 1:
            diag["prev_1h_low"] = self.hist_1h[-1][3]
            diag["prev_1h_high"] = self.hist_1h[-1][2]
        if len(self.pivot_h) >= 1 and len(self.pivot_l) >= 1:
            last_ph_idx, last_ph_px = self.pivot_h[-1]
            last_pl_idx, last_pl_px = self.pivot_l[-1]
            diag["pivot_high"] = last_ph_px
            diag["pivot_low"] = last_pl_px
            diag["swing_pts"] = round(abs(last_ph_px - last_pl_px), 2)
            idx_1h = self.hist_1h_offset + len(self.hist_1h) - 1
            if last_ph_idx > last_pl_idx:
                imp_pts = last_ph_px - last_pl_px
                pb_depth = last_ph_px - c_5m
                diag["retracement_pct"] = round((pb_depth / imp_pts) * 100, 1) if imp_pts > 0 else 0.0
                t_imp = max(2, last_ph_idx - last_pl_idx)
                t_pb = max(1, idx_1h - last_ph_idx)
                imp_vel = imp_pts / t_imp
                pb_vel = max(0.01, pb_depth / t_pb)
                diag["vel_ratio_live"] = round(imp_vel / pb_vel, 2)
                diag["break_1h_ok"] = bool(diag["prev_1h_low"] is not None and c_5m < diag["prev_1h_low"])
            elif last_pl_idx > last_ph_idx:
                imp_pts = last_ph_px - last_pl_px
                pb_depth = c_5m - last_pl_px
                diag["retracement_pct"] = round((pb_depth / imp_pts) * 100, 1) if imp_pts > 0 else 0.0
                t_imp = max(2, last_pl_idx - last_ph_idx)
                t_pb = max(1, idx_1h - last_pl_idx)
                imp_vel = imp_pts / t_imp
                pb_vel = max(0.01, pb_depth / t_pb)
                diag["vel_ratio_live"] = round(imp_vel / pb_vel, 2)
                diag["break_1h_ok"] = bool(diag["prev_1h_high"] is not None and c_5m > diag["prev_1h_high"])

        if setup_b:
            diag["edge"] = setup_b.get("edge")
            diag["sl_ref"] = setup_b.get("sl_ref")
            diag["dir"] = setup_b.get("dir")
            diag["extreme"] = setup_b.get("extreme_high" if setup_b.get("dir") == 1 else "extreme_low")
        return diag

    def on_1m_bar(self, ts: datetime, o: float, h: float, l: float, c: float, equity: float) -> None:
        setup = self.state.get("active_setup_b")
        if setup is None:
            return

        # 1. Dynamic Cancel / Reset if price makes new extreme
        if setup.get("dir") == 1 and h > setup.get("extreme_high", float("inf")):
            self.logger.info(
                "[B] Canceled active setup: price made new high (%.2f > %.2f)",
                h, setup.get("extreme_high")
            )
            self.state["active_setup_b"] = None
            self._save_state()
            return
        elif setup.get("dir") == -1 and l < setup.get("extreme_low", float("-inf")):
            self.logger.info(
                "[B] Canceled active setup: price made new low (%.2f < %.2f)",
                l, setup.get("extreme_low")
            )
            self.state["active_setup_b"] = None
            self._save_state()
            return

        # 2. Setup expiry check
        if ts > datetime.fromisoformat(setup["exp_ts"]):
            self.logger.info("[B] Setup expired at %s", setup["exp_ts"])
            self.state["active_setup_b"] = None
            self._save_state()
            return

        # 3. Limit fill touch
        if self.state["pos_b"] is None and ts.hour in set(self.eb_cfg["active_hours_et"]):
            if l <= setup["edge"] <= h:
                d = setup["dir"]
                epx = setup["edge"]
                if not ((d == 1 and setup["sl_ref"] >= epx) or (d == -1 and setup["sl_ref"] <= epx)):
                    r_dist = snap_tick(max(self.eb_cfg["min_sl_pts"], abs(epx - setup["sl_ref"])))
                    if r_dist <= self.eb_cfg["max_sl_atr_mult"] * setup["atr_1h"]:
                        lots = self.calc_lots(equity, self.eb_cfg["risk_pct"], r_dist)
                        if lots > 0:
                            es_q, mes_q = self.split_es_mes(lots)
                            self._place_entry_orders("B", d, es_q, mes_q, epx)
                            sl_px = snap_tick(epx - d * r_dist)
                            sl_ids = self._place_stop("B", d, es_q, mes_q, sl_px)
                            tp_r = self.eb_cfg["tp_r_levels"]
                            self.state["pos_b"] = {
                                "rule": "R1_FIB618",
                                "side": d,
                                "et": ts.isoformat(),
                                "entry": epx,
                                "init_es": es_q,
                                "init_mes": mes_q,
                                "rem_es": es_q,
                                "rem_mes": mes_q,
                                "r": r_dist,
                                "sl": sl_px,
                                "sl_order_ids": sl_ids,
                                "realized_pnl": -calc_comm(lots),
                                "tp1": snap_tick(epx + d * tp_r[0] * r_dist),
                                "tp2": snap_tick(epx + d * tp_r[1] * r_dist),
                                "tp3": snap_tick(epx + d * tp_r[2] * r_dist),
                                "tp1_hit": False,
                                "tp2_hit": False,
                                "be_hit": False,
                            }
                            self.state["active_setup_b"] = None
                            self._save_state()
                            self.logger.info(
                                "[B] FILLED R1_FIB618 %s @ %.2f (lots=%d, R=%.2f, SL=%.2f)",
                                "LONG" if d == 1 else "SHORT", epx, lots, r_dist, sl_px
                            )

    def _on_bar(self, bars: Any, has_new: bool) -> None:
        if not has_new:
            return
        b = bars[-1]
        ts = b.time.astimezone(self.tz)
        b1_ts = ts.replace(second=0, microsecond=0)
        b5_ts = ts.replace(minute=(ts.minute // 5) * 5, second=0, microsecond=0)
        b1h_ts = ts.replace(minute=0, second=0, microsecond=0)

        # 1. Aggregate & close 1M bar
        if self.b1 is None:
            self.b1 = {"ts": b1_ts, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
        elif b1_ts != self.b1["ts"]:
            c1 = self.b1
            eq = self._get_equity()
            self._manage_engine("A", "pos_a", c1["ts"], c1["h"], c1["l"], c1["c"], self.ea_cfg)
            self._manage_engine("B", "pos_b", c1["ts"], c1["h"], c1["l"], c1["c"], self.eb_cfg)
            self.on_1m_bar(c1["ts"], c1["o"], c1["h"], c1["l"], c1["c"], eq)
            self.b1 = {"ts": b1_ts, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
        else:
            self.b1["h"] = max(self.b1["h"], b.high)
            self.b1["l"] = min(self.b1["l"], b.low)
            self.b1["c"] = b.close

        # 2. Aggregate & close 5M bar
        if self.b5 is None:
            self.b5 = {"ts": b5_ts, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
        elif b5_ts != self.b5["ts"]:
            c5 = self.b5
            eq = self._get_equity()
            self.on_5m_bar_close(c5["ts"], c5["o"], c5["h"], c5["l"], c5["c"], eq)
            self.b5 = {"ts": b5_ts, "o": b.open_, "h": b.high, "l": b.low, "c": b.close}
        else:
            self.b5["h"] = max(self.b5["h"], b.high)
            self.b5["l"] = min(self.b5["l"], b.low)
            self.b5["c"] = b.close

        # 3. Aggregate & close 1H bar
        if self.b1h is None:
            self.b1h = {"ts": b1h_ts, "o": b.open_, "h": b.high, "l": b.low, "c": b.close, "v": getattr(b, "volume", 0.0)}
        elif b1h_ts != self.b1h["ts"]:
            c1h = self.b1h
            self.on_1h_bar_close(c1h["ts"], c1h["o"], c1h["h"], c1h["l"], c1h["c"], c1h["v"])
            self.b1h = {"ts": b1h_ts, "o": b.open_, "h": b.high, "l": b.low, "c": b.close, "v": getattr(b, "volume", 0.0)}
        else:
            self.b1h["h"] = max(self.b1h["h"], b.high)
            self.b1h["l"] = min(self.b1h["l"], b.low)
            self.b1h["c"] = b.close
            self.b1h["v"] += getattr(b, "volume", 0.0)

    def run(self) -> None:
        if self.dry_run:
            now = datetime.now(self.tz)
            lots_a = self.calc_lots(30000.0, self.ea_cfg["risk_pct"], 5.0)
            lots_b = self.calc_lots(30000.0, self.eb_cfg["risk_pct"], 10.0)
            self.logger.info(
                "DRY-RUN OK: %s (%s) | Engine A=%s (sample lots@5pt=%d) | Engine B=%s (sample lots@10pt=%d) | ts=%s",
                self.cfg["strategy_name"], self.cfg["version"],
                self.ea_cfg["name"], lots_a, self.eb_cfg["name"], lots_b, now.isoformat(),
            )
            return

        ic = self.cfg["ibkr"]
        self.ib.connect(ic["host"], ic["port"], clientId=ic["client_id"])
        self.mes_c = self._resolve_front(ic["micro_symbol"])
        self.es_c = self._resolve_front(ic["std_symbol"])
        self.logger.info("Connected IBKR %s:%d | MES=%s | ES=%s", ic["host"], ic["port"], self.mes_c.localSymbol, self.es_c.localSymbol)
        self._warmup()
        rt = self.ib.reqRealTimeBars(self.es_c, 5, "TRADES", False)
        rt.updateEvent += self._on_bar
        self.logger.info("%s running on IBKR %s:%d", self.cfg["strategy_name"], ic["host"], ic["port"])
        self.ib.run()


def main() -> None:
    parser = argparse.ArgumentParser(description="V16.0 Dual-Engine IBKR Live Runner")
    parser.add_argument("config_pos", nargs="?", default=None, help="Path to JSON config file")
    parser.add_argument("--config", default=None, help="Path to JSON config file")
    parser.add_argument("--dry-run", action="store_true", help="Validate config and sizing without connecting to IBKR")
    args = parser.parse_args()
    cfg_path = args.config or args.config_pos or "v16_0_dual_config.json"
    cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
    DualEngineTrader(cfg, dry_run=args.dry_run).run()


if __name__ == "__main__":
    main()
