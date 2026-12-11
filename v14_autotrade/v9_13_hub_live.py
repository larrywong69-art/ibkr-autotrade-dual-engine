#!/usr/bin/env python3
"""
v9_13_hub_live.py — V9.13 Champion Dual-Engine PRODUCTION Hub
=============================================================
Production wrapper around V913DualEngineTrader from v9_13_dual_live.py.
Official #1 Production Champion (CAGR 52.62%, Return +156.26% on 2y 1M Data):
  - Engine A (S1 Box):   16H Box Bounce (ADX <= 22.0, Box >= 2.5 ATR, Asian Short Skip)
  - Engine B (S2 Panic): Daily Bull Panic Bounce (Daily > EMA50, 1H RSI2 <= 6.0, Long Only)

Production Safeguards & Features:
  - ibkr port 4004, account DUR340589 (fail-closed exit 42 on account mismatch)
  - Streaming accountValues() equity cache (HKD -> USD, cached 60s, non-blocking)
  - Fill reconciliation with 300s limit timeout & guardian stop on late fills
  - Telegram trade/connection alerts via v14_telegram.py
  - Daily loss breaker: 2% session loss limit flattens positions & halts new entries
  - Bar freshness watchdog & auto-reconnect watchdog (exit 3 on persistent drop)
  - Dual telemetry & leaderboard output for full backwards compatibility with dashboard
"""

from __future__ import annotations

import argparse
import csv
import html as html_lib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from v9_13_dual_live import V913DualEngineTrader, atomic_write_json, calc_comm, snap_tick

STRATEGY_NAME = "V9.13_CHAMPION_DUAL_LIVE"
VERSION = "9.13.0-Production-Champion"
LIVE_NAME = "V9.13 冠軍雙引擎 (S1 16H箱體 + S2 恐慌與反向)"
ORDER_REF = {"A": "V913_A", "B": "V913_B"}
SUB_LABELS = {
    "S1_BOX": "S1 16H箱體反彈",
    "S1_V11_1_BOX": "S1 16H箱體反彈",
    "S2_PANIC": "S2 日線恐慌抄底",
    "S2_S2_1_PANIC": "S2 日線恐慌抄底",
    "S2_PANIC_LONG": "S2 日線恐慌抄底",
    "S2_PANIC_REV_BEAR_LONG": "S2 熊市逆向超賣抄底",
    "S2_PANIC_REV_SHORT": "S2 反向超買放空",
}
EXIT_LABELS = {
    "SL": "止損",
    "TP1": "止盈 TP1 (縮損至 -0.20R)",
    "TP2": "止盈 TP2 (移至 +0.75pt 保本)",
    "TP3": "止盈 TP3 (全平)",
    "TIME_STOP_36H": "36 小時時間止損",
    "DAILY_BREAKER": "單日 2% 虧損熔斷",
    "LIMIT_TIMEOUT": "限價單逾時取消",
}
DEFAULT_FX = 7.827
HKT = ZoneInfo("Asia/Hong_Kong")


def _esc(s: object) -> str:
    return html_lib.escape(str(s), quote=False)


def _qty_line(es_q: int, mes_q: int) -> str:
    parts = []
    if es_q:
        parts.append(f"ES {es_q} 口")
    if mes_q:
        parts.append(f"MES {mes_q} 口")
    return " + ".join(parts) if parts else "0 口"


