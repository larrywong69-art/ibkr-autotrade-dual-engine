#!/usr/bin/env python3
"""
v14_telegram.py — V14 Hub Telegram 交易通知 (動態文字版)
================================================================
設計原則 (Larry 要求: 改版唔使再改 Telegram 設定):

1. 單一設定來源: Bot Token / Chat ID 只係由 ~/ibkr_paper_trading/.env
   讀取 (同 V13 telegram_notifier.py 同一個檔案), 唔會每個 Hub 版本
   再設一次。開倉 / 平倉通知開關亦放喺 .env:
     TELEGRAM_NOTIFY_TRADES=true   (總開關, 預設 true)
     TELEGRAM_NOTIFY_OPEN=true     (開倉通知, 預設 true)
     TELEGRAM_NOTIFY_CLOSE=true    (平倉通知, 預設 true)
     TELEGRAM_NOTIFY_CONNECTION=true (連線中斷/恢復通知, 預設 true)
   想停其中一種, 改 .env 一行就得, 唔使改 code、唔使改 Hub config。

2. 全部內容動態: 版本、策略名、子策略、數量、價格、盈虧、PE 級別、
   帳戶淨值全部由呼叫方 (Hub) 執行時傳入, 呢個檔案入面冇任何
   硬編碼版本號、策略名或者舊版規則文字。

3. 絕不阻塞交易: 發送永遠喺 daemon 線程做, 失敗只係記 log,
   唔會拋例外、唔會拖慢主回圈。訊息超過 4096 字會截斷。

4. 只用標準庫 (urllib / json / threading), Hub venv 冇 dotenv 都用到。
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Optional

logger = logging.getLogger("V14Telegram")

# 子策略代碼 -> 顯示名 (有新子策略加入, 呢度加一行就得; 未知代碼原樣顯示)
SUB_LABELS = {
    "S1_BOX_REV": "S1 箱體反轉",
    "S3_EXT_FADE": "S3 延伸衰竭反轉",
}

# 平倉原因代碼 -> 顯示名
EXIT_LABELS = {
    "SL": "止損",
    "TP3_COMPLETE": "止盈 TP3",
    "TIME_STOP_6H": "6 小時時間止損",
    "DAILY_BREAKER": "單日虧損熔斷",
}

# USD -> HKD 顯示用匯率 (Hub _get_equity 用同一 fallback 7.8341)
DEFAULT_FX = 7.8341


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except Exception as e:
        logger.warning("Telegram env file read failed (%s): %s", path, e)
    return out


def _load_settings() -> dict[str, str]:
    """Token / Chat ID / 開關: 環境變數優先, 其次共用 .env, 最後模組旁邊嘅 .env。"""
    settings: dict[str, str] = {}
    candidates = [
        Path.home() / "ibkr_paper_trading" / ".env",
        Path(__file__).resolve().parent / ".env",
    ]
    for p in candidates:
        for k, v in _parse_env_file(p).items():
            settings.setdefault(k, v)
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
              "TELEGRAM_NOTIFY_TRADES", "TELEGRAM_NOTIFY_OPEN",
              "TELEGRAM_NOTIFY_CLOSE"):
        if os.getenv(k):
            settings[k] = os.getenv(k, "").strip()
    return settings


def _esc(s: object) -> str:
    return html_lib.escape(str(s), quote=False)


def _qty_line(es_q: int, mes_q: int) -> str:
    parts = []
    if es_q:
        parts.append(f"ES {es_q} 口")
    if mes_q:
        parts.append(f"MES {mes_q} 口")
    return " + ".join(parts) if parts else "0 口"


class TelegramHubNotifier:
    """Hub 專用 Telegram 通知器: 開倉 / 平倉 / 更正, 全部動態內容。"""

    def __init__(self, settings: Optional[dict[str, str]] = None,
                 log: Optional[logging.Logger] = None):
        self.log = log or logger
        s = settings if settings is not None else _load_settings()
        self.bot_token = s.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = s.get("TELEGRAM_CHAT_ID", "").strip()
        self.notify_trades_enabled = s.get("TELEGRAM_NOTIFY_TRADES", "true").lower() == "true"
        self.notify_open_enabled = s.get("TELEGRAM_NOTIFY_OPEN", "true").lower() == "true"
        self.notify_close_enabled = s.get("TELEGRAM_NOTIFY_CLOSE", "true").lower() == "true"
        self.notify_connection_enabled = s.get("TELEGRAM_NOTIFY_CONNECTION", "true").lower() == "true"

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    # -- 發送層 ---------------------------------------------------------
    def _send_sync(self, text: str, max_retries: int = 3) -> bool:
        if not self.is_configured:
            self.log.debug("Telegram 未配置 Token/ChatID, 跳過發送。")
            return False
        if len(text) > 4096:
            text = text[:4000] + "\n...(內容過長已截斷)"
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        data = json.dumps({
            "chat_id": self.chat_id, "text": text,
            "parse_mode": "HTML", "disable_web_page_preview": True,
        }).encode("utf-8")
        last_err: Optional[Exception] = None
        for attempt in range(1, max(1, max_retries) + 1):
            try:
                req = urllib.request.Request(
                    url, data=data,
                    headers={"Content-Type": "application/json", "Connection": "close"})
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    if json.loads(resp.read().decode("utf-8")).get("ok", False):
                        return True
                    last_err = RuntimeError("Telegram API ok=False")
            except Exception as e:
                last_err = e
            if attempt < max_retries:
                time.sleep(1.5 * attempt)
        self.log.warning("Telegram 發送失敗 (已重試 %d 次): %s", max_retries, last_err)
        return False

    def _send_async(self, text: str) -> None:
        t = threading.Thread(target=self._send_sync, args=(text,), daemon=True)
        t.start()

    # -- 訊息格式 (全部欄位由 Hub 傳入, 呢度唔 hardcode 版本/策略) ------
    def _header(self, version: str, live_name: str) -> str:
        return f"📌 <b>版本</b>: {_esc(version)} ({_esc(live_name)})"

    def _pnl_block(self, pnl: float, commission: float,
                   fx_rate: float = DEFAULT_FX) -> str:
        pnl_hkd = pnl * fx_rate
        if pnl > 0:
            line = (f"\n💵 <b>實現損益</b>: <b>+{pnl:,.2f} USD "
                    f"(+HK${pnl_hkd:,.2f})</b> 🟢")
        elif pnl < 0:
            line = (f"\n💵 <b>實現損益</b>: <b>-{abs(pnl):,.2f} USD "
                    f"(-HK${abs(pnl_hkd):,.2f})</b> 🔴")
        else:
            line = "\n💵 <b>實現損益</b>: <b>$0.00 USD (HK$0.00 保本)</b> ⚪"
        if commission and commission > 0:
            comm_hkd = commission * fx_rate
            net_usd = pnl - commission
            net_hkd = pnl_hkd - comm_hkd
            sign = "+" if net_usd > 0 else ("-" if net_usd < 0 else "")
            line += (f"\n💸 <b>手續費</b>: <code>{commission:,.2f} USD "
                     f"(HK${comm_hkd:,.2f})</code> ｜ <b>淨損益</b>: "
                     f"<b>{sign}${abs(net_usd):,.2f} USD "
                     f"({sign}HK${abs(net_hkd):,.2f})</b>")
        return line

    def format_open(self, *, version: str, live_name: str, sub: str,
                    side: int, es_q: int, mes_q: int, entry_px: float,
                    sl_px: float, tp1: float, tp2: float, tp3: float,
                    pe_tier: str, equity: float, time_str: str) -> str:
        sub_label = SUB_LABELS.get(sub, sub)
        if side == 1:
            title = "🟢 <b>【AutoTrade 交易成交通報 - 開倉 (好倉)】</b>"
            action = "買入開倉 (好倉 / LONG)"
        else:
            title = "🔴 <b>【AutoTrade 交易成交通報 - 開倉 (淡倉)】</b>"
            action = "沽出開倉 (淡倉 / SHORT)"
        return (
            f"{title}\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{self._header(version, live_name)}\n"
            f"📊 <b>執行策略</b>: {_esc(sub_label)}\n"
            f"🎯 <b>標的合約</b>: MES / ES (CME)\n"
            f"⚡ <b>動作類型</b>: <b>{action}</b> ({_qty_line(es_q, mes_q)})\n"
            f"📈 <b>訊號價</b>: <code>{entry_px:,.2f}</code> (市價單, 實際成交價以成交為準)\n"
            f"🛑 <b>初始止損</b>: <code>{sl_px:,.2f}</code> ｜ "
            f"🎯 <b>止盈</b>: <code>{tp1:,.2f} / {tp2:,.2f} / {tp3:,.2f}</code>\n"
            f"📶 <b>倉位級別</b>: {_esc(pe_tier)}\n"
            f"💼 <b>帳戶淨值</b>: <code>${equity:,.2f} USD</code>\n"
            f"⏰ <b>開倉時間</b>: {_esc(time_str)}"
        )

    def format_close(self, *, version: str, live_name: str, sub: str,
                     side: int, mes_eq_qty: int, entry_px: float,
                     exit_px: float, pnl: float, commission: float,
                     reason: str, exit_time: str, equity: float,
                     price_source: str = "fill",
                     fx_rate: float = DEFAULT_FX) -> str:
        sub_label = SUB_LABELS.get(sub, sub)
        reason_label = EXIT_LABELS.get(reason, reason)
        if pnl > 0:
            title = "💰 <b>【AutoTrade 交易成交通報 - 平倉 (獲利)】</b>"
        elif pnl < 0:
            title = "🛑 <b>【AutoTrade 交易成交通報 - 平倉 (止損)】</b>"
        else:
            title = "🛡️ <b>【AutoTrade 交易成交通報 - 平倉 (保本)】</b>"
        action = "沽出平倉 (平好倉 / SELL CLOSE)" if side == 1 else "買入平倉 (平淡倉 / BUY TO COVER)"
        if price_source == "fill":
            price_note = "實際成交均價"
            warn = ""
        else:
            price_note = "模型價 (成交未齊, 待補齊後更正)"
            warn = "\n⚠️ <b>注意</b>: 成交紀錄未齊, 上面價格同盈虧係模型價, 成交補齊後會再發更正。"
        return (
            f"{title}\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{self._header(version, live_name)}\n"
            f"📊 <b>執行策略</b>: {_esc(sub_label)}\n"
            f"🎯 <b>標的合約</b>: MES / ES (CME)\n"
            f"⚡ <b>動作類型</b>: <b>{action}</b> ({mes_eq_qty} 口 MES 等值)\n"
            f"📈 <b>入場{price_note}</b>: <code>{entry_px:,.2f}</code> ｜ "
            f"<b>出場{price_note}</b>: <code>{exit_px:,.2f}</code>\n"
            f"🎯 <b>出場原因</b>: <b>{_esc(reason_label)}</b> ({_esc(reason)})"
            f"{self._pnl_block(pnl, commission, fx_rate)}"
            f"{warn}\n"
            f"💼 <b>帳戶淨值</b>: <code>${equity:,.2f} USD</code>\n"
            f"⏰ <b>平倉時間</b>: {_esc(exit_time)}"
        )

    def format_close_correction(self, *, version: str, live_name: str,
                                sub: str, side: int, mes_eq_qty: int,
                                entry_px: float, exit_px: float,
                                pnl: float, commission: float, reason: str,
                                exit_time: str, model_pnl: float,
                                fx_rate: float = DEFAULT_FX) -> str:
        sub_label = SUB_LABELS.get(sub, sub)
        return (
            f"✏️ <b>【AutoTrade 平倉更正 - 實際成交價】</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{self._header(version, live_name)}\n"
            f"📊 <b>執行策略</b>: {_esc(sub_label)}\n"
            f"📈 <b>入場實際成交均價</b>: <code>{entry_px:,.2f}</code> ｜ "
            f"<b>出場實際成交均價</b>: <code>{exit_px:,.2f}</code>\n"
            f"🎯 <b>出場原因</b>: <b>{_esc(EXIT_LABELS.get(reason, reason))}</b> ({_esc(reason)})"
            f"{self._pnl_block(pnl, commission, fx_rate)}\n"
            f"📝 <b>之前模型價盈虧</b>: <code>${model_pnl:+,.2f} USD</code> (已更正為上面實際數字)\n"
            f"⏰ <b>平倉時間</b>: {_esc(exit_time)}"
        )

    # -- 對外入口 (永不拋例外) ------------------------------------------
    def notify_open(self, **kw) -> bool:
        try:
            if not (self.notify_trades_enabled and self.notify_open_enabled):
                return False
            self._send_async(self.format_open(**kw))
            return True
        except Exception as e:
            self.log.warning("Telegram 開倉通知失敗: %s", e)
            return False

    def notify_close(self, **kw) -> bool:
        try:
            if not (self.notify_trades_enabled and self.notify_close_enabled):
                return False
            self._send_async(self.format_close(**kw))
            return True
        except Exception as e:
            self.log.warning("Telegram 平倉通知失敗: %s", e)
            return False

    def format_connection(self, *, event: str, version: str, live_name: str,
                          when_et: str, when_hkt: str, detail: str) -> str:
        """連線事件通知 (event: connected / disconnected / restored)。
        全部內容由 Hub 傳入, 呢度唔 hardcode 版本/策略/時間。"""
        if event == "disconnected":
            title = "🔴 <b>IBKR 連線中斷</b>"
            note = "Hub 繼續運行中，但收唔到新行情，亦唔會開倉；暫時未有自動重連。"
        elif event == "restored":
            title = "🟢 <b>IBKR 連線恢復</b>"
            note = "行情已恢復，Hub 繼續監察。"
        else:  # connected (Hub 啟動後首次連線)
            title = "🟢 <b>IBKR 已連線</b>"
            note = "Hub 啟動並已連線 Gateway。"
        lines = [
            title,
            self._header(version, live_name),
            f"🕐 <b>時間</b>: {_esc(when_hkt)} (美東 {_esc(when_et)})",
        ]
        if detail:
            lines.append(f"ℹ️ <b>詳情</b>: {_esc(detail)}")
        lines.append(note)
        return "\n".join(lines)

    def notify_connection(self, **kw) -> bool:
        """Send a connection event notification (async, never raises)."""
        try:
            if not self.notify_connection_enabled:
                return False
            self._send_async(self.format_connection(**kw))
            return True
        except Exception as e:
            self.log.warning("Connection notification failed: %s", e)
            return False

    def notify_close_correction(self, **kw) -> bool:
        try:
            if not (self.notify_trades_enabled and self.notify_close_enabled):
                return False
            self._send_async(self.format_close_correction(**kw))
            return True
        except Exception as e:
            self.log.warning("Telegram 平倉更正通知失敗: %s", e)
            return False

    def send_test(self) -> bool:
        """連通測試 (部署時用, 訊息會註明係測試)。"""
        return self._send_sync(
            "🔔 <b>【AutoTrade Telegram 連通測試】</b>\n"
            "Hub 通知模組已成功配置並能正常發送訊息。\n"
            "呢條係測試訊息, 唔係真實交易。"
        )


if __name__ == "__main__":
    n = TelegramHubNotifier()
    print(f"Token: {'已配置' if n.bot_token else '未配置'}")
    print(f"ChatID: {'已配置' if n.chat_id else '未配置'}")
    print(f"開關: trades={n.notify_trades_enabled} open={n.notify_open_enabled} close={n.notify_close_enabled}")
    if n.is_configured:
        print("發送測試訊息中...")
        print("結果:", "成功" if n.send_test() else "失敗")
    else:
        print("未配置: 請檢查 ~/ibkr_paper_trading/.env 嘅 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID。")
