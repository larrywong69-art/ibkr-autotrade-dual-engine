#!/usr/bin/env python3
"""
v16_hub_live.py — V16.0 Dual-Engine PRODUCTION hub (staging build)
===================================================================
Production wrapper around Larry's v16_0_dual_live.py. Larry's file is used
VERBATIM (byte-identical) for ALL signal / exit / sizing logic; this file
only subclasses DualEngineTrader and adds infrastructure:

  * Deploy settings via v16_0_dual_config.deploy.json (port 4004, account
    DUR340589) — Larry's Drive config is never edited.
  * Equity read via the streaming accountValues() cache (V15 pattern):
    Larry's _get_equity() calls ib.accountSummary(), which raises
    "event loop is already running" inside a real-time-bar callback, so the
    stock file would crash on the first 1M bar close after connect. The
    override also converts HKD NetLiquidation to USD (paper account is
    HKD-based, V15-proven) and caches for 60s.
  * Fill reconciliation: entry LIMIT orders are watched (300s timeout).
    A position is NEVER managed before its entry has filled (phantom
    positions are cancelled + cleared). Fills update the recorded entry
    VWAP and quantities; a late fill after a timeout restores the position
    with a fresh stop (guardian).
  * Telegram open/close/connection/freshness alerts (v14_telegram.py
    pattern: dynamic text, real fill prices, async non-raising sends).
    V16-specific message text lives here so v14_telegram.py stays
    untouched for the V15 hub.
  * Auto-reconnect watchdog (V15 pattern: 5s check, 10s grace, exit 3).
  * Bar-freshness watchdog (Dec 8 2026 incident: hub blind ~7h with a live
    socket): no new 5M bar for >12 min outside the ET 17:00-18:00 halt ->
    alert + supervised hub restart; still stale after restart -> Gateway
    restart (max 1/hour); still stale 15 min after that -> circuit breaker
    (stop auto restarts, urgent alert). Config switch in the deploy file.
  * Telemetry v16_telemetry.json + connection status
    v16_connection_status.json + leaderboard v16_leaderboard.json.
  * Daily Drive export at ET 17:00 (V15 pattern, V16 remote folder).
  * Account safety check: refuse to trade if the connected account is not
    DUR340589 (exit 42 = do NOT restart, see v16-hub.service).

  * Daily loss breaker (Larry 2026-12-09: 「每日止蝕照跟 2%」): V15
    semantics — session loss >= 2% flattens all open filled positions and
    halts new entries for the rest of the session. Value from Larry's
    config (portfolio_risk.daily_loss_breaker_pct = 0.02), mirrored in the
    deploy config; a mismatch fails closed (exit 42).

Usage (staging):
  python3 v16_hub_live.py --config v16_0_dual_config.json \
      --deploy-config v16_0_dual_config.deploy.json [--dry-run]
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

from v16_0_dual_live import DualEngineTrader, atomic_write_json, calc_comm, snap_tick

STRATEGY_NAME = "V16.0_DUAL_ENGINE_OFFICIAL"
VERSION = "16.0-1M-Verified"
LIVE_NAME = "V16.0 雙引擎 (A V15.25 + B R1_FIB618)"
ORDER_REF = {"A": "V16_A", "B": "V16_B"}
SUB_LABELS = {"S3_EXT_FADE": "S3 延伸衰竭反轉", "R1_FIB618": "R1 斐波 61.8% 回調"}
EXIT_LABELS = {
    "SL": "止損",
    "TP1_COMPLETE": "止盈 TP1 (全平)",
    "TP2_COMPLETE": "止盈 TP2 (全平)",
    "TP3_COMPLETE": "止盈 TP3",
    "TIME_STOP_6H": "6 小時時間止損",
    "TIME_STOP_48H": "48 小時時間止損",
    "DAILY_BREAKER": "單日虧損熔斷",
    "LIMIT_TIMEOUT": "限價單逾時取消",
}
DEFAULT_FX = 7.8341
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


class V16ProductionHub(DualEngineTrader):
    """Production subclass: Larry's logic + infrastructure. See module docstring."""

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
        self._ar = self.infra.get("auto_reconnect", {}) or {}
        self._auto_reconnect_enabled = bool(self._ar.get("enabled", True))
        self._reconnect_grace_s = float(self._ar.get("grace_s", 10))
        self._watchdog_interval_s = float(self._ar.get("check_interval_s", 5))
        self._fresh_cfg: dict[str, Any] = self.infra.get("bar_freshness", {}) or {}
        self._fresh_enabled = bool(self._fresh_cfg.get("enabled", True))
        self._breaker_pct = float(self.pr_cfg.get("daily_loss_breaker_pct", 0.02))

        # Extra session/equity tracking keys (display + future breaker only;
        # they do not change any trading decision in this build).
        self.state.setdefault("init_equity", 0.0)
        self.state.setdefault("session_date", "")
        self.state.setdefault("session_start_equity", 0.0)
        self.state.setdefault("last_export_date", "")
        self.state.setdefault("halted_session", "")
        self._save_state()

        # Telegram (same .env as the V15 hub; never raises into trading).
        self._tg = None
        if not dry_run and deploy_cfg.get("telegram_enabled", True):
            try:
                from v14_telegram import TelegramHubNotifier
                cand = TelegramHubNotifier(log=self.logger)
                if cand.is_configured:
                    self._tg = cand
                    self.logger.info("Telegram notifications enabled (V16).")
                else:
                    self.logger.info("Telegram disabled (no Token/ChatID in shared .env).")
            except Exception as e:
                self.logger.warning("Telegram notifier init failed: %s", e)

        # Connection-status history (V15 shape).
        self._conn: dict[str, Any] = {
            "connected": False, "connected_since": None, "last_disconnect_at": None,
            "disconnect_count": 0, "last_error": None,
            "last_account_ok_at": None, "last_equity_usd": None,
        }
        # Equity cache (streaming accountValues, V15 pattern).
        self._eq_cache_val: Optional[float] = None
        self._eq_cache_ts: float = 0.0
        self._eq_ccy_logged = False
        # Fill reconciliation state (persisted to v16_live_fills.json).
        self._pending_entry: dict[str, Optional[dict[str, Any]]] = {"A": None, "B": None}
        self._all_fills: list[dict[str, Any]] = []
        self._pending_closes: list[dict[str, Any]] = []
        self._cancelled_pending: dict[str, Optional[dict[str, Any]]] = {"A": None, "B": None}
        self._load_fills()
        # Bar-freshness state (persisted to v16_freshness.json).
        self._fresh: dict[str, Any] = {
            "stage": "", "stage_ts": "", "last_gateway_restart_ts": "",
            "circuit_open": False, "circuit_opened_ts": "",
            "last_stale_alert_ts": "", "stale_alerted": False,
        }
        self._load_fresh()
        self._last_5m_close: Optional[datetime] = None
        self._last_price: float = 0.0
        self._warmup_done = False
        self._start_ts: Optional[datetime] = None
        self._last_f5: Optional[dict[str, Any]] = None

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------
    def _load_fills(self) -> None:
        if not self._fills_path.exists():
            return
        try:
            d = json.loads(self._fills_path.read_text(encoding="utf-8"))
            self._pending_entry = d.get("pending_entry", {"A": None, "B": None})
            self._all_fills = d.get("fills", [])
            self._pending_closes = d.get("pending_closes", [])
            self._cancelled_pending = d.get("cancelled_pending", {"A": None, "B": None})
        except Exception as e:
            self.logger.error("Failed to load fills file %s: %s", self._fills_path, e)

    def _save_fills(self) -> None:
        try:
            atomic_write_json(self._fills_path, {
                "pending_entry": self._pending_entry,
                "fills": self._all_fills[-200:],
                "pending_closes": self._pending_closes,
                "cancelled_pending": self._cancelled_pending,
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

    # ------------------------------------------------------------------
    # Equity: streaming cache (V15 pattern) + 60s TTL.
    # Larry's _get_equity() calls ib.accountSummary(), which runs
    # loop.run_until_complete() and raises inside a real-time-bar callback.
    # This override only reads the local accountValues() cache populated by
    # reqAccountSummary() in run(), so it is safe inside callbacks.
    # ------------------------------------------------------------------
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
        nl = None
        nl_ccy = ""
        fx = None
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
                nl = float(v.value)
                nl_ccy = v.currency
            elif v.tag in ("$LEDGER-ExchangeRate", "ExchangeRate") and v.currency == "USD":
                fx = float(v.value)
        if nl is None:
            return self._eq_cache_val if self._eq_cache_val is not None else (self.state.get("peak_equity") or 30000.0)
        if nl_ccy == "USD":
            eq = nl
        elif fx:
            eq = nl / fx
        else:
            eq = nl / DEFAULT_FX
        if not self._eq_ccy_logged:
            self._eq_ccy_logged = True
            self.logger.info("Equity source: NetLiquidation %.2f %s (fx=%s) -> USD %.2f", nl, nl_ccy, fx, eq)
        try:
            self._conn["last_account_ok_at"] = datetime.now(self.tz).isoformat()
            self._conn["last_equity_usd"] = round(eq, 2)
        except Exception:
            pass
        self._eq_cache_val = eq
        self._eq_cache_ts = now_m
        return eq

    # ------------------------------------------------------------------
    # Telegram (V16 text, same async non-raising send layer as V15).
    # ------------------------------------------------------------------
    def _tg_send(self, text: str) -> bool:
        try:
            if self._tg is None:
                return False
            self._tg._send_async(text)
            return True
        except Exception as e:
            self.logger.warning("Telegram send failed: %s", e)
            return False

    def _tg_header(self) -> str:
        return f"📌 <b>版本</b>: {_esc(VERSION)} ({_esc(LIVE_NAME)})"

    def _tg_times(self, when: Optional[datetime] = None) -> str:
        now_et = when or datetime.now(self.tz)
        now_hkt = now_et.astimezone(HKT)
        return f"🕐 <b>時間</b>: {_esc(now_hkt.strftime('%m-%d %H:%M'))} (美東 {_esc(now_et.strftime('%m-%d %H:%M'))})"

    def _tg_notify_connection(self, event: str, detail: str = "") -> None:
        try:
            if event == "disconnected":
                title, note = "🔴 <b>IBKR 連線中斷 (V16)</b>", "Hub 繼續運行中，但收唔到新行情，亦唔會開倉；10 秒後自動重啟。"
            elif event == "restored":
                title, note = "🟢 <b>IBKR 連線恢復 (V16)</b>", "行情已恢復，Hub 繼續監察。"
            elif event == "stale":
                title, note = "🟡 <b>行情停滯警告 (V16)</b>", "連線未斷，但超過 12 分鐘冇新 5 分鐘 K 線；Hub 將自動重啟。"
            elif event == "resumed":
                title, note = "🟢 <b>行情已恢復 (V16)</b>", "5 分鐘 K 線重新出現，Hub 繼續監察。"
            else:
                title, note = "🟢 <b>IBKR 已連線 (V16)</b>", "Hub 啟動並已連線 Gateway。"
            lines = [title, self._tg_header(), self._tg_times()]
            if detail:
                lines.append(f"ℹ️ <b>詳情</b>: {_esc(detail)}")
            lines.append(note)
            self._tg_send("\n".join(lines))
        except Exception as e:
            self.logger.warning("Telegram connection notify failed: %s", e)

    def _tg_notify_open(self, engine: str, pos: dict[str, Any], equity: float) -> None:
        try:
            side = int(pos["side"])
            title = "🟢 <b>【V16 開倉 (好倉)】</b>" if side == 1 else "🔴 <b>【V16 開倉 (淡倉)】</b>"
            action = "買入開倉 (好倉 / LONG)" if side == 1 else "沽出開倉 (淡倉 / SHORT)"
            text = (
                f"{title}\n━━━━━━━━━━━━━━━━━━\n{self._tg_header()}\n"
                f"📊 <b>引擎</b>: {_esc(engine)} ({_esc(SUB_LABELS.get(pos['rule'], pos['rule']))})\n"
                f"🎯 <b>標的合約</b>: MES / ES (CME)\n"
                f"⚡ <b>動作類型</b>: <b>{action}</b> ({_qty_line(int(pos['rem_es']), int(pos['rem_mes']))})\n"
                f"📈 <b>實際成交均價</b>: <code>{float(pos['entry']):,.2f}</code> (限價單已成交)\n"
                f"🛑 <b>初始止損</b>: <code>{float(pos['sl']):,.2f}</code> ｜ "
                f"🎯 <b>止盈</b>: <code>{float(pos['tp1']):,.2f} / {float(pos['tp2']):,.2f} / {float(pos['tp3']):,.2f}</code>\n"
                f"💼 <b>帳戶淨值</b>: <code>${equity:,.2f} USD</code>\n"
                f"⏰ <b>開倉時間</b>: {_esc(str(pos['et']))}"
            )
            self._tg_send(text)
        except Exception as e:
            self.logger.warning("Telegram open notify failed: %s", e)

    def _tg_notify_close(self, nc: dict[str, Any], price_source: str, equity: float) -> None:
        try:
            pnl = float(nc["pnl"])
            title = ("💰 <b>【V16 平倉 (獲利)】</b>" if pnl > 0 else
                     "🛑 <b>【V16 平倉 (止損)】</b>" if pnl < 0 else "🛡️ <b>【V16 平倉 (保本)】</b>")
            action = "沽出平倉 (平好倉)" if int(nc["side"]) == 1 else "買入平倉 (平淡倉)"
            note = "實際成交均價" if price_source == "fill" else "模型價 (成交未齊, 待補齊後更正)"
            warn = "" if price_source == "fill" else "\n⚠️ <b>注意</b>: 成交紀錄未齊, 上面價格同盈虧係模型價, 成交補齊後會再發更正。"
            pnl_hkd = pnl * DEFAULT_FX
            pnl_line = (f"\n💵 <b>實現損益</b>: <b>{pnl:+,.2f} USD ({pnl_hkd:+,.2f} HKD)</b> "
                        f"{'🟢' if pnl > 0 else ('🔴' if pnl < 0 else '⚪')}")
            text = (
                f"{title}\n━━━━━━━━━━━━━━━━━━\n{self._tg_header()}\n"
                f"📊 <b>引擎</b>: {_esc(nc['engine'])} ({_esc(SUB_LABELS.get(nc['sub'], nc['sub']))})\n"
                f"⚡ <b>動作類型</b>: <b>{action}</b> ({int(nc['mes_eq_qty'])} 口 MES 等值)\n"
                f"📈 <b>入場{note}</b>: <code>{float(nc['entry_px']):,.2f}</code> ｜ "
                f"<b>出場{note}</b>: <code>{float(nc['exit_px']):,.2f}</code>\n"
                f"🎯 <b>出場原因</b>: <b>{_esc(EXIT_LABELS.get(nc['reason'], nc['reason']))}</b> ({_esc(nc['reason'])})"
                f"{pnl_line}{warn}\n"
                f"💼 <b>帳戶淨值</b>: <code>${equity:,.2f} USD</code>\n"
                f"⏰ <b>平倉時間</b>: {_esc(str(nc['exit_time']))}"
            )
            self._tg_send(text)
        except Exception as e:
            self.logger.warning("Telegram close notify failed: %s", e)

    def _tg_notify_close_correction(self, nc: dict[str, Any], real_pnl: float, equity: float) -> None:
        try:
            text = (
                f"✏️ <b>【V16 平倉更正 - 實際成交價】</b>\n━━━━━━━━━━━━━━━━━━\n{self._tg_header()}\n"
                f"📊 <b>引擎</b>: {_esc(nc['engine'])} ({_esc(SUB_LABELS.get(nc['sub'], nc['sub']))})\n"
                f"📈 <b>入場實際成交均價</b>: <code>{float(nc['entry_px']):,.2f}</code> ｜ "
                f"<b>出場實際成交均價</b>: <code>{float(nc['exit_px']):,.2f}</code>\n"
                f"🎯 <b>出場原因</b>: <b>{_esc(EXIT_LABELS.get(nc['reason'], nc['reason']))}</b> ({_esc(nc['reason'])})\n"
                f"💵 <b>實現損益 (已更正)</b>: <b>{real_pnl:+,.2f} USD ({real_pnl * DEFAULT_FX:+,.2f} HKD)</b>\n"
                f"📝 <b>之前模型價盈虧</b>: <code>${float(nc['pnl']):+,.2f} USD</code>\n"
                f"💼 <b>帳戶淨值</b>: <code>${equity:,.2f} USD</code>\n"
                f"⏰ <b>平倉時間</b>: {_esc(str(nc['exit_time']))}"
            )
            self._tg_send(text)
        except Exception as e:
            self.logger.warning("Telegram correction notify failed: %s", e)

    def _tg_alert(self, title: str, detail: str) -> None:
        try:
            text = f"{title}\n━━━━━━━━━━━━━━━━━━\n{self._tg_header()}\n{self._tg_times()}\nℹ️ <b>詳情</b>: {_esc(detail)}"
            self._tg_send(text)
        except Exception as e:
            self.logger.warning("Telegram alert failed: %s", e)

    # ------------------------------------------------------------------
    # Fill reconciliation. Larry's code writes pos_a/pos_b to state the
    # moment the LIMIT order is placed, with no fill check and no timeout.
    # This section makes the position real only after fills arrive:
    #   * _place_entry_orders records a pending entry (300s watch).
    #   * execDetails fills accumulate per engine; a full fill corrects
    #     the recorded entry to the real fill VWAP and marks filled=True.
    #   * _manage_engine refuses to touch an unfilled position.
    #   * On timeout: 0 fills -> cancel all engine orders + clear the
    #     phantom position; partial fill -> cancel the remainder, shrink
    #     the position to the filled qty, re-place the stop for that qty.
    #   * A fill arriving after a timeout restores the position from the
    #     saved record and re-places its stop (guardian).
    # Signal gates, entry prices and SL/TP levels are Larry's, untouched.
    # ------------------------------------------------------------------
    def _place_entry_orders(self, engine: str, side: int, es_q: int, mes_q: int, limit_px: float) -> None:
        super()._place_entry_orders(engine, side, es_q, mes_q, limit_px)
        if self.dry_run:
            return
        now = datetime.now(self.tz)
        self._pending_entry[engine] = {
            "engine": engine, "side": int(side), "placed_ts": now.isoformat(),
            "limit_px": snap_tick(limit_px), "es_q": int(es_q), "mes_q": int(mes_q),
            "filled_es": 0, "filled_mes": 0, "fills": [], "open_notified": False,
        }
        self._save_fills()
        self.logger.info("[%s] Entry LIMIT placed, fill watch started (timeout %ds).",
                         engine, self._limit_timeout_s)

    def _on_exec_details(self, trade: Any, fill: Any) -> None:
        """Record every real fill for V16 orders (ib_insync execDetailsEvent).
        Orders are identified by orderRef (V16_A / V16_B), which Larry's
        code sets on every entry, stop and exit order."""
        try:
            ref = getattr(trade.order, "orderRef", "") or ""
            if ref not in ("V16_A", "V16_B"):
                return
            engine = ref[-1]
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
            t = ex.time
            if hasattr(t, "astimezone"):
                try:
                    t = t.astimezone(self.tz)
                except Exception:
                    pass
            tstr = t.isoformat() if hasattr(t, "isoformat") else str(t)
            rec = {
                "execId": str(ex.execId), "orderId": int(trade.order.orderId),
                "orderType": str(trade.order.orderType), "symbol": sym,
                "side": str(ex.side), "qty": int(ex.shares), "price": float(ex.price),
                "time": tstr, "commission": comm, "engine": engine,
            }
            if any(f["execId"] == rec["execId"] for f in self._all_fills):
                return
            self._all_fills.append(rec)
            self.logger.info("V16 fill: %s %s %d @ %.2f (%s, order %d)",
                             rec["side"], sym, rec["qty"], rec["price"], rec["orderType"], rec["orderId"])
            if rec["orderType"] == "LMT":
                self._apply_entry_fill(engine, rec)
            self._save_fills()
        except Exception as e:
            self.logger.warning("execDetails handler failed: %s", e)

    def _apply_entry_fill(self, engine: str, rec: dict[str, Any]) -> None:
        pos_key = "pos_a" if engine == "A" else "pos_b"
        pend = self._pending_entry.get(engine)
        if pend is None:
            # Late fill after a timeout: restore the position from the
            # saved record (guardian) instead of leaving a naked fill.
            saved = self._cancelled_pending.get(engine)
            if saved is not None and saved.get("pos") is not None:
                pos = dict(saved["pos"])
                eqv = int(rec["qty"]) * (10 if rec["symbol"] == "ES" else 1)
                self.logger.warning("[%s] LATE entry fill after timeout (%d MES-eq @ %.2f); restoring position + stop.",
                                    engine, eqv, rec["price"])
                self._tg_alert("🚨 <b>【V16 逾時後成交】</b>",
                               f"引擎 {engine} 限價單逾時取消後仍有成交 ({eqv} 口 @ {rec['price']:.2f})，已恢復持倉並重新掛止損，請檢查。")
                self._restore_position_from_fill(engine, pos_key, pos, rec)
                self._cancelled_pending[engine] = None
                self._save_fills()
            return
        pend["fills"].append(rec)
        if rec["symbol"] == "ES":
            pend["filled_es"] += int(rec["qty"])
        else:
            pend["filled_mes"] += int(rec["qty"])
        intended = int(pend["es_q"]) * 10 + int(pend["mes_q"])
        filled = int(pend["filled_es"]) * 10 + int(pend["filled_mes"])
        if intended > 0 and filled >= intended:
            self._mark_entry_filled(engine, pos_key, pend)

    def _entry_vwap(self, pend: dict[str, Any]) -> float:
        tot_q, tot_v = 0, 0.0
        for f in pend.get("fills", []):
            q = int(f["qty"]) * (10 if f["symbol"] == "ES" else 1)
            tot_q += q
            tot_v += q * float(f["price"])
        return round(tot_v / tot_q, 2) if tot_q > 0 else float(pend["limit_px"])

    def _mark_entry_filled(self, engine: str, pos_key: str, pend: dict[str, Any]) -> None:
        """Entry fully filled: correct the recorded entry to the real fill
        VWAP (V15 fill-amendment pattern), mark filled, notify open."""
        pos = self.state.get(pos_key)
        vwap = self._entry_vwap(pend)
        if pos is not None:
            if abs(float(pos.get("entry", vwap)) - vwap) > 0.001:
                self.logger.info("[%s] Entry amended to fill VWAP %.2f (limit was %.2f).",
                                 engine, vwap, pos.get("entry"))
            pos["entry"] = vwap
            pos["rem_es"] = int(pend["filled_es"])
            pos["rem_mes"] = int(pend["filled_mes"])
            pos["init_es"] = int(pend["filled_es"])
            pos["init_mes"] = int(pend["filled_mes"])
            pos["filled"] = True
            self._save_state()
        self._pending_entry[engine] = None
        self._save_fills()
        if pos is not None and not pend.get("open_notified"):
            pend["open_notified"] = True
            try:
                self._tg_notify_open(engine, pos, self._get_equity())
            except Exception:
                pass
            self._ensure_working_stop(engine, pos_key)
        self.logger.info("[%s] Entry FILLED (%d MES-eq @ VWAP %.2f).",
                         engine, int(pend["filled_es"]) * 10 + int(pend["filled_mes"]), vwap)

    def _ensure_working_stop(self, engine: str, pos_key: str) -> None:
        """Guardian: after a fill, a working stop must exist for the
        position. If the stop was rejected / is missing, re-place it at
        Larry's SL level for the remaining qty (same level, not a new one)."""
        if self.dry_run:
            return
        try:
            pos = self.state.get(pos_key)
            if not pos or not pos.get("filled"):
                return
            ref = ORDER_REF[engine]
            has_stop = any(
                t.contract.symbol in {"ES", "MES"}
                and getattr(t.order, "orderRef", "") == ref
                and t.order.orderType == "STP"
                for t in self.ib.openTrades()
            )
            if not has_stop:
                self.logger.warning("[%s] No working stop after fill; re-placing stop @ %.2f.",
                                    engine, pos["sl"])
                self._tg_alert("🚨 <b>【V16 止損缺失】</b>",
                               f"引擎 {engine} 成交後搵唔到止損單，已按原止損價 {pos['sl']:.2f} 重新掛單，請檢查。")
                ids = self._place_stop(engine, int(pos["side"]), int(pos["rem_es"]), int(pos["rem_mes"]), float(pos["sl"]))
                pos["sl_order_ids"] = ids
                self._save_state()
        except Exception as e:
            self.logger.warning("Stop guardian failed: %s", e)

    def _restore_position_from_fill(self, engine: str, pos_key: str, pos: dict[str, Any], rec: dict[str, Any]) -> None:
        eqv = int(rec["qty"]) * (10 if rec["symbol"] == "ES" else 1)
        es_q = eqv // 10
        mes_q = eqv % 10
        pos["entry"] = float(rec["price"])
        pos["init_es"] = es_q
        pos["init_mes"] = mes_q
        pos["rem_es"] = es_q
        pos["rem_mes"] = mes_q
        pos["realized_pnl"] = -calc_comm(eqv)
        pos["filled"] = True
        self.state[pos_key] = pos
        self._save_state()
        ids = self._place_stop(engine, int(pos["side"]), es_q, mes_q, float(pos["sl"]))
        pos["sl_order_ids"] = ids
        self._save_state()
        try:
            self._tg_notify_open(engine, pos, self._get_equity())
        except Exception:
            pass

    def _check_entry_timeouts(self, now: datetime) -> None:
        """300s timeout for unfilled entry limits (called from _after_bar)."""
        for engine in ("A", "B"):
            pend = self._pending_entry.get(engine)
            if pend is None:
                continue
            try:
                placed = datetime.fromisoformat(str(pend["placed_ts"]))
            except Exception:
                continue
            if (now - placed).total_seconds() < self._limit_timeout_s:
                continue
            pos_key = "pos_a" if engine == "A" else "pos_b"
            pos = self.state.get(pos_key)
            filled = int(pend["filled_es"]) * 10 + int(pend["filled_mes"])
            self._cancel_engine_orders(engine)
            if filled <= 0:
                self.logger.warning("[%s] Entry LIMIT timeout (%.0fs, 0 filled); phantom position cleared.",
                                    engine, self._limit_timeout_s)
                self._cancelled_pending[engine] = {"pos": pos, "at": now.isoformat()} if pos else None
                self.state[pos_key] = None
                self._save_state()
                self._tg_alert("⏱️ <b>【V16 限價單逾時】</b>",
                               f"引擎 {engine} 限價單 {self._limit_timeout_s} 秒內未成交，已取消掛單及止損，冇開倉。")
            else:
                intended = int(pend["es_q"]) * 10 + int(pend["mes_q"])
                self.logger.warning("[%s] Entry LIMIT timeout: partial fill %d/%d MES-eq; shrinking position.",
                                    engine, filled, intended)
                if pos is not None:
                    es_q, mes_q = filled // 10, filled % 10
                    pos["entry"] = self._entry_vwap(pend)
                    pos["init_es"] = es_q
                    pos["init_mes"] = mes_q
                    pos["rem_es"] = es_q
                    pos["rem_mes"] = mes_q
                    pos["realized_pnl"] = -calc_comm(filled)
                    pos["filled"] = True
                    self._save_state()
                    ids = self._place_stop(engine, int(pos["side"]), es_q, mes_q, float(pos["sl"]))
                    pos["sl_order_ids"] = ids
                    self._save_state()
                    self._tg_alert("⏱️ <b>【V16 限價單部分成交】</b>",
                                   f"引擎 {engine} 限價單逾時，只成交 {filled}/{intended} 口，已按成交量縮細持倉並重新掛止損。")
                    try:
                        self._tg_notify_open(engine, pos, self._get_equity())
                    except Exception:
                        pass
            self._pending_entry[engine] = None
            self._save_fills()

    def _manage_engine(self, engine: str, pos_key: str, ts: datetime, h: float, l: float, c: float,
                       e_cfg: dict[str, Any]) -> None:
        # NEVER manage a position whose entry has not filled. Larry's
        # _manage_engine (TP/BE/time-stop/SL) only runs on filled positions.
        pos = self.state.get(pos_key)
        if not pos:
            return
        if not pos.get("filled", False):
            return
        super()._manage_engine(engine, pos_key, ts, h, l, c, e_cfg)

    # ------------------------------------------------------------------
    # Daily loss breaker (V15 semantics; Larry 2026-12-09: 2%).
    # Larry's code has no breaker logic; the value lives in his config
    # (portfolio_risk.daily_loss_breaker_pct) and is enforced here:
    # session loss >= breaker -> flatten all open FILLED positions and
    # halt new entries for the rest of the session. The check runs on
    # every 1M/5M bar via the on_1m_bar / on_5m_bar_close overrides
    # below. Open positions keep being managed (TP/SL) if a flatten fails.
    # ------------------------------------------------------------------
    def _breaker_halted(self, now: datetime, equity: float) -> bool:
        try:
            self._update_session(now)
            sess = str(self.state.get("session_date", ""))
            if sess and self.state.get("halted_session") == sess:
                return True
            st_eq = float(self.state.get("session_start_equity") or 0.0)
            if st_eq <= 0:
                return False
            if (st_eq - equity) / st_eq >= self._breaker_pct:
                self.logger.error("DAILY %.0f%% LOSS BREAKER HIT (session start %.2f, equity %.2f); flattening.",
                                  self._breaker_pct * 100, st_eq, equity)
                for engine, pos_key in (("A", "pos_a"), ("B", "pos_b")):
                    pos = self.state.get(pos_key)
                    if pos and pos.get("filled"):
                        try:
                            ref_px = self._last_price or float(pos["entry"])
                            self._flatten_engine(engine, pos_key, now, ref_px, "DAILY_BREAKER")
                        except Exception as e:
                            self.logger.error("Breaker flatten %s failed: %s", engine, e)
                self.state["halted_session"] = sess
                self._save_state()
                self._tg_alert("🚨 <b>【V16 單日止蝕熔斷】</b>",
                               f"單日虧損已達 {self._breaker_pct * 100:.0f}% (開市淨值 ${st_eq:,.2f} → ${equity:,.2f})，已平掉所有持倉，今日餘下時間唔會再開倉。")
                return True
            return False
        except Exception as e:
            self.logger.warning("Breaker check failed: %s", e)
            return False

    def on_5m_bar_close(self, ts: datetime, o: float, h: float, l: float, c: float, equity: float) -> None:
        # Breaker gates NEW Engine A entries only; position management
        # runs separately in _on_bar and is unaffected.
        if self._breaker_halted(ts, equity):
            return
        super().on_5m_bar_close(ts, o, h, l, c, equity)

    def on_1m_bar(self, ts: datetime, o: float, h: float, l: float, c: float, equity: float) -> None:
        # Breaker gates NEW Engine B entries only (setup TTL expiry is
        # deferred to the next unhalted bar; harmless — the setup's exp_ts
        # is long past by then and it clears on the next call).
        if self._breaker_halted(ts, equity):
            self._write_1m_telemetry(ts, c)
            return
        super().on_1m_bar(ts, o, h, l, c, equity)
        self._write_1m_telemetry(ts, c)

    def _write_1m_telemetry(self, ts: datetime, price: float) -> None:
        # 1-minute freshness: refresh price/equity/updated_at every 1M
        # bar without touching the 5M bar fields. Never raises into the
        # trading path (telemetry failures only warn).
        try:
            last5 = self._last_5m_close
            if last5 is None and isinstance(self.b5, dict) and self.b5.get("ts") is not None:
                # Fresh restart: no 5M bar has closed yet in this process,
                # but b5 is the in-progress 5M bar, so the last closed one
                # started exactly 5 minutes earlier. Seed the shared field
                # so the connection file + freshness watchdog see it too.
                last5 = self.b5["ts"] - timedelta(minutes=5)
                self._last_5m_close = last5
            if last5 is None:
                return
            self._write_telemetry({"ts": last5}, price, bar_1m_ts=ts)
            self._save_connection_status()
        except Exception as e:
            self.logger.warning("1M telemetry write failed: %s", e)

    def _log_trade(self, engine: str, pos: dict[str, Any], ts: datetime, exit_px: float, pnl: float, reason: str) -> None:
        super()._log_trade(engine, pos, ts, exit_px, pnl, reason)
        try:
            self._pending_closes.append({
                "engine": engine, "sub": str(pos.get("rule", "")),
                "side": int(pos["side"]), "et": str(pos.get("et", "")),
                "mes_eq_qty": int(pos.get("init_es", 0)) * 10 + int(pos.get("init_mes", 0)),
                "entry_px": float(pos.get("entry", 0.0)), "exit_px": float(exit_px),
                "pnl": float(pnl), "reason": str(reason),
                "exit_time": ts.isoformat(), "created_ts": datetime.now(self.tz).isoformat(),
                "sent": False, "sent_model": False, "corrected": False,
            })
            self._save_fills()
        except Exception as e:
            self.logger.warning("Close-notice queue failed: %s", e)

    def _exit_fills_for(self, nc: dict[str, Any]) -> list[dict[str, Any]]:
        """Exit fills (STP/MKT) for this trade. Matched by EXECUTION time
        (not arrival time): a fill reported late still carries its true
        execution time, so it cannot be misattributed to the next trade
        (the Dec 7 2026 bug class). Window: [entry, exit + 60s]."""
        try:
            et = datetime.fromisoformat(str(nc["et"]))
            xt = datetime.fromisoformat(str(nc["exit_time"]))
        except Exception:
            return []
        out = []
        for f in self._all_fills:
            if f.get("engine") != nc["engine"] or f.get("orderType") == "LMT":
                continue
            try:
                ft = datetime.fromisoformat(str(f["time"]))
            except Exception:
                continue
            if et <= ft <= xt + timedelta(seconds=60):
                out.append(f)
        return out

    def _real_close_numbers(self, nc: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Recompute a closed trade's exit VWAP + PnL from real fills.
        Returns None if the exit fills are not complete yet."""
        exits = self._exit_fills_for(nc)
        qty = int(nc["mes_eq_qty"])
        tot_q, tot_v = 0, 0.0
        for f in exits:
            q = int(f["qty"]) * (10 if f["symbol"] == "ES" else 1)
            tot_q += q
            tot_v += q * float(f["price"])
        if qty <= 0 or tot_q < qty:
            return None
        entry_vwap = float(nc["entry_px"])  # already fill-corrected at open
        side = int(nc["side"])
        gross = 0.0
        tot_comm = 0.0
        for f in exits:
            q = int(f["qty"]) * (10 if f["symbol"] == "ES" else 1)
            gross += (float(f["price"]) - entry_vwap) * side * q * 5.0
            tot_comm += float(f.get("commission", 0.0))
        try:
            et = datetime.fromisoformat(str(nc["et"]))
            for f in self._all_fills:
                if f.get("engine") != nc["engine"] or f.get("orderType") != "LMT":
                    continue
                try:
                    ft = datetime.fromisoformat(str(f["time"]))
                except Exception:
                    continue
                if ft >= et:
                    tot_comm += float(f.get("commission", 0.0))
        except Exception:
            pass
        return {
            "exit_vwap": round(tot_v / tot_q, 2),
            "pnl": round(gross - tot_comm, 2),
        }

    def _send_pending_closes(self, now: datetime) -> None:
        """Close notices with real fill prices when available (V15 pattern):
        wait up to 180s for exit fills; then send model prices flagged, and
        send a correction later if the real PnL differs by > $5."""
        if not self._pending_closes:
            return
        changed = False
        for nc in list(self._pending_closes):
            if nc.get("sent") and nc.get("corrected"):
                continue
            try:
                created = datetime.fromisoformat(str(nc["created_ts"]))
            except Exception:
                continue
            age = (now - created).total_seconds()
            real = self._real_close_numbers(nc)
            if not nc.get("sent"):
                if real is not None or age >= 180:
                    if real is not None:
                        nc["exit_px"] = real["exit_vwap"]
                        nc["pnl"] = real["pnl"]
                        self._tg_notify_close(nc, "fill", self._get_equity())
                    else:
                        self._tg_notify_close(nc, "model", self._get_equity())
                        nc["sent_model"] = True
                    nc["sent"] = True
                    changed = True
            elif nc.get("sent_model") and real is not None and not nc.get("corrected"):
                if abs(real["pnl"] - float(nc["pnl"])) > 5:
                    nc["exit_px"] = real["exit_vwap"]
                    self._tg_notify_close_correction(nc, real["pnl"], self._get_equity())
                nc["corrected"] = True
                changed = True
        if changed:
            self._save_fills()
        # Prune fully handled notices (keep the file small).
        keep = [nc for nc in self._pending_closes
                if not (nc.get("sent") and (nc.get("corrected") or not nc.get("sent_model")))]
        if len(keep) != len(self._pending_closes):
            self._pending_closes = keep
            self._save_fills()

    # ------------------------------------------------------------------
    # Bar hook: freshness timestamps, entry timeouts, telemetry.
    # ------------------------------------------------------------------
    def _on_bar(self, bars: Any, has_new: bool) -> None:
        if not has_new or not bars:
            return
        try:
            self._last_price = float(bars[-1].close)
        except Exception:
            pass
        b5_before = dict(self.b5) if isinstance(self.b5, dict) else None
        super()._on_bar(bars, has_new)
        try:
            self._after_bar(b5_before)
        except Exception as e:
            self.logger.warning("post-bar hook failed: %s", e)

    def _after_bar(self, b5_before: Optional[dict[str, Any]]) -> None:
        now = datetime.now(self.tz)
        # Link freshly placed positions to the fill watch (filled=False
        # until the entry fill confirms them).
        for pos_key in ("pos_a", "pos_b"):
            pos = self.state.get(pos_key)
            if pos is not None and "filled" not in pos:
                pos["filled"] = False
                self._save_state()
        self._check_entry_timeouts(now)
        b5_after = self.b5 if isinstance(self.b5, dict) else None
        if b5_before is not None and b5_after is not None and b5_after.get("ts") != b5_before.get("ts"):
            # A 5M bar closed (b5_before is the closed bar).
            self._last_5m_close = b5_before["ts"]
            self._last_f5 = self._current_f5(b5_before)
            self._update_session(now)
            self._write_telemetry(b5_before, self._last_price)
            self._write_leaderboard()
            self._save_connection_status()

    def _current_f5(self, bar: dict[str, Any]) -> dict[str, Any]:
        ind = self.ind_5m
        try:
            ac = float(ind._get_ac())
        except Exception:
            ac = -0.05
        atr = float(ind.atr) if ind.atr else 0.0
        rng = float(bar["h"]) - float(bar["l"])
        return {
            "ts": bar["ts"], "hr": bar["ts"].hour,
            "o": bar["o"], "h": bar["h"], "l": bar["l"], "c": bar["c"],
            "atr": round(atr, 2), "adx": round(float(ind.adx), 2),
            "ema20": round(float(ind.ema20), 2) if ind.ema20 is not None else None,
            "ema50": round(float(ind.ema50), 2) if ind.ema50 is not None else None,
            "ema200": round(float(ind.ema200), 2) if ind.ema200 is not None else None,
            "bar_atr": round(rng / atr, 2) if atr > 0 else 0.0,
            "ac": round(ac, 4),
        }

    def _update_session(self, now: datetime) -> None:
        sess = (now + timedelta(days=1) if now.hour >= 18 else now).strftime("%Y-%m-%d")
        if self.state.get("session_date") != sess:
            eq = self._get_equity()
            self.state["session_date"] = sess
            self.state["session_start_equity"] = eq
            if not self.state.get("init_equity"):
                self.state["init_equity"] = eq
            self._save_state()

    # ------------------------------------------------------------------
    # Connection events + status (V15 shape, V16 file).
    # ------------------------------------------------------------------
    def _on_ib_connected(self) -> None:
        try:
            now = datetime.now(self.tz)
            self._conn["connected"] = True
            self._conn["connected_since"] = now.isoformat()
            self._save_connection_status()
        except Exception as e:
            self.logger.warning("Connect handler failed: %s", e)

    def _on_ib_disconnected(self) -> None:
        try:
            now = datetime.now(self.tz)
            self._conn["connected"] = False
            self._conn["last_disconnect_at"] = now.isoformat()
            self._conn["disconnect_count"] = int(self._conn.get("disconnect_count") or 0) + 1
            self._tg_notify_connection("disconnected", f"斷線第 {self._conn['disconnect_count']} 次")
            self._save_connection_status()
        except Exception as e:
            self.logger.warning("Disconnect handler failed: %s", e)

    def _on_ib_error(self, reqId: int, errorCode: int, errorString: str, contract: Any) -> None:
        try:
            now = datetime.now(self.tz)
            if errorCode in (100, 101, 102, 1100, 1101, 1102):
                self._conn["last_error"] = {
                    "code": int(errorCode), "msg": str(errorString)[:200], "at": now.isoformat(),
                }
            if errorCode in (1101, 1102):
                self._conn["connected"] = True
                if not self._conn.get("connected_since"):
                    self._conn["connected_since"] = now.isoformat()
                self._tg_notify_connection("restored", f"錯誤 {errorCode}")
            if errorCode == 1100:
                self._conn["connected"] = False
                if not self._conn.get("last_disconnect_at"):
                    self._conn["last_disconnect_at"] = now.isoformat()
            if errorCode in (1100, 1101, 1102):
                self._save_connection_status()
        except Exception as e:
            self.logger.warning("IB error handler failed: %s", e)

    def _connection_status(self) -> dict[str, Any]:
        ic = self.cfg["ibkr"]
        now = datetime.now(self.tz)
        try:
            live_connected = bool(self.ib.isConnected())
        except Exception:
            live_connected = False
        if live_connected and not self._conn.get("connected_since"):
            self._conn["connected_since"] = now.isoformat()
        if not live_connected and self._conn.get("connected") and not self._conn.get("last_disconnect_at"):
            self._conn["last_disconnect_at"] = now.isoformat()
        self._conn["connected"] = live_connected
        last_ok = self._conn.get("last_account_ok_at")
        acct_ok = False
        acct_age_s = None
        if last_ok:
            try:
                acct_age_s = (now - datetime.fromisoformat(str(last_ok))).total_seconds()
                acct_ok = bool(live_connected and acct_age_s is not None and acct_age_s <= 600)
            except Exception:
                acct_ok = False
        return {
            "updated_at_et": now.isoformat(),
            "hub_version": VERSION,
            "gateway": {
                "host": str(ic.get("host", "127.0.0.1")),
                "port": int(ic.get("port", 4004)),
                "connected": live_connected,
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
                "last_5m_bar_et": self._last_5m_close.isoformat() if self._last_5m_close else None,
            },
        }

    def _save_connection_status(self) -> None:
        try:
            atomic_write_json(self._conn_file, self._connection_status())
        except Exception as e:
            self.logger.warning("Failed to save connection status: %s", e)

    # ------------------------------------------------------------------
    # Watchdogs: connection (V15 pattern) + bar freshness (Dec 8 fix).
    # ------------------------------------------------------------------
    def _check_connection_down(self, now: datetime) -> bool:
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

    def _throttled_stale_alert(self, now: datetime, detail: str) -> None:
        try:
            last = self._fresh.get("last_stale_alert_ts") or ""
            repeat = float(self._fresh_cfg.get("stale_alert_repeat_s", 1800))
            if last:
                try:
                    if (now - datetime.fromisoformat(last)).total_seconds() < repeat:
                        return
                except Exception:
                    pass
            self._fresh["last_stale_alert_ts"] = now.isoformat()
            self._save_fresh()
            self._tg_alert("🟡 <b>【V16 行情停滯】</b>", detail)
        except Exception as e:
            self.logger.warning("Stale alert failed: %s", e)

    def _check_freshness(self, now: datetime) -> None:
        if not self._fresh_enabled or not self._warmup_done or self._start_ts is None:
            return
        if (now - self._start_ts).total_seconds() < float(self._fresh_cfg.get("startup_grace_s", 900)):
            return
        if self._last_5m_close is None:
            return
        if now.hour in set(self._fresh_cfg.get("break_hours_et", [17])):
            return  # daily 17:00-18:00 ET halt: no bars expected
        if self._fresh.get("circuit_open"):
            self._throttled_stale_alert(
                now, "行情停滯，自動重啟已停用 (斷路器開啟)，請人手檢查 (可能另一 IBKR 登入搶咗行情)。")
            return
        age = (now - self._last_5m_close).total_seconds()
        stale_after = float(self._fresh_cfg.get("stale_after_s", 720))
        max_age = float(self._fresh_cfg.get("restart_only_if_age_le_s", 3600))
        if age <= stale_after:
            return
        if age > max_age:
            # >60 min stale: assume a long halt / holiday — alert only.
            self._throttled_stale_alert(
                now, f"行情停滯超過 {int(age // 60)} 分鐘，已超過自動重啟窗口 (60 分鐘)，未自動重啟 (可能假期/休市)，請檢查。")
            return
        self._tg_notify_connection(
            "stale", f"最後 5 分鐘 K 線 {self._last_5m_close.isoformat()} ({int(age // 60)} 分鐘前)")
        self._fresh["stage"] = "hub_restart"
        self._fresh["stage_ts"] = now.isoformat()
        self._fresh["stale_alerted"] = True
        self._save_fresh()
        self.logger.warning("No 5M bar for %.0fs; exiting for supervised restart.", age)
        try:
            self._save_connection_status()
        except Exception:
            pass
        time.sleep(1.0)
        os._exit(3)

    def _check_circuit(self, now: datetime) -> None:
        if self._fresh.get("stage") != "gateway_restart":
            return
        try:
            gw_ts = datetime.fromisoformat(str(self._fresh.get("last_gateway_restart_ts", "")))
        except Exception:
            return
        limit = float(self._fresh_cfg.get("gateway_restart_stale_limit_s", 900))
        if (now - gw_ts).total_seconds() <= limit:
            return
        if self._last_5m_close is None:
            return
        age = (now - self._last_5m_close).total_seconds()
        if age > float(self._fresh_cfg.get("stale_after_s", 720)):
            self._open_circuit("Gateway 重啟 15 分鐘後行情仍然停滯。")

    def _check_resumed(self, now: datetime) -> None:
        if not (self._fresh.get("stage") or self._fresh.get("circuit_open") or self._fresh.get("stale_alerted")):
            return
        if self._last_5m_close is None:
            return
        if (now - self._last_5m_close).total_seconds() < 300:
            self._fresh.update({"stage": "", "stage_ts": "", "circuit_open": False,
                                "circuit_opened_ts": "", "stale_alerted": False})
            self._save_fresh()
            self._tg_notify_connection("resumed", "5 分鐘 K 線重新出現")
            self.logger.info("Data feed resumed; freshness state cleared.")

    def _open_circuit(self, detail: str) -> None:
        self._fresh["circuit_open"] = True
        self._fresh["circuit_opened_ts"] = datetime.now(self.tz).isoformat()
        self._save_fresh()
        self.logger.error("Circuit breaker OPEN: %s", detail)
        self._tg_alert("🚨 <b>【V16 斷路器開啟】</b>",
                       detail + " 已停止自動重啟，請人手檢查 (通常係另一 IBKR 登入搶咗行情，登出後重啟 Gateway)。")

    def _watchdog_loop(self) -> None:
        while True:
            try:
                time.sleep(self._watchdog_interval_s)
                now = datetime.now(self.tz)
                if self._check_connection_down(now):
                    self.logger.warning("IBKR API down for >= %.0fs; exiting for supervised restart.",
                                        self._reconnect_grace_s)
                    try:
                        self._save_connection_status()
                    except Exception:
                        pass
                    time.sleep(1.0)
                    os._exit(3)
                self._check_freshness(now)
                self._check_circuit(now)
                self._check_resumed(now)
            except Exception as e:
                self.logger.warning("Watchdog error: %s", e)

    def _boot_freshness_check(self) -> None:
        """After a freshness-triggered restart, wait for the first fresh 5M
        bar. If none arrives, the market-data farm is still stolen: restart
        the Gateway (max 1/hour) or open the circuit breaker."""
        try:
            if self._fresh.get("stage") != "hub_restart":
                return
            try:
                stage_ts = datetime.fromisoformat(str(self._fresh.get("stage_ts", "")))
            except Exception:
                return
            if (datetime.now(self.tz) - stage_ts).total_seconds() > 1800:
                return  # stale marker, ignore
            wait_s = float(self._fresh_cfg.get("boot_check_wait_s", 300))
            deadline = time.monotonic() + wait_s
            start_close = self._last_5m_close
            while time.monotonic() < deadline:
                time.sleep(5)
                if self._last_5m_close is not None and self._last_5m_close != start_close:
                    self._fresh.update({"stage": "", "stage_ts": "", "stale_alerted": False})
                    self._save_fresh()
                    self._tg_notify_connection("resumed", "重啟後行情恢復")
                    self.logger.info("Boot freshness check: bars resumed after hub restart.")
                    return
            if not bool(self._fresh_cfg.get("auto_gateway_restart", True)):
                self._open_circuit("Gateway 自動重啟已停用 (設定)，行情仍然停滯。")
                return
            try:
                last_gw = datetime.fromisoformat(str(self._fresh.get("last_gateway_restart_ts", "")))
                gw_age = (datetime.now(self.tz) - last_gw).total_seconds()
            except Exception:
                gw_age = 1e9
            cooldown = float(self._fresh_cfg.get("gateway_restart_cooldown_s", 3600))
            if gw_age < cooldown:
                self._open_circuit(f"Gateway {int(gw_age // 60)} 分鐘前已重啟過，冷卻期內唔再重啟，行情仍然停滯。")
                return
            self.logger.warning("Bars still stale after hub restart; restarting Gateway (docker restart ibgateway).")
            self._tg_alert("🔄 <b>【V16 重啟 Gateway】</b>",
                           "Hub 重啟後行情仍然停滯，現自動重啟 Gateway 以奪回行情 (每小時最多一次)。")
            try:
                subprocess.run(["docker", "restart", "ibgateway"], check=True, timeout=120,
                               capture_output=True, text=True)
            except Exception as e:
                self.logger.error("Gateway restart failed: %s", e)
                self._open_circuit(f"Gateway 自動重啟失敗: {e}。")
                return
            now = datetime.now(self.tz)
            self._fresh["stage"] = "gateway_restart"
            self._fresh["stage_ts"] = now.isoformat()
            self._fresh["last_gateway_restart_ts"] = now.isoformat()
            self._save_fresh()
            time.sleep(2.0)
            os._exit(3)  # systemd restarts the hub once the Gateway is back
        except Exception as e:
            self.logger.warning("Boot freshness check failed: %s", e)

    # ------------------------------------------------------------------
    # Telemetry + leaderboard (V15 shape, V16 files).
    # ------------------------------------------------------------------
    def _pos_detail(self, pos: Optional[dict[str, Any]], e_cfg: dict[str, Any], price: float) -> Optional[dict[str, Any]]:
        if not pos:
            return None
        try:
            et = datetime.fromisoformat(str(pos["et"]))
            remain_min = max(0, int(float(e_cfg["time_stop_hours"]) * 60 - (datetime.now(self.tz) - et).total_seconds() // 60))
        except Exception:
            remain_min = 0
        q = int(pos["rem_es"]) * 10 + int(pos["rem_mes"])
        return {
            "rule": pos["rule"], "side": pos["side"], "entry": pos["entry"],
            "qty_es": pos["rem_es"], "qty_mes": pos["rem_mes"],
            "sl": pos["sl"], "tp1": pos["tp1"], "tp2": pos["tp2"], "tp3": pos["tp3"],
            "tp1_hit": pos["tp1_hit"], "tp2_hit": pos["tp2_hit"], "be_hit": pos.get("be_hit", False),
            "entry_time": pos["et"], "time_stop_in_min": remain_min,
            "unreal_usd": round(float(pos.get("realized_pnl", 0.0)) + (price - float(pos["entry"])) * int(pos["side"]) * q * 5.0, 2),
            "filled": bool(pos.get("filled", False)),
        }

    def _write_telemetry(self, bar: dict[str, Any], price: float, bar_1m_ts: datetime | None = None) -> None:
        try:
            eq = self._get_equity(force=True)
            f5 = self._last_f5
            diag = None
            if f5:
                ea = self.ea_cfg
                c = float(f5["c"])
                ema20 = f5["ema20"] if f5["ema20"] is not None else c
                dist = c - ema20
                atr = float(f5["atr"])
                gates_a = [
                    ("活躍時段 (ET 22–08)", f5["hr"] in set(ea["active_hours_et"])),
                    ("ATR ≥ 4.5 pt", atr >= float(ea["min_sl_pts"])),
                    ("單根 ≤ 1.8×ATR", float(f5["bar_atr"]) <= float(ea["max_bar_atr"])),
                    ("22 < ADX ≤ 50", float(ea["adx_min"]) < float(f5["adx"]) <= float(ea["adx_max"])),
                    ("自相關 ≤ -0.02", float(f5["ac"]) <= float(ea["ac_max"])),
                    ("低於 EMA20 1.8×ATR (多)", dist <= -float(ea["ema20_ext_atr"]) * atr),
                    ("高於 EMA20 1.8×ATR (空)", dist >= float(ea["ema20_ext_atr"]) * atr),
                ]
                setup_b = self.state.get("active_setup_b")
                b_status = self.get_engine_b_diagnostics(float(f5["c"]) if f5 and "c" in f5 else price)
                if setup_b:
                    try:
                        ttl_min = max(0, int((datetime.fromisoformat(setup_b["exp_ts"]) - bar["ts"]).total_seconds() // 60))
                    except Exception:
                        ttl_min = 0
                    b_status["ttl_min"] = ttl_min
                diag = {"engine_a_gates": gates_a, "engine_b": b_status}
            peak = max(float(self.state.get("peak_equity", 0.0)), eq)
            dd = (peak - eq) / peak if peak > 0 else 0.0
            thr = (self.pr_cfg["dd_mult_2"] if dd >= self.pr_cfg["dd_throttle_2"]
                   else (self.pr_cfg["dd_mult_1"] if dd >= self.pr_cfg["dd_throttle_1"] else 1.0))
            cool_a = self.state.get("cool_until_a", {}) or {}
            tele = {
                # Wall-clock write time: this is the file-freshness stamp
                # the dashboard's data-age metric reads (0-60s when healthy).
                "updated_at_et": datetime.now(self.tz).isoformat(),
                "price": round(price, 2),
                "bar_5m": bar["ts"].isoformat(),
                "bar_1m": bar_1m_ts.isoformat() if bar_1m_ts is not None else None,
                "f5": ({k: f5[k] for k in ("hr", "atr", "adx", "ema20", "ema50", "ema200", "bar_atr", "ac")
                        if k in f5} if f5 else None),
                "diag": diag,
                "gates": {
                    "deadzone": (not (f5["hr"] in set(self.ea_cfg["active_hours_et"])
                                      or f5["hr"] in set(self.eb_cfg["active_hours_et"]))) if f5 else None,
                    "breaker_enforced": True,
                    "breaker_halted": bool(self.state.get("halted_session")) and self.state.get("halted_session") == self.state.get("session_date"),
                    "dd_pct": round(dd * 100, 2),
                    "throttle": thr,
                    "cool_long_until": cool_a.get("1", ""),
                    "cool_short_until": cool_a.get("-1", ""),
                    "consec_loss_a": self.state.get("consec_loss_a", {}),
                },
                "live": {
                    "pos_a": self._pos_detail(self.state.get("pos_a"), self.ea_cfg, price),
                    "pos_b": self._pos_detail(self.state.get("pos_b"), self.eb_cfg, price),
                    "equity": round(eq, 2),
                },
            }
            atomic_write_json(self._tele_path, tele)
        except Exception as e:
            self.logger.warning("Telemetry write failed: %s", e)

    def _trade_stats(self) -> tuple[int, int, float, float]:
        tot = wins = 0
        gw = gl = 0.0
        try:
            if self.trade_csv_path.exists():
                with self.trade_csv_path.open(newline="", encoding="utf-8") as fh:
                    for r in csv.DictReader(fh):
                        tot += 1
                        pnl = float(r["pnl_usd"])
                        if pnl > 0:
                            wins += 1
                            gw += pnl
                        else:
                            gl += -pnl
        except Exception:
            pass
        return tot, wins, gw, gl

    def _live_snapshot(self) -> dict[str, Any]:
        eq = self._get_equity()
        init_eq = float(self.state.get("init_equity") or eq)
        st_eq = float(self.state.get("session_start_equity") or eq)
        peak = max(float(self.state.get("peak_equity", 0.0)), eq)
        mdd = (peak - eq) / peak if peak > 0 else 0.0
        tot, wins, gw, gl = self._trade_stats()
        pf = round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0)
        parts = []
        for eng, key in (("A", "pos_a"), ("B", "pos_b")):
            p = self.state.get(key)
            if p:
                parts.append(f"{eng}_{'LONG' if p['side'] == 1 else 'SHORT'}")
        return {
            "strategy": STRATEGY_NAME, "mode": "LIVE", "equity": round(eq, 2),
            "total_ret_pct": round((eq / init_eq - 1.0) * 100, 2) if init_eq > 0 else 0.0,
            "daily_pnl": round(eq - st_eq, 2),
            "mdd_pct": round(mdd * 100, 2), "trades": tot,
            "wr_pct": round(wins / tot * 100, 2) if tot > 0 else 0.0,
            "pf": pf, "open_pos": "FLAT" if not parts else "+".join(parts),
        }

    def _write_leaderboard(self) -> None:
        try:
            atomic_write_json(self._lb_path, [self._live_snapshot()])
        except Exception as e:
            self.logger.warning("Leaderboard write failed: %s", e)

    # ------------------------------------------------------------------
    # Daily Drive export (V15 pattern; V16 remote folder). The live row
    # comes from this hub; shadow rows are read (read-only) from the
    # shadow hub's shadow_leaderboard.json + shadow_all_trades.csv.
    # ------------------------------------------------------------------
    def export_daily_report(self, now_et: datetime) -> None:
        dc = self.infra.get("daily_drive_export", {}) or {}
        if not dc.get("enabled", False):
            return
        day_str = now_et.strftime("%Y-%m-%d")
        if self.state.get("last_export_date") == day_str:
            return
        out_dir = Path(dc.get("local_reports_dir", "daily_reports_v16")) / day_str
        out_dir.mkdir(parents=True, exist_ok=True)
        rows = [self._live_snapshot()]
        try:
            sh_lb = Path("shadow_leaderboard.json")
            if sh_lb.exists():
                for r in json.loads(sh_lb.read_text(encoding="utf-8")):
                    if isinstance(r, dict) and r.get("mode") == "SHADOW":
                        rows.append(r)
        except Exception as e:
            self.logger.warning("Shadow leaderboard read failed: %s", e)
        fields = ["strategy", "mode", "equity", "total_ret_pct", "daily_pnl",
                  "mdd_pct", "trades", "wr_pct", "pf", "open_pos"]
        with open(out_dir / f"V16_每日對照總表_{day_str}.csv", "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        # Detail: V16 trades (mapped to the common schema) + shadow trades.
        common = ["strategy", "mode", "sub", "side", "entry_time", "exit_time",
                  "lots_mes_eq", "entry_px", "exit_px", "pnl_usd", "reason", "equity_after"]
        with open(out_dir / f"V16_交易明細_{day_str}.csv", "w", newline="", encoding="utf-8-sig") as out_f:
            w = csv.DictWriter(out_f, fieldnames=common)
            w.writeheader()
            try:
                if self.trade_csv_path.exists():
                    with self.trade_csv_path.open(newline="", encoding="utf-8") as in_f:
                        for r in csv.DictReader(in_f):
                            w.writerow({
                                "strategy": r.get("strategy", STRATEGY_NAME), "mode": "LIVE",
                                "sub": r.get("rule", ""), "side": 1 if r.get("side") == "LONG" else -1,
                                "entry_time": r.get("entry_time", ""), "exit_time": r.get("exit_time", ""),
                                "lots_mes_eq": r.get("lots_mes_eq", ""), "entry_px": r.get("entry_px", ""),
                                "exit_px": r.get("exit_px", ""), "pnl_usd": r.get("pnl_usd", ""),
                                "reason": r.get("reason", ""), "equity_after": r.get("equity_after", ""),
                            })
            except Exception as e:
                self.logger.warning("V16 detail export failed: %s", e)
            try:
                sh_csv = Path("shadow_all_trades.csv")
                if sh_csv.exists():
                    with sh_csv.open(newline="", encoding="utf-8") as in_f:
                        for r in csv.DictReader(in_f):
                            w.writerow({k: r.get(k, "") for k in common})
            except Exception as e:
                self.logger.warning("Shadow detail export failed: %s", e)
        lines = [
            f"# V16 每日實盤與影子對照簡報 ({day_str})",
            "",
            "| 策略 | 模式 | 淨值 (USD) | 累計回報 | 當日損益 | MDD | 交易數 | 勝率 | PF | 當前持倉 |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
        for r in rows:
            lines.append(f"| **{r['strategy']}** | {r['mode']} | ${r['equity']:,.2f} | {r['total_ret_pct']:+.2f}% | "
                         f"${r['daily_pnl']:+,.2f} | {r['mdd_pct']:.2f}% | {r['trades']} | {r['wr_pct']:.1f}% | "
                         f"{r['pf']:.2f} | {r['open_pos']} |")
        (out_dir / f"V16_每日簡報_{day_str}.md").write_text("\n".join(lines), encoding="utf-8")
        self.state["last_export_date"] = day_str
        self._save_state()
        if dc.get("rclone_enabled", False):
            target = f"{dc['rclone_remote_dir']}/{day_str}"
            try:
                subprocess.Popen(["rclone", "copy", str(out_dir), target, "--quiet"])
                self.logger.info("Triggered background rclone sync -> %s", target)
            except Exception as e:
                self.logger.error("rclone sync trigger failed: %s", e)

    def _timer_loop(self) -> None:
        while True:
            try:
                time.sleep(10)
                now = datetime.now(self.tz)
                try:
                    self._send_pending_closes(now)
                except Exception as e:
                    self.logger.warning("Close-notice sender failed: %s", e)
                try:
                    if (now.weekday() < 5 and now.hour >= 17
                            and self.state.get("last_export_date") != now.strftime("%Y-%m-%d")):
                        self.export_daily_report(now)
                except Exception as e:
                    self.logger.error("Daily export timer error: %s", e)
            except Exception as e:
                self.logger.error("Timer loop error: %s", e)

    # ------------------------------------------------------------------
    # Restart reconciliation: a restored position whose entry cannot be
    # proven filled is a phantom — unless a live IBKR position proves it
    # did fill. Runs once after connect + warmup.
    # ------------------------------------------------------------------
    def _reconcile_restored_positions(self) -> None:
        if self.dry_run:
            return
        try:
            live_long = 0
            live_short = 0
            for p in self.ib.positions():
                if p.contract.symbol in {"ES", "MES"} and p.position != 0:
                    q = abs(int(p.position)) * (10 if p.contract.symbol == "ES" else 1)
                    if p.position > 0:
                        live_long += q
                    else:
                        live_short += q
            open_refs: dict[str, list] = {"A": [], "B": []}
            for t in self.ib.openTrades():
                ref = getattr(t.order, "orderRef", "") or ""
                if ref in ("V16_A", "V16_B"):
                    open_refs[ref[-1]].append(t)
            unfilled = []
            for engine, pos_key in (("A", "pos_a"), ("B", "pos_b")):
                pos = self.state.get(pos_key)
                if not pos:
                    self._cancel_engine_orders(engine)
                    self._pending_entry[engine] = None
                    continue
                if pos.get("filled"):
                    continue
                unfilled.append((engine, pos_key, pos))
            if len(unfilled) == 2:
                # Both engines unrestorable and live positions are netted
                # (cannot attribute): clear both, cancel all, alert.
                for engine, pos_key, pos in unfilled:
                    self._cancel_engine_orders(engine)
                    self.state[pos_key] = None
                self._save_state()
                self._tg_alert("🚨 <b>【V16 重啟對賬】</b>",
                               "重啟後兩個引擎都有未確認持倉，無法對賬，已全部取消並清空，請人手檢查。")
                return
            for engine, pos_key, pos in unfilled:
                pend = self._pending_entry.get(engine)
                if pend is not None:
                    filled = int(pend["filled_es"]) * 10 + int(pend["filled_mes"])
                    intended_p = int(pend["es_q"]) * 10 + int(pend["mes_q"])
                    if intended_p > 0 and filled >= intended_p:
                        self._mark_entry_filled(engine, pos_key, pend)
                        continue
                    lmt_open = [t for t in open_refs.get(engine, []) if t.order.orderType == "LMT"]
                    if lmt_open:
                        self.logger.info("[%s] Restored pending entry (%d/%d filled), resuming watch.",
                                         engine, filled, intended_p)
                        continue
                intended = int(pos.get("init_es", 0)) * 10 + int(pos.get("init_mes", 0))
                side = int(pos["side"])
                live_q = live_long if side == 1 else live_short
                if intended > 0 and live_q >= max(1, intended // 2):
                    self.logger.warning("[%s] Restored position proven by live IBKR position (%d MES-eq); "
                                        "marking filled (entry price = limit, unverified).", engine, live_q)
                    pos["rem_es"] = live_q // 10
                    pos["rem_mes"] = live_q % 10
                    pos["init_es"] = live_q // 10
                    pos["init_mes"] = live_q % 10
                    pos["filled"] = True
                    self._save_state()
                    self._ensure_working_stop(engine, pos_key)
                else:
                    self.logger.warning("[%s] Restored unfilled position with no live position; clearing phantom.",
                                        engine)
                    self._cancel_engine_orders(engine)
                    self._cancelled_pending[engine] = {"pos": pos, "at": datetime.now(self.tz).isoformat()}
                    self.state[pos_key] = None
                    self._save_state()
                    self._tg_alert("🚨 <b>【V16 重啟對賬】</b>",
                                   f"引擎 {engine} 重啟後有未確認持倉，但戶口冇相應持倉，已取消掛單並清空。")
            self._save_fills()
        except Exception as e:
            self.logger.warning("Restart reconcile failed: %s", e)

    # ------------------------------------------------------------------
    # Main run loop (Larry's run() sequence + infrastructure).
    # ------------------------------------------------------------------
    def run(self) -> None:
        # Deploy guard: the deploy config's breaker must match Larry's
        # strategy config (both 0.02 after his 2026-12-09 correction).
        # A risk-limit mismatch fails closed (exit 42 = do NOT restart).
        deploy_brk = self.deploy_cfg.get("daily_loss_breaker_pct")
        if deploy_brk is not None and float(deploy_brk) != float(self._breaker_pct):
            self.logger.error("BREAKER MISMATCH: deploy config %.4f vs strategy config %.4f — refusing to start.",
                              float(deploy_brk), float(self._breaker_pct))
            try:
                self._tg_alert("🚨 <b>【V16 設定不符】</b>",
                               f"部署設定單日止蝕 {float(deploy_brk) * 100:.0f}% 同策略設定 {float(self._breaker_pct) * 100:.0f}% 唔一致，Hub 已停止，唔會自動重啟。")
            except Exception:
                pass
            sys.exit(42)
        if self.dry_run:
            super().run()
            return
        ic = self.cfg["ibkr"]
        last_err = None
        for attempt in range(1, 6):
            try:
                self.ib.connect(ic["host"], ic["port"], clientId=ic["client_id"])
                break
            except Exception as e:
                last_err = e
                self.logger.warning("IBKR connect attempt %d/5 failed: %s", attempt, e)
                time.sleep(10)
        else:
            self.logger.error("IBKR connect failed after 5 attempts: %s", last_err)
            try:
                self._tg_alert("🚨 <b>【V16 連線失敗】</b>",
                               f"連接 Gateway {ic['host']}:{ic['port']} 5 次失敗 ({last_err})，Hub 將由 systemd 重啟。")
            except Exception:
                pass
            os._exit(3)
        # Account safety check (fail closed: exit 42 = do NOT restart).
        expected = str(ic.get("account_id", ""))
        accts: set[str] = set()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                accts = {str(a) for a in self.ib.managedAccounts()}
            except Exception:
                accts = set()
            if accts:
                break
            time.sleep(1)
        if expected and (not accts or expected not in accts):
            self.logger.error("ACCOUNT MISMATCH: connected %s, expected %s — refusing to trade.",
                              sorted(accts), expected)
            try:
                self._tg_alert("🚨 <b>【V16 帳戶不符】</b>",
                               f"已連接帳戶 {sorted(accts)}，預期 {expected}，為安全起見 Hub 已停止，唔會自動重啟。")
            except Exception:
                pass
            sys.exit(42)
        self.logger.info("Connected IBKR %s:%d | account %s", ic["host"], ic["port"], expected)
        self.ib.connectedEvent += self._on_ib_connected
        self.ib.disconnectedEvent += self._on_ib_disconnected
        self.ib.errorEvent += self._on_ib_error
        self._conn["connected"] = True
        self._conn["connected_since"] = datetime.now(self.tz).isoformat()
        self._save_connection_status()
        self._tg_notify_connection("connected", "Hub 啟動並已連線 Gateway")
        self.ib.reqAccountSummary()
        self.mes_c = self._resolve_front(ic["micro_symbol"])
        self.es_c = self._resolve_front(ic["std_symbol"])
        self.logger.info("Contracts resolved: MES=%s ES=%s", self.mes_c.localSymbol, self.es_c.localSymbol)
        self._warmup()
        self._warmup_done = True
        self._reconcile_restored_positions()
        rt = self.ib.reqRealTimeBars(self.es_c, 5, "TRADES", False)
        rt.updateEvent += self._on_bar
        self.ib.execDetailsEvent += self._on_exec_details
        self._start_ts = datetime.now(self.tz)
        threading.Thread(target=self._boot_freshness_check, daemon=True).start()
        threading.Thread(target=self._watchdog_loop, daemon=True).start()
        threading.Thread(target=self._timer_loop, daemon=True).start()
        self.logger.info("V16 Production Hub ACTIVE (A V15.25 + B R1_FIB618, live + fills + freshness watchdog).")
        self.ib.run()


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="V16.0 Dual-Engine Production Hub")
    parser.add_argument("--config", default="v16_0_dual_config.json",
                        help="Larry's strategy config (never edited)")
    parser.add_argument("--deploy-config", default="v16_0_dual_config.deploy.json",
                        help="Deploy overrides (port/account/infra)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Validate config and sizing without connecting to IBKR")
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    deploy_cfg = json.loads(Path(args.deploy_config).read_text(encoding="utf-8"))
    # Deploy overrides (infrastructure only): port 4002 -> 4004, account "" -> DUR340589.
    cfg["ibkr"] = _deep_merge(cfg.get("ibkr", {}), deploy_cfg.get("ibkr", {}))
    hub = V16ProductionHub(cfg, deploy_cfg, dry_run=args.dry_run)
    hub.run()


if __name__ == "__main__":
    main()