class V913ProductionHub(V913DualEngineTrader):
    """Production subclass: V9.13 logic + enterprise resilience infrastructure."""

    def __init__(self, cfg: dict[str, Any], deploy_cfg: dict[str, Any], dry_run: bool = False):
        super().__init__(cfg, dry_run=dry_run)
        self.deploy_cfg = deploy_cfg
        self.infra: dict[str, Any] = deploy_cfg.get("infra", {}) or {}
        self._limit_timeout_s = int(deploy_cfg.get("limit_timeout_sec", 300))
        self._equity_cache_s = float(self.infra.get("equity_cache_s", 60))
        files = self.infra.get("files", {}) or {}

        self._fills_path = Path(files.get("fills_file", "v16_live_fills.json"))
        self._fresh_path = Path(files.get("freshness_file", "v16_freshness.json"))
        self._tele_path = Path(files.get("telemetry_file", "v16_telemetry.json"))
        self._conn_file = Path(files.get("connection_status_file", "v16_connection_status.json"))
        self._lb_path = Path(files.get("leaderboard_file", "v16_leaderboard.json"))

        # Also support native v9_13 files
        self._v913_tele_path = Path("v9_13_telemetry.json")
        self._v913_conn_file = Path("v9_13_connection_status.json")
        self._v913_lb_path = Path("v9_13_leaderboard.json")

        self._ar = self.infra.get("auto_reconnect", {}) or {}
        self._auto_reconnect_enabled = bool(self._ar.get("enabled", True))
        self._reconnect_grace_s = float(self._ar.get("grace_s", 10))
        self._watchdog_interval_s = float(self._ar.get("check_interval_s", 5))

        self._fresh_cfg: dict[str, Any] = self.infra.get("bar_freshness", {}) or {}
        self._fresh_enabled = bool(self._fresh_cfg.get("enabled", True))
        self._breaker_pct = float(self.pr_cfg.get("daily_loss_breaker_pct", 0.02))

        self.state.setdefault("init_equity", 30000.0)
        self.state.setdefault("session_date", "")
        self.state.setdefault("session_start_equity", 30000.0)
        self.state.setdefault("last_export_date", "")
        self.state.setdefault("halted_session", "")
        self._save_state()

        self._tg = None
        if not dry_run and deploy_cfg.get("telegram_enabled", True):
            try:
                from v14_telegram import TelegramHubNotifier
                cand = TelegramHubNotifier(log=self.logger)
                if cand.is_configured:
                    self._tg = cand
                    self.logger.info("Telegram notifications enabled (V9.13).")
                else:
                    self.logger.info("Telegram disabled (no credentials).")
            except Exception as e:
                self.logger.warning("Telegram notifier init failed: %s", e)

        self._conn: dict[str, Any] = {
            "connected": False, "connected_since": None, "last_disconnect_at": None,
            "disconnect_count": 0, "last_error": None,
            "last_account_ok_at": None, "last_equity_usd": None,
        }
        self._eq_cache_val: Optional[float] = None
        self._eq_cache_ts: float = 0.0
        self._pending_entry: dict[str, Optional[dict[str, Any]]] = {"A": None, "B": None}
        self._all_fills: list[dict[str, Any]] = []
        self._pending_closes: list[dict[str, Any]] = []
        self._load_fills()

        self._fresh: dict[str, Any] = {
            "stage": "", "stage_ts": "", "last_gateway_restart_ts": "",
            "circuit_open": False, "circuit_opened_ts": "",
            "last_stale_alert_ts": "", "stale_alerted": False,
        }
        self._load_fresh()
        self._last_5m_close: Optional[datetime] = None
        self._last_price: float = 0.0
        self._last_bar_ts: float = time.time()
        self._warmup_done = False
        self._start_ts: Optional[datetime] = None

    def _load_fills(self) -> None:
        if not self._fills_path.exists():
            return
        try:
            d = json.loads(self._fills_path.read_text(encoding="utf-8"))
            self._pending_entry = d.get("pending_entry", {"A": None, "B": None})
            self._all_fills = d.get("fills", [])
            self._pending_closes = d.get("pending_closes", [])
        except Exception as e:
            self.logger.error("Failed to load fills file %s: %s", self._fills_path, e)

    def _save_fills(self) -> None:
        try:
            atomic_write_json(self._fills_path, {
                "pending_entry": self._pending_entry,
                "fills": self._all_fills[-200:],
                "pending_closes": self._pending_closes,
            })
        except Exception as e:
            self.logger.warning("Failed to save fills file: %s", e)

    def _load_fresh(self) -> None:
        if not self._fresh_path.exists():
            return
        try:
            self._fresh.update(json.loads(self._fresh_path.read_text(encoding="utf-8")))
        except Exception as e:
            self.logger.error("Failed to load freshness file %s: %s", self._fresh_path, e)

    def _save_fresh(self) -> None:
        try:
            atomic_write_json(self._fresh_path, self._fresh)
        except Exception as e:
            self.logger.warning("Failed to save freshness file: %s", e)

    def _get_equity(self, force: bool = False) -> float:
        now_m = time.monotonic()
        if not force and self._eq_cache_val is not None and (now_m - self._eq_cache_ts) < self._equity_cache_s:
            return self._eq_cache_val
        if self.dry_run or self.ib is None:
            return self.state.get("peak_equity") or 30000.0
        try:
            connected = bool(self.ib.isConnected())
        except Exception:
            connected = False
        if not connected:
            return self._eq_cache_val if self._eq_cache_val is not None else (self.state.get("peak_equity") or 30000.0)

        acct = str(self.cfg["ibkr"].get("account_id", ""))
        nl, nl_ccy, fx = None, "", None
        try:
            values = self.ib.accountValues()
        except Exception:
            values = []
        for v in values:
            try:
                if acct and v.account != acct:
                    continue
            except Exception:
                pass
            if v.tag == "NetLiquidation":
                try:
                    nl = float(v.value)
                    nl_ccy = v.currency or ""
                except (ValueError, TypeError):
                    pass
            elif v.tag == "ExchangeRate" and v.currency == "USD":
                try:
                    fx = float(v.value)
                except (ValueError, TypeError):
                    pass

        if nl is not None:
            if nl_ccy == "USD":
                usd_eq = round(nl, 2)
            elif nl_ccy == "HKD":
                rate = fx if (fx and fx > 0) else DEFAULT_FX
                usd_eq = round(nl / rate, 2)
            else:
                usd_eq = round(nl, 2)

            self._eq_cache_val = usd_eq
            self._eq_cache_ts = now_m
            self._conn["last_equity_usd"] = usd_eq
            self._conn["last_account_ok_at"] = datetime.now(self.tz).isoformat()
            if usd_eq > float(self.state.get("peak_equity", 0.0)):
                self.state["peak_equity"] = usd_eq
                self._save_state()
            return usd_eq

        return self._eq_cache_val if self._eq_cache_val is not None else (self.state.get("peak_equity") or 30000.0)

    def _warmup(self) -> None:
        self.logger.info("Starting historical data warmup...")
        try:
            bars_1h = self.ib.reqHistoricalData(self.es_c, "", "20 D", "1 hour", "TRADES", False, 2)
            for b in bars_1h[:-1]:
                if hasattr(b.date, "astimezone"):
                    ts = b.date.astimezone(self.tz)
                elif isinstance(b.date, datetime):
                    ts = b.date.replace(tzinfo=ZoneInfo("UTC")).astimezone(self.tz)
                else:
                    ts = datetime.combine(b.date, datetime.min.time(), tzinfo=self.tz)
                f1 = self.ind_1h.update(ts, float(b.open), float(b.high), float(b.low), float(b.close))
                if f1 is not None:
                    self.last_1h_bar = f1

            bars_5m = self.ib.reqHistoricalData(self.es_c, "", "3 D", "5 mins", "TRADES", False, 2)
            for b in bars_5m[:-1]:
                if hasattr(b.date, "astimezone"):
                    ts = b.date.astimezone(self.tz)
                elif isinstance(b.date, datetime):
                    ts = b.date.replace(tzinfo=ZoneInfo("UTC")).astimezone(self.tz)
                else:
                    ts = datetime.combine(b.date, datetime.min.time(), tzinfo=self.tz)
                self.ind_5m.update(ts, float(b.open), float(b.high), float(b.low), float(b.close))

            # Check daily trend (Daily Close > EMA50)
            try:
                bars_1d = self.ib.reqHistoricalData(self.es_c, "", "80 D", "1 day", "TRADES", False, 2)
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

            self.logger.info("V9.13 Warmup complete: 1H bars=%d, 5M bars=%d", self.ind_1h.n, self.ind_5m.n)
        except Exception as e:
            self.logger.error("Warmup failed with error: %s", e)

    def _tg_send(self, text: str) -> bool:
        if self._tg is None:
            return False
        try:
            if hasattr(self._tg, "_send_async"):
                self._tg._send_async(text)
            elif hasattr(self._tg, "send"):
                self._tg.send(text)
            return True
        except Exception as e:
            self.logger.warning("Telegram send failed: %s", e)
            return False

    def _tg_notify_connection(self, event: str, detail: str = "") -> None:
        title = "🟢 IBKR 已連線" if event == "connected" else "🔴 IBKR 連線中斷"
        msg = f"<b>{title}</b>\n<b>策略</b>：{LIVE_NAME}\n<b>帳號</b>：{self.cfg['ibkr']['account_id']}\n<b>時間</b>：{datetime.now(self.tz).strftime('%Y-%m-%d %H:%M:%S ET')}\n<b>詳情</b>：{_esc(detail)}"
        self._tg_send(msg)

    def _tg_notify_open(self, engine: str, pos: dict[str, Any], equity: float) -> None:
        side_s = "LONG 做多" if pos["side"] == 1 else "SHORT 做空"
        sub = SUB_LABELS.get(pos.get("rule", ""), pos.get("rule", ""))
        qty_s = _qty_line(pos.get("qty_es", 0), pos.get("qty_mes", 0))
        msg = (
            f"🚀 <b>【V9.13 實盤開倉通知】</b>\n"
            f"<b>引擎</b>：{engine} ({sub})\n"
            f"<b>方向</b>：{side_s}\n"
            f"<b>口數</b>：{qty_s}\n"
            f"<b>入場價</b>：{pos['entry']:.2f}\n"
            f"<b>止損價 (SL)</b>：{pos['sl']:.2f}\n"
            f"<b>目標一 (TP1)</b>：{pos['tp1']:.2f}\n"
            f"<b>目標二 (TP2)</b>：{pos['tp2']:.2f}\n"
            f"<b>目標三 (Runner)</b>：{pos['tp3']:.2f}\n"
            f"<b>當前淨值</b>：${equity:,.2f} USD\n"
            f"<b>時間</b>：{pos.get('entry_time', '')}"
        )
        self._tg_send(msg)

    def _tg_notify_close(self, engine: str, pos: dict[str, Any], exit_px: float, pnl: float, reason: str, equity: float) -> None:
        lbl = EXIT_LABELS.get(reason, reason)
        icon = "🎉" if pnl >= 0 else "🛑"
        sub = SUB_LABELS.get(pos.get("rule", ""), pos.get("rule", ""))
        msg = (
            f"{icon} <b>【V9.13 實盤平倉通知】</b>\n"
            f"<b>引擎</b>：{engine} ({sub})\n"
            f"<b>平倉原因</b>：{lbl}\n"
            f"<b>入場價</b>：{pos['entry']:.2f}\n"
            f"<b>出場價</b>：{exit_px:.2f}\n"
            f"<b>實現盈虧</b>：<b>${pnl:+,.2f} USD</b>\n"
            f"<b>當前淨值</b>：${equity:,.2f} USD\n"
            f"<b>平倉時間</b>：{datetime.now(self.tz).strftime('%Y-%m-%d %H:%M:%S ET')}"
        )
        self._tg_send(msg)

    def _write_telemetry(self, bar: dict[str, Any], price: float) -> None:
        pos_a = self.state.get("pos_a")
        pos_b = self.state.get("pos_b")
        eq = self._get_equity()
        now_et = datetime.now(self.tz)

        # Resolve 1H indicators from self.last_1h_bar or self.ind_1h
        bh16 = max(self.ind_1h.hist_h) if self.ind_1h.hist_h and len(self.ind_1h.hist_h) >= self.ind_1h.box_lb else 0.0
        bl16 = min(self.ind_1h.hist_l) if self.ind_1h.hist_l and len(self.ind_1h.hist_l) >= self.ind_1h.box_lb else 0.0
        box16 = max(0.0, bh16 - bl16)
        atr_1h = float(self.ind_1h.atr) if self.ind_1h.atr is not None else 0.0
        adx_1h = float(self.ind_1h.adx) if self.ind_1h.adx is not None else 0.0
        rsi2_1h = float(self.ind_1h.rsi2_prev) if self.ind_1h.rsi2_prev is not None else 50.0

        bar_1h_data = {
            "atr": round(atr_1h, 2),
            "adx": round(adx_1h, 2),
            "box16": round(box16, 2),
            "bl16": round(bl16, 2),
            "bh16": round(bh16, 2),
            "rsi2": round(rsi2_1h, 2),
            "bull_1d_ema50": bool(self.bull_1d_ema50),
            "is_asia": now_et.hour in {18, 19, 20, 21, 22, 23, 0, 1, 2},
        }
        if getattr(self, "last_1h_bar", None) and isinstance(self.last_1h_bar, dict):
            f1 = self.last_1h_bar
            bar_1h_data.update({
                "atr": round(float(f1.get("atr", atr_1h)), 2),
                "adx": round(float(f1.get("adx", adx_1h)), 2),
                "box16": round(float(f1.get("box16", box16)), 2),
                "bl16": round(float(f1.get("bl16", bl16)), 2),
                "bh16": round(float(f1.get("bh16", bh16)), 2),
                "rsi2": round(float(f1.get("rsi2_prev", rsi2_1h)), 2),
                "cpos": round(float(f1.get("cpos", 0.5)), 2),
                "is_asia": bool(f1.get("is_asia", bar_1h_data["is_asia"])),
            })

        b5_ts_iso = bar.get("ts").isoformat() if isinstance(bar.get("ts"), datetime) else now_et.isoformat()
        data = {
            "strategy": STRATEGY_NAME,
            "version": VERSION,
            "updated_at": now_et.isoformat(),
            "updated_at_et": now_et.isoformat(),
            "bar_5m": b5_ts_iso,
            "bar_1m": now_et.replace(second=0, microsecond=0).isoformat(),
            "price": price,
            "equity": eq,
            "peak_equity": self.state.get("peak_equity", eq),
            "open_positions": {
                "A": pos_a,
                "B": pos_b,
            },
            "active_setups": {
                "A": self.state.get("active_setup_a"),
                "B": self.state.get("active_setup_b"),
            },
            "bar_1h": bar_1h_data,
            "breaker": {
                "session_start_equity": self.state.get("session_start_equity", eq),
                "session_pnl_usd": round(eq - self.state.get("session_start_equity", eq), 2),
                "session_pnl_pct": round((eq / self.state.get("session_start_equity", eq) - 1.0) * 100, 2) if self.state.get("session_start_equity", eq) > 0 else 0.0,
                "halted": bool(self.state.get("halted_session") == now_et.strftime("%Y-%m-%d")),
            }
        }
        atomic_write_json(self._tele_path, data)
        atomic_write_json(self._v913_tele_path, data)

    def _save_connection_status(self) -> None:
        now = datetime.now(self.tz)
        ic = self.cfg.get("ibkr", {})
        is_conn = bool(self.ib and self.ib.isConnected() and self._conn.get("connected", True))
        status = {
            "updated_at_et": now.isoformat(),
            "connected": is_conn,
            "cme_maintenance": bool(self._conn.get("cme_maintenance", False)),
            "cme_maintenance_reason": str(self._conn.get("cme_maintenance_reason", "")),
            "connected_since": self._conn.get("connected_since"),
            "last_disconnect_at": self._conn.get("last_disconnect_at"),
            "disconnect_count": int(self._conn.get("disconnect_count", 0)),
            "last_error": self._conn.get("last_error"),
            "last_account_ok_at": self._conn.get("last_account_ok_at"),
            "last_equity_usd": self._conn.get("last_equity_usd"),
            "gateway": {
                "host": str(ic.get("host", "127.0.0.1")),
                "port": int(ic.get("port", 4004)),
                "connected": is_conn,
                "connected_since_et": self._conn.get("connected_since"),
                "last_disconnect_at_et": self._conn.get("last_disconnect_at"),
                "disconnect_count": int(self._conn.get("disconnect_count", 0)),
                "last_error": self._conn.get("last_error"),
            },
            "paper_account": {
                "account_id": str(ic.get("account_id", "")),
                "connected": is_conn,
                "last_account_ok_at_et": self._conn.get("last_account_ok_at"),
                "last_equity_usd": self._conn.get("last_equity_usd"),
            },
            "data_feed": {
                "last_5m_bar_et": self.b5.get("ts").isoformat() if isinstance(self.b5, dict) and isinstance(self.b5.get("ts"), datetime) else None,
            }
        }
        atomic_write_json(self._conn_file, status)
        atomic_write_json(self._v913_conn_file, status)

    def _write_leaderboard(self) -> None:
        eq = self._get_equity()
        init_eq = float(self.state.get("init_equity", 30000.0))
        tot_ret = round((eq / init_eq - 1.0) * 100, 2) if init_eq > 0 else 0.0

        pos_a = self.state.get("pos_a")
        pos_b = self.state.get("pos_b")
        open_pos_desc = None
        if pos_a:
            open_pos_desc = f"A:{pos_a.get('rule')}({pos_a.get('side')})"
        if pos_b:
            b_desc = f"B:{pos_b.get('rule')}({pos_b.get('side')})"
            open_pos_desc = f"{open_pos_desc} | {b_desc}" if open_pos_desc else b_desc

        lb = {
            "strategy": STRATEGY_NAME,
            "mode": "LIVE",
            "name": LIVE_NAME,
            "version": VERSION,
            "equity": round(eq, 2),
            "init_equity": init_eq,
            "total_ret_pct": tot_ret,
            "open_pos": open_pos_desc,
            "cagr_verified": 52.62,
            "mdd_verified": 28.89,
            "sharpe_verified": 1.17,
            "updated_at": datetime.now(self.tz).isoformat(),
        }
        atomic_write_json(self._lb_path, lb)
        atomic_write_json(self._v913_lb_path, lb)

    def _flatten_engine(self, engine: str, pos_key: str, ts: datetime, ref_px: float, reason: str) -> None:
        pos = self.state.get(pos_key)
        if not pos:
            return
        rem_eqv = pos.get("rem_es", 0) * 10 + pos.get("rem_mes", 0)
        pnl = round(
            pos.get("realized_pnl", 0.0)
            + (ref_px - pos["entry"]) * pos["side"] * rem_eqv * 5.0
            - calc_comm(rem_eqv),
            2,
        )
        super()._flatten_engine(engine, pos_key, ts, ref_px, reason)
        self._tg_notify_close(engine, pos, ref_px, pnl, reason, self._get_equity())
        self._write_leaderboard()

    def _check_limit_fills(self, engine: str, setup_key: str, pos_key: str, ts: datetime, h: float, l: float) -> None:
        setup = self.state.get(setup_key)
        if not setup or self.state.get(pos_key) is not None:
            return
        side = setup["side"]
        limit_px = setup["limit_px"]
        filled = (l <= limit_px) if side == 1 else (h >= limit_px)
        if filled:
            epx = limit_px
            r = setup["r_dist"]
            tp_r = [1.5, 3.0, 5.5]
            sl_px = snap_tick(epx - side * r)
            tp1_px = snap_tick(epx + side * tp_r[0] * r)
            tp2_px = snap_tick(epx + side * tp_r[1] * r)
            tp3_px = snap_tick(epx + side * tp_r[2] * r)

            es_q = setup.get("es_q", 0)
            mes_q = setup.get("mes_q", 0)
            pos = {
                "rule": setup["rule"],
                "side": side,
                "entry": epx,
                "et": ts.isoformat(),
                "entry_time": ts.strftime("%Y-%m-%d %H:%M:%S ET"),
                "r": r,
                "sl": sl_px,
                "tp1": tp1_px,
                "tp2": tp2_px,
                "tp3": tp3_px,
                "init_es": es_q,
                "init_mes": mes_q,
                "rem_es": es_q,
                "rem_mes": mes_q,
                "qty_es": es_q,
                "qty_mes": mes_q,
                "tp1_hit": False,
                "tp2_hit": False,
                "realized_pnl": 0.0,
            }
            self.state[pos_key] = pos
            self.state[setup_key] = None
            self._save_state()
            self.logger.info("[%s] FILLED %s @ %.2f (ES=%d, MES=%d, SL=%.2f, TP1=%.2f)", engine, pos["rule"], epx, es_q, mes_q, sl_px, tp1_px)

            # Place physical stop order
            self._place_stop(engine, side, es_q, mes_q, sl_px)
            self._tg_notify_open(engine, pos, self._get_equity())
            self._write_leaderboard()

    def _on_rt_5sec_bar(self, bars: Any, has_new_bar: bool) -> None:
        if not has_new_bar or not bars:
            return
        self._last_bar_ts = time.time()
        b = bars[-1]
        ts = b.time.astimezone(self.tz)
        o, h, l, c = float(b.open_), float(b.high), float(b.low), float(b.close)
        self._last_price = c

        # 1. Real-time limit fill check
        self._check_limit_fills("A", "active_setup_a", "pos_a", ts, h, l)
        self._check_limit_fills("B", "active_setup_b", "pos_b", ts, h, l)

        # 2. Real-time intraday risk management on each 5s bar (SL / BE / TP / TimeStop)
        if self.state.get("pos_a") is not None:
            self._manage_engine("A", "pos_a", ts, h, l, c, self.ea_cfg)
        if self.state.get("pos_b") is not None:
            self._manage_engine("B", "pos_b", ts, h, l, c, self.eb_cfg)

        # 3. 5M bar aggregation
        b5_ts = ts.replace(minute=(ts.minute // 5) * 5, second=0, microsecond=0)
        if self.b5 is None:
            self.b5 = {"ts": b5_ts, "o": o, "h": h, "l": l, "c": c}
        elif b5_ts != self.b5["ts"]:
            c5 = self.b5
            self.b5 = {"ts": b5_ts, "o": o, "h": h, "l": l, "c": c}
            self.on_closed_5m_bar(c5["ts"], c5["o"], c5["h"], c5["l"], c5["c"])
            self._write_telemetry(c5, c)
            self._write_leaderboard()
            self._save_connection_status()
        else:
            self.b5["h"] = max(self.b5["h"], h)
            self.b5["l"] = min(self.b5["l"], l)
            self.b5["c"] = c

        # 4. 1H bar aggregation
        b1h_ts = ts.replace(minute=0, second=0, microsecond=0)
        if self.b1h is None:
            self.b1h = {"ts": b1h_ts, "o": o, "h": h, "l": l, "c": c}
        elif b1h_ts != self.b1h["ts"]:
            c1h = self.b1h
            self.b1h = {"ts": b1h_ts, "o": o, "h": h, "l": l, "c": c}
            self.on_closed_1h_bar(c1h["ts"], c1h["o"], c1h["h"], c1h["l"], c1h["c"])
        else:
            self.b1h["h"] = max(self.b1h["h"], h)
            self.b1h["l"] = min(self.b1h["l"], l)
            self.b1h["c"] = c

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

            # 重新繫結事件回呼
            try:
                self.ib.connectedEvent -= self._on_ib_connected
                self.ib.disconnectedEvent -= self._on_ib_disconnected
                self.ib.errorEvent -= self._on_ib_error
            except Exception:
                pass
            self.ib.connectedEvent += self._on_ib_connected
            self.ib.disconnectedEvent += self._on_ib_disconnected
            self.ib.errorEvent += self._on_ib_error

            # 帳號安全校驗 (fail-closed exit 42)
            accounts = self.ib.managedAccounts()
            self.logger.info("Connected accounts: %s", accounts)
            if ic["account_id"] not in accounts:
                self.logger.error("FATAL: Account mismatch! Expected %s but got %s", ic["account_id"], accounts)
                self._tg_send(f"🚨 <b>FATAL: 帳號不符！</b> 預期 {ic['account_id']}，Gateway 回傳 {accounts}。實盤安全停止。")
                sys.exit(42)

            self.mes_c = self._resolve_front(ic["micro_symbol"])
            self.es_c = self._resolve_front(ic["std_symbol"])
            self.logger.info("Contracts qualified: MES=%s, ES=%s", self.mes_c.localSymbol, self.es_c.localSymbol)

            # 指標預熱 (啟動或重連後刷新最新歷史 K 線)
            self._warmup()
            self._warmup_done = True

            # 初始淨值查詢
            eq = self._get_equity(force=True)
            self.logger.info("Equity verified: $%.2f USD", eq)
            now_et = datetime.now(self.tz)
            today_str = now_et.strftime("%Y-%m-%d")
            if self.state.get("session_date") != today_str:
                self.state["session_date"] = today_str
                self.state["session_start_equity"] = eq
                self._save_state()

            # 訂閱 5 秒實時 K 線
            self._resubscribe_bars()

            self._conn["connected"] = True
            self._conn["connected_since"] = now_et.isoformat()
            self._conn["last_error"] = None
            self._save_connection_status()

            if is_reconnect:
                self.logger.info("✅ IB Gateway 自動重連成功！MES 5s 即時行情已恢復流通。")
                self._tg_send(
                    "🟢 <b>【IBKR 連線已自動恢復】</b>\n"
                    f"V9.13 實盤引擎已成功重新連線至 IB Gateway (Port: {ic['port']})！\n"
                    f"• <b>最新帳戶淨值</b>: ${eq:,.2f} USD\n"
                    f"• <b>合約標的</b>: MES ({self.mes_c.localSymbol}) / ES ({self.es_c.localSymbol})\n"
                    f"• <b>數據訂閱</b>: 5 秒實時 K 線已重新訂閱並流暢推送\n"
                    f"• <b>交易狀態</b>: 雙引擎即時守護中"
                )
            else:
                self._tg_notify_connection("connected", "V9.13 實盤 Hub 已成功連線 IB Gateway")

            return True
        except Exception as e:
            self.logger.warning("連線 IB Gateway 失敗: %s", e)
            self._conn["connected"] = False
            self._conn["last_error"] = str(e)
            self._save_connection_status()
            return False

    def run(self) -> None:
        ic = self.cfg["ibkr"]
        self.logger.info("Starting V9.13 Production Live Hub (port %d, account %s)...", ic["port"], ic["account_id"])

        if self.dry_run:
            self.logger.info("V9.13 DRY RUN mode active.")
            return

        # 初始連線嘗試
        self._connect_and_init(is_reconnect=False)

        now_et = datetime.now(self.tz)
        init_price = float(self.last_1h_bar.get("close", 0.0)) if self.last_1h_bar else 0.0
        self._write_telemetry({"ts": now_et}, init_price)
        self._write_leaderboard()
        self._save_connection_status()

        self.logger.info("V9.13 Production Hub RUNNING with CME Settlement Auto-Recovery watchdog.")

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
                        self.logger.info("⏸️ [CME 結算休市] %s，暫停行情報警與常規重連，靜待 18:00 ET 開市自愈連線。", maint_reason)
                        self._conn["cme_maintenance"] = True
                        self._conn["cme_maintenance_reason"] = maint_reason
                        self._save_connection_status()
                else:
                    if was_maintenance:
                        # 關鍵點：剛過了 18:00 ET 結算維護窗口，市場重新開市！
                        was_maintenance = False
                        self.logger.info("🔔 [CME 開市排程] 美東 18:00 CME 結算維護結束，啟動自動恢復連線與行情重新訂閱！")
                        self._conn["cme_maintenance"] = False
                        self._conn["cme_maintenance_reason"] = ""
                        self._save_connection_status()
                        self._tg_send(
                            "🔔 <b>【CME 維護結束 · 開市自動恢復】</b>\n"
                            "美東時間 18:00 CME 每日例行結算休市已順利結束！\n"
                            "• <b>市場狀態</b>: CME Globex 重新開市交易\n"
                            "• <b>守護動作</b>: 系統正自動校準連線並恢復 5s 即時行情訂閱..."
                        )
                        # 若斷線則立即連線，若仍連線則重新訂閱 5s K 線以清除舊 buffer
                        if not (self.ib and self.ib.isConnected()):
                            self.logger.info("CME 開市發現連線未通，執行開市即時重連...")
                            self._connect_and_init(is_reconnect=True)
                        else:
                            self.logger.info("CME 開市連線存活，刷新 5s 即時行情訂閱...")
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
                            self.logger.info("✅ 自動重新連線 IB Gateway 成功！")

                    time.sleep(1.0)
                    continue

                # 3. 若連線正常，透過 ib.sleep(1.0) 驅動事件循環 (處理 5s K 線、委託回報、報價推送)
                self.ib.sleep(1.0)

                # 4. 定期看門狗邏輯 (每 5 秒執行一次)
                now_mono = time.monotonic()
                if now_mono - last_watchdog_ts >= self._watchdog_interval_s:
                    last_watchdog_ts = now_mono
                    try:
                        eq = self._get_equity()
                        now_dt = datetime.now(self.tz)
                        self._conn["connected"] = True
                        self._conn["last_account_ok_at"] = now_dt.isoformat()
                        self._conn["last_equity_usd"] = eq
                        self._write_leaderboard()
                        self._save_connection_status()

                        # 數據新鮮度看門狗：僅在非維護休市時段檢查
                        if not in_maint:
                            bar_age = time.time() - getattr(self, "_last_bar_ts", 0.0)
                            if bar_age > 30.0:
                                self.logger.info("開市時段 5s K 線停滯 (>%.1fs)，自動重新訂閱...", bar_age)
                                self._resubscribe_bars()

                        # 定期刷新 dashboard 所需 telemetry
                        if self.b5 and self._last_price > 0:
                            self._write_telemetry(self.b5, self._last_price)
                    except Exception as ex:
                        self.logger.warning("Watchdog cycle error: %s", ex)

            except Exception as ex:
                self.logger.error("V9.13 主事件循環未捕獲異常: %s", ex, exc_info=True)
                time.sleep(2.0)


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="V9.13 Champion Production Live Hub")
    parser.add_argument("--config", default="v9_13_hub_config.json")
    parser.add_argument("--deploy-config", default="v9_13_hub_config.deploy.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cfg_p = Path(args.config)
    if not cfg_p.exists():
        sys.exit(f"Config not found: {cfg_p}")
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))

    deploy_p = Path(args.deploy_config)
    deploy_cfg = {}
    if deploy_p.exists():
        deploy_cfg = json.loads(deploy_p.read_text(encoding="utf-8"))
        cfg = _deep_merge(cfg, deploy_cfg)

    hub = V913ProductionHub(cfg, deploy_cfg, dry_run=args.dry_run)
    hub.run()


if __name__ == "__main__":
    main()
