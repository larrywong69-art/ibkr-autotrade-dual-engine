#!/usr/bin/env python3
"""
================================================================================
live_ibkr_dual_engine.py
AutoTrade 旗艦守護引擎 (V9.1 Master Hybrid Plus Live Daemon)
================================================================================
核心架構規格：
1. 資金分配 6:4：
   - V9.1 MES 專屬資金池：總資產 60% (享有絕對開火權)
   - V9.1 MNQ 專屬資金池：總資產 40% (受防飢餓動態約束)
2. 旗艦策略升級為 V9.1 Master Hybrid Plus：
   - 4H 宏觀趨勢鎖定 (4H_LOCK: 4H EMA20 > EMA50 且 4H Close > EMA200 始得多頭開火)
   - 緊密止損錨定 0.82x ATR，單筆下行風險極致壓縮
   - 38% / 42% / 20% 三階梯獲利收割 (1.55R / 3.10R / 5.50R + ATR 動態跑道移動止盈)
   - 1.15x 動態槓桿與資產階梯自適應擴口 (10 年回測總報酬 1,003%，MDD 僅 4.80%)
   - 規則 2 (箱體邊界) & 規則 3 (假突破反轉) 嚴格鎖定 1 口合約
3. 防飢餓保護機制 (Anti-Starvation Gatekeeper)：
   - V9.1 MNQ 送出前執行防飢餓校驗：可用資金扣除 MNQ 所需保證金後，必須高於 MES 的 60% 預留底線
   - 保證金緊張時 MNQ 自適應降口至 1 口或暫緩開倉
4. 物理標的分流（零撮合衝突）：
   - 主策略 1 負責 CME MES (微型標普500期貨主力合約)
   - 主策略 2 負責 CME MNQ (微型納斯達克100期貨主力合約)
5. 單一 Socket 直連 IB Gateway (Port 4002) 或 TWS (Port 7497)：
   - 杜絕進程間 ClientId 競爭與端口衝突
   - 統一同步 IBKR 官方淨值、持倉、掛單與成交流水
================================================================================
"""

import os
import sys
import time
import json
import math
import copy
import logging
from datetime import datetime, time as dt_time
from zoneinfo import ZoneInfo
from typing import Optional, Dict, Any, List, Tuple
from types import SimpleNamespace

import pandas as pd
import numpy as np

# 設定路徑
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
AUTOTRADE_DIR = os.path.abspath(os.path.join(CURRENT_DIR, "..", "AutoTrade", "AutoTrade"))
if AUTOTRADE_DIR not in sys.path:
    sys.path.insert(0, AUTOTRADE_DIR)
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

# 載入 ib_async
try:
    from ib_async import IB, Future, LimitOrder, StopOrder, MarketOrder, Trade, util
    IB_ASYNC_AVAILABLE = True
except ImportError:
    try:
        from ib_insync import IB, Future, LimitOrder, StopOrder, MarketOrder, Trade, util
        IB_ASYNC_AVAILABLE = True
    except ImportError:
        IB_ASYNC_AVAILABLE = False

VERSION = "12.1.0"

try:
    from strategies.defense_champion_v9_1.strategy import StrategyEngineV91, StrategyEngineV93
except ImportError:
    try:
        from strategies.defense_champion_v9_3.strategy import StrategyEngineV93
        StrategyEngineV91 = StrategyEngineV93
    except ImportError:
        StrategyEngineV91 = None
        StrategyEngineV93 = None
try:
    from strategies.defense_champion_v9_9.strategy import StrategyEngineV99
except ImportError:
    StrategyEngineV99 = StrategyEngineV91
try:
    from strategies.defense_champion_v11_0.strategy import StrategyEngineV11
except ImportError:
    StrategyEngineV11 = None
try:
    from strategies.defense_champion_v12_1.strategy import StrategyEngineV12_1, StrategyEngineV12
except ImportError:
    try:
        from strategies.defense_champion_v12_0.strategy import StrategyEngineV12
        StrategyEngineV12_1 = StrategyEngineV12
    except ImportError:
        StrategyEngineV12_1 = None
        StrategyEngineV12 = None
try:
    from strategies.defense_champion_v13_0.strategy import StrategyEngineV13
except ImportError:
    StrategyEngineV13 = None
StrategyEngineV91 = StrategyEngineV93
StrategyEngineV43 = StrategyEngineV93
StrategyEngineV5 = StrategyEngineV93
from mes_strategy.strategy_models import Direction, SignalType, TradeSignal, MomentumSnapshot
from report_and_incident_manager import IncidentManager, TradeLedgerManager, ReportScheduler

LOG_DIR = os.path.join(CURRENT_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "mes_dual_engine_live.log")
STATUS_FILE = os.path.join(CURRENT_DIR, "trade_status.json")
CONTROL_FILE = os.path.join(CURRENT_DIR, "trade_control.json")

CONFIG_V91 = os.path.join(CURRENT_DIR, "strategies", "defense_champion_v9_1", "config.json")
CONFIG_V93 = CONFIG_V91 if os.path.exists(CONFIG_V91) else os.path.join(CURRENT_DIR, "strategies", "defense_champion_v9_3", "config.json")
CONFIG_V99 = os.path.join(CURRENT_DIR, "strategies", "defense_champion_v9_9", "config.json") if os.path.exists(os.path.join(CURRENT_DIR, "strategies", "defense_champion_v9_9", "config.json")) else CONFIG_V91
CONFIG_V11 = os.path.join(CURRENT_DIR, "strategies", "defense_champion_v11_0", "v11_0_official_config.json")
CONFIG_V12_1 = os.path.join(CURRENT_DIR, "strategies", "defense_champion_v12_1", "v12_1_official_config.json")
CONFIG_V12_0 = os.path.join(CURRENT_DIR, "strategies", "defense_champion_v12_0", "v12_0_official_config.json")
CONFIG_V12 = CONFIG_V12_1 if os.path.exists(CONFIG_V12_1) else CONFIG_V12_0
CONFIG_V13 = os.path.join(CURRENT_DIR, "strategies", "defense_champion_v13_0", "v13_0_official_config.json")
CONFIG_V91 = CONFIG_V93
CONFIG_V43 = CONFIG_V93
CONFIG_V50 = CONFIG_V93

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout)
    ],
    force=True
)
logger = logging.getLogger("DualEngineLive")


class _IBKRWrapperNoiseFilter(logging.Filter):
    """過濾 ib_async/ib_insync 底層對 162 HMDS 查詢取消與 2109 無害訊息的重複刷屏"""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "API historical data query cancelled" in msg:
            return False
        if "Error 2109" in msg and "now being processed" in msg:
            return False
        return True


for _wrapper_name in ("ib_async.wrapper", "ib_insync.wrapper"):
    logging.getLogger(_wrapper_name).addFilter(_IBKRWrapperNoiseFilter())


def calculate_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df['high']
    low = df['low']
    close = df['close'].shift(1)
    tr1 = high - low
    tr2 = (high - close).abs()
    tr3 = (low - close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    return tr.rolling(period, min_periods=1).mean()


def calculate_session_vwap(df: pd.DataFrame) -> pd.Series:
    """計算日內滾動成交量加權平均價 (Session VWAP)"""
    typical_price = (df['high'] + df['low'] + df['close']) / 3.0
    vol = df.get('volume', pd.Series(1.0, index=df.index)).replace(0, 1.0)
    if isinstance(df.index, pd.DatetimeIndex):
        day_group = df.index.date
    else:
        day_group = [0] * len(df)
    cum_pv = (typical_price * vol).groupby(day_group).cumsum()
    cum_vol = vol.groupby(day_group).cumsum()
    vwap = cum_pv / cum_vol.replace(0, 1.0)
    return vwap.fillna(df['close'])


def pair_executions_fifo(
    executions: List[Dict[str, Any]],
    fx_rate: float = 7.78,
    current_positions: Optional[Dict[str, int]] = None,
) -> List[Dict[str, Any]]:
    """依標的採 FIFO 配對開倉與平倉成交，組成『開倉在上、平倉次級子單在下』的交易組（盈虧已含手續費）。"""
    if not executions:
        return []

    def _positive_price(rec: Dict[str, Any]) -> float:
        for k in ("price", "exit_price", "entry_price", "avg_price", "fill_price"):
            val = rec.get(k)
            try:
                f = float(val)
                if f > 0 and math.isfinite(f):
                    return round(f, 2)
            except (TypeError, ValueError):
                pass
        return 0.0

    def _safe_num(val: Any, default: float = 0.0) -> float:
        try:
            f = float(val)
            return f if math.isfinite(f) else default
        except (TypeError, ValueError):
            return default

    # 按時間升序排列；同秒先處理明確開倉單 (ENTRY/OPEN)，次處理已實現損益結算單，平倉單 (SL/TP/FLAT/CLOSE) 在後，次級由 IBKR exec_id 遞增保證撮合順序
    def _sort_key(x: Dict[str, Any]):
        ts = str(x.get("timestamp") or "")
        ref = str(x.get("order_ref") or x.get("tranche") or "").upper()
        realized = _safe_num(x.get("realized_pnl"), 0.0)
        if "ENTRY" in ref or "OPEN" in ref:
            priority = 0
        elif any(k in ref for k in ("SL", "TP", "FLAT", "CLOSE")):
            priority = 2
        elif abs(realized) > 1e-6:
            priority = 1
        else:
            priority = 3
        return (ts, priority, str(x.get("exec_id") or ""))

    ordered = sorted(executions, key=_sort_key)

    open_lots: Dict[str, List[Dict[str, Any]]] = {}
    groups: List[Dict[str, Any]] = []

    for ex in ordered:
        raw_sym = str(ex.get("symbol") or "").upper()
        sym = "MNQ" if "MNQ" in raw_sym else ("MES" if "MES" in raw_sym else (raw_sym or "MES"))
        side = str(ex.get("side") or "").upper()
        if side not in ("BOT", "SLD"):
            side = "BOT" if str(ex.get("direction") or "").upper() == "LONG" else "SLD"
        dir_label = "LONG" if side == "BOT" else "SHORT"
        qty = max(1, int(round(_safe_num(ex.get("contracts") or ex.get("shares") or 1, 1.0))))
        price = _positive_price(ex)
        comm = _safe_num(ex.get("commission"), 0.0)
        realized = _safe_num(ex.get("realized_pnl"), 0.0)
        ts = str(ex.get("timestamp") or "")
        order_ref = str(ex.get("order_ref") or ex.get("tranche") or "")
        exec_id = str(ex.get("exec_id") or "")

        mult = 2.0 if sym == "MNQ" else 5.0
        queue = open_lots.setdefault(sym, [])
        remaining = float(qty)

        while remaining > 1e-6 and queue and queue[0]["direction"] != dir_label:
            lot = queue[0]
            matched = min(remaining, lot["remaining_qty"])
            pts = (price - lot["open_price"]) if lot["direction"] == "LONG" else (lot["open_price"] - price)
            gross_portion = pts * mult * matched
            open_comm_portion = lot["open_comm"] * (matched / lot["open_qty"])
            close_comm_portion = comm * (matched / qty)

            if abs(realized) > 1e-6:
                sub_pnl = round(realized * (matched / qty), 2)
            else:
                sub_pnl = round(gross_portion - open_comm_portion - close_comm_portion, 2)

            grp = lot["group"]
            grp["close_orders"].append({
                "timestamp": ts,
                "side": side,
                "action_label": "買入平倉 BUY" if side == "BOT" else "沽出平倉 SELL",
                "contracts": int(round(matched)) if abs(matched - round(matched)) < 1e-6 else matched,
                "close_price": price,
                "pnl": sub_pnl,
                "pnl_hkd": round(sub_pnl * fx_rate, 2),
                "order_ref": order_ref,
                "exec_id": exec_id,
            })
            grp["closed_contracts"] = round(grp["closed_contracts"] + matched, 4)
            grp["total_pnl"] = round(grp["total_pnl"] + sub_pnl, 2)
            grp["total_pnl_hkd"] = round(grp["total_pnl"] * fx_rate, 2)
            grp["latest_timestamp"] = ts or grp["latest_timestamp"]

            lot["remaining_qty"] -= matched
            remaining -= matched
            if lot["remaining_qty"] <= 1e-6:
                queue.pop(0)

            grp["status"] = "CLOSED" if grp["closed_contracts"] + 1e-6 >= grp["contracts"] else "PARTIAL"

        if remaining > 1e-6:
            rem_int = int(round(remaining)) if abs(remaining - round(remaining)) < 1e-6 else remaining
            # 若此筆在視窗最前緣就已是帶已實現損益的平倉單（開倉早於查詢視窗），保留為獨立已平倉組以免漏記
            if remaining == qty and abs(realized) > 1e-6:
                pnl_val = round(realized, 2)
                groups.append({
                    "symbol": sym,
                    "direction": "SHORT" if side == "BOT" else "LONG",
                    "status": "ORPHAN_CLOSE",
                    "open_timestamp": "",
                    "open_price": None,
                    "contracts": rem_int,
                    "closed_contracts": rem_int,
                    "total_pnl": pnl_val,
                    "total_pnl_hkd": round(pnl_val * fx_rate, 2),
                    "order_ref": order_ref,
                    "exec_id": exec_id,
                    "latest_timestamp": ts,
                    "close_orders": [{
                        "timestamp": ts,
                        "side": side,
                        "action_label": "買入平倉 BUY" if side == "BOT" else "沽出平倉 SELL",
                        "contracts": rem_int,
                        "close_price": price,
                        "pnl": pnl_val,
                        "pnl_hkd": round(pnl_val * fx_rate, 2),
                        "order_ref": order_ref,
                        "exec_id": exec_id,
                    }],
                })
            else:
                grp = {
                    "symbol": sym,
                    "direction": dir_label,
                    "status": "OPEN",
                    "open_timestamp": ts,
                    "open_price": price,
                    "contracts": rem_int,
                    "closed_contracts": 0,
                    "total_pnl": 0.0,
                    "total_pnl_hkd": 0.0,
                    "order_ref": order_ref,
                    "exec_id": exec_id,
                    "latest_timestamp": ts,
                    "close_orders": [],
                }
                groups.append(grp)
                queue.append({
                    "group": grp,
                    "direction": dir_label,
                    "open_price": price,
                    "open_qty": remaining,
                    "remaining_qty": remaining,
                    "open_comm": comm * (remaining / qty),
                })

    # Position Grounding 雙保險：若已知當前經紀商持倉為 0，強行將殘留的 OPEN 群組校準為 CLOSED
    if current_positions is not None:
        for sym, pos_qty in current_positions.items():
            if pos_qty == 0:
                for grp in groups:
                    if grp.get("symbol") == sym and grp.get("status") == "OPEN":
                        grp["status"] = "CLOSED"
                        grp["closed_contracts"] = grp.get("contracts", 1)

    groups.sort(
        key=lambda g: (
            str(g.get("latest_timestamp") or g.get("open_timestamp") or ""),
            1 if g.get("status") == "OPEN" else 0,
        ),
        reverse=True,
    )
    return groups


class LiveIBKRDualEngine:
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    realized_pnl_hkd: float = 0.0
    realized_pnl_usd: float = 0.0
    futures_pnl_hkd: float = 0.0
    futures_pnl_usd: float = 0.0
    net_liquidation: float = 0.0
    cash_balance: float = 0.0
    available_funds: float = 0.0
    init_margin_req: float = 0.0
    equity_usd_total: float = 0.0
    pool_v43_usd: float = 0.0
    pool_v50_usd: float = 0.0
    price_mes: float = 0.0
    bid_mes: float = 0.0
    ask_mes: float = 0.0
    price_mnq: float = 0.0
    bid_mnq: float = 0.0
    ask_mnq: float = 0.0
    symbol_mes: str = "MES"
    symbol_mnq: str = "MNQ"
    trading_enabled_global: bool = True
    trading_enabled_v43: bool = True
    trading_enabled_v50: bool = True
    market_paused: bool = False
    account_id: str = ""
    usd_hkd_rate: float = 7.78
    currency: str = "HKD"
    ticker_mes: Any = None
    ticker_mnq: Any = None
    last_snapshot_time: float = 0.0
    _force_golden_window: Optional[bool] = None
    market_data_status: str = "REAL_TIME"
    market_data_type: int = 1
    is_connected: bool = False
    is_reconnecting: bool = False
    reconnect_attempts: int = 0
    reconnect_delay: float = 5.0
    status_message: str = "系統待命"

    def __init__(self, check_interval_sec: float = 2.0):
        self.interval = check_interval_sec
        self.strategy_version = os.getenv("STRATEGY_VERSION", "v12.1").lower()
        is_v13 = self.strategy_version.startswith("v13")
        self.latest_telemetry_mes: Dict[str, Any] = {}

        # V13.0 正式定版三引擎單倉實例 (S2 > S1 > S3-F 優先權強制切換 ＋ 5M 原價限價 ＋ 自動轉 ES)
        # V13 模式：只實例化 V13 MES 引擎；V11/V12.1 不實例化，MNQ 停用
        self.engine_v13_mes = None
        self.engine_v13_mnq = None
        if is_v13:
            try:
                self.engine_v13_mes = StrategyEngineV13(CONFIG_V13, symbol="MES") if StrategyEngineV13 and os.path.exists(CONFIG_V13) else None
            except Exception as e:
                logger.warning(f"初始化 V13.0 引擎警告: {e}")
                self.engine_v13_mes = None

        # V12.1 / V12.0 全天候雙系統高周轉正式定版引擎實例 (S1 箱體反轉 ＋ S2 恐慌極值反彈 ＋ 5M 原價限價 ＋ 自動轉 ES)
        try:
            engine_v12_cls = StrategyEngineV12_1 or StrategyEngineV12
            self.engine_v12_mes = engine_v12_cls(CONFIG_V12, symbol="MES") if (engine_v12_cls and os.path.exists(CONFIG_V12) and not is_v13) else None
            self.engine_v12_mnq = engine_v12_cls(CONFIG_V12, symbol="MNQ") if (engine_v12_cls and os.path.exists(CONFIG_V12) and not is_v13) else None
        except Exception as e:
            logger.warning(f"初始化 V12.1 引擎警告: {e}")
            self.engine_v12_mes = None
            self.engine_v12_mnq = None

        # V11.0 正式定版策略引擎實例 (高能真複利 ＋ 5M 原價限價微結構 ＋ 自動轉 ES)
        try:
            self.engine_v11_mes = StrategyEngineV11(CONFIG_V11, symbol="MES") if (StrategyEngineV11 and os.path.exists(CONFIG_V11) and not is_v13) else None
            self.engine_v11_mnq = StrategyEngineV11(CONFIG_V11, symbol="MNQ") if (StrategyEngineV11 and os.path.exists(CONFIG_V11) and not is_v13) else None
        except Exception as e:
            logger.warning(f"初始化 V11.0 引擎警告: {e}")
            self.engine_v11_mes = None
            self.engine_v11_mnq = None

        # 旗艦 V9.3 策略引擎實例 (MES 享有 60% 優先池，MNQ 享有 40% 防飢餓池)
        self.engine_v93_mes = StrategyEngineV93(CONFIG_V93, symbol="MES")
        self.engine_v93_mnq = StrategyEngineV93(CONFIG_V93, symbol="MNQ")
        # 向下相容別名，確保原有調用與 API 無縫銜接
        self.engine_v91_mes = self.engine_v93_mes
        self.engine_v91_mnq = self.engine_v93_mnq
        self.engine_v43 = self.engine_v93_mes
        self.engine_v50 = self.engine_v93_mnq
        self.ib: Optional[IB] = None
        self.client_id = 25
        self.account_id: str = ""
        self.currency: str = "HKD"
        self.usd_hkd_rate: float = 7.78
        self.is_connected = False

        # 連輸熔斷與避震冷卻控制
        self._consecutive_losses_today: int = 0
        self._daily_loss_circuit_until: float = 0.0
        self._daily_trading_halted: bool = False
        self._last_circuit_reset_day: str = ""
        self._last_shock_absorber_log_ts: Dict[str, float] = {}
        self._eod_squared_today: bool = False

        # 4H 宏觀趨勢濾網快取 (4H_LOCK: 15 分鐘動態更新)
        self.macro_cache_mes: Dict[str, Any] = {"ts": 0.0, "long": True, "short": False, "e20": 0.0, "e50": 0.0, "e200": 0.0, "c": 0.0}
        self.macro_cache_mnq: Dict[str, Any] = {"ts": 0.0, "long": True, "short": False, "e20": 0.0, "e50": 0.0, "e200": 0.0, "c": 0.0}

        # 多時間架構 (MTF): 1H Setup + 5m Precision Trigger
        self.enable_mtf: bool = os.getenv("ENABLE_MTF", "true").lower() in ("true", "1", "yes")
        self.armed_setup: Dict[str, Optional[Dict[str, Any]]] = {"MES": None, "MNQ": None}
        self._last_1h_cache_ts: Dict[str, float] = {}
        self._last_1h_eval_bar_ts: Dict[str, str] = {}

        # 控制開關
        self.trading_enabled_global = True
        self.trading_enabled_v43 = True
        self.trading_enabled_v50 = True

        # 合約對象與代號
        self.contract_mes: Optional[Any] = None
        self.symbol_mes: str = "MES (等待確認)"
        self.ticker_mes: Optional[Any] = None
        self.price_mes: float = 0.0
        self.bid_mes: float = 0.0
        self.ask_mes: float = 0.0

        self.contract_mnq: Optional[Any] = None
        self.symbol_mnq: str = "MNQ (等待確認)"
        self.ticker_mnq: Optional[Any] = None
        self.price_mnq: float = 0.0
        self.bid_mnq: float = 0.0
        self.ask_mnq: float = 0.0

        # V11.0 大標普 (ES) 合約對象 (滿 10 口 MES 自動換 1 口 ES 大合約)
        self.contract_es: Optional[Any] = None
        self.symbol_es: str = "ES (等待確認)"
        self.ticker_es: Optional[Any] = None
        self.price_es: float = 0.0

        # 即時帳戶資金數據（由 IBKR 實時同步）
        self.net_liquidation = 0.0
        self.cash_balance = 0.0
        self.available_funds = 0.0
        self.init_margin_req = 0.0
        self.realized_pnl = 0.0
        self.unrealized_pnl = 0.0
        self.realized_pnl_usd = 0.0
        self.realized_pnl_hkd = 0.0
        self.futures_pnl_usd = 0.0
        self.futures_pnl_hkd = 0.0

        # 資金池與真複利高點追蹤 (Drawdown Throttle)
        self.equity_usd_total = 0.0
        self.peak_equity_usd = 0.0
        self.pool_v43_usd = 0.0
        self.pool_v50_usd = 0.0

        self.last_bar_eval_v43: Optional[datetime] = None
        self.last_bar_eval_v50: Optional[datetime] = None
        self._last_eval_bar_ts: Dict[str, str] = {}
        self._last_eval_bucket: Dict[str, int] = {}
        self._last_protect_ts: Dict[str, float] = {}
        self._entry_order_first_seen: Dict[int, float] = {}
        self._last_hist_fail_ts: Dict[str, float] = {}
        self._hist_fail_streak: Dict[str, int] = {}
        self._last_macro_fail_ts: Dict[str, float] = {}
        self._last_162_log_ts: float = 0.0
        self._last_hmds_recovery_ts: float = 0.0
        self._last_scan_log_ts: Dict[str, float] = {}
        self._warned_uncancellable_ids: set = set()
        self._dead_order_ids: Set[int] = set()
        self._cancel_attempt_ts: Dict[int, float] = {}
        self._stop_breach_first_seen: Dict[str, float] = {}
        self._last_soft_stop_ts: Dict[str, float] = {}
        self._active_trade_meta: Dict[str, Dict[str, Any]] = {}
        self._v13_pending_preempt: Dict[str, Dict[str, Any]] = {}
        self._v13_preempt_cooldown_until: Dict[str, float] = {}
        self._v13_preempt_executing: bool = False
        self._last_sl_modify_ts: Dict[str, float] = {}
        # 訂單元數據與成交通報追蹤字典 (支援 Telegram 推播顯示開平倉、規則邏輯、出場原因與 HKD 損益)
        self._order_rules: Dict[int, str] = {}
        self._order_exit_reasons: Dict[int, str] = {}
        self._order_kinds: Dict[int, str] = {}  # "ENTRY" or "EXIT"
        self._notified_exec_ids: Set[str] = set()
        self.status_message = "正在初始化雙引擎交易調度器..."

        # 自動重連與斷線守護狀態
        self.is_reconnecting = False
        self.reconnect_attempts = 0
        self.last_reconnect_time = 0.0
        self.reconnect_delay = 5.0

        # 市場行情數據訂閱狀態 (1 = 實時 Type 1, 3 = 延遲 Type 3)
        self.market_data_type = 1
        self.market_data_status = "REAL_TIME"
        self._competing_session_ts: float = 0.0
        self._last_10197_log_ts: float = 0.0
        self._last_competing_notify_ts: float = 0.0
        self._competing_session_paused: bool = False
        self._last_competing_refresh_ts: float = 0.0
        self._competing_healthy_ticks: int = 0
        self._last_gateway_restart_ts: float = 0.0
        self._last_live_quote_sig: Optional[Tuple[float, float, float, float, float, float]] = None

        # 異常稽核與每日結算報告管理器
        self.incident_mgr = IncidentManager()
        self.ledger_mgr = TradeLedgerManager()
        self.report_scheduler = ReportScheduler()
        self.report_scheduler.start()
        self.last_snapshot_time = 0.0

    @property
    def active_engine_mes(self):
        if getattr(self, "strategy_version", "").startswith("v13") and getattr(self, "engine_v13_mes", None):
            return self.engine_v13_mes
        if getattr(self, "strategy_version", "").startswith("v12") and getattr(self, "engine_v12_mes", None):
            return self.engine_v12_mes
        if getattr(self, "strategy_version", "").startswith("v11") and getattr(self, "engine_v11_mes", None):
            return self.engine_v11_mes
        return getattr(self, "engine_v99_mes", None) or getattr(self, "engine_v93_mes", None)

    @property
    def active_engine_mnq(self):
        if getattr(self, "strategy_version", "").startswith("v13"):
            return None  # V13.0：MNQ 全面停用（全帳戶只行 MES/ES）
        if getattr(self, "strategy_version", "").startswith("v12") and getattr(self, "engine_v12_mnq", None):
            return self.engine_v12_mnq
        if getattr(self, "strategy_version", "").startswith("v11") and getattr(self, "engine_v11_mnq", None):
            return self.engine_v11_mnq
        return getattr(self, "engine_v99_mnq", None) or getattr(self, "engine_v93_mnq", None)

    def _handle_competing_session_detected(self, error_code: int, error_string: str):
        """處理 IBKR 搶線異常 (10197 或 162)：主動安全暫停策略開倉、更新狀態檔案並發送 Telegram 警報"""
        now_ts = time.time()
        self._competing_session_ts = now_ts
        self._competing_session_paused = True
        self._competing_healthy_ticks = 0
        self.market_data_status = "COMPETING_SESSION"

        # 1. 紀錄前次狀態並立即置為暫停
        was_enabled = bool(getattr(self, "trading_enabled_global", True))
        self.trading_enabled_global = False

        # 2. 持久化寫入 trade_control.json，使系統與儀表板徹底鎖定暫停
        try:
            ctrl = {}
            if os.path.exists(CONTROL_FILE):
                try:
                    with open(CONTROL_FILE, "r", encoding="utf-8") as f:
                        ctrl = json.load(f)
                except Exception:
                    ctrl = {}
            ctrl["trading_enabled"] = False
            ctrl["pause_reason"] = f"COMPETING_SESSION_{error_code}"
            ctrl["pause_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ctrl["pause_detail"] = f"偵測到其他裝置搶線 (代碼 {error_code}): {error_string}"
            with open(CONTROL_FILE, "w", encoding="utf-8") as fw:
                json.dump(ctrl, fw, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"寫入搶線暫停控制檔案異常: {e}")

        # 3. 記錄日誌與狀態訊息
        self.status_message = (
            f"🚨 系統已自動暫停：偵測到其他裝置搶線 (代碼 {error_code})！"
            "為防行情中斷已阻斷新開倉。其他裝置用完關閉後，系統將自動重啟連接並恢復交易！"
        )
        logger.critical(
            f"🚨 [搶線阻斷守護] 偵測到其他裝置登入搶線 (代碼 {error_code}: {error_string})！"
            "系統已自動將 trading_enabled 設置為 False 暫停開倉守護。"
        )

        # 立即刷新狀態檔案
        try:
            self.write_status_file()
        except Exception:
            pass

        # 4. 推播高優先級 Telegram 告警 (10 分鐘內不重複洗版)
        last_notify = getattr(self, "_last_competing_notify_ts", 0.0)
        if was_enabled or (now_ts - last_notify >= 600.0):
            self._last_competing_notify_ts = now_ts
            try:
                from telegram_notifier import notifier
                msg = (
                    f"🚨 <b>【交易安全守護：自動暫停交易】</b>\n\n"
                    f"⚠️ <b>偵測到其他裝置搶線登入！</b>\n"
                    f"• <b>錯誤代碼</b>: <code>{error_code}</code>\n"
                    f"• <b>原因說明</b>: 另一台裝置（如手機 IBKR Mobile、網頁 Client Portal 或其他 TWS）正在使用同一個帳號登入，導致本機連線或行情被搶佔。\n"
                    f"• <b>安全處置</b>: <b>系統已立即自動暫停所有新開倉！</b>（既有在場持倉與 IBKR 伺服器端原生止損單仍有效生效）\n\n"
                    f"👉 <b>全自動復原說明</b>：\n"
                    f"1. 當您於手機 App 或網頁版使用完畢並關閉後，系統將會<b>自動探測、重新連線並刷新報價流</b>。\n"
                    f"2. 報價與連線穩定後，將<b>自動解除暫停並推播通知</b>，無須手動重啟！"
                )
                notifier.send_message_async(msg)
            except Exception as te:
                logger.warning(f"發送搶線 Telegram 通知失敗: {te}")

    def check_and_recover_competing_session(self):
        """巡檢搶線狀態：當其他裝置使用完畢退出後，自動重啟連接、刷新行情訂閱並恢復自動交易"""
        # 1. 檢查是否處於搶線暫停狀態 (記憶體標記或持久化控制檔案)
        is_paused = getattr(self, "_competing_session_paused", False)
        if not is_paused:
            if os.path.exists(CONTROL_FILE):
                try:
                    with open(CONTROL_FILE, "r", encoding="utf-8") as f:
                        ctrl = json.load(f)
                    if str(ctrl.get("pause_reason", "")).startswith("COMPETING_SESSION_"):
                        is_paused = True
                        self._competing_session_paused = True
                except Exception:
                    pass

        if not is_paused:
            return

        now_ts = time.time()
        last_comp = float(getattr(self, "_competing_session_ts", 0.0) or 0.0)

        # 2. 定期 (每 15 秒) 主動向 IBKR 發送行情重新訂閱請求，探測其他裝置是否已釋放連線與報價
        last_refresh = float(getattr(self, "_last_competing_refresh_ts", 0.0) or 0.0)
        if now_ts - last_refresh >= 15.0:
            self._last_competing_refresh_ts = now_ts
            if self.ib and self.ib.isConnected():
                try:
                    logger.info("🔄 [搶線自癒探測] 正在發送行情重新訂閱請求，探測其他裝置是否已釋放連線與報價權限...")
                    self.ib.reqMarketDataType(1)
                    if self.contract_mes:
                        self.ticker_mes = self.ib.reqMktData(self.contract_mes, '', False, False)
                    if self.contract_mnq:
                        self.ticker_mnq = self.ib.reqMktData(self.contract_mnq, '', False, False)
                except Exception as e:
                    logger.warning(f"搶線自癒探測刷新行情異常: {e}")

        # 3. 檢查自上次搶線報錯後是否已冷卻足夠時間 (至少 20 秒，避免手機切換背景引起頻繁震盪)
        if last_comp > 0.0 and (now_ts - last_comp) < 20.0:
            return

        # 4. 檢查連線狀態
        if not (self.is_connected and self.ib and self.ib.isConnected()):
            return

        # 5. 檢查 MES 與 MNQ 實時報價是否已正常恢復
        mes_ok = False
        mnq_ok = False
        if self.ticker_mes and ((self.ticker_mes.last and self.ticker_mes.last > 0) or (self.ticker_mes.close and self.ticker_mes.close > 0) or (self.ticker_mes.bid and self.ticker_mes.bid > 0)):
            mes_ok = True
        if self.ticker_mnq and ((self.ticker_mnq.last and self.ticker_mnq.last > 0) or (self.ticker_mnq.close and self.ticker_mnq.close > 0) or (self.ticker_mnq.bid and self.ticker_mnq.bid > 0)):
            mnq_ok = True

        if mes_ok and mnq_ok and self.market_data_status != "COMPETING_SESSION":
            self._competing_healthy_ticks = getattr(self, "_competing_healthy_ticks", 0) + 1
        else:
            self._competing_healthy_ticks = 0

        # 6. 連續 3 次輪詢 (約 6 秒) 確認報價數據流持續健康且無任何 10197/162 錯誤 -> 執行自動恢復！
        if self._competing_healthy_ticks >= 3:
            self._competing_session_paused = False
            self._competing_session_ts = 0.0
            self._competing_healthy_ticks = 0
            self.market_data_status = "REAL_TIME"
            self.trading_enabled_global = True

            # 更新持久化控制檔案
            ctrl = {}
            if os.path.exists(CONTROL_FILE):
                try:
                    with open(CONTROL_FILE, "r", encoding="utf-8") as f:
                        ctrl = json.load(f)
                except Exception:
                    ctrl = {}
            ctrl["trading_enabled"] = True
            ctrl["pause_reason"] = None
            ctrl["resumed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ctrl["resume_note"] = "其他裝置已離線，實時報價流穩定重啟，系統已自動重啟連接並恢復交易"
            try:
                with open(CONTROL_FILE, "w", encoding="utf-8") as fw:
                    json.dump(ctrl, fw, indent=2, ensure_ascii=False)
            except Exception as e:
                logger.warning(f"更新自動恢復控制檔案異常: {e}")

            self.status_message = "🟢 其他裝置已結束使用，實時行情與連線已自動重啟，交易守護已全面恢復！"
            logger.info("🟢 [搶線自癒完成] 偵測到其他裝置已退出，報價數據流已穩定恢復，系統已自動重啟連接並恢復雙策略交易！")
            try:
                self.write_status_file()
            except Exception:
                pass

            # 推播 Telegram 恢復通知
            try:
                from telegram_notifier import notifier
                msg = (
                    f"🟢 <b>【AutoTrade 守護已自動重啟連接】</b>\n\n"
                    f"✅ <b>偵測到其他裝置已結束使用！</b>\n"
                    f"• <b>連線狀態</b>: IB Gateway 已正常連通 (Port: 4002)\n"
                    f"• <b>市場報價</b>: MES 與 MNQ 實時報價流已穩定恢復\n"
                    f"• <b>交易狀態</b>: <b>已自動解除暫停，雙策略交易守護已全面恢復運作！</b>"
                )
                notifier.send_message_async(msg)
            except Exception as te:
                logger.warning(f"發送自動恢復 Telegram 通知失敗: {te}")

    def on_disconnected(self):
        """IBKR 連線中斷回呼（如被另一裝置登入踢出、Gateway 重啟或網絡斷線）"""
        was_connected = self.is_connected
        self.is_connected = False
        self.is_reconnecting = True
        self.status_message = "⚠️ 與 IBKR 連線中斷（可能因另一裝置登入踢出或網絡中斷），啟動自動重連守護..."
        logger.warning(self.status_message)
        if was_connected:
            self.incident_mgr.record_incident(
                severity="WARNING",
                category="CONNECTION",
                code=1100,
                message="與 IB Gateway 連線中斷 (可能因另一裝置登入被踢出、或網絡波動)，守護引擎已進入自動重連模式",
                source="DUAL_ENGINE"
            )

    def on_ibkr_error(self, req_id: int, error_code: int, error_string: str, contract: Any = None):
        """IBKR API 異常回呼鉤子"""
        self.incident_mgr.handle_ibkr_error_event(req_id, error_code, error_string, contract)
        # 捕獲斷線或踢出類型的關鍵錯誤代碼
        if error_code in (1100, 2110, 504):
            self.is_connected = False
            self.is_reconnecting = True
            self.status_message = f"⚠️ 收到 IBKR 斷線代碼 {error_code}: {error_string}，自動重連守護啟動中..."
            logger.warning(self.status_message)
        elif error_code in (1101, 1102):
            logger.info(f"🟢 收到 IBKR 恢復代碼 {error_code}: {error_string}，立即執行帳戶同步與持倉止損對帳補單...")
            self.is_connected = True
            self.is_reconnecting = False
            self.status_message = f"🟢 雙策略守護運行中 (帳戶: {self.account_id} | MES 60% + MNQ 40%)"
            try:
                self.sync_account_and_market()
                self.ensure_position_protection()
            except Exception as se:
                logger.warning(f"重連後對帳補單異常: {se}")
        elif error_code in (354, 10168):
            # 請求 Type 1 但目前工作階段尚未載入實時行情權限，自動降級至 Type 3 延遲行情避免無報價卡死
            logger.warning(f"⚠️ 收到 IBKR 代碼 {error_code} (實時報價尚未在當前工作階段生效)，自動切換至 Type 3 延遲行情守護模式。請重新登入/重啟 IB Gateway 載入最新 CME 實時權限。")
            self.market_data_type = 3
            self.market_data_status = "DELAYED"
            try:
                if self.ib and self.ib.isConnected():
                    self.ib.reqMarketDataType(3)
                    if self.contract_mes:
                        self.ticker_mes = self.ib.reqMktData(self.contract_mes, '', False, False)
                    if self.contract_mnq:
                        self.ticker_mnq = self.ib.reqMktData(self.contract_mnq, '', False, False)
            except Exception:
                pass
        elif error_code == 10167:
            self.market_data_type = 3
            self.market_data_status = "DELAYED"
        elif error_code == 10197 or "competing live session" in error_string.lower():
            # 行情被其他裝置搶佔，觸發自動暫停交易與警報
            self._handle_competing_session_detected(error_code, error_string)
        elif error_code == 162 and any(k in error_string.lower() for k in ("different ip address", "competing live session", "competing")):
            # 連線 IP 衝突或搶線，觸發自動暫停交易與警報
            self._handle_competing_session_detected(error_code, error_string)
        elif error_code in (10147, 10148, 135, 136):
            # 撤銷幽靈單自癒：經紀商確認 OrderId 已不存在/已撤銷/已終止
            # 自動標記為死單並更新本地狀態，徹底根除 30 秒重複撤銷與洗版死循環
            target_oid = int(req_id or 0)
            if not hasattr(self, "_dead_order_ids"):
                self._dead_order_ids = set()
            found_ids = set()
            if target_oid > 0:
                found_ids.add(target_oid)
            try:
                import re
                m = re.search(r"OrderId\s+(\d+)", error_string, re.IGNORECASE)
                if m:
                    parsed_id = int(m.group(1))
                    if parsed_id > 0:
                        found_ids.add(parsed_id)
            except Exception:
                pass

            for dead_id in found_ids:
                self._dead_order_ids.add(dead_id)
                self._cancel_attempt_ts[dead_id] = time.time() + 86400.0  # 凍結後續重試

            if self.ib and found_ids:
                try:
                    for t in self.ib.trades():
                        t_oid = int(getattr(t.order, "orderId", 0) or 0)
                        if t_oid in found_ids:
                            if hasattr(t, "orderStatus") and t.orderStatus:
                                t.orderStatus.status = "Cancelled"
                except Exception:
                    pass
            logger.info(f"👻 [幽靈掛單終結] IDs={found_ids} 經紀商已不存在此單 ({error_string})，已自動自活躍掛單快取中排除。")

    @staticmethod
    def _safe_float(val: Any, default: float = 0.0, decimals: int = 2) -> float:
        """安全解析 IBKR 數值，過濾 None、NaN 與 UNSET_DOUBLE 等異常佔位值"""
        try:
            v = float(val)
            if math.isnan(v) or math.isinf(v) or abs(v) > 1e100:
                return default
            return round(v, decimals)
        except (TypeError, ValueError):
            return default

    def on_exec_details(self, trade: Any, fill: Any):
        """官方即時成交流水回呼鉤子 (升級版：支援開平倉標記、規則邏輯、出場原因與雙幣損益)"""
        try:
            sym = getattr(fill.contract, "symbol", "")
            strat = "v9.3" if sym in ("MES", "MNQ") else "UNKNOWN"
            report = getattr(fill, "commissionReport", None)
            comm = self._safe_float(getattr(report, "commission", 0.0)) if report else 0.0
            pnl = self._safe_float(getattr(report, "realizedPNL", 0.0)) if report else 0.0
            exec_id = getattr(fill.execution, "execId", "")
            order_id = int(getattr(fill.execution, "orderId", 0) or 0)
            order_ref = str(getattr(fill.execution, "orderRef", "") or "")
            side = getattr(fill.execution, "side", "")
            shares = float(getattr(fill.execution, "shares", 0.0) or 0.0)
            price = float(getattr(fill.execution, "price", 0.0) or 0.0)

            self.ledger_mgr.record_execution(
                exec_id=exec_id,
                time_val=fill.execution.time,
                symbol=sym,
                side=side,
                shares=shares,
                price=price,
                realized_pnl=pnl,
                commission=comm,
                strategy=strat,
                account_id=self.account_id,
                order_id=order_id,
                client_id=fill.execution.clientId,
                order_ref=order_ref
            )

            # 方案 C：自動發送 Telegram 專業成交通知
            if exec_id and hasattr(self, "_notified_exec_ids") and exec_id in self._notified_exec_ids:
                return

            try:
                from telegram_notifier import notifier

                # 1. 判斷開倉 vs 平倉
                is_closing = False
                order_kind = self._order_kinds.get(order_id) if hasattr(self, "_order_kinds") else None
                if order_kind == "ENTRY":
                    is_closing = False
                elif order_kind == "EXIT":
                    is_closing = True
                elif "_ENTRY_" in order_ref:
                    is_closing = False
                elif any(k in order_ref for k in ["_SL_", "_TP_", "GUARD_", "SOFT_STOP", "MANUAL", "FLAT"]):
                    is_closing = True
                elif pnl != 0.0:
                    is_closing = True
                else:
                    meta = self._active_trade_meta.get(sym, {}) if hasattr(self, "_active_trade_meta") else {}
                    pos_dir = meta.get("direction")
                    if pos_dir == "LONG" and side == "SLD":
                        is_closing = True
                    elif pos_dir == "SHORT" and side == "BOT":
                        is_closing = True
                    else:
                        is_closing = False

                # 2. 開倉邏輯
                entry_rule = ""
                if hasattr(self, "_order_rules"):
                    entry_rule = self._order_rules.get(order_id, "")
                if not entry_rule and hasattr(self, "_active_trade_meta"):
                    entry_rule = self._active_trade_meta.get(sym, {}).get("rule_desc", "")
                if not entry_rule:
                    if sym == "MNQ":
                        entry_rule = "規則 2：箱體邊界反彈 (頂1口)"
                    elif side == "SLD" and not is_closing:
                        entry_rule = "規則 3：假突破反轉 (頂1口)"
                    else:
                        entry_rule = "規則 1：順勢波 3 回踩"

                # 3. 出場原因
                exit_reason = ""
                if is_closing:
                    if hasattr(self, "_order_exit_reasons"):
                        exit_reason = self._order_exit_reasons.get(order_id, "")
                    if not exit_reason:
                        if "_TP1" in order_ref:
                            exit_reason = "🎯 第一止盈 (TP1 1.55R)"
                        elif "_TP2" in order_ref:
                            exit_reason = "🎯 第二止盈 (TP2 3.10R)"
                        elif "RUNNER" in order_ref:
                            exit_reason = "🚀 趨勢奔馳 (Runner 5.50R)"
                        elif "_SL" in order_ref:
                            meta = self._active_trade_meta.get(sym, {}) if hasattr(self, "_active_trade_meta") else {}
                            if meta.get("trailing_active"):
                                exit_reason = "⚡ 追蹤止盈 (Trailing Stop)"
                            elif meta.get("be_active"):
                                exit_reason = "🛡️ 保本平倉 (Breakeven)"
                            else:
                                exit_reason = "🛑 原生止損 (Stop Loss)"
                        elif any(k in order_ref for k in ["SOFT_STOP", "7007", "GUARD"]):
                            exit_reason = "🚨 軟體防穿倉 (Soft Stop 7007)"
                        elif any(k in order_ref for k in ["MANUAL", "FLAT"]):
                            exit_reason = "✋ 手動緊急平倉 (Manual Flat)"
                        elif pnl > 0.0:
                            exit_reason = "🎯 策略目標止盈 (Take Profit)"
                        elif pnl < 0.0:
                            exit_reason = "🛑 原生止損 (Stop Loss)"
                        else:
                            exit_reason = "🛡️ 保本平倉 (Breakeven)"

                # 4. 動作描述
                if not is_closing:
                    action_text = "🟢 買入開倉 (好倉 / LONG)" if side == "BOT" else "🔴 沽出開倉 (淡倉 / SHORT)"
                else:
                    action_text = "買入平倉 (平淡倉 / BUY TO COVER)" if side == "BOT" else "沽出平倉 (平好倉 / SELL CLOSE)"

                # 5. 實現損益 (USD + HKD)
                fx_rate = float(getattr(self, "usd_hkd_rate", 7.78) or 7.78)
                pnl_val = None
                pnl_hkd_val = None

                if is_closing:
                    if pnl != 0.0:
                        pnl_val = pnl
                    else:
                        meta = self._active_trade_meta.get(sym, {}) if hasattr(self, "_active_trade_meta") else {}
                        entry_p = float(meta.get("entry") or 0.0)
                        pos_dir = meta.get("direction", "LONG" if side == "SLD" else "SHORT")
                        multiplier = 5.0 if sym == "MES" else 2.0
                        if entry_p > 0:
                            if pos_dir == "LONG" or side == "SLD":
                                calc_pnl = (price - entry_p) * multiplier * shares
                            else:
                                calc_pnl = (entry_p - price) * multiplier * shares
                            pnl_val = round(calc_pnl, 2)
                        else:
                            pnl_val = 0.0
                    pnl_hkd_val = round(pnl_val * fx_rate, 2)

                    # 連輸風控計數與熔斷監控 (5 秒防抖避免多梯次同單重複計次)
                    now_exec_ts = time.time()
                    if pnl_val < -0.01:
                        last_loss_ts = getattr(self, "_last_loss_event_ts", 0.0)
                        if (now_exec_ts - last_loss_ts) > 5.0:
                            self._last_loss_event_ts = now_exec_ts
                            self._consecutive_losses_today = getattr(self, "_consecutive_losses_today", 0) + 1
                            logger.warning(
                                f"⚠️ [連輸風控計數] 今日連續虧損: {self._consecutive_losses_today} 回合 (本次結算: USD ${pnl_val:.2f})"
                            )
                            if self._consecutive_losses_today >= 5:
                                circuit_msg = f"⚠️ [連輸5次風控 5002] 今日連續虧損達到 {self._consecutive_losses_today} 回合，已取消全面停開，改為後續開倉強制限制為 1 張！"
                                logger.warning(circuit_msg)
                                self.incident_mgr.record_incident(
                                    severity="WARNING",
                                    category="RISK",
                                    code=5002,
                                    message=circuit_msg,
                                    details={"consecutive_losses": self._consecutive_losses_today, "last_pnl": pnl_val, "action": "LIMIT_1_CONTRACT"},
                                    source="CONSECUTIVE_LOSS_GUARD"
                                )
                            elif self._consecutive_losses_today >= 3:
                                circuit_msg = f"⚠️ [連輸3次風控 5001] 今日連續虧損達到 {self._consecutive_losses_today} 回合，已取消冷卻停開，改為後續開倉注碼強制減半！"
                                logger.warning(circuit_msg)
                                self.incident_mgr.record_incident(
                                    severity="WARNING",
                                    category="RISK",
                                    code=5001,
                                    message=circuit_msg,
                                    details={"consecutive_losses": self._consecutive_losses_today, "last_pnl": pnl_val, "action": "HALVE_POSITION_SIZE"},
                                    source="CONSECUTIVE_LOSS_GUARD"
                                )
                    elif pnl_val > 0.01:
                        if getattr(self, "_consecutive_losses_today", 0) > 0:
                            logger.info(f"🟢 [連輸歸零/止盈重算] 獲利平倉 (+USD ${pnl_val:.2f})，今日連續虧損計數重設為 0，恢復常規注碼")
                            self._consecutive_losses_today = 0
                            self._daily_loss_circuit_until = 0.0

                # 6. 開倉保護目標
                tp_target = None
                sl_target = None
                if not is_closing and hasattr(self, "_active_trade_meta"):
                    meta = self._active_trade_meta.get(sym, {})
                    tp_target = meta.get("tp1") or meta.get("tp2")
                    sl_target = meta.get("init_sl")

                notifier.notify_trade(
                    strategy=f"V9.3 旗艦雙引擎 ({sym})",
                    symbol=sym,
                    contract=getattr(fill.contract, "localSymbol", sym),
                    action=action_text,
                    quantity=shares,
                    price=price,
                    order_type="FILLED",
                    tp_price=tp_target,
                    sl_price=sl_target,
                    pnl=pnl_val,
                    pnl_hkd=pnl_hkd_val,
                    commission=comm if comm > 0 else None,
                    is_closing=is_closing,
                    entry_rule=entry_rule,
                    exit_reason=exit_reason,
                    fx_rate=fx_rate
                )

                if exec_id and hasattr(self, "_notified_exec_ids"):
                    self._notified_exec_ids.add(exec_id)

            except Exception as te:
                logger.warning(f"Telegram 成交通報發送異常: {te}")
        except Exception as e:
            logger.error(f"處理成交流水回呼異常: {e}")

    def on_commission_report(self, trade: Any, fill: Any, report: Any):
        """官方佣金與平倉損益更新回呼鉤子"""
        try:
            self.ledger_mgr.update_commission_pnl(
                exec_id=report.execId,
                commission=self._safe_float(getattr(report, "commission", 0.0)),
                realized_pnl=self._safe_float(getattr(report, "realizedPNL", 0.0))
            )
        except Exception as e:
            logger.error(f"處理佣金報告異常: {e}")

    def _sync_historical_fills(self):
        """連線成功後補全今日所有歷史成交流水"""
        try:
            if not self.ib:
                return
            fills = self.ib.fills()
            for f in fills:
                sym = getattr(f.contract, "symbol", "")
                strat = "v9.1" if sym in ("MES", "MNQ") else "UNKNOWN"
                report = getattr(f, "commissionReport", None)
                comm = self._safe_float(getattr(report, "commission", 0.0)) if report else 0.0
                pnl = self._safe_float(getattr(report, "realizedPNL", 0.0)) if report else 0.0
                self.ledger_mgr.record_execution(
                    exec_id=f.execution.execId,
                    time_val=f.execution.time,
                    symbol=sym,
                    side=f.execution.side,
                    shares=f.execution.shares,
                    price=f.execution.price,
                    realized_pnl=pnl,
                    commission=comm,
                    strategy=strat,
                    account_id=self.account_id,
                    order_id=f.execution.orderId,
                    client_id=f.execution.clientId,
                    order_ref=getattr(f.execution, "orderRef", "")
                )
        except Exception as e:
            logger.warning(f"同步歷史成交流水異常: {e}")

    def try_connect(self) -> bool:
        """嘗試連線至 IB Gateway (4002) 或 TWS (7497)，支援動態 ClientId 避讓與斷線自動再連線"""
        if not IB_ASYNC_AVAILABLE:
            self.status_message = "環境缺少 ib_async 套件，請於虛擬環境中安裝。"
            logger.error(self.status_message)
            return False

        if self.ib and self.ib.isConnected():
            self.is_connected = True
            self.is_reconnecting = False
            self.status_message = f"🟢 雙策略守護運行中 (帳戶: {self.account_id} | MES 60% + MNQ 40%)"
            return True

        # 若之前有殘留的連線實例，先清理監聽器並強制斷開
        if self.ib:
            try:
                self.ib.disconnectedEvent.clear()
                self.ib.errorEvent.clear()
                self.ib.execDetailsEvent.clear()
                self.ib.commissionReportEvent.clear()
                self.ib.disconnect()
            except Exception:
                pass
            self.ib = None

        # 主端口 4004 經容器內 socat 轉發至 Gateway 本地 4002（Gateway 只信任本機連線，直連 4002 會被即斷）
        ports_to_try = [4004, 7497]
        # 動態 ClientId 列表：優先嘗試常用 ClientId，發生衝突時自動輪替避讓
        client_ids_to_try = [25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35]

        for port in ports_to_try:
            for cid in client_ids_to_try:
                try:
                    ib = IB()
                    # 掛載即時異常、成交流水與斷線監聽器
                    ib.errorEvent += self.on_ibkr_error
                    ib.execDetailsEvent += self.on_exec_details
                    ib.commissionReportEvent += self.on_commission_report
                    ib.disconnectedEvent += self.on_disconnected

                    ib.connect("127.0.0.1", port, clientId=cid, timeout=15)
                    
                    accounts = ib.managedAccounts()
                    if not accounts:
                        ib.disconnect()
                        continue

                    # 嚴格安全校驗：僅限 Paper Trading 帳戶 (DU / DF 開頭)
                    is_paper = any(acc.startswith(('DU', 'DF')) for acc in accounts)
                    if not is_paper:
                        logger.critical(f"[安全攔截] 帳號 {accounts} 非 Paper 模擬帳號！立即中斷連線。")
                        ib.disconnect()
                        self.status_message = f"安全警報：帳戶 {accounts[0]} 非 DU/DF 模擬帳號，已自動拒絕連線。"
                        self.incident_mgr.record_incident(
                            severity="CRITICAL",
                            category="SECURITY",
                            code=9001,
                            message=f"安全攔截：偵測到實盤帳號 {accounts}，非 DU/DF 模擬盤！拒絕連線。",
                            source="DUAL_ENGINE"
                        )
                        return False

                    self.ib = ib
                    self.client_id = cid
                    self.account_id = accounts[0]
                    self.is_connected = True
                    self.is_reconnecting = False
                    self.reconnect_attempts = 0
                    self.reconnect_delay = 5.0
                    logger.info(f"[✓] 雙引擎成功連線 IBKR 模擬帳戶: {self.account_id} (Port: {port}, ClientId: {cid})")
                    self.incident_mgr.record_incident(
                        severity="INFO",
                        category="CONNECTION",
                        code=0,
                        message=f"雙引擎成功連線 IBKR 模擬帳戶: {self.account_id} (Port: {port}, ClientId: {cid})",
                        source="DUAL_ENGINE"
                    )

                    # 訂閱官方即時每日損益 (PnL) 與全帳戶跨 ClientId 掛單同步
                    try:
                        self.ib.reqPnL(self.account_id, "")
                    except Exception:
                        pass
                    try:
                        self.ib.reqAllOpenOrders()
                        self.ib.sleep(0.5)
                    except Exception:
                        pass
                    # 同步鎖定雙主力合約：MES 與 MNQ
                    self._qualify_dual_contracts()
                    # 立即拉取一次帳戶資金與行情
                    self.sync_account_and_market()
                    # 同步歷史成交分錄
                    self._sync_historical_fills()

                    self.status_message = f"V9.1 旗艦雙策略已就緒！帳戶: {self.account_id} | MES: {self.symbol_mes} (60%) | MNQ: {self.symbol_mnq} (40%)"
                    return True

                except Exception as e:
                    err_msg = str(e)
                    if "already in use" in err_msg or "326" in err_msg:
                        self.incident_mgr.record_incident(
                            severity="WARNING",
                            category="CONNECTION",
                            code=326,
                            message=f"Port {port} ClientId {cid} 已被佔用，自動嘗試遞增 ClientId 避讓",
                            source="DUAL_ENGINE"
                        )
                        continue
                    if "ConnectionRefused" in err_msg or "Connect call failed" in err_msg:
                        # 7497 為 TWS 實盤後備端口，純模擬盤設定下預期關閉，不發警告免洗版
                        if port == 4002:
                            self.incident_mgr.record_incident(
                                severity="WARNING",
                                category="CONNECTION",
                                code=61,
                                message=f"無法連線 Port {port} (Connection Refused)，請確認 IB Gateway 端口已開啟",
                                source="DUAL_ENGINE"
                            )
                        break
                    pass

        self.is_connected = False
        retry_tip = f" (已重試 {self.reconnect_attempts} 次，將於 {int(self.reconnect_delay)} 秒後再次重試)" if self.reconnect_attempts > 0 else ""
        self.status_message = f"⚠️ 尚未連線至 IB Gateway / TWS{retry_tip}。若另一裝置正在登入，系統將持續自動守護重連。"

        # 若連續重試多次 (>= 6 次) 仍無法連線，且處於搶線或 Gateway 假死狀態，嘗試自動重啟 Docker Gateway 容器
        now_gw = time.time()
        last_gw_restart = float(getattr(self, "_last_gateway_restart_ts", 0.0) or 0.0)
        if self.reconnect_attempts >= 6 and (now_gw - last_gw_restart >= 300.0):
            if sys.platform.startswith("linux"):
                self._last_gateway_restart_ts = now_gw
                logger.warning("⚠️ [Gateway 容器自癒] 連續重連多次失敗，正在嘗試自動重啟 IB Gateway 容器以修復連線死鎖...")
                try:
                    subprocess.run(["docker", "restart", "ibgateway"], check=False, timeout=30)
                    time.sleep(10)
                except Exception as de:
                    logger.warning(f"自動重啟 Docker Gateway 異常: {de}")

        return False

    def _qualify_dual_contracts(self):
        """鎖定 CME MES 與 CME MNQ 當季主力合約"""
        if not self.ib or not self.ib.isConnected():
            return

        # 優先請求實時市場行情 (Type 1 實時串流；若無訂閱或工作階段未重啟則由 error 10168 自動回退 Type 3 延遲行情)
        try:
            self.ib.reqMarketDataType(1)
            self.market_data_type = 1
            self.market_data_status = "REAL_TIME"
        except Exception:
            pass

        # 1. 鎖定 CME MES 主力合約 (完全參數已鎖定，無須經過 sec-def farm 網絡查詢)
        try:
            self.contract_mes = Future(
                conId=815824257,
                symbol="MES",
                lastTradeDateOrContractMonth="20261218",
                multiplier="5",
                exchange="CME",
                currency="USD",
                localSymbol="MESZ6",
                tradingClass="MES"
            )
            self.symbol_mes = self.contract_mes.localSymbol or "MESZ6"
            logger.info(f"[✓] 成功鎖定 V9.1 MES 標的: CME {self.symbol_mes} (ConId: {self.contract_mes.conId})")
            try:
                self.ticker_mes = self.ib.reqMktData(self.contract_mes, '', False, False)
            except Exception as me:
                logger.warning(f"訂閱 MES 行情報價警告: {me}")
        except Exception as e:
            logger.error(f"[!] 鎖定 MES 合約異常: {e}")

        # 2. 鎖定 CME MNQ 主力合約 (完全參數已鎖定，無須經過 sec-def farm 網絡查詢)
        try:
            self.contract_mnq = Future(
                conId=815824267,
                symbol="MNQ",
                lastTradeDateOrContractMonth="20261218",
                multiplier="2",
                exchange="CME",
                currency="USD",
                localSymbol="MNQZ6",
                tradingClass="MNQ"
            )
            self.symbol_mnq = self.contract_mnq.localSymbol or "MNQZ6"
            logger.info(f"[✓] 成功鎖定 V9.1 MNQ 標的: CME {self.symbol_mnq} (ConId: {self.contract_mnq.conId})")
            try:
                self.ticker_mnq = self.ib.reqMktData(self.contract_mnq, '', False, False)
            except Exception as me:
                logger.warning(f"訂閱 MNQ 行情報價警告: {me}")
        except Exception as e:
            logger.error(f"[!] 鎖定 MNQ 合約異常: {e}")

        # 3. 鎖定 CME ES 大標普合約 (V11.0 滿 10 口 MES 自動換 1 口 ES 大合約)
        try:
            self.contract_es = Future(
                conId=515416632,
                symbol="ES",
                lastTradeDateOrContractMonth="20261218",
                multiplier="50",
                exchange="CME",
                currency="USD",
                localSymbol="ESZ6",
                tradingClass="ES"
            )
            self.symbol_es = self.contract_es.localSymbol or "ESZ6"
            logger.info(f"[✓] 成功鎖定 V11.0 ES 標的: CME {self.symbol_es} (ConId: {self.contract_es.conId})")
            try:
                self.ticker_es = self.ib.reqMktData(self.contract_es, '', False, False)
            except Exception as me:
                logger.warning(f"訂閱 ES 行情報價警告: {me}")
        except Exception as e:
            logger.error(f"[!] 鎖定 ES 合約異常: {e}")

        self.ib.sleep(1.0)

    def sync_account_and_market(self):
        """實時同步 IBKR 全球資金、保證金與雙合約報價"""
        if not self.ib or not self.ib.isConnected():
            return

        # 1. 資金總覽 (優先使用已訂閱的 accountValues 避免 Error 322)
        try:
            summary = self.ib.accountValues(self.account_id)
            if not summary:
                summary = self.ib.accountSummary()
            for item in summary:
                if item.tag == "NetLiquidation":
                    self.net_liquidation = float(item.value)
                    self.currency = item.currency or "HKD"
                elif item.tag == "TotalCashValue":
                    self.cash_balance = float(item.value)
                elif item.tag == "AvailableFunds":
                    self.available_funds = float(item.value)
                elif item.tag == "InitMarginReq":
                    self.init_margin_req = float(item.value)
                elif item.tag == "$LEDGER-RealizedPnL":
                    curr = getattr(item, "currency", "")
                    try:
                        val = float(item.value)
                        if curr == "USD":
                            self.realized_pnl_usd = val
                        elif curr in ("BASE", "HKD"):
                            self.realized_pnl_hkd = val
                    except (ValueError, TypeError):
                        pass
                elif item.tag == "RealizedPnL":
                    curr = getattr(item, "currency", "")
                    try:
                        val = float(item.value)
                        if val != 0.0:
                            if curr == "USD" and self.realized_pnl_usd == 0.0:
                                self.realized_pnl_usd = val
                            elif curr in ("BASE", "HKD") and self.realized_pnl_hkd == 0.0:
                                self.realized_pnl_hkd = val
                    except (ValueError, TypeError):
                        pass
                elif item.tag == "$LEDGER-FuturesPNL":
                    curr = getattr(item, "currency", "")
                    try:
                        val = float(item.value)
                        if curr == "USD":
                            self.futures_pnl_usd = val
                        elif curr in ("BASE", "HKD"):
                            self.futures_pnl_hkd = val
                    except (ValueError, TypeError):
                        pass
                elif item.tag == "FuturesPNL":
                    curr = getattr(item, "currency", "")
                    try:
                        val = float(item.value)
                        if val != 0.0:
                            if curr == "USD" and self.futures_pnl_usd == 0.0:
                                self.futures_pnl_usd = val
                            elif curr in ("BASE", "HKD") and self.futures_pnl_hkd == 0.0:
                                self.futures_pnl_hkd = val
                    except (ValueError, TypeError):
                        pass
                elif item.tag == "UnrealizedPnL":
                    try:
                        self.unrealized_pnl = float(item.value)
                    except (ValueError, TypeError):
                        pass
                elif item.tag in ("$LEDGER-ExchangeRate", "ExchangeRate") and getattr(item, "currency", "") == "USD":
                    try:
                        fx = float(item.value)
                        if 6.5 <= fx <= 9.0:
                            self.usd_hkd_rate = round(fx, 4)
                    except (TypeError, ValueError):
                        pass

            # 跨幣種損益補齊 (若其中一方未設定則依即時匯率換算)
            if self.realized_pnl_hkd != 0.0 and self.realized_pnl_usd == 0.0:
                self.realized_pnl_usd = round(self.realized_pnl_hkd / self.usd_hkd_rate, 2)
            elif self.realized_pnl_usd != 0.0 and self.realized_pnl_hkd == 0.0:
                self.realized_pnl_hkd = round(self.realized_pnl_usd * self.usd_hkd_rate, 2)

            if self.futures_pnl_hkd != 0.0 and self.futures_pnl_usd == 0.0:
                self.futures_pnl_usd = round(self.futures_pnl_hkd / self.usd_hkd_rate, 2)
            elif self.futures_pnl_usd != 0.0 and self.futures_pnl_hkd == 0.0:
                self.futures_pnl_hkd = round(self.futures_pnl_usd * self.usd_hkd_rate, 2)

            if self.currency == "HKD" and self.realized_pnl_hkd != 0.0:
                self.realized_pnl = self.realized_pnl_hkd
            elif self.currency == "USD" and self.realized_pnl_usd != 0.0:
                self.realized_pnl = self.realized_pnl_usd

            # 從官方 reqPnL() 訂閱更新即時每日已實現與未實現損益
            try:
                pnl_list = self.ib.pnl()
                if pnl_list:
                    pnl_obj = pnl_list[-1]
                    u_val = getattr(pnl_obj, "unrealizedPnL", None)
                    r_val = getattr(pnl_obj, "realizedPnL", None)
                    if u_val is not None and not math.isnan(u_val) and abs(u_val) < 1e12:
                        self.unrealized_pnl = round(float(u_val), 2)
                    if r_val is not None and not math.isnan(r_val) and abs(r_val) < 1e12:
                        self.realized_pnl = round(float(r_val), 2)
            except Exception:
                pass

            # 計算美金淨值與 6:4 資金池（僅於淨值已同步 > 0 時啟用，避免啟動瞬間誤用假設淨值）
            usd_rate = self.usd_hkd_rate if self.currency == "HKD" else 1.0
            if self.net_liquidation > 0:
                self.equity_usd_total = self.net_liquidation / usd_rate
                if self.equity_usd_total > getattr(self, "peak_equity_usd", 0.0):
                    self.peak_equity_usd = self.equity_usd_total
                is_single_pool = getattr(self, "strategy_version", "").startswith(("v11", "v12", "v13"))
                if is_single_pool:
                    self.pool_v43_usd = self.equity_usd_total
                    self.pool_v50_usd = 0.0
                else:
                    self.pool_v43_usd = self.equity_usd_total * 0.60
                    self.pool_v50_usd = self.equity_usd_total * 0.40
            else:
                self.equity_usd_total = 0.0
                self.pool_v43_usd = 0.0
                self.pool_v50_usd = 0.0

            # 每 60 秒記錄一次官方淨值歷史快照
            now_ts = time.time()
            if hasattr(self, "ledger_mgr") and now_ts - getattr(self, "last_snapshot_time", 0.0) >= 60.0:
                self.last_snapshot_time = now_ts
                self.ledger_mgr.record_equity_snapshot({
                    "equity": self.net_liquidation,
                    "cash_balance": self.cash_balance,
                    "available_funds": self.available_funds,
                    "margin_requirement": self.init_margin_req,
                    "realized_pnl": self.realized_pnl,
                    "unrealized_pnl": self.unrealized_pnl,
                    "currency": self.currency
                })

        except Exception as e:
            logger.warning(f"同步資金異常: {e}")

        # 2. MES 最新市價
        if getattr(self, "ticker_mes", None):
            p = self.ticker_mes.marketPrice()
            if p and not math.isnan(p) and p > 0:
                self.price_mes = round(float(p), 2)
            elif self.ticker_mes.last and not math.isnan(self.ticker_mes.last) and self.ticker_mes.last > 0:
                self.price_mes = round(float(self.ticker_mes.last), 2)
            elif self.ticker_mes.close and not math.isnan(self.ticker_mes.close) and self.ticker_mes.close > 0:
                self.price_mes = round(float(self.ticker_mes.close), 2)

            if self.ticker_mes.bid and not math.isnan(self.ticker_mes.bid):
                self.bid_mes = round(float(self.ticker_mes.bid), 2)
            if self.ticker_mes.ask and not math.isnan(self.ticker_mes.ask):
                self.ask_mes = round(float(self.ticker_mes.ask), 2)

        # 3. MNQ 最新市價
        if getattr(self, "ticker_mnq", None):
            p = self.ticker_mnq.marketPrice()
            if p and not math.isnan(p) and p > 0:
                self.price_mnq = round(float(p), 2)
            elif self.ticker_mnq.last and not math.isnan(self.ticker_mnq.last) and self.ticker_mnq.last > 0:
                self.price_mnq = round(float(self.ticker_mnq.last), 2)
            elif self.ticker_mnq.close and not math.isnan(self.ticker_mnq.close) and self.ticker_mnq.close > 0:
                self.price_mnq = round(float(self.ticker_mnq.close), 2)

            if self.ticker_mnq.bid and not math.isnan(self.ticker_mnq.bid):
                self.bid_mnq = round(float(self.ticker_mnq.bid), 2)
            if self.ticker_mnq.ask and not math.isnan(self.ticker_mnq.ask):
                self.ask_mnq = round(float(self.ticker_mnq.ask), 2)

        # 4. ES 最新市價 (V11.0 大標普)
        if getattr(self, "ticker_es", None):
            p = self.ticker_es.marketPrice()
            if p and not math.isnan(p) and p > 0:
                self.price_es = round(float(p), 2)
            elif self.ticker_es.last and not math.isnan(self.ticker_es.last) and self.ticker_es.last > 0:
                self.price_es = round(float(self.ticker_es.last), 2)
            elif self.ticker_es.close and not math.isnan(self.ticker_es.close) and self.ticker_es.close > 0:
                self.price_es = round(float(self.ticker_es.close), 2)

        # 5. 同步當前報價數據流狀態 (優先保留 10197 工作階段衝突警告，直到新報價到達或逾時清除)
        quote_sig = (
            float(getattr(self, "price_mes", 0.0) or 0.0),
            float(getattr(self, "bid_mes", 0.0) or 0.0),
            float(getattr(self, "ask_mes", 0.0) or 0.0),
            float(getattr(self, "price_mnq", 0.0) or 0.0),
            float(getattr(self, "bid_mnq", 0.0) or 0.0),
            float(getattr(self, "ask_mnq", 0.0) or 0.0),
        )
        prev_sig = getattr(self, "_last_live_quote_sig", None)
        comp_ts = float(getattr(self, "_competing_session_ts", 0.0) or 0.0)
        now_sync = time.time()
        if comp_ts > 0.0 and prev_sig is not None and quote_sig != prev_sig and (now_sync - comp_ts) >= 2.0:
            self._competing_session_ts = 0.0
            comp_ts = 0.0
        self._last_live_quote_sig = quote_sig

        if comp_ts > 0.0 and (now_sync - comp_ts) < 90.0:
            self.market_data_status = "COMPETING_SESSION"
        elif self.ticker_mes and hasattr(self.ticker_mes, "marketDataType") and self.ticker_mes.marketDataType > 0:
            self.market_data_type = self.ticker_mes.marketDataType
            self.market_data_status = "REAL_TIME" if self.market_data_type == 1 else "DELAYED"
        elif self.market_data_status == "COMPETING_SESSION":
            self.market_data_status = "REAL_TIME" if self.market_data_type == 1 else "DELAYED"

    def get_real_positions(self) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """從 IBKR 分流拉取 MES (V4.3) 與 MNQ (V5.0) 的真實持倉"""
        if not self.ib or not self.ib.isConnected():
            return None, None

        pos_v43 = None
        pos_v50 = None

        try:
            positions = self.ib.positions(self.account_id)
            for p in positions:
                sym = p.contract.symbol
                qty = abs(int(p.position))
                if qty == 0:
                    continue

                pos_direction = "LONG" if p.position > 0 else "SHORT"
                if sym in ("MES", "MNQ", "ES"):
                    snap = self._build_position_snapshot(sym, qty, pos_direction, p.avgCost)
                    if sym in ("MES", "ES"):
                        pos_v43 = snap
                    else:
                        pos_v50 = snap
        except Exception as e:
            logger.warning(f"讀取持倉異常: {e}")

        return pos_v43, pos_v50

    def _build_position_snapshot(self, sym: str, qty: int, pos_direction: str, avg_cost: float) -> Dict[str, Any]:
        """建立單標的即時持倉快照，並同時輸出 USD 與 HKD 浮動損益。"""
        is_mnq = sym == "MNQ"
        is_es = sym == "ES"
        multiplier = 50.0 if is_es else (2.0 if is_mnq else 5.0)
        entry_p = round(float(avg_cost / multiplier), 2)
        if is_es:
            market_p = self.price_es if getattr(self, "price_es", 0.0) > 0 else (self.price_mes if getattr(self, "price_mes", 0.0) > 0 else entry_p)
        elif is_mnq:
            market_p = self.price_mnq
        else:
            market_p = self.price_mes
        cur_p = market_p if market_p > 0 else entry_p
        pts = (cur_p - entry_p) if pos_direction == "LONG" else (entry_p - cur_p)
        u_pnl_usd = round(pts * qty * multiplier, 2)
        u_pnl_hkd = round(u_pnl_usd * self.usd_hkd_rate, 2)
        engine = self.active_engine_mnq if is_mnq else self.active_engine_mes
        if hasattr(engine, "calculate_tranches"):
            c_a, c_b, c_c = engine.calculate_tranches(qty)
        else:
            c_a, c_b, c_c = (0, 0, qty)
        contract_label = self.symbol_es if is_es else (self.symbol_mnq if is_mnq else self.symbol_mes)
        strat_ver = getattr(self, "strategy_version", "v12.0")
        return {
            "strategy": strat_ver,
            "symbol": sym,
            "position_id": f"POS_{contract_label}",
            "direction": pos_direction,
            "contracts": qty,
            "entry_price": entry_p,
            "current_price": cur_p,
            "unrealized_pnl": u_pnl_usd,
            "unrealized_pnl_hkd": u_pnl_hkd,
            "fx_rate_usd_hkd": self.usd_hkd_rate,
            "floating_points": round(pts, 2),
            "tranche_a_contracts": c_a,
            "tranche_b_contracts": c_b,
            "tranche_c_contracts": c_c,
        }

    def get_position_legs(self):
        """(顯示用) 列出 V13 持倉的全部合約腿 (MES + ES)，供儀表板合計張數與浮動損益。
        只供 write_status_file 讀取，不影響任何交易邏輯。"""
        legs = []
        if not self.ib or not self.ib.isConnected():
            return legs
        try:
            positions = self.ib.positions(self.account_id)
            for p in positions:
                sym = p.contract.symbol
                qty = abs(int(p.position))
                if qty == 0 or sym not in ("MES", "ES"):
                    continue
                direction = "LONG" if p.position > 0 else "SHORT"
                legs.append(self._build_position_snapshot(sym, qty, direction, p.avgCost))
        except Exception as e:
            logger.warning(f"讀取持倉分腿異常: {e}")
        legs.sort(key=lambda s: {"MES": 0, "ES": 1}.get(s.get("symbol", ""), 9))
        return legs

    def get_real_open_orders(self) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """從 IBKR 分流拉取 MES (V4.3) 與 MNQ (V5.0) 的當前真實掛單"""
        if not self.ib or not self.ib.isConnected():
            return [], []

        orders_v43 = []
        orders_v50 = []
        dead_ids = getattr(self, "_dead_order_ids", set())

        try:
            open_trades = self.ib.openTrades()
            for t in open_trades:
                sym = t.contract.symbol
                if sym not in ("MES", "MNQ", "ES"):
                    continue
                oid = int(getattr(t.order, "orderId", 0) or 0)
                perm_id = int(getattr(t.order, "permId", 0) or 0)
                if oid in dead_ids or perm_id in dead_ids:
                    continue
                status_str = getattr(t.orderStatus, "status", "") or ""
                if status_str in ("Cancelled", "ApiCancelled", "Filled", "Inactive", "PendingCancel"):
                    continue

                act_zh = "買入 BUY" if t.order.action == "BUY" else "沽出 SELL"
                price_val = t.order.lmtPrice if t.order.orderType in ("LMT", "STP LMT") else t.order.auxPrice
                name_zh = "限價單 (LMT)"
                if t.order.orderType == "STP":
                    name_zh = "CME 原生止蝕盤 (STP)"
                elif t.order.orderType == "STP PRT":
                    name_zh = "CME 交易所託管止蝕 (STP PRT)"

                item = {
                    "order_id": str(t.order.orderId),
                    "perm_id": int(getattr(t.order, "permId", 0) or 0),
                    "parent_id": int(getattr(t.order, "parentId", 0) or 0),
                    "client_id": int(getattr(t.order, "clientId", 0) or 0),
                    "oca_group": getattr(t.order, "ocaGroup", "") or "",
                    "order_ref": getattr(t.order, "orderRef", ""),
                    "symbol": sym,
                    "order_type": t.order.orderType,
                    "name": name_zh,
                    "action": act_zh,
                    "contracts": int(t.order.totalQuantity),
                    "price": float(price_val) if price_val else 0.0,
                    "tif": t.order.tif,
                    "status": status_str
                }

                if sym in ("MES", "ES"):
                    orders_v43.append(item)
                else:
                    orders_v50.append(item)
        except Exception as e:
            logger.warning(f"讀取掛單異常: {e}")

        return orders_v43, orders_v50

    def get_real_executions(self) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """從 IBKR 分流拉取今日成交紀錄"""
        if not self.ib or not self.ib.isConnected():
            return [], []

        trades_v43 = []
        trades_v50 = []

        try:
            fills = self.ib.fills()
            for f in reversed(fills):
                sym = f.contract.symbol
                if sym not in ("MES", "MNQ", "ES"):
                    continue

                direction = "LONG" if f.execution.side == "BOT" else "SHORT"
                fill_price = self._safe_float(
                    getattr(f.execution, "price", 0.0) or getattr(f.execution, "avgPrice", 0.0),
                    decimals=4
                )
                report = getattr(f, "commissionReport", None)
                comm = self._safe_float(getattr(report, "commission", 0.0)) if report else 0.0
                realized = self._safe_float(getattr(report, "realizedPNL", 0.0)) if report else 0.0
                # IBKR commissionReport.realizedPNL 已扣除開倉與平倉雙邊手續費
                net_pnl = round(realized, 2) if abs(realized) > 1e-6 else round(-comm, 2)

                item = {
                    "exec_id": f.execution.execId,
                    "order_id": int(getattr(f.execution, "orderId", 0) or 0),
                    "order_ref": getattr(f.execution, "orderRef", "") or "",
                    "position_id": f"FILL_{f.execution.execId}",
                    "symbol": sym,
                    "timestamp": f.execution.time.strftime("%Y-%m-%d %H:%M:%S") if isinstance(f.execution.time, datetime) else str(f.execution.time),
                    "side": f.execution.side,
                    "direction": direction,
                    "contracts": int(float(f.execution.shares)),
                    "price": fill_price,
                    "realized_pnl": realized,
                    "commission": comm,
                    "net_pnl": net_pnl,
                    "pnl": net_pnl,
                    "realized_pnl_hkd": round(realized * self.usd_hkd_rate, 2),
                    "net_pnl_hkd": round(net_pnl * self.usd_hkd_rate, 2),
                    "fx_rate_usd_hkd": self.usd_hkd_rate,
                    "is_live": True
                }

                if sym in ("MES", "ES"):
                    trades_v43.append(item)
                elif sym == "MNQ":
                    trades_v50.append(item)
        except Exception as e:
            logger.warning(f"讀取成交異常: {e}")

        return trades_v43, trades_v50

    @staticmethod
    def _round_to_tick(price: float, tick: float = 0.25) -> float:
        """將委託價格對齊 CME 最小跳動點位 (MES/MNQ 為 0.25)，避免 Error 110 拒單"""
        return round(round(float(price) / tick) * tick, 2)

    def get_4h_macro_regime(self, contract: Any, symbol: str) -> Dict[str, Any]:
        """
        獲取 4H 宏觀趨勢狀態 (4H_LOCK: 4H EMA20 > EMA50 且 4H Close > EMA200 為做多)
        具備 15 分鐘動態快取，避免頻繁請求 IBKR 歷史數據接口
        """
        now = time.time()
        cache = self.macro_cache_mes if symbol == "MES" else self.macro_cache_mnq
        if now - cache.get("ts", 0.0) < 900.0 and cache.get("c", 0.0) > 0:
            return cache
        macro_fail_map = getattr(self, "_last_macro_fail_ts", None)
        if macro_fail_map is not None and now - macro_fail_map.get(symbol, 0.0) < 180.0:
            return cache

        try:
            if self.ib and self.ib.isConnected() and contract:
                bars_4h = self.ib.reqHistoricalData(
                    contract,
                    endDateTime='',
                    durationStr='60 D',
                    barSizeSetting='4 hours',
                    whatToShow='TRADES',
                    useRTH=False,
                    formatDate=1,
                    timeout=20
                )
                if bars_4h and len(bars_4h) >= 20:
                    if macro_fail_map is not None:
                        macro_fail_map[symbol] = 0.0
                    df_4h = util.df(bars_4h)
                    idx_target = -2 if len(df_4h) >= 2 else -1
                    e20 = float(df_4h['close'].ewm(span=20, adjust=False).mean().iloc[idx_target])
                    e50 = float(df_4h['close'].ewm(span=50, adjust=False).mean().iloc[idx_target])
                    e200 = float(df_4h['close'].ewm(span=200, adjust=False).mean().iloc[idx_target])
                    c = float(df_4h['close'].iloc[idx_target])
                    cache["long"] = (e20 > e50) and (c > e200)
                    cache["short"] = (e20 < e50) and (c < e200)
                    cache["e20"] = e20
                    cache["e50"] = e50
                    cache["e200"] = e200
                    cache["c"] = c
                    cache["ts"] = now

                    # 提取 1H ADX 用於 R2 強趨勢保護
                    try:
                        from mes_strategy.indicators import calculate_adx
                        bars_1h = self.ib.reqHistoricalData(
                            contract,
                            endDateTime='',
                            durationStr='5 D',
                            barSizeSetting='1 hour',
                            whatToShow='TRADES',
                            useRTH=False,
                            formatDate=1,
                            timeout=12
                        )
                        if bars_1h and len(bars_1h) >= 15:
                            df_1h = util.df(bars_1h)
                            adx_s, _, _ = calculate_adx(df_1h['high'], df_1h['low'], df_1h['close'], 14)
                            cache["adx_1h"] = float(adx_s.iloc[-2]) if len(adx_s) >= 2 else float(adx_s.iloc[-1])
                        else:
                            cache["adx_1h"] = 20.0
                    except Exception:
                        cache["adx_1h"] = 20.0

                    logger.info(
                        f"📊 [4H 宏觀趨勢更新] {symbol}: 4H收盤 {c:.2f} | EMA20 {e20:.2f} | "
                        f"EMA50 {e50:.2f} | EMA200 {e200:.2f} | 1H ADX: {cache.get('adx_1h', 20.0):.1f} -> 允許做多: {cache['long']} / 允許做空: {cache['short']}"
                    )
                else:
                    if macro_fail_map is not None:
                        macro_fail_map[symbol] = now
        except Exception as e:
            if macro_fail_map is not None:
                macro_fail_map[symbol] = now
            logger.warning(f"獲取 {symbol} 4H 宏觀趨勢異常: {e}")

        return cache

    def _refresh_1h_telemetry(self, symbol: str, contract: Any) -> None:
        """Display-only 1H 遙測快取刷新 (2026-12-03)：有倉時 MTF 段會被防重複開倉閘門跳過，
        令 latest_telemetry_mes 喺重啟後一路係空（箱體高=低=市價，顯示「同步中...」）。
        此方法每 300 秒拉一次 1H 歷史數據，只更新顯示用指標，唔評估訊號、唔落單、唔改 armed_setup。"""
        if symbol != "MES":
            return
        if not self.ib or not self.ib.isConnected() or not contract:
            return
        now_ts = time.time()
        last_ts = getattr(self, "_last_1h_telemetry_ts", {}).get(symbol, 0.0)
        if now_ts - last_ts < 300.0:
            return
        try:
            from mes_strategy.indicators import calculate_adx  # calculate_atr 是本檔案頂層自訂函數 (df, period)，唔係 indicators 嗰個
            bars_1h = self.ib.reqHistoricalData(
                contract,
                endDateTime='',
                durationStr='15 D',
                barSizeSetting='1 hour',
                whatToShow='TRADES',
                useRTH=False,
                formatDate=2,
                timeout=15
            )
            if not bars_1h or len(bars_1h) < 30:
                return
            df_1h = util.df(bars_1h)
            if 'date' in df_1h.columns:
                df_1h['date'] = pd.to_datetime(df_1h['date'], utc=True)
                df_1h = df_1h.set_index('date')
            fallback_atr = 25.0
            df_1h['atr14'] = calculate_atr(df_1h, period=14).fillna(fallback_atr)
            macro = self.get_4h_macro_regime(contract, symbol)
            idx_1h = len(df_1h) - 2
            c_last = float(df_1h['close'].iloc[idx_1h])
            o_last = float(df_1h['open'].iloc[idx_1h])
            h_last = float(df_1h['high'].iloc[idx_1h])
            l_last = float(df_1h['low'].iloc[idx_1h])
            atr_val = float(df_1h['atr14'].iloc[idx_1h])
            adx_s, pdi_s, mdi_s = calculate_adx(df_1h['high'], df_1h['low'], df_1h['close'], 14)
            adx_val = float(adx_s.iloc[idx_1h]) if len(adx_s) > idx_1h and not np.isnan(adx_s.iloc[idx_1h]) else float(macro.get('adx_1h', 20.0))
            adx_prev = float(adx_s.iloc[idx_1h - 1]) if idx_1h >= 1 and len(adx_s) > idx_1h - 1 and not np.isnan(adx_s.iloc[idx_1h - 1]) else adx_val
            pdi_val = float(pdi_s.iloc[idx_1h]) if len(pdi_s) > idx_1h and not np.isnan(pdi_s.iloc[idx_1h]) else 0.0
            mdi_val = float(mdi_s.iloc[idx_1h]) if len(mdi_s) > idx_1h and not np.isnan(mdi_s.iloc[idx_1h]) else 0.0
            ema20_val = float(df_1h['close'].ewm(span=20, adjust=False).mean().iloc[idx_1h])
            chg = df_1h['close'].diff()
            ag = chg.clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
            al = (-chg).clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
            rsi2_s = (100.0 - 100.0 / (1.0 + ag / al.replace(0, np.nan))).fillna(50.0)
            rsi2_prev = rsi2_s.shift(1).fillna(50.0)
            rsi2_val = float(rsi2_prev.iloc[idx_1h]) if len(rsi2_prev) > idx_1h and not np.isnan(rsi2_prev.iloc[idx_1h]) else 50.0
            box_slice = df_1h.iloc[max(0, idx_1h - 16):idx_1h]
            b_high = float(box_slice['high'].max()) if len(box_slice) > 0 else c_last
            b_low = float(box_slice['low'].min()) if len(box_slice) > 0 else c_last
            if macro.get("c", 0.0) > 0 and macro.get("e50", 0.0) > 0:
                bull = bool(float(macro.get("c")) > float(macro.get("e50")))
            else:
                _ema_long = df_1h['close'].ewm(span=min(len(df_1h), 350), adjust=False).mean().iloc[idx_1h]
                bull = bool(float(df_1h['close'].iloc[idx_1h]) > float(_ema_long))
            try:
                _ts_1h = df_1h.index[idx_1h]
                if isinstance(_ts_1h, pd.Timestamp):
                    _et_1h = _ts_1h.tz_convert("America/New_York") if _ts_1h.tz is not None else _ts_1h.tz_localize("UTC").tz_convert("America/New_York")
                    _et_h = int(_et_1h.hour)
                else:
                    _et_h = int(datetime.now(ZoneInfo("America/New_York")).hour)
            except Exception:
                _et_h = int(datetime.now(ZoneInfo("America/New_York")).hour)
            if symbol in ("MES", "ES"):
                self.latest_telemetry_mes = {
                    "market_price": c_last,
                    "atr_1h": atr_val,
                    "adx_1h": adx_val,
                    "rsi2_1h": rsi2_val,
                    "box_16h_high": b_high,
                    "box_16h_low": b_low,
                    "adx14_prev": adx_prev,
                    "pdi14": pdi_val,
                    "mdi14": mdi_val,
                    "ema20_1h": ema20_val,
                    "bar_1h_open": o_last,
                    "bar_1h_high": h_last,
                    "bar_1h_low": l_last,
                    "bar_1h_close": c_last,
                    "bar_1h_et_hour": _et_h,
                    "bar_1h_is_asia": (_et_h >= 16 or _et_h < 2),
                    "bull_1d_ema50": bull,
                }
            if not hasattr(self, "_last_1h_telemetry_ts"):
                self._last_1h_telemetry_ts = {}
            self._last_1h_telemetry_ts[symbol] = now_ts
        except Exception as e:
            logger.warning(f"刷新 {symbol} 1H 遙測快取異常: {e}")

    def evaluate_1h_setup(
        self,
        symbol: str,
        contract: Any,
        engine_inst: Any,
        pool_usd: float,
        consec_losses: int
    ) -> Optional[Dict[str, Any]]:
        """
        多週期核心架構 (Multi-Timeframe): 在 1H 週期評估波段進場設定 (1H Setup)
        - 依據 1H K 棒計算 1H EMA20/50、1H ATR(14)、1H Box(24)、1H ADX(14) 及 4H 宏觀趨勢
        - 符合 R1 (波段順勢回踩) 或 R2 (箱體邊界反彈) 且通過 4H 鎖定與 1H ADX 濾網時，發出 1H Armed Setup
        - 記錄 1H ATR 止損距離與入場目標，供 5m 週期精準尋找入場點
        - 具備 300 秒動態快取與 1H K 棒時間戳對齊，杜絕重複計算與頻繁請求
        """
        if not self.ib or not self.ib.isConnected() or not contract or not engine_inst:
            return getattr(self, "armed_setup", {}).get(symbol)

        now_ts = time.time()
        last_eval_ts = getattr(self, "_last_1h_cache_ts", {}).get(symbol, 0.0)
        cached_setup = getattr(self, "armed_setup", {}).get(symbol)

        # 若已有武裝訊號且在 1 小時有效期內，且距上次檢查未滿 300 秒，直接返回快取
        if cached_setup and cached_setup.get("is_armed") and now_ts < cached_setup.get("expiry_ts", 0.0):
            if now_ts - last_eval_ts < 300.0:
                return cached_setup

        try:
            bars_1h = self.ib.reqHistoricalData(
                contract,
                endDateTime='',
                durationStr='15 D',
                barSizeSetting='1 hour',
                whatToShow='TRADES',
                useRTH=False,
                formatDate=2,
                timeout=15
            )
            if not bars_1h or len(bars_1h) < 30:
                return cached_setup

            if not hasattr(self, "_last_1h_cache_ts"):
                self._last_1h_cache_ts = {}
            self._last_1h_cache_ts[symbol] = now_ts

            df_1h = util.df(bars_1h)
            if 'date' in df_1h.columns:
                df_1h['date'] = pd.to_datetime(df_1h['date'], utc=True)
                df_1h = df_1h.set_index('date')

            fallback_atr = 25.0 if symbol == "MES" else 120.0
            from mes_strategy.indicators import calculate_price_sortino
            df_1h['atr14'] = calculate_atr(df_1h, period=14).fillna(fallback_atr)
            df_1h['atr'] = df_1h['atr14']
            df_1h['price_sortino'] = calculate_price_sortino(df_1h['close'], window=20).fillna(1.0)
            df_1h['rvol'] = 1.0

            # 注入 4H 宏觀趨勢狀態 (4H_LOCK) 與 1H ADX
            macro = self.get_4h_macro_regime(contract, symbol)
            if macro.get("c", 0.0) > 0:
                df_1h["ema20_4h"] = macro.get("e20", df_1h["close"].iloc[-1])
                df_1h["ema50_4h"] = macro.get("e50", df_1h["close"].iloc[-1])
                df_1h["ema200_4h"] = macro.get("e200", df_1h["close"].iloc[-1])
                df_1h["close_4h"] = macro.get("c", df_1h["close"].iloc[-1])
            df_1h["adx_1h"] = macro.get("adx_1h", 20.0)

            # 只評估倒數第二根「已收盤」1H K 棒 (len-2)
            idx_1h = len(df_1h) - 2
            bar_ts_1h = str(df_1h.index[idx_1h])

            # 計算並更新實時遙測指標快取 (供前端就緒矩陣即時呈現)
            try:
                c_last = float(df_1h['close'].iloc[idx_1h])
                o_last = float(df_1h['open'].iloc[idx_1h])
                h_last = float(df_1h['high'].iloc[idx_1h])
                l_last = float(df_1h['low'].iloc[idx_1h])
                atr_val = float(df_1h['atr14'].iloc[idx_1h])
                adx_val = float(macro.get('adx_1h', 20.0))

                chg = df_1h['close'].diff()
                ag = chg.clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
                al = (-chg).clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
                rsi2_s = (100.0 - 100.0 / (1.0 + ag / al.replace(0, np.nan))).fillna(50.0)
                rsi2_prev = rsi2_s.shift(1).fillna(50.0)
                rsi2_val = float(rsi2_prev.iloc[idx_1h]) if len(rsi2_prev) > idx_1h and not np.isnan(rsi2_prev.iloc[idx_1h]) else 50.0

                box_slice = df_1h.iloc[max(0, idx_1h - 16):idx_1h]
                b_high = float(box_slice['high'].max()) if len(box_slice) > 0 else c_last
                b_low = float(box_slice['low'].min()) if len(box_slice) > 0 else c_last

                if symbol in ("MES", "ES"):
                    self.latest_telemetry_mes = {
                        "market_price": c_last,
                        "atr_1h": atr_val,
                        "adx_1h": adx_val,
                        "rsi2_1h": rsi2_val,
                        "box_16h_high": b_high,
                        "box_16h_low": b_low,
                    }
            except Exception as e_tele:
                logger.warning(f"計算 {symbol} 實時遙測指標異常: {e_tele}", exc_info=True)

            if getattr(self, "_last_1h_eval_bar_ts", {}).get(symbol) == bar_ts_1h and cached_setup:
                return cached_setup

            if not hasattr(self, "_last_1h_eval_bar_ts"):
                self._last_1h_eval_bar_ts = {}
            self._last_1h_eval_bar_ts[symbol] = bar_ts_1h

            engine_inst.pending_limit_order = None
            eval_kwargs = {
                "rolling_sortino": 0.5,
                "consecutive_losses": consec_losses,
            }
            eval_bar_code = getattr(getattr(engine_inst, "evaluate_bar", None), "__code__", None)
            if hasattr(engine_inst, "determine_sizing") and eval_bar_code and "peak_equity" in eval_bar_code.co_varnames:
                eval_kwargs["peak_equity"] = getattr(self, "peak_equity_usd", None)

            sig_1h, pending_1h = engine_inst.evaluate_bar(
                idx_1h, df_1h, pool_usd, **eval_kwargs
            )
            target_sig = sig_1h or (pending_1h.signal if pending_1h else None)

            # 若策略內部已生成精準指標欄位，進一步同步至實時遙測快取
            if symbol in ("MES", "ES"):
                try:
                    if "box_high_16" in df_1h.columns and "box_low_16" in df_1h.columns:
                        bh = float(df_1h["box_high_16"].iloc[idx_1h])
                        bl = float(df_1h["box_low_16"].iloc[idx_1h])
                        if bh > bl:
                            self.latest_telemetry_mes["box_16h_high"] = bh
                            self.latest_telemetry_mes["box_16h_low"] = bl
                    if "adx14" in df_1h.columns:
                        self.latest_telemetry_mes["adx_1h"] = float(df_1h["adx14"].iloc[idx_1h])
                    if "rsi2_prev" in df_1h.columns:
                        self.latest_telemetry_mes["rsi2_1h"] = float(df_1h["rsi2_prev"].iloc[idx_1h])
                    # S3-F 遙測原始值：最後一支已收 1H K 線的 ADX/DI/EMA20/OHLC/時段
                    # (供 _build_live_telemetry 以 v13 模組同邏輯計算 S3 衰竭卡片)
                    if "adx14" in df_1h.columns and idx_1h >= 1:
                        self.latest_telemetry_mes["adx14_prev"] = float(df_1h["adx14"].iloc[idx_1h - 1])
                    if "pdi14" in df_1h.columns:
                        self.latest_telemetry_mes["pdi14"] = float(df_1h["pdi14"].iloc[idx_1h])
                    if "mdi14" in df_1h.columns:
                        self.latest_telemetry_mes["mdi14"] = float(df_1h["mdi14"].iloc[idx_1h])
                    if "ema20" in df_1h.columns:
                        self.latest_telemetry_mes["ema20_1h"] = float(df_1h["ema20"].iloc[idx_1h])
                    self.latest_telemetry_mes["bar_1h_open"] = float(df_1h["open"].iloc[idx_1h])
                    self.latest_telemetry_mes["bar_1h_high"] = float(df_1h["high"].iloc[idx_1h])
                    self.latest_telemetry_mes["bar_1h_low"] = float(df_1h["low"].iloc[idx_1h])
                    self.latest_telemetry_mes["bar_1h_close"] = float(df_1h["close"].iloc[idx_1h])
                    if "close_4h" in df_1h.columns and "ema50_4h" in df_1h.columns:
                        self.latest_telemetry_mes["bull_1d_ema50"] = bool(float(df_1h["close_4h"].iloc[idx_1h]) > float(df_1h["ema50_4h"].iloc[idx_1h]))
                    else:
                        # 與接駁層 _build_bar_1h 同後備邏輯：1H 收盤 vs 長 EMA (4H 宏觀缺失時)
                        _ema_long = df_1h["close"].ewm(span=min(len(df_1h), 350), adjust=False).mean().iloc[idx_1h]
                        self.latest_telemetry_mes["bull_1d_ema50"] = bool(float(df_1h["close"].iloc[idx_1h]) > float(_ema_long))
                    try:
                        _ts_1h = df_1h.index[idx_1h]
                        if isinstance(_ts_1h, pd.Timestamp):
                            _et_1h = _ts_1h.tz_convert("America/New_York") if _ts_1h.tz is not None else _ts_1h.tz_localize("UTC").tz_convert("America/New_York")
                            _et_h = int(_et_1h.hour)
                        else:
                            _et_h = int(datetime.now(ZoneInfo("America/New_York")).hour)
                    except Exception:
                        _et_h = int(datetime.now(ZoneInfo("America/New_York")).hour)
                    self.latest_telemetry_mes["bar_1h_et_hour"] = _et_h
                    self.latest_telemetry_mes["bar_1h_is_asia"] = (_et_h >= 16 or _et_h < 2)
                except Exception:
                    pass

            if target_sig:
                is_v12 = getattr(self, "strategy_version", "").startswith("v12")
                is_v13 = getattr(self, "strategy_version", "").startswith("v13")
                atr_val = float(target_sig.atr or df_1h['atr14'].iloc[idx_1h] or fallback_atr)
                min_sl = 18.0 if symbol == "MNQ" else 4.0
                sl_dist = float(target_sig.sl_dist or max(min_sl, (1.20 if (is_v12 or is_v13) else 0.82) * atr_val))
                tp1_dist = float(target_sig.tp1_dist or ((1.50 if (is_v12 or is_v13) else 1.55) * atr_val))
                tp2_dist = float(target_sig.tp2_dist or ((2.80 if (is_v12 or is_v13) else 3.10) * atr_val))

                setup = {
                    "is_armed": True,
                    "symbol": symbol,
                    "direction": target_sig.direction,
                    "rule_code": getattr(target_sig, "rule_code", "R1"),
                    "subsystem": getattr(target_sig, "subsystem", getattr(target_sig, "rule_code", "S1_V11_1_BOX")),
                    "signal_type": target_sig.signal_type,
                    "setup_price": float(df_1h['close'].iloc[idx_1h]),
                    "setup_time": bar_ts_1h,
                    "atr_1h": atr_val,
                    "sl_dist": sl_dist,
                    "tp1_dist": tp1_dist,
                    "tp2_dist": tp2_dist,
                    "contracts": int(target_sig.contracts),
                    "split_lots": target_sig.split_lots,
                    "armed_ts": now_ts,
                    "expiry_ts": now_ts + 3600.0,
                    "routed_contracts": getattr(target_sig, "routed_contracts", None),
                    "throttle_mult": getattr(target_sig, "throttle_mult", 1.0),
                    "order_type": getattr(target_sig, "order_type", "LIMIT"),
                    "timeout_seconds": getattr(target_sig, "timeout_seconds", 300),
                    "runner_price": getattr(target_sig, "runner_price", None),
                    "order_placed": False,
                }
                if not hasattr(self, "armed_setup"):
                    self.armed_setup = {}
                self.armed_setup[symbol] = setup
                logger.info(
                    f"🎯 [MTF 1H 訊號武裝] {symbol} 1H 週期發出 {setup['rule_code']} {setup['direction'].name} 訊號！"
                    f"基準價={setup['setup_price']:.2f}, 1H ATR={atr_val:.2f}, SL距={sl_dist:.2f}, TP1距={tp1_dist:.2f} "
                    f"-> 啟動 5m 週期精準尋找入場點 (有效期 60 分鐘)"
                )
                return setup
            else:
                if not hasattr(self, "armed_setup"):
                    self.armed_setup = {}
                self.armed_setup[symbol] = None
                return None
        except Exception as e:
            logger.warning(f"獲取 {symbol} 1H Setup 異常: {e}")
            return cached_setup

    def _build_single_bracket(
        self,
        direction_action: str,
        exit_action: str,
        qty: int,
        entry_p: float,
        sl_p: float,
        tp_p: float,
        order_ref_prefix: str,
        tp_tag: str
    ) -> List[Any]:
        """建立單一梯次 1-to-1 Bracket (嚴格僅含 1 張 SL + 1 張 TP，避免 IBKR 覆寫多梯次子單口數與 OCA 誤撤)"""
        parent = LimitOrder(
            action=direction_action,
            totalQuantity=qty,
            lmtPrice=entry_p,
            tif="GTC",
            outsideRth=True
        )
        parent.orderId = self.ib.client.getReqId()
        parent.orderRef = f"{order_ref_prefix}_ENTRY_{tp_tag}"
        parent.transmit = False

        sl_order = StopOrder(
            action=exit_action,
            totalQuantity=qty,
            stopPrice=sl_p,
            tif="GTC",
            outsideRth=True
        )
        sl_order.orderId = self.ib.client.getReqId()
        sl_order.parentId = parent.orderId
        sl_order.orderRef = f"{order_ref_prefix}_SL_{tp_tag}"
        sl_order.transmit = False

        tp_order = LimitOrder(
            action=exit_action,
            totalQuantity=qty,
            lmtPrice=tp_p,
            tif="GTC",
            outsideRth=True
        )
        tp_order.orderId = self.ib.client.getReqId()
        tp_order.parentId = parent.orderId
        tp_order.orderRef = f"{order_ref_prefix}_TP_{tp_tag}"
        tp_order.transmit = True

        return [parent, sl_order, tp_order]

    def _apply_live_margin_guard(self, symbol: str, signal: TradeSignal) -> bool:
        """統一雙標的開倉前資金與保證金校驗 (含防飢餓配額保留、真實匯率折算與雙向降口保護)"""
        net_liq = float(getattr(self, "net_liquidation", 0.0) or 0.0)
        if net_liq <= 0:
            logger.warning(f"⏸️ [資金未就緒] 尚未同步 IBKR 帳戶淨值，暫緩 {symbol} 開倉。")
            return False

        avail_funds = float(getattr(self, "available_funds", 0.0) or 0.0)
        if avail_funds <= 0:
            logger.warning(f"🛑 [可用資金為零] AvailableFunds ({avail_funds:.2f}) 不足，拒絕 {symbol} 開倉。")
            return False

        cur = getattr(self, "currency", "HKD")
        fx = float(getattr(self, "usd_hkd_rate", 7.78) or 7.78) if cur == "HKD" else 1.0
        avail_usd = avail_funds / fx
        est_margin_per_contract = 2000.0 if symbol == "MNQ" else 1800.0
        reserve_floor = (float(getattr(self, "pool_v43_usd", 0.0) or 0.0) * 0.20) if symbol == "MNQ" else 0.0
        usable_usd = avail_usd - reserve_floor

        orig_qty = int(signal.contracts)
        req_margin = orig_qty * est_margin_per_contract
        if req_margin <= usable_usd:
            return True

        affordable = int(usable_usd // est_margin_per_contract)
        if affordable >= 1:
            signal.contracts = min(orig_qty, affordable)
            logger.warning(
                f"⚠️ [保證金防飢餓] 可用資金 (${avail_usd:,.0f}) 偏緊，自動將 V9.3 {symbol} 開倉由 {orig_qty} 口降至 {signal.contracts} 口"
                + (f"以保障 MES 配額 (${reserve_floor:,.0f} USD)。" if reserve_floor > 0 else "。")
            )
            self.incident_mgr.record_incident(
                severity="WARNING",
                category="MARGIN",
                code=4001,
                message=f"V9.3 保證金自適應調整: {symbol} 開倉口數由 {orig_qty} 口降至 {signal.contracts} 口",
                details={"symbol": symbol, "avail_usd": round(avail_usd, 2), "floor_usd": round(reserve_floor, 2)},
                source="GATEKEEPER"
            )
            return True

        logger.critical(
            f"🛑 [保證金安全攔截] 拒絕 V9.3 {symbol} 開倉！可用資金 (${avail_usd:,.0f} USD) 不足以支應 1 口保證金 (${est_margin_per_contract:,.0f} USD)"
            + (f" 與 MES 保留金 (${reserve_floor:,.0f} USD)。" if reserve_floor > 0 else "。")
        )
        self.incident_mgr.record_incident(
            severity="ERROR",
            category="MARGIN",
            code=4002,
            message=f"V9.3 保證金安全攔截: 拒絕 {symbol} 開倉！可用資金 (${avail_usd:,.0f} USD) 不足",
            details={"symbol": symbol, "avail_usd": round(avail_usd, 2), "floor_usd": round(reserve_floor, 2)},
            source="GATEKEEPER"
        )
        return False

    def place_v93_bracket_order(self, symbol: str, signal: TradeSignal):
        """
        向 IBKR 下發 V9.3 旗艦雙引擎整數自適應實盤版專屬 Bracket 訂單 (100% 整數口分梯獨立 Bracket + 0.82x ATR 緊密止損)
        """
        if not self.ib or not self.ib.isConnected():
            return
        target_contract = self.contract_mes if symbol == "MES" else self.contract_mnq
        if not target_contract:
            return

        if not self._apply_live_margin_guard(symbol, signal):
            return

        direction_action = "BUY" if signal.direction == Direction.LONG else "SELL"
        exit_action = "SELL" if signal.direction == Direction.LONG else "BUY"
        qty = int(signal.contracts)
        if qty <= 0:
            return

        is_v12 = getattr(self, "strategy_version", "").startswith("v12")
        is_v11 = getattr(self, "strategy_version", "").startswith("v11")
        is_v13 = getattr(self, "strategy_version", "").startswith("v13")

        if is_v11 or is_v12 or is_v13:
            # V11.0 / V12.0 / V13.0 模式：具備真複利注碼、回撤減速閥與 60 口微型合約封頂保護，
            # 保持策略定版注碼，黃金窗口已有 7.0 點 (MES) 緊密止損保證
            pass
        else:
            # -------------------------------------------------------------
            # 1. 美股黃金窗口 (22:30–04:00 HKT) vs 其他時段 (暫停歐盤/尾盤重倉，注碼強制減半)
            # -------------------------------------------------------------
            try:
                hkt_now = datetime.now(ZoneInfo("Asia/Hong_Kong"))
            except Exception:
                hkt_now = datetime.now()

            if getattr(self, "_force_golden_window", None) is not None:
                is_golden_window = bool(self._force_golden_window)
            else:
                hm_hkt = hkt_now.hour * 60 + hkt_now.minute
                is_golden_window = (hm_hkt >= 1350 or hm_hkt < 240)

            if not is_golden_window:
                if qty > 1:
                    halved_qty = max(1, qty // 2)
                    logger.info(
                        f"🛡️ [非黃金窗口注碼減半] {symbol} 當前 HKT 時間 {hkt_now.strftime('%H:%M:%S')} 處於非黃金窗口 (暫停歐盤/尾盤重倉)，"
                        f"注碼限制減半: {qty} 口 -> {halved_qty} 口"
                    )
                    qty = halved_qty
                else:
                    logger.info(
                        f"🛡️ [非黃金窗口注碼限制] {symbol} 當前 HKT 時間 {hkt_now.strftime('%H:%M:%S')} 處於非黃金窗口，維持基礎注碼 1 口"
                    )
            else:
                logger.info(
                    f"🔥 [美股黃金窗口集中火力] {symbol} 當前 HKT 時間 {hkt_now.strftime('%H:%M:%S')} 處於美股黃金窗口 (22:30–04:00 HKT)，"
                    f"常規全額注碼: {qty} 口"
                )

            # -------------------------------------------------------------
            # 2. 連輸風控動態階梯注碼 (連輸3次減半注碼，連輸5次限制1張，止盈則重算)
            # -------------------------------------------------------------
            consec_losses = getattr(self, "_consecutive_losses_today", 0)
            if consec_losses >= 5:
                if qty > 1:
                    logger.warning(
                        f"⚠️ [連輸5次強制限1張] {symbol} 今日連輸 {consec_losses} 次 (>=5)，注碼強制限制為 1 張 (原 {qty} 口 -> 1 口)"
                    )
                    qty = 1
                else:
                    logger.info(f"⚠️ [連輸5次限制] {symbol} 今日連輸 {consec_losses} 次 (>=5)，維持注碼 1 口")
            elif consec_losses >= 3:
                if qty > 1:
                    halved_loss_qty = max(1, qty // 2)
                    logger.warning(
                        f"⚠️ [連輸3次注碼減半] {symbol} 今日連輸 {consec_losses} 次 (>=3)，注碼強制減半 (原 {qty} 口 -> {halved_loss_qty} 口)"
                    )
                    qty = halved_loss_qty

            # -------------------------------------------------------------
            # 3. 美盤開市頭 15 分鐘 (09:30–09:45 ET) 避震保護：強制限制下注為 1 張
            # -------------------------------------------------------------
            try:
                et_now = datetime.now(ZoneInfo("America/New_York"))
            except Exception:
                et_now = datetime.now()
            cur_et_time = et_now.time()
            if dt_time(9, 30) <= cur_et_time < dt_time(9, 45):
                if qty > 1:
                    logger.info(f"🛡️ [美盤開市避震落注限制] {symbol} 開市頭 15 分鐘落注限 1 張 (原 {qty} 口已限制為 1 口)")
                    qty = 1

        signal.contracts = qty
        if qty == 1:
            signal.split_lots = (0, 1, 0)
        else:
            if is_v13 and symbol == "MES":
                engine_inst = getattr(self, "engine_v13_mes", None)
            elif is_v12 and symbol == "MES":
                engine_inst = getattr(self, "engine_v12_mes", None)
            elif is_v12 and symbol == "MNQ":
                engine_inst = getattr(self, "engine_v12_mnq", None)
            elif is_v11 and symbol == "MES":
                engine_inst = getattr(self, "engine_v11_mes", None)
            elif is_v11 and symbol == "MNQ":
                engine_inst = getattr(self, "engine_v11_mnq", None)
            elif symbol == "MES":
                engine_inst = getattr(self, "engine_v99_mes", None) or getattr(self, "engine_v93_mes", None)
            else:
                engine_inst = getattr(self, "engine_v99_mnq", None) or getattr(self, "engine_v93_mnq", None)
            signal.split_lots = engine_inst.calculate_tranches(qty) if engine_inst else (0, 0, qty)

        entry_p = self._round_to_tick(signal.entry_price, 0.25)
        raw_sl_p = self._round_to_tick(signal.sl_price, 0.25)

        # 下單前防呆校驗：統一止損基準與止損距離下限 (MNQ >= 18.0 pts, MES >= 4.0 pts，徹底消除 1-4 秒秒斬)
        min_sl_dist = 18.0 if symbol == "MNQ" else 4.0
        actual_dist = abs(entry_p - raw_sl_p)
        if actual_dist < min_sl_dist:
            sl_p = self._round_to_tick(
                entry_p - min_sl_dist if signal.direction == Direction.LONG else entry_p + min_sl_dist,
                0.25
            )
            logger.warning(f"🛡️ [{symbol} 止損下限校準] 原止損距 {actual_dist:.2f} 點小於下限 {min_sl_dist:.2f} 點，已強制校準為 {sl_p:.2f}")
        else:
            sl_p = raw_sl_p

        tp1_p = self._round_to_tick(signal.tp1_price, 0.25)
        tp2_p = self._round_to_tick(signal.tp2_price, 0.25)
        runner_mult = 4.00 if (is_v12 or is_v13) else 5.50
        runner_calc = entry_p + runner_mult * abs(entry_p - sl_p) if signal.direction == Direction.LONG else entry_p - runner_mult * abs(entry_p - sl_p)
        raw_runner = getattr(signal, "runner_price", None)
        runner_p = self._round_to_tick(raw_runner if raw_runner is not None else runner_calc, 0.25)

        if is_v13:
            ver_label = "V13.0"
            subsys = getattr(signal, "subsystem", getattr(signal, "rule_code", "S1_V11_1_BOX"))
            if subsys == "S2_S2_1_PANIC" or getattr(signal, "rule_code", "") in ("S2", "S2_1"):
                rule_desc = f"{ver_label} S2 日線牛市恐慌反彈 (Daily+1H過濾＋5M讓價1Tick限價)"
            elif subsys == "S3_HIGH_ADX_EXHAUSTION":
                rule_desc = f"{ver_label} S3-F 高 ADX 趨勢衰竭回歸 (ADX>22＋雙向乖離回歸)"
            else:
                rule_desc = f"{ver_label} S1 16H箱體反彈 (ADX<=22過濾＋5M讓價1Tick限價)"
        elif is_v12:
            ver_label = "V12.1" if (getattr(self, "strategy_version", "").startswith("v12.1") or getattr(self, "strategy_version", "") == "v12.1") else "V12.0"
            subsys = getattr(signal, "subsystem", getattr(signal, "rule_code", "S1_V11_1_BOX"))
            if subsys == "S2_S2_1_PANIC" or getattr(signal, "rule_code", "") in ("S2", "S2_1"):
                rule_desc = f"{ver_label} S2 恐慌極值反彈 (Daily+1H過濾＋5M原價限價)"
            else:
                rule_desc = f"{ver_label} S1 16H箱體反彈 (ADX<=22過濾＋5M原價限價)"
        elif is_v11:
            rule_desc = "V11.0 純淨 R2 箱體反彈 (5M 原價限價＋真複利)"
        else:
            rule_code = getattr(signal, "rule_code", None)
            if rule_code == "R1":
                rule_desc = "規則 1：順勢波 3 回踩"
            elif rule_code == "R2":
                rule_desc = "規則 2：箱體邊界反彈 (頂1口)"
            elif rule_code == "R3":
                rule_desc = "規則 3：假突破反轉 (頂1口)"
            else:
                if symbol == "MNQ":
                    rule_desc = "規則 2：箱體邊界反彈 (頂1口)"
                elif signal.direction == Direction.SHORT:
                    rule_desc = "規則 3：假突破反轉 (頂1口)"
                else:
                    rule_desc = "規則 1：順勢波 3 回踩"

        routed = getattr(signal, "routed_contracts", None) or {symbol: qty}
        targets_to_place = []
        if (is_v11 or is_v12 or is_v13) and symbol == "MES" and routed.get("ES", 0) > 0 and self.contract_es:
            prefix_es = "V13_ES" if is_v13 else ("V12_ES" if is_v12 else "V11_ES")
            prefix_mes = "V13_MES" if is_v13 else ("V12_MES" if is_v12 else "V11_MES")
            targets_to_place.append(("ES", self.contract_es, routed["ES"], prefix_es))
            if routed.get("MES", 0) > 0:
                targets_to_place.append(("MES", self.contract_mes, routed["MES"], prefix_mes))
        else:
            prefix = (f"V13_{symbol}" if is_v13 else (f"V12_{symbol}" if is_v12 else f"V11_{symbol}")) if (is_v11 or is_v12 or is_v13) else f"V93_{symbol}"
            targets_to_place.append((symbol, target_contract, qty, prefix))

        all_parent_ids = []
        for sub_sym, sub_contract, sub_qty, sub_prefix in targets_to_place:
            if sub_qty <= 0:
                continue

            if sub_qty == 1:
                tranche_specs = [(1, tp2_p, "TP2")]
            elif sub_qty == 2:
                tranche_specs = [(1, tp1_p, "TP1"), (1, runner_p, "RUNNER")]
            elif sub_qty == 3:
                tranche_specs = [(1, tp1_p, "TP1"), (1, tp2_p, "TP2"), (1, runner_p, "RUNNER")]
            else:
                if is_v13:
                    from strategies.defense_champion_v13_0.v13_0_official_live import split_dynamic_tranches
                    ca, cb, cc = split_dynamic_tranches(sub_qty)
                elif is_v12:
                    try:
                        from strategies.defense_champion_v12_1.v12_1_official_live import split_dynamic_tranches
                    except ImportError:
                        from strategies.defense_champion_v12_0.v12_0_official_live import split_dynamic_tranches
                    ca, cb, cc = split_dynamic_tranches(sub_qty)
                elif is_v11:
                    from strategies.defense_champion_v11_0.v11_0_official_live import split_dynamic_tranches
                    ca, cb, cc = split_dynamic_tranches(sub_qty)
                else:
                    ca, cb, cc = engine_inst.calculate_tranches(sub_qty)
                tranche_specs = []
                if ca > 0: tranche_specs.append((int(ca), tp1_p, "TP1"))
                if cb > 0: tranche_specs.append((int(cb), tp2_p, "TP2"))
                if cc > 0: tranche_specs.append((int(cc), runner_p, "RUNNER"))

            be_buf = 0.75 if ((is_v11 or is_v12 or is_v13) and sub_sym in ("MES", "ES")) else (0.25 if sub_sym == "MES" else 1.0)
            if hasattr(self, "_active_trade_meta"):
                self._active_trade_meta[sub_sym] = {
                    "direction": "LONG" if signal.direction == Direction.LONG else "SHORT",
                    "entry": entry_p,
                    "init_sl": sl_p,
                    "current_sl": sl_p,
                    "sl_dist": max(min_sl_dist, abs(entry_p - sl_p)),
                    "tp1": tp1_p,
                    "tp2": tp2_p,
                    "runner": runner_p,
                    "be_active": False,
                    "trailing_active": False,
                    "opened_at": time.time(),
                    "rule_desc": rule_desc,
                    "be_buf": be_buf,
                    "is_v12": is_v12,
                    "is_v11": is_v11,
                    "is_v13": is_v13,
                    "subsystem": getattr(signal, "subsystem", None),
                    "tp1_reduce_sl_r": -0.20 if (is_v12 or is_v13) else None,
                    "trail_coeff": 0.55 if (is_v12 or is_v13) else 0.50,
                    "trail_min_gap": 2.0 if (is_v12 or is_v13) else 0.50,
                }
                self._active_trade_meta[symbol] = self._active_trade_meta[sub_sym]

            logger.info(
                f"🚀 [{sub_prefix} 開火] 送出 {sub_sym} 分梯 Bracket ({rule_desc}): {direction_action} {sub_qty} 口 @ LMT {entry_p:.2f} | "
                f"止蝕: {sl_p:.2f} | TP1: {tp1_p:.2f} | TP2: {tp2_p:.2f} | Runner: {runner_p:.2f} | 拆單: {tranche_specs}"
            )

            parent_ids = []
            for t_qty, t_tp, t_tag in tranche_specs:
                bracket_orders = self._build_single_bracket(
                    direction_action=direction_action,
                    exit_action=exit_action,
                    qty=t_qty,
                    entry_p=entry_p,
                    sl_p=sl_p,
                    tp_p=t_tp,
                    order_ref_prefix=sub_prefix,
                    tp_tag=t_tag
                )
                parent_o, sl_o, tp_o = bracket_orders[0], bracket_orders[1], bracket_orders[2]
                parent_ids.append(parent_o.orderId)
                all_parent_ids.append(parent_o.orderId)

                # 記錄訂單元數據供成交通報與維度分析使用
                if hasattr(self, "_order_rules"):
                    self._order_rules[parent_o.orderId] = rule_desc
                    self._order_rules[sl_o.orderId] = rule_desc
                    self._order_rules[tp_o.orderId] = rule_desc

                if hasattr(self, "_order_kinds"):
                    self._order_kinds[parent_o.orderId] = "ENTRY"
                    self._order_kinds[sl_o.orderId] = "EXIT"
                    self._order_kinds[tp_o.orderId] = "EXIT"

                if hasattr(self, "_order_exit_reasons"):
                    self._order_exit_reasons[sl_o.orderId] = "🛑 原生止損 (Stop Loss)"
                    if t_tag == "TP1":
                        self._order_exit_reasons[tp_o.orderId] = "🎯 第一止盈 (TP1)"
                    elif t_tag == "RUNNER":
                        self._order_exit_reasons[tp_o.orderId] = "🚀 趨勢奔馳 (Runner)"
                    else:
                        self._order_exit_reasons[tp_o.orderId] = "🎯 第二止盈 (TP2)"

                for o in bracket_orders:
                    self.ib.placeOrder(sub_contract, o)

            logger.info(f"[✓] {sub_prefix} 分梯保護實單已下發至芝商所 (ParentIds: {parent_ids})")

    def place_v91_bracket_order(self, symbol: str, signal: TradeSignal):
        """向下相容別名：MES/MNQ V9.1 -> V9.3 下單"""
        self.place_v93_bracket_order(symbol, signal)

    def place_v43_bracket_order(self, signal: TradeSignal):
        """向下相容別名：MES V9.3 下單"""
        self.place_v93_bracket_order("MES", signal)

    def place_v50_bracket_order(self, signal: TradeSignal):
        """向下相容別名：MNQ V9.3 下單"""
        self.place_v93_bracket_order("MNQ", signal)

    def _fetch_latest_atr(self, contract: Any, fallback_atr: float) -> float:
        """取得最新 5 分鐘 ATR(14)，供裸倉補掛保護單估算止損距離"""
        try:
            bars = self.ib.reqHistoricalData(
                contract,
                endDateTime='',
                durationStr='1 D',
                barSizeSetting='5 mins',
                whatToShow='TRADES',
                useRTH=False,
                formatDate=1,
                timeout=15
            )
            if bars and len(bars) >= 15:
                df = util.df(bars)
                atr_s = calculate_atr(df, period=14).dropna()
                if len(atr_s) > 0:
                    val = float(atr_s.iloc[-2] if len(atr_s) >= 2 else atr_s.iloc[-1])
                    if val > 0 and not math.isnan(val):
                        return val
        except Exception:
            pass
        return fallback_atr

    def _get_symbol_open_trades(self, symbol: str) -> List[Any]:
        """取得指定標的仍在掛單中的 IBKR Trade 物件 (過濾已終結狀態與幽靈單)"""
        if not self.ib or not self.ib.isConnected():
            return []
        active = []
        dead_ids = getattr(self, "_dead_order_ids", set())
        trades_list = []
        if hasattr(self.ib, "openTrades"):
            ot = self.ib.openTrades()
            if isinstance(ot, (list, tuple)):
                trades_list = ot
        if not trades_list and hasattr(self.ib, "trades"):
            tr = self.ib.trades()
            if isinstance(tr, (list, tuple)):
                trades_list = tr

        for t in trades_list:
            t_contract = getattr(t, "contract", None)
            t_sym = getattr(t_contract, "symbol", "") if t_contract else ""
            if t_sym and t_sym != symbol:
                continue
            oid = int(getattr(t.order, "orderId", 0) or 0)
            perm_id = int(getattr(t.order, "permId", 0) or 0)
            if oid in dead_ids or perm_id in dead_ids:
                continue
            status_str = getattr(getattr(t, "orderStatus", None), "status", "") or ""
            if status_str in ("Cancelled", "ApiCancelled", "Filled", "Inactive", "PendingCancel"):
                continue
            active.append(t)
        return active

    def _cancel_trade_safely(self, trade: Any, symbol: str, code: int, reason_msg: str) -> bool:
        """安全撤銷異常/殘留掛單並記錄稽核事件 (同一掛單 30 秒內不重複洗版)"""
        oid = int(getattr(trade.order, "orderId", 0) or 0)
        perm_id = int(getattr(trade.order, "permId", 0) or 0)
        cid = int(getattr(trade.order, "clientId", 0) or 0)
        cancel_key = oid if oid > 0 else perm_id
        dead_ids = getattr(self, "_dead_order_ids", set())
        if cancel_key in dead_ids or oid in dead_ids or perm_id in dead_ids:
            return False
        now_ts = time.time()
        if not hasattr(self, "_cancel_attempt_ts"):
            self._cancel_attempt_ts = {}
        if cancel_key > 0 and (now_ts - self._cancel_attempt_ts.get(cancel_key, 0.0) < 30.0):
            return False
        if cancel_key > 0:
            self._cancel_attempt_ts[cancel_key] = now_ts

        try:
            self.ib.cancelOrder(trade.order)
            logger.warning(f"🧹 [{symbol} 掛單清理] {reason_msg} (OrderId={oid}, PermId={perm_id}, ClientId={cid})")
            self.incident_mgr.record_incident(
                severity="WARNING",
                category="TRADING",
                code=code,
                message=f"[{symbol} 掛單清理] {reason_msg} (OrderId={oid})",
                source="POSITION_GUARDIAN",
                details={"symbol": symbol, "order_id": oid, "perm_id": perm_id, "client_id": cid, "order_ref": getattr(trade.order, "orderRef", "")}
            )
            return True
        except Exception as ce:
            if cancel_key not in self._warned_uncancellable_ids:
                self._warned_uncancellable_ids.add(cancel_key)
                logger.warning(f"⚠️ 無法自動撤銷 {symbol} OrderId={oid} (ClientId={cid}): {ce}")
            return False

    @staticmethod
    def _is_orphan_exit_when_flat(trade: Any, all_symbol_trades: List[Any]) -> bool:
        """當持倉為 0 時，分辨該掛單屬於無主殘留出場單，還是等待進場的 Bracket Parent"""
        o = trade.order
        oid = int(getattr(o, "orderId", 0) or 0)
        parent_id = int(getattr(o, "parentId", 0) or 0)
        order_ref = str(getattr(o, "orderRef", "") or "")
        order_type = str(getattr(o, "orderType", "") or "")

        # 有 _ENTRY_ 標籤且為主單者，屬待成交開倉 Bracket
        if "_ENTRY_" in order_ref and parent_id == 0:
            return False

        # 若為主單 (parentId == 0) 且存在依附於它的子單，屬待成交開倉 Bracket (相容舊標籤)
        if parent_id == 0 and any(int(getattr(c.order, "parentId", 0) or 0) == oid for c in all_symbol_trades):
            return False

        # 若為子單 (parentId > 0)，檢查其母開倉單是否仍在掛單中
        if parent_id > 0:
            parent_alive = any(
                int(getattr(p.order, "orderId", 0) or 0) == parent_id
                for p in all_symbol_trades
            )
            if parent_alive:
                return False
            return True

        # 其餘所有空倉下的獨立 STP / GUARD_ / *_TP* / *_SL* / *_RUNNER* 均為殘留出場單
        if order_type in ("STP", "STP PRT", "TRAIL"):
            return True
        if order_ref.startswith("GUARD_") or any(tag in order_ref for tag in ("_TP", "_SL", "_RUNNER")):
            return True

        # 若無出場單特徵且為主單 (parentId == 0)，視為待成交進場單而非殘留出場單
        if parent_id == 0:
            return False

        return False

    def ensure_position_protection(self):
        """倉位與掛單全域守護：清理空倉殘留單、撤銷反向衝突單、修正超額掛單，並為裸倉補掛 OCA 止損止盈"""
        if not self.ib or not self.ib.isConnected():
            return

        now_ts = time.time()
        pos_v43, pos_v50 = self.get_real_positions()

        contract_mes = getattr(self, "contract_mes", None) or (SimpleNamespace(symbol="MES") if getattr(self, "symbol_mes", None) else None)
        contract_mnq = getattr(self, "contract_mnq", None) or (SimpleNamespace(symbol="MNQ") if getattr(self, "symbol_mnq", None) else None)

        targets = [
            ("MES", contract_mes, pos_v43 if (pos_v43 and pos_v43.get("symbol", "MES") == "MES") else None, self.active_engine_mes, 4.5),
            ("MNQ", contract_mnq, pos_v50 if (pos_v50 and pos_v50.get("symbol", "MNQ") == "MNQ") else None, self.active_engine_mnq, 15.0),
        ]
        if getattr(self, "contract_es", None):
            pos_es = pos_v43 if (pos_v43 and pos_v43.get("symbol") == "ES") else None
            targets.append(("ES", self.contract_es, pos_es, self.active_engine_mes, 4.5))

        for symbol, contract, pos, engine_inst, fallback_atr in targets:
            if not contract:
                continue

            sym_trades = self._get_symbol_open_trades(symbol)
            qty = int(pos.get("contracts", 0)) if pos else 0

            # -----------------------------------------------------------------
            # A. 空倉檢查：清理無主殘留出場單 & 超時未成交進場單 (> 15 分鐘，或 V11 > 5 分鐘)
            # -----------------------------------------------------------------
            if qty <= 0:
                if hasattr(self, "_stop_breach_first_seen"):
                    self._stop_breach_first_seen.pop(symbol, None)
                if hasattr(self, "_active_trade_meta"):
                    self._active_trade_meta.pop(symbol, None)
                if hasattr(self, "_last_sl_modify_ts"):
                    self._last_sl_modify_ts.pop(symbol, None)
                cancelled_any = False
                for t in sym_trades:
                    oid = int(getattr(t.order, "orderId", 0) or 0)
                    if self._is_orphan_exit_when_flat(t, sym_trades):
                        act = getattr(t.order, "action", "")
                        otype = getattr(t.order, "orderType", "")
                        oref = getattr(t.order, "orderRef", "")
                        if self._cancel_trade_safely(
                            t, symbol, 7003,
                            f"空倉下發現殘留出場單 ({otype} {act} {t.order.totalQuantity}口, ref={oref})，強制撤銷"
                        ):
                            cancelled_any = True
                    elif int(getattr(t.order, "parentId", 0) or 0) == 0:
                        first_seen = self._entry_order_first_seen.setdefault(oid, now_ts)
                        timeout_limit = 300.0 if getattr(self, "strategy_version", "").startswith(("v11", "v12", "v13")) else 900.0
                        if now_ts - first_seen > timeout_limit:
                            timeout_min = int(timeout_limit // 60)
                            if self._cancel_trade_safely(
                                t, symbol, 7004,
                                f"進場限價單超過 {timeout_min} 分鐘未成交，撤銷避免阻擋後續訊號 (CANCEL_NO_CHASE)"
                            ):
                                self._entry_order_first_seen.pop(oid, None)
                                if hasattr(self, "armed_setup") and symbol in self.armed_setup:
                                    self.armed_setup[symbol] = None
                                cancelled_any = True
                if cancelled_any:
                    self.ib.sleep(0.3)
                continue

            direction = pos.get("direction", "LONG")
            exit_action = "SELL" if direction == "LONG" else "BUY"

            # -----------------------------------------------------------------
            # B-0-a. V12.1 36小時持倉時間硬止損 (Time-based Exit, 36.0h)
            # 若部位持倉超過 36 小時仍未觸發 TP/SL，依市價平倉釋放保證金防範悶磨震盪
            # -----------------------------------------------------------------
            meta = getattr(self, "_active_trade_meta", {}).setdefault(symbol, {})
            is_v12_active = getattr(self, "strategy_version", "").startswith("v12") or meta.get("is_v12", False)
            is_v13_active = getattr(self, "strategy_version", "").startswith("v13") or meta.get("is_v13", False)
            if is_v12_active or is_v13_active:
                opened_at = meta.get("opened_at", 0.0)
                if opened_at <= 0:
                    meta["opened_at"] = now_ts
                    opened_at = now_ts
                dwell_sec = now_ts - opened_at
                if dwell_sec >= 36.0 * 3600.0:
                    dwell_hrs = dwell_sec / 3600.0
                    ver_tag_36h = "V13.0" if is_v13_active else "V12.1"
                    logger.warning(f"⏰ [{ver_tag_36h} 36h 時間平倉] {symbol} 持倉已達 {dwell_hrs:.1f} 小時 (>= 36.0h)，執行市價平倉釋放保證金！")
                    if is_v13_active and symbol == "MES":
                        self._v13_flat_mes_and_es(f"{ver_tag_36h} 36h時間止損 (已持有 {dwell_hrs:.1f}h)")
                    else:
                        self.emergency_flat_symbol(symbol, reason=f"{ver_tag_36h} 36h時間止損 (已持有 {dwell_hrs:.1f}h)")
                    continue

            # -----------------------------------------------------------------
            # B-0. 美盤開市頭 15 分鐘 (09:30–09:45 ET) 虧損部位限 1 張保護
            # 若開市前或開市初期持有多張部位且處於浮虧狀態，強制減倉至 1 口以防絞肉虧損擴大
            # -----------------------------------------------------------------
            try:
                et_now = datetime.now(ZoneInfo("America/New_York"))
            except Exception:
                et_now = datetime.now()
            cur_et_time = et_now.time()
            if dt_time(9, 30) <= cur_et_time < dt_time(9, 45):
                u_pnl = float(pos.get("unrealized_pnl", 0.0) or 0.0)
                if u_pnl <= 0 and qty > 1:
                    last_trim = getattr(self, "_last_open_shock_trim_ts", {}).get(symbol, 0.0)
                    if now_ts - last_trim > 30.0:
                        if not hasattr(self, "_last_open_shock_trim_ts"):
                            self._last_open_shock_trim_ts = {}
                        self._last_open_shock_trim_ts[symbol] = now_ts
                        trim_cnt = qty - 1
                        logger.warning(
                            f"🛡️ [開市避震保護] {symbol} 開市頭 15 分鐘持倉浮虧 USD ${u_pnl:.2f} 且持倉 {qty} 口，"
                            f"強制減倉 {trim_cnt} 口 (保留 1 口) 防範絞肉虧損擴大"
                        )
                        self._trim_position_to_one(symbol, pos, trim_cnt, reason="美盤開市頭15分鐘虧損限1張保護")
                        if hasattr(self, "incident_mgr") and self.incident_mgr:
                            self.incident_mgr.record_incident(
                                severity="WARNING",
                                category="TRADING",
                                code=7014,
                                message=f"美盤開市頭15分鐘避震保護：{symbol} 處於浮虧 USD ${u_pnl:.2f}，持倉 {qty} 口已減倉至 1 口",
                                details={"symbol": symbol, "retained_contracts": 1, "trimmed_contracts": trim_cnt, "unrealized_pnl": u_pnl},
                                source="SHOCK_ABSORBER"
                            )
                        # 減倉後重新抓取最新持倉快照與掛單
                        pos_v43, pos_v50 = self.get_real_positions()
                        pos = pos_v43 if symbol == "MES" else pos_v50
                        qty = int(pos.get("contracts", 0)) if pos else 0
                        sym_trades = self._get_symbol_open_trades(symbol)

            # -----------------------------------------------------------------
            # B. 有持倉檢查：撤銷錯誤方向掛單，對進行中的分梯 _ENTRY_ 父單保留 15 秒成交寬限期
            # -----------------------------------------------------------------
            wrong_dir_trades = [t for t in sym_trades if getattr(t.order, "action", "") != exit_action]
            cancelled_dirty = False
            for t in wrong_dir_trades:
                oid = int(getattr(t.order, "orderId", 0) or 0)
                pid = int(getattr(t.order, "parentId", 0) or 0)
                act = getattr(t.order, "action", "")
                otype = getattr(t.order, "orderType", "")
                oref = str(getattr(t.order, "orderRef", "") or "")
                if pid == 0 and "_ENTRY_" in oref:
                    first_seen = self._entry_order_first_seen.setdefault(oid, now_ts)
                    if (now_ts - first_seen) < 15.0:
                        continue
                    if self._cancel_trade_safely(
                        t, symbol, 7008,
                        f"分梯進場限價單部分成交後逾時 15 秒仍有殘餘未成交 ({otype} {act} {t.order.totalQuantity}口, ref={oref})，自動撤銷尾部進場掛單"
                    ):
                        self._entry_order_first_seen.pop(oid, None)
                        cancelled_dirty = True
                    continue

                if self._cancel_trade_safely(
                    t, symbol, 7002,
                    f"持倉為 {direction} (應平倉方向={exit_action})，撤銷反向衝突掛單 ({otype} {act} {t.order.totalQuantity}口, ref={oref})"
                ):
                    cancelled_dirty = True
            if cancelled_dirty:
                self.ib.sleep(0.3)
                sym_trades = self._get_symbol_open_trades(symbol)

            # -----------------------------------------------------------------
            # C. 檢查同方向平倉掛單是否超額 (排除尚在等待父單成交的未啟動子單)
            # -----------------------------------------------------------------
            pending_entry_parent_ids = {
                int(getattr(t.order, "orderId", 0) or 0)
                for t in sym_trades
                if int(getattr(t.order, "parentId", 0) or 0) == 0 and getattr(t.order, "action", "") != exit_action
            }
            exit_trades = [t for t in sym_trades if getattr(t.order, "action", "") == exit_action]
            active_exit_trades = [
                t for t in exit_trades
                if int(getattr(t.order, "parentId", 0) or 0) not in pending_entry_parent_ids
            ]
            sl_trades = [t for t in active_exit_trades if getattr(t.order, "orderType", "") in ("STP", "STP PRT", "TRAIL")]
            tp_trades = [t for t in active_exit_trades if getattr(t.order, "orderType", "") == "LMT"]
            all_sl_trades = [t for t in exit_trades if getattr(t.order, "orderType", "") in ("STP", "STP PRT", "TRAIL")]

            sl_qty = sum(int(t.order.totalQuantity) for t in sl_trades)
            tp_qty = sum(int(t.order.totalQuantity) for t in tp_trades)

            def _trim_excess(trade_list: List[Any], current_sum: int, kind_label: str) -> bool:
                if current_sum <= qty:
                    return False
                # 優先撤銷 GUARD_ 補掛單，其次撤銷最新/同口數多餘掛單，保留原始策略單
                ordered = sorted(
                    trade_list,
                    key=lambda x: (0 if str(getattr(x.order, "orderRef", "")).startswith("GUARD_") else 1, -int(getattr(x.order, "orderId", 0) or 0))
                )
                did_cancel = False
                rem = current_sum
                for tr in ordered:
                    if rem <= qty:
                        break
                    t_q = int(tr.order.totalQuantity)
                    if self._cancel_trade_safely(
                        tr, symbol, 7005,
                        f"{kind_label} 掛單總口數 ({current_sum}) 超出持倉 ({qty})，撤銷多餘掛單 {t_q} 口以防反手錯單"
                    ):
                        rem -= t_q
                        did_cancel = True
                return did_cancel

            trimmed_sl = _trim_excess(sl_trades, sl_qty, "止損 STP")
            trimmed_tp = _trim_excess(tp_trades, tp_qty, "止盈 LMT")
            if trimmed_sl or trimmed_tp:
                self.ib.sleep(0.3)
                sym_trades = self._get_symbol_open_trades(symbol)
                pending_entry_parent_ids = {
                    int(getattr(t.order, "orderId", 0) or 0)
                    for t in sym_trades
                    if int(getattr(t.order, "parentId", 0) or 0) == 0 and getattr(t.order, "action", "") != exit_action
                }
                exit_trades = [t for t in sym_trades if getattr(t.order, "action", "") == exit_action]
                active_exit_trades = [
                    t for t in exit_trades
                    if int(getattr(t.order, "parentId", 0) or 0) not in pending_entry_parent_ids
                ]
                sl_trades = [t for t in active_exit_trades if getattr(t.order, "orderType", "") in ("STP", "STP PRT", "TRAIL")]
                tp_trades = [t for t in active_exit_trades if getattr(t.order, "orderType", "") == "LMT"]
                all_sl_trades = [t for t in exit_trades if getattr(t.order, "orderType", "") in ("STP", "STP PRT", "TRAIL")]
                sl_qty = sum(int(t.order.totalQuantity) for t in sl_trades)
                tp_qty = sum(int(t.order.totalQuantity) for t in tp_trades)

            # -----------------------------------------------------------------
            # D. 軟體級防穿倉緊急市價止損 (Soft Hard-Stop Failsafe, Code 7007)
            # 防止 IBKR 模擬撮合或盤前掛單卡在 PreSubmitted 導致穿過止蝕價仍未平倉
            # -----------------------------------------------------------------
            if not hasattr(self, "_stop_breach_first_seen"):
                self._stop_breach_first_seen = {}
            if not hasattr(self, "_last_soft_stop_ts"):
                self._last_soft_stop_ts = {}

            sl_prices = []
            for t in (sl_trades or all_sl_trades):
                try:
                    ap = float(getattr(t.order, "auxPrice", 0.0) or 0.0)
                    if ap > 0:
                        sl_prices.append(ap)
                except (TypeError, ValueError):
                    pass

            # -----------------------------------------------------------------
            # D-0. 止損價差自動修復 (Stop Loss Harmonization - 徹底修復 ~27 點價差 Bug)
            # 當同一標的多張分批子單止損價出現異常分散 (> 0.50 pt for MES / > 1.00 pt for MNQ)
            # 自動校準至統一基準價，防止同一筆交易不同口數在不同價位止損
            # -----------------------------------------------------------------
            max_allowed_spread = 0.50 if symbol == "MES" else 1.00
            if len(sl_prices) > 1 and (max(sl_prices) - min(sl_prices)) > max_allowed_spread:
                meta = getattr(self, "_active_trade_meta", {}).get(symbol, {})
                target_sl = float(meta.get("current_sl") or 0.0)
                if target_sl <= 0:
                    if direction == "LONG":
                        target_sl = max(sl_prices) if meta.get("be_active") else min(sl_prices)
                    else:
                        target_sl = min(sl_prices) if meta.get("be_active") else max(sl_prices)

                # 確保 target_sl 相對於現價合理
                cur_mkt = float(pos.get("current_price") or 0.0)
                if cur_mkt > 0:
                    if direction == "LONG":
                        target_sl = min(target_sl, cur_mkt - max_allowed_spread)
                    else:
                        target_sl = max(target_sl, cur_mkt + max_allowed_spread)
                target_sl = self._round_to_tick(target_sl, 0.25)

                harmonized_count = 0
                for t in (sl_trades or all_sl_trades):
                    cur_ap = float(getattr(t.order, "auxPrice", 0.0) or 0.0)
                    if abs(cur_ap - target_sl) >= 0.25:
                        try:
                            t.order.auxPrice = target_sl
                            t.order.outsideRth = True
                            t.order.transmit = True
                            self.ib.placeOrder(contract, t.order)
                            harmonized_count += 1
                        except Exception as he:
                            logger.warning(f"修復 {symbol} 止損價差失敗: {he}")

                if harmonized_count > 0:
                    logger.warning(
                        f"🛡️ [止損價差修復] 發現 {symbol} 止損價差 ({max(sl_prices) - min(sl_prices):.2f} 點)，"
                        f"已自動校準 {harmonized_count} 張子單至統一基準 {target_sl:.2f}"
                    )
                    self.incident_mgr.record_incident(
                        severity="WARNING",
                        category="TRADING",
                        code=7011,
                        message=f"止損價差修復: 已校準 {symbol} {harmonized_count} 張子單止損價至 {target_sl:.2f}",
                        details={"symbol": symbol, "original_prices": sl_prices, "target_sl": target_sl},
                        source="POSITION_GUARDIAN"
                    )
                    sl_prices = [target_sl] * len(sl_prices)

            cur_mkt = float(pos.get("current_price") or 0.0)
            breach_tol = 0.50 if symbol == "MES" else 1.00
            breached = False
            sl_trigger = 0.0
            if sl_prices and cur_mkt > 0:
                if direction == "LONG":
                    # 軟體止蝕底線：以最深的原生止蝕價為基準，防止分梯保本單造成過早誤平
                    sl_trigger = min(sl_prices)
                    breached = cur_mkt <= (sl_trigger - breach_tol)
                else:
                    sl_trigger = max(sl_prices)
                    breached = cur_mkt >= (sl_trigger + breach_tol)

            if breached:
                first_breach = self._stop_breach_first_seen.setdefault(symbol, now_ts)
                dwell = now_ts - first_breach
                last_soft = self._last_soft_stop_ts.get(symbol, 0.0)
                if dwell >= 5.0 and (now_ts - last_soft) >= 15.0:
                    self._last_soft_stop_ts[symbol] = now_ts
                    self._stop_breach_first_seen.pop(symbol, None)
                    fail_msg = (
                        f"🚨 [軟體止蝕防穿倉 7007] {symbol} {direction} {qty} 口現價 ({cur_mkt:.2f}) "
                        f"已穿過原生止蝕價 ({sl_trigger:.2f}) 超過 {dwell:.1f} 秒仍未觸發，立即執行市價強制平倉！"
                    )
                    logger.critical(fail_msg)
                    self.incident_mgr.record_incident(
                        severity="CRITICAL",
                        category="TRADING",
                        code=7007,
                        message=fail_msg,
                        source="SOFT_STOP_FAILSAFE",
                        details={
                            "symbol": symbol,
                            "direction": direction,
                            "qty": qty,
                            "current_price": cur_mkt,
                            "stop_price": sl_trigger,
                            "dwell_seconds": round(dwell, 2),
                        },
                    )
                    self.emergency_flat_symbol(
                        symbol,
                        reason=f"軟體止蝕防穿倉保護 (現價 {cur_mkt:.2f} 穿過止蝕 {sl_trigger:.2f})",
                    )
                    continue
            else:
                self._stop_breach_first_seen.pop(symbol, None)

            if sl_qty >= qty:
                self._update_live_breakeven_and_trailing(symbol, contract, pos, sl_trades, now_ts)
                continue

            if sl_qty == 0 and pending_entry_parent_ids and sum(int(t.order.totalQuantity) for t in all_sl_trades) >= qty:
                continue

            last_ts = self._last_protect_ts.get(symbol, 0.0)
            if now_ts - last_ts < 60.0:
                continue
            self._last_protect_ts[symbol] = now_ts

            missing_qty = qty - sl_qty
            entry_p = float(pos.get("entry_price") or 0.0)
            cur_p = float(pos.get("current_price") or entry_p)
            if cur_p <= 0:
                continue

            atr = self._fetch_latest_atr(contract, fallback_atr)
            min_sl_dist = 18.0 if symbol == "MNQ" else 4.0
            sl_dist = max(min_sl_dist, atr * 0.82)
            min_buf = max(0.50, atr * 0.25)

            # 若有現存 SL 單或 meta current_sl，優先對齊現有基準，防止補掛產生價差
            meta = getattr(self, "_active_trade_meta", {}).get(symbol, {})
            existing_target_sl = None
            if sl_prices:
                existing_target_sl = sl_prices[0]
            elif meta.get("current_sl"):
                existing_target_sl = float(meta["current_sl"])

            if direction == "LONG":
                if existing_target_sl and existing_target_sl < cur_p:
                    sl_p = existing_target_sl
                else:
                    raw_sl = (entry_p - sl_dist) if entry_p > 0 else (cur_p - sl_dist)
                    sl_p = self._round_to_tick(min(raw_sl, cur_p - min_buf), 0.25)
                raw_tp1 = max((entry_p if entry_p > 0 else cur_p) + sl_dist * 1.55, cur_p + 0.50)
                raw_tp2 = max((entry_p if entry_p > 0 else cur_p) + sl_dist * 3.10, raw_tp1 + 0.50)
                raw_run = max((entry_p if entry_p > 0 else cur_p) + sl_dist * 5.50, raw_tp2 + 0.50)
            else:
                if existing_target_sl and existing_target_sl > cur_p:
                    sl_p = existing_target_sl
                else:
                    raw_sl = (entry_p + sl_dist) if entry_p > 0 else (cur_p + sl_dist)
                    sl_p = self._round_to_tick(max(raw_sl, cur_p + min_buf), 0.25)
                raw_tp1 = min((entry_p if entry_p > 0 else cur_p) - sl_dist * 1.55, cur_p - 0.50)
                raw_tp2 = min((entry_p if entry_p > 0 else cur_p) - sl_dist * 3.10, raw_tp1 - 0.50)
                raw_run = min((entry_p if entry_p > 0 else cur_p) - sl_dist * 5.50, raw_tp2 - 0.50)

            tp1_p = self._round_to_tick(raw_tp1, 0.25)
            tp2_p = self._round_to_tick(raw_tp2, 0.25)
            runner_p = self._round_to_tick(raw_run, 0.25)

            # 若舊有 TP 沒有綁定 OCA (例如遺留裸 TP 單)，趁現在同步補掛完整 OCA 並清理未綁定 TP
            unlinked_tps = [t for t in tp_trades if not getattr(t.order, "ocaGroup", "")]
            if sl_qty == 0 and tp_qty > 0 and len(unlinked_tps) == len(tp_trades):
                for t in unlinked_tps:
                    self._cancel_trade_safely(
                        t, symbol, 7006,
                        f"清理未綁定 OCA 之獨立止盈單 (ref={getattr(t.order, 'orderRef', '')})，改為完整 SL+TP OCA 保護組"
                    )
                tp_qty = 0

            need_tp = (tp_qty == 0)
            if need_tp:
                cnt_a, cnt_b, cnt_c = engine_inst.calculate_tranches(missing_qty)
                if missing_qty == 1:
                    specs = [(1, tp2_p, "TP2")]
                else:
                    specs = []
                    if cnt_a > 0:
                        specs.append((int(cnt_a), tp1_p, "TP1"))
                    if cnt_b > 0:
                        specs.append((int(cnt_b), tp2_p, "TP2"))
                    if cnt_c > 0:
                        specs.append((int(cnt_c), runner_p, "RUNNER"))
            else:
                specs = [(missing_qty, None, "SL_ONLY")]

            placed_ids = []
            ts_tag = int(now_ts)
            for idx, (t_qty, t_tp, t_tag) in enumerate(specs):
                oca_name = f"GUARD_{symbol}_{ts_tag}_{idx}"
                sl_o = StopOrder(
                    action=exit_action,
                    totalQuantity=t_qty,
                    stopPrice=sl_p,
                    tif="GTC",
                    outsideRth=True
                )
                sl_o.orderId = self.ib.client.getReqId()
                sl_o.orderRef = f"GUARD_{symbol}_SL_{t_tag}"
                if t_tp is not None:
                    sl_o.ocaGroup = oca_name
                    sl_o.ocaType = 1
                self.ib.placeOrder(contract, sl_o)
                placed_ids.append(sl_o.orderId)

                if t_tp is not None:
                    tp_o = LimitOrder(
                        action=exit_action,
                        totalQuantity=t_qty,
                        lmtPrice=t_tp,
                        tif="GTC",
                        outsideRth=True
                    )
                    tp_o.orderId = self.ib.client.getReqId()
                    tp_o.orderRef = f"GUARD_{symbol}_TP_{t_tag}"
                    tp_o.ocaGroup = oca_name
                    tp_o.ocaType = 1
                    self.ib.placeOrder(contract, tp_o)
                    placed_ids.append(tp_o.orderId)

            msg = (
                f"🛡️ [裸倉自動補掛] {symbol} {direction} {qty} 口缺少止損保護 (SL={sl_qty}, TP={tp_qty})，"
                f"已自動補掛 {missing_qty} 口 STP @ {sl_p:.2f}" + (f" 及 OCA 止盈保護 (OrderIds: {placed_ids})" if need_tp else f" (OrderIds: {placed_ids})")
            )
            logger.warning(msg)
            self.incident_mgr.record_incident(
                severity="WARNING",
                category="TRADING",
                code=7001,
                message=msg,
                source="POSITION_GUARDIAN",
                details={"symbol": symbol, "qty": qty, "sl_price": sl_p, "need_tp": need_tp, "order_ids": placed_ids}
            )

    def _update_live_breakeven_and_trailing(
        self,
        symbol: str,
        contract: Any,
        pos: Dict[str, Any],
        sl_trades: List[Any],
        now_ts: float
    ):
        """TP1(1.55R) 觸及後將剩餘倉位 STP 單調移至保本 (BE +/- 0.25)，TP2(3.10R) 後啟動 Runner 追蹤止盈"""
        if not sl_trades:
            return
        entry_p = float(pos.get("entry_price") or 0.0)
        cur_mkt = float(pos.get("current_price") or 0.0)
        direction = pos.get("direction", "LONG")
        if entry_p <= 0 or cur_mkt <= 0:
            return

        mod_map = getattr(self, "_last_sl_modify_ts", None)
        if mod_map is None:
            self._last_sl_modify_ts = {}
            mod_map = self._last_sl_modify_ts
        if now_ts - mod_map.get(symbol, 0.0) < 10.0:
            return

        meta_map = getattr(self, "_active_trade_meta", None)
        if meta_map is None:
            self._active_trade_meta = {}
            meta_map = self._active_trade_meta
        meta = meta_map.get(symbol)

        sl_prices = [
            float(getattr(t.order, "auxPrice", 0.0) or 0.0)
            for t in sl_trades
            if float(getattr(t.order, "auxPrice", 0.0) or 0.0) > 0
        ]
        if not sl_prices:
            return

        if not meta or meta.get("direction") != direction:
            init_sl = min(sl_prices) if direction == "LONG" else max(sl_prices)
            inferred_dist = (entry_p - init_sl) if direction == "LONG" else (init_sl - entry_p)
            if inferred_dist < 2.0 or inferred_dist > 250.0:
                return
            is_v12_guess = getattr(self, "strategy_version", "").startswith("v12")
            is_v13_guess = getattr(self, "strategy_version", "").startswith("v13")
            tp1_ratio = 1.50 if (is_v12_guess or is_v13_guess) else 1.55
            tp2_ratio = 2.80 if (is_v12_guess or is_v13_guess) else 3.10
            meta = {
                "direction": direction,
                "entry": entry_p,
                "init_sl": init_sl,
                "sl_dist": inferred_dist,
                "tp1": self._round_to_tick(entry_p + (tp1_ratio * inferred_dist if direction == "LONG" else -tp1_ratio * inferred_dist), 0.25),
                "tp2": self._round_to_tick(entry_p + (tp2_ratio * inferred_dist if direction == "LONG" else -tp2_ratio * inferred_dist), 0.25),
                "be_active": False,
                "trailing_active": False,
                "is_v12": is_v12_guess,
                "is_v13": is_v13_guess,
            }
            meta_map[symbol] = meta

        tp1_p = float(meta.get("tp1") or 0.0)
        tp2_p = float(meta.get("tp2") or 0.0)
        if tp1_p <= 0 or tp2_p <= 0:
            return

        is_v12_trade = meta.get("is_v12", False) or meta.get("is_v13", False) or getattr(self, "strategy_version", "").startswith(("v12", "v13"))
        be_buf = float(meta.get("be_buf", 0.75 if is_v12_trade else 0.25))
        trail_coeff = float(meta.get("trail_coeff", 0.55 if is_v12_trade else 0.50))
        trail_min_gap = float(meta.get("trail_min_gap", 2.0 if is_v12_trade else 0.50))
        sl_dist = float(meta.get("sl_dist", abs(entry_p - float(meta.get("init_sl", entry_p)))))

        if direction == "LONG":
            tp1_hit = bool(meta.get("be_active")) or bool(meta.get("tp1_active")) or (cur_mkt >= tp1_p)
            tp2_hit = bool(meta.get("trailing_active")) or (cur_mkt >= tp2_p)
            if not tp1_hit:
                return

            if is_v12_trade:
                # V12.0: TP1(+1.5R) 觸及後將剩餘 SL 調至 -0.20R，TP2(+3.0R) 觸及後移至保本(+0.75 pt)並啟動 0.55 Runner 追蹤止盈
                if tp2_hit:
                    be_target = self._round_to_tick(entry_p + be_buf, 0.25)
                    trail_sl = self._round_to_tick(tp1_p + max(0.0, cur_mkt - tp2_p) * trail_coeff, 0.25)
                    desired_sl = max(be_target, trail_sl)
                    desired_sl = min(desired_sl, self._round_to_tick(cur_mkt - trail_min_gap, 0.25))
                else:
                    desired_sl = self._round_to_tick(entry_p - 0.20 * sl_dist, 0.25)
            else:
                be_target = self._round_to_tick(entry_p + 0.25, 0.25)
                desired_sl = be_target
                if tp2_hit:
                    trail_sl = self._round_to_tick(tp1_p + max(0.0, cur_mkt - tp2_p) * 0.5, 0.25)
                    desired_sl = max(be_target, trail_sl)
                desired_sl = min(desired_sl, self._round_to_tick(cur_mkt - 0.50, 0.25))
        else:
            tp1_hit = bool(meta.get("be_active")) or bool(meta.get("tp1_active")) or (cur_mkt <= tp1_p)
            tp2_hit = bool(meta.get("trailing_active")) or (cur_mkt <= tp2_p)
            if not tp1_hit:
                return

            if is_v12_trade:
                if tp2_hit:
                    be_target = self._round_to_tick(entry_p - be_buf, 0.25)
                    trail_sl = self._round_to_tick(tp1_p - max(0.0, tp2_p - cur_mkt) * trail_coeff, 0.25)
                    desired_sl = min(be_target, trail_sl)
                    desired_sl = max(desired_sl, self._round_to_tick(cur_mkt + trail_min_gap, 0.25))
                else:
                    desired_sl = self._round_to_tick(entry_p + 0.20 * sl_dist, 0.25)
            else:
                be_target = self._round_to_tick(entry_p - 0.25, 0.25)
                desired_sl = be_target
                if tp2_hit:
                    trail_sl = self._round_to_tick(tp1_p - max(0.0, tp2_p - cur_mkt) * 0.5, 0.25)
                    desired_sl = min(be_target, trail_sl)
                desired_sl = max(desired_sl, self._round_to_tick(cur_mkt + 0.50, 0.25))

        meta["tp1_active"] = True
        if tp2_hit or not is_v12_trade:
            meta["be_active"] = True
        if tp2_hit:
            meta["trailing_active"] = True
        meta["current_sl"] = desired_sl

        modified_ids = []
        for t in sl_trades:
            cur_sl = float(getattr(t.order, "auxPrice", 0.0) or 0.0)
            if cur_sl <= 0:
                continue
            improved = (desired_sl >= cur_sl + 0.25) if direction == "LONG" else (desired_sl <= cur_sl - 0.25)
            if not improved:
                continue
            try:
                t.order.auxPrice = desired_sl
                t.order.outsideRth = True
                t.order.transmit = True
                self.ib.placeOrder(contract, t.order)
                oid = getattr(t.order, "orderId", 0)
                if oid:
                    modified_ids.append(oid)
                    if hasattr(self, "_order_exit_reasons"):
                        if tp2_hit:
                            self._order_exit_reasons[oid] = "⚡ 追蹤止盈 (Trailing Stop)"
                        elif is_v12_trade and not meta.get("be_active"):
                            self._order_exit_reasons[oid] = "🛡️ TP1 風險收窄 (-0.2R SL)"
                        else:
                            self._order_exit_reasons[oid] = "🛡️ 保本平倉 (Breakeven)"
            except Exception as me:
                logger.warning(f"移動 {symbol} 保本/追蹤止損失敗: {me}")

        if modified_ids:
            mod_map[symbol] = now_ts
            if tp2_hit:
                stage = "追蹤止盈"
            elif is_v12_trade and not meta.get("be_active"):
                stage = "TP1 風險收窄 (-0.2R)"
            else:
                stage = "保本保護 (BE)"
            logger.info(
                f"⚡ [{stage} 啟動] {symbol} {direction} 現價 {cur_mkt:.2f} 已達目標，將 {len(modified_ids)} 張 STP 單調移至 {desired_sl:.2f} (OrderIds: {modified_ids})"
            )

    def _can_query_hist_bar(self, symbol: str, now_ts: float) -> bool:
        """檢查是否允許發起 5m 歷史 K 棒查詢（失敗指數退避 + 同 5 分鐘週期去重）"""
        streak_map = getattr(self, "_hist_fail_streak", {})
        fail_ts_map = getattr(self, "_last_hist_fail_ts", {})
        bucket_map = getattr(self, "_last_eval_bucket", {})

        streak = int(streak_map.get(symbol, 0))
        if streak > 0:
            cooldown = min(300.0, 60.0 * (2 ** (streak - 1)))
            if now_ts - fail_ts_map.get(symbol, 0.0) < cooldown:
                return False

        cur_bucket = int(now_ts // 300)
        if bucket_map.get(symbol) == cur_bucket:
            return False
        if symbol in bucket_map and (now_ts % 300.0) < 4.0:
            return False
        return True

    def _record_hist_failure(self, symbol: str, now_ts: float) -> float:
        """記錄歷史 K 棒查詢失敗並計算下次退避冷卻秒數 (60s -> 120s -> 240s -> 300s)"""
        streak_map = getattr(self, "_hist_fail_streak", None)
        if streak_map is None:
            self._hist_fail_streak = {}
            streak_map = self._hist_fail_streak
        fail_ts_map = getattr(self, "_last_hist_fail_ts", None)
        if fail_ts_map is None:
            self._last_hist_fail_ts = {}
            fail_ts_map = self._last_hist_fail_ts

        streak = int(streak_map.get(symbol, 0)) + 1
        streak_map[symbol] = streak
        fail_ts_map[symbol] = now_ts
        cooldown = min(300.0, 60.0 * (2 ** (streak - 1)))

        if (
            int(streak_map.get("MES", 0)) >= 4
            and int(streak_map.get("MNQ", 0)) >= 4
            and getattr(self, "market_data_status", "REAL_TIME") != "COMPETING_SESSION"
            and (now_ts - getattr(self, "_last_hmds_recovery_ts", 0.0)) >= 1800.0
        ):
            self._last_hmds_recovery_ts = now_ts
            streak_map["MES"] = 0
            streak_map["MNQ"] = 0
            logger.warning(
                "🔄 [HMDS 長期假死自癒] MES/MNQ 連續多次歷史數據逾時 (ushmds 未響應)，主動重連 IB Gateway 刷新數據農場連線..."
            )
            try:
                if getattr(self, "ib", None) and self.ib.isConnected():
                    self.ib.disconnect()
            except Exception:
                pass
            self.is_connected = False
            self.is_reconnecting = True

        return cooldown

    def _log_bar_scan_diagnostics(self, symbol: str, df: pd.DataFrame, last_idx: int, macro: Dict[str, Any], now_ts: float):
        """每 15 分鐘輸出一次 5m 策略掃描摘要，讓診斷日誌明確呈現評估狀態與未開倉原因"""
        log_map = getattr(self, "_last_scan_log_ts", None)
        if log_map is None:
            self._last_scan_log_ts = {}
            log_map = self._last_scan_log_ts
        if now_ts - log_map.get(symbol, 0.0) < 890.0:
            return
        log_map[symbol] = now_ts

        row = df.iloc[last_idx]
        c = float(row.get("close", 0.0) or 0.0)
        o = float(row.get("open", 0.0) or 0.0)
        h = float(row.get("high", 0.0) or 0.0)
        l = float(row.get("low", 0.0) or 0.0)
        e20 = float(row.get("ema20", c) or c)
        e50 = float(row.get("ema50", c) or c)
        atr = max(1.0, float(row.get("atr", 1.0) or 1.0))
        adx_1h = float(row.get("adx_1h", macro.get("adx_1h", 20.0)) or 20.0)
        m_long = bool(macro.get("long", True))
        m_short = bool(macro.get("short", True))

        reasons = []
        if e20 > e50 and not m_long:
            reasons.append("5m均線多頭但4H僅准做空")
        elif e20 < e50 and not m_short:
            reasons.append("5m均線空頭但4H僅准做多")
        elif m_long and e20 > e50:
            if l > e20 + 0.25 * atr:
                reasons.append("未回踩5mEMA20多頭支撐帶")
            elif not (c > o and c > e20):
                reasons.append("回踩尚未收陽站上EMA20")
        elif m_short and e20 < e50:
            if h < e20 - 0.25 * atr:
                reasons.append("未回彈至5mEMA20空頭壓力帶")
            elif not (c < o and c < e20):
                reasons.append("回彈尚未收陰跌破EMA20")

        if adx_1h > 30.0:
            reasons.append(f"1H_ADX({adx_1h:.1f})>30禁R2逆勢")
        reason_txt = " / ".join(reasons) if reasons else "未符合R1/R2進場條件"
        logger.info(
            f"🔎 [V9.3 {symbol} 5m掃描] Bar={df.index[last_idx]} | 收盤 {c:.2f} | "
            f"5mEMA20 {e20:.2f} vs EMA50 {e50:.2f} | 4H多:{m_long} 空:{m_short} | {reason_txt}"
        )

    def _has_es_position(self) -> bool:
        """檢查帳戶是否持有 ES 合約部位（V13 單倉的 ES 分倉）"""
        try:
            for p in self.ib.positions(self.account_id):
                if getattr(p.contract, "symbol", "") == "ES" and p.position != 0:
                    return True
        except Exception:
            pass
        return bool(getattr(self, "_active_trade_meta", {}).get("ES"))

    def _v13_flat_mes_and_es(self, reason: str) -> bool:
        """
        V13 單倉平倉：平 MES 主倉＋ES 分倉（如有）。
        回傳 True 僅當兩者皆成功（或無倉可平）；任一失敗回傳 False，呼叫方不得開新倉。
        """
        res_mes = self.emergency_flat_symbol("MES", reason=reason)
        if not isinstance(res_mes, dict) or res_mes.get("status") != "ok":
            logger.error(f"[V13 平倉中止] MES 平倉失敗，保留舊倉不開新倉: {res_mes}")
            return False
        if getattr(self, "contract_es", None) and self._has_es_position():
            res_es = self.emergency_flat_symbol("ES", reason=f"{reason} (ES分倉)")
            if not isinstance(res_es, dict) or res_es.get("status") != "ok":
                logger.error(f"[V13 平倉警告] ES 分倉平倉異常，請人工檢查殘留持倉: {res_es}")
                return False
        return True

    # ------------------------------------------------------------------
    # V13.0 單倉優先權強制切換 (PREEMPT_AND_SWITCH) — 安全順序版
    # 回測設計 preempt_only_when_entry_limit_touched：
    #   1. 新訊號出現時先武裝（舊倉保留），監聽即時報價是否觸及新倉
    #      entry_limit_price（300 秒內，多單 price <= limit；空單 price >= limit）。
    #   2. 觸價後：(a) 撤舊倉全部附屬單並等 IBKR Cancelled 確認
    #      (b) 市價平舊倉 (MES + ES) (c) 驗證淨持倉歸零
    #      (d) 依凍結的武裝設定開新倉 (build_v13_0_trade_plan 路由)。
    #   3. 300 秒內未觸價：放棄切換、保留舊倉不動。
    # 任一步驟失敗即中止、不開新倉（帳戶保持空倉或保留舊倉的安全態）。
    # ------------------------------------------------------------------
    def _v13_get_mes_es_quantities(self):
        """回傳 (MES 口數, ES 口數) 淨持倉；未連線或查詢失敗回傳 (None, None)。"""
        ib = getattr(self, "ib", None)
        if not ib or not ib.isConnected():
            return None, None
        try:
            mes_qty = 0
            es_qty = 0
            for p in ib.positions(self.account_id):
                sym = getattr(p.contract, "symbol", "")
                qty = int(getattr(p, "position", 0) or 0)
                if sym == "MES":
                    mes_qty = abs(qty)
                elif sym == "ES":
                    es_qty = abs(qty)
            return mes_qty, es_qty
        except Exception:
            return None, None

    def _v13_wait_orders_terminal(self, order_ids, timeout_sec=15.0) -> bool:
        """等待指定訂單全部進入終結狀態 (Cancelled/ApiCancelled/Filled/Inactive)
        或自 openTrades 消失；逾時回傳 False。"""
        if not order_ids:
            return True
        pending = set(int(i) for i in order_ids if int(i) > 0)
        if not pending:
            return True
        terminal = {"Cancelled", "ApiCancelled", "Filled", "Inactive"}
        deadline = time.time() + max(1.0, float(timeout_sec))
        while time.time() < deadline:
            try:
                open_trades = self.ib.openTrades() if self.ib else []
            except Exception:
                open_trades = []
            still_open = set()
            for t in open_trades or []:
                oid = int(getattr(t.order, "orderId", 0) or 0)
                if oid in pending:
                    st = getattr(getattr(t, "orderStatus", None), "status", "") or ""
                    if st not in terminal:
                        still_open.add(oid)
            if not still_open:
                return True
            if self.ib is not None and hasattr(self.ib, "sleep"):
                self.ib.sleep(0.5)
            else:
                time.sleep(0.5)
        return False

    def _v13_verify_net_zero(self, timeout_sec=10.0) -> bool:
        """輪詢 MES/ES 淨持倉直至雙雙歸零（或逾時回傳 False）。"""
        deadline = time.time() + max(1.0, float(timeout_sec))
        while True:
            mes_qty, es_qty = self._v13_get_mes_es_quantities()
            if mes_qty is not None and mes_qty == 0 and es_qty == 0:
                return True
            if time.time() >= deadline:
                return False
            if self.ib is not None and hasattr(self.ib, "sleep"):
                self.ib.sleep(0.5)
            else:
                time.sleep(0.5)

    def _v13_has_pending_preempt(self, symbol: str) -> bool:
        return bool(getattr(self, "_v13_pending_preempt", {}).get(symbol))

    def _v13_abort_preempt(self, symbol: str, state: Dict[str, Any], reason: str):
        """中止切換：清除待處理狀態、記錄錯誤事件、設 120 秒防重試冷卻；舊倉保留（若仍在）。"""
        getattr(self, "_v13_pending_preempt", {}).pop(symbol, None)
        if not hasattr(self, "_v13_preempt_cooldown_until"):
            self._v13_preempt_cooldown_until = {}
        self._v13_preempt_cooldown_until[symbol] = time.time() + 120.0
        logger.error(
            f"❌ [V13 強切中止] {symbol} {state.get('old_subsystem')} -> {state.get('new_subsystem')}：{reason}；"
            f"未開新倉，保留舊倉（若仍在）"
        )
        try:
            if hasattr(self, "incident_mgr") and self.incident_mgr:
                self.incident_mgr.record_incident(
                    severity="ERROR", category="TRADING", code=7023,
                    message=f"[V13 強切中止] {symbol} {state.get('old_subsystem')}->{state.get('new_subsystem')}：{reason}；未開新倉",
                    source="V13_SCHEDULER",
                    details={"symbol": symbol, "old_subsystem": state.get("old_subsystem"), "new_subsystem": state.get("new_subsystem"), "reason": reason},
                )
        except Exception:
            pass

    def _v13_signal_from_setup(self, setup: Dict[str, Any]):
        """由凍結的武裝設定重建 TradeSignal（與 _evaluate_symbol_bar MTF 下單路徑同構）。"""
        entry_p = self._round_to_tick(setup["setup_price"], 0.25)
        sl_dist = float(setup["sl_dist"])
        tp1_dist = float(setup["tp1_dist"])
        tp2_dist = float(setup["tp2_dist"])
        direction = setup["direction"]
        sign = 1.0 if direction == Direction.LONG else -1.0
        sl_p = self._round_to_tick(entry_p - sign * sl_dist, 0.25)
        tp1_p = self._round_to_tick(entry_p + sign * tp1_dist, 0.25)
        tp2_p = self._round_to_tick(entry_p + sign * tp2_dist, 0.25)
        v_sig = TradeSignal(
            timestamp=pd.to_datetime(setup["setup_time"]),
            signal_type=setup["signal_type"],
            direction=direction,
            entry_price=entry_p,
            sl_price=sl_p,
            tp1_price=tp1_p,
            tp2_price=tp2_p,
            weighted_rr=2.5,
            contracts=setup["contracts"],
            momentum=MomentumSnapshot.STRONG,
            entry_bar_body=0.0,
            atr=setup["atr_1h"],
        )
        v_sig.runner_price = setup.get("runner_price")
        v_sig.rule_code = setup.get("rule_code", "R2")
        setattr(v_sig, "subsystem", setup.get("subsystem", "S1_V11_1_BOX"))
        v_sig.sl_dist = sl_dist
        v_sig.tp1_dist = tp1_dist
        v_sig.tp2_dist = tp2_dist
        v_sig.split_lots = setup["split_lots"]
        setattr(v_sig, "routed_contracts", setup.get("routed_contracts"))
        setattr(v_sig, "throttle_mult", setup.get("throttle_mult", 1.0))
        setattr(v_sig, "order_type", setup.get("order_type", "LIMIT"))
        setattr(v_sig, "timeout_seconds", setup.get("timeout_seconds", 300))
        return v_sig

    def _v13_arm_preempt(self, symbol: str, pos: Dict[str, Any], orders: List[Dict[str, Any]], engine_inst: Any, pool_usd: float, now_ts: float) -> bool:
        """
        V13.0 強切武裝（第 1 步：只武裝、不平倉）：
        - 僅在 v13 模式、MES 持倉、無待成交進場單時執行。
        - 以當前 1H 訊號評估新子系統；若新子系統優先權嚴格高於現有持倉子系統，
          凍結武裝設定（entry_limit_price = 1H 收盤價）並啟動 300 秒觸價監控，
          舊倉完整保留；回傳 True。
        - 若已有待觸價強切：僅當新訊號優先權嚴格更高才取代，否則保留原武裝。
        - 若無更高優先權訊號或現有持倉無子系統記錄，回傳 False（維持舊倉）。
        """
        if not getattr(self, "strategy_version", "").startswith("v13"):
            return False
        if symbol != "MES":
            return False
        if not pos or int(pos.get("contracts", 0)) <= 0:
            return False
        if orders:
            return False
        meta = getattr(self, "_active_trade_meta", {}).get(symbol, {}) or {}
        active_subsystem = meta.get("subsystem")
        if not active_subsystem:
            # 重啟後由實盤訂單重建的 meta 無子系統記錄：無法判斷優先權，保守不切換
            return False
        if getattr(self, "_v13_preempt_cooldown_until", {}).get(symbol, 0.0) > now_ts:
            return False
        try:
            setup = self.evaluate_1h_setup(symbol, self.contract_mes, engine_inst, pool_usd, getattr(self, "_consecutive_losses_today", 0))
        except Exception as e:
            logger.warning(f"[V13 強切評估異常] {symbol}: {e}")
            return False
        if not setup or not setup.get("is_armed"):
            return False
        new_subsystem = setup.get("subsystem", setup.get("rule_code"))
        if not new_subsystem:
            return False
        try:
            from strategies.defense_champion_v13_0.v13_0_official_live import decide_scheduler_action, get_priority_rank_map
            dir_val = setup.get("direction")
            dir_str = dir_val.name if hasattr(dir_val, "name") else str(dir_val)
            decision = decide_scheduler_action(
                [(new_subsystem, dir_str)],
                active_subsystem=active_subsystem,
                cfg=getattr(engine_inst, "raw_cfg", None),
            )
        except Exception as e:
            logger.warning(f"[V13 強切決策異常] {symbol}: {e}")
            return False
        if not isinstance(decision, dict) or decision.get("action") != "PREEMPT_AND_SWITCH":
            return False
        # 若已有待觸價強切：僅當新訊號優先權嚴格更高才取代，否則保留原武裝
        pending = getattr(self, "_v13_pending_preempt", {}).get(symbol)
        if pending:
            try:
                prio = get_priority_rank_map(getattr(engine_inst, "raw_cfg", None))
                if prio.get(new_subsystem, 99) >= prio.get(pending["new_subsystem"], 99):
                    return False
                logger.warning(
                    f"⚡ [V13 強切武裝取代] {symbol} 待觸價 {pending['new_subsystem']} 被更高優先權 {new_subsystem} 取代"
                )
            except Exception:
                return False
        entry_limit = self._round_to_tick(float(setup["setup_price"]), 0.25)
        mes_qty, es_qty = self._v13_get_mes_es_quantities()
        old_micro = int(pos.get("contracts", 0))
        if mes_qty is not None:
            old_micro = int(mes_qty) + int(es_qty) * 10
        frozen = {
            "setup_price": float(setup["setup_price"]),
            "direction": setup["direction"],
            "subsystem": new_subsystem,
            "rule_code": setup.get("rule_code", "R2"),
            "signal_type": setup.get("signal_type"),
            "setup_time": setup.get("setup_time"),
            "atr_1h": float(setup.get("atr_1h", 0.0)),
            "sl_dist": float(setup["sl_dist"]),
            "tp1_dist": float(setup["tp1_dist"]),
            "tp2_dist": float(setup["tp2_dist"]),
            "contracts": int(setup["contracts"]),
            "split_lots": setup.get("split_lots"),
            "routed_contracts": setup.get("routed_contracts"),
            "throttle_mult": setup.get("throttle_mult", 1.0),
            "order_type": setup.get("order_type", "LIMIT"),
            "timeout_seconds": setup.get("timeout_seconds", 300),
            "runner_price": setup.get("runner_price"),
        }
        if not hasattr(self, "_v13_pending_preempt"):
            self._v13_pending_preempt = {}
        self._v13_pending_preempt[symbol] = {
            "old_subsystem": active_subsystem,
            "old_direction": meta.get("direction"),
            "old_micro_lots": old_micro,
            "new_subsystem": new_subsystem,
            "direction": dir_str,
            "entry_limit_price": entry_limit,
            "armed_ts": now_ts,
            "deadline_ts": now_ts + 300.0,
            "setup": frozen,
        }
        logger.warning(
            f"⚡ [V13 強切武裝・待觸價] {symbol} 現有持倉 {active_subsystem} ({meta.get('direction')}) -> 新訊號 {new_subsystem} {dir_str} | "
            f"觸價位 {entry_limit:.2f}（300 秒內觸及才執行切換；逾時放棄、保留舊倉）"
        )
        try:
            if hasattr(self, "incident_mgr") and self.incident_mgr:
                self.incident_mgr.record_incident(
                    severity="WARNING", category="TRADING", code=7020,
                    message=f"[V13 強切武裝] {symbol} {active_subsystem} -> {new_subsystem} {dir_str}，觸價位 {entry_limit:.2f}，300 秒監控中（舊倉保留）",
                    source="V13_SCHEDULER",
                    details={"symbol": symbol, "old_subsystem": active_subsystem, "new_subsystem": new_subsystem, "direction": dir_str, "entry_limit_price": entry_limit, "deadline_ts": now_ts + 300.0},
                )
        except Exception:
            pass
        return True

    def _v13_poll_pending_preempt(self, symbol: str, now_ts: float) -> bool:
        """
        待觸價強切輪詢（第 2 步）：逾時放棄（保留舊倉）或觸價執行切換。
        回傳 True 僅當切換成功執行（舊倉已平、新倉進場單已下發）。
        即時報價源：sync_account_and_market 每 2 秒自 IBKR Ticker 刷新的 self.price_mes
        （marketPrice → last → close），與掛單成交判定同一報價源。
        """
        if not getattr(self, "strategy_version", "").startswith("v13"):
            return False
        if symbol != "MES":
            return False
        state = getattr(self, "_v13_pending_preempt", {}).get(symbol)
        if not state:
            return False
        # 1. 300 秒逾時：放棄切換、保留舊倉
        if now_ts >= float(state["deadline_ts"]):
            getattr(self, "_v13_pending_preempt", {}).pop(symbol, None)
            logger.warning(
                f"⏰ [V13 強切放棄・逾時未觸價] {symbol} {state['old_subsystem']} -> {state['new_subsystem']} {state['direction']} "
                f"觸價位 {state['entry_limit_price']:.2f} 於 300 秒內未觸及，放棄切換、保留舊倉不動"
            )
            try:
                if hasattr(self, "incident_mgr") and self.incident_mgr:
                    self.incident_mgr.record_incident(
                        severity="WARNING", category="TRADING", code=7022,
                        message=f"[V13 強切放棄] {symbol} {state['old_subsystem']}->{state['new_subsystem']} 300 秒內未觸及 {state['entry_limit_price']:.2f}，保留舊倉",
                        source="V13_SCHEDULER",
                        details={"symbol": symbol, "old_subsystem": state["old_subsystem"], "new_subsystem": state["new_subsystem"], "entry_limit_price": state["entry_limit_price"]},
                    )
            except Exception:
                pass
            return False
        # 2. 即時報價觸價檢查：多單 price <= limit；空單 price >= limit
        price = float(getattr(self, "price_mes", 0.0) or 0.0)
        if price <= 0:
            return False
        limit = float(state["entry_limit_price"])
        direction = state["direction"]
        touched = (price <= limit) if direction == "LONG" else (price >= limit)
        if not touched:
            return False
        return self._v13_execute_preempt_switch(symbol, state, now_ts, live_price=price)

    def _v13_execute_preempt_switch(self, symbol: str, state: Dict[str, Any], now_ts: float, live_price: float = 0.0) -> bool:
        """
        觸價後安全切換（第 3 步）：
        (a) 撤銷舊倉全部附屬掛單 (SL/TP1/TP2/Runner, MES+ES)，等待 IBKR Cancelled 確認；
        (b) 市價平舊倉 (MES + ES 分倉)；
        (c) 驗證 MES/ES 淨持倉歸零；
        (d) 依凍結的武裝設定開新倉 (build_v13_0_trade_plan 路由 + 梯次止盈/止損)。
        任一步驟失敗即中止、不開新倉；成功後設 300 秒防反覆冷卻。
        """
        if getattr(self, "_v13_preempt_executing", False):
            return False
        self._v13_preempt_executing = True
        new_subsystem = state["new_subsystem"]
        old_subsystem = state["old_subsystem"]
        direction = state["direction"]
        try:
            if not self.ib or not self.ib.isConnected():
                self._v13_abort_preempt(symbol, state, "執行切換時未連線至 IBKR")
                return False
            logger.warning(
                f"⚡ [V13 強切觸價執行] {symbol} {old_subsystem} -> {new_subsystem} {direction} "
                f"即時價 {live_price:.2f} 觸及限價 {state['entry_limit_price']:.2f}，開始安全切換"
            )
            # (a) 撤銷舊倉全部附屬掛單 (MES + ES)，等待 IBKR Cancelled 確認
            attached = []
            for sym in ("MES", "ES"):
                try:
                    attached.extend(self._get_symbol_open_trades(sym))
                except Exception:
                    pass
            target_ids = [int(getattr(t.order, "orderId", 0) or 0) for t in attached]
            target_ids = [i for i in target_ids if i > 0]
            if target_ids:
                for t in attached:
                    try:
                        self.ib.cancelOrder(t.order)
                    except Exception as ce:
                        logger.warning(f"[V13 強切] 撤單請求異常 OrderId={getattr(t.order, 'orderId', '?')}: {ce}")
                if not self._v13_wait_orders_terminal(target_ids, timeout_sec=15.0):
                    self._v13_abort_preempt(symbol, state, "撤銷舊倉附屬單後 15 秒內未獲 IBKR Cancelled 確認")
                    return False
            # (b) 市價平舊倉 (MES + ES 分倉)
            if not self._v13_flat_mes_and_es(f"V13 強切 {old_subsystem}->{new_subsystem} (觸價 {live_price:.2f})"):
                self._v13_abort_preempt(symbol, state, "市價平舊倉失敗")
                return False
            # (c) 驗證 MES/ES 淨持倉歸零
            if not self._v13_verify_net_zero(timeout_sec=10.0):
                self._v13_abort_preempt(symbol, state, "平倉後 MES/ES 淨持倉未歸零")
                return False
            # (d) 依凍結的武裝設定開新倉
            before_ids = set()
            try:
                for sym in ("MES", "ES"):
                    for t in self._get_symbol_open_trades(sym):
                        before_ids.add(int(getattr(t.order, "orderId", 0) or 0))
            except Exception:
                pass
            v_sig = self._v13_signal_from_setup(state["setup"])
            self.place_v93_bracket_order("MES", v_sig)
            if hasattr(self.ib, "sleep"):
                self.ib.sleep(0.5)
            new_entry_placed = False
            try:
                for sym in ("MES", "ES"):
                    for t in self._get_symbol_open_trades(sym):
                        oid = int(getattr(t.order, "orderId", 0) or 0)
                        oref = str(getattr(t.order, "orderRef", "") or "")
                        if oid > 0 and oid not in before_ids and "_ENTRY_" in oref:
                            new_entry_placed = True
            except Exception:
                pass
            if not new_entry_placed:
                # 新倉未成功下發（例如保證金守衛拒絕）：帳戶現為空倉安全態，不視為成功；
                # 下一 1H 訊號將以 OPEN_NEW 正常開倉。
                getattr(self, "_v13_pending_preempt", {}).pop(symbol, None)
                logger.error(
                    f"❌ [V13 強切異常] {symbol} 舊倉已平，但新倉 {new_subsystem} 進場單未成功下發（帳戶現為空倉）；"
                    f"待下一訊號以 OPEN_NEW 開倉"
                )
                try:
                    if hasattr(self, "incident_mgr") and self.incident_mgr:
                        self.incident_mgr.record_incident(
                            severity="ERROR", category="TRADING", code=7023,
                            message=f"[V13 強切異常] {symbol} 舊倉已平但新倉 {new_subsystem} 進場單未下發（空倉待命）",
                            source="V13_SCHEDULER",
                            details={"symbol": symbol, "old_subsystem": old_subsystem, "new_subsystem": new_subsystem},
                        )
                except Exception:
                    pass
                return False
            # 成功：清除待處理狀態、設定 300 秒防反覆冷卻
            getattr(self, "_v13_pending_preempt", {}).pop(symbol, None)
            if not hasattr(self, "_v13_preempt_cooldown_until"):
                self._v13_preempt_cooldown_until = {}
            self._v13_preempt_cooldown_until[symbol] = now_ts + 300.0
            if hasattr(self, "armed_setup"):
                self.armed_setup[symbol] = None
            logger.warning(
                f"✅ [V13 強切完成] {symbol} {old_subsystem} -> {new_subsystem} {direction} @ {v_sig.entry_price:.2f}，300 秒防反覆冷卻啟動"
            )
            try:
                if hasattr(self, "incident_mgr") and self.incident_mgr:
                    self.incident_mgr.record_incident(
                        severity="WARNING", category="TRADING", code=7021,
                        message=f"[V13 強切完成] {symbol} {old_subsystem}->{new_subsystem} {direction} @ {v_sig.entry_price:.2f}（觸價 {live_price:.2f}）",
                        source="V13_SCHEDULER",
                        details={"symbol": symbol, "old_subsystem": old_subsystem, "new_subsystem": new_subsystem, "direction": direction, "entry_price": v_sig.entry_price, "touch_price": live_price},
                    )
            except Exception:
                pass
            return True
        finally:
            self._v13_preempt_executing = False

    def _evaluate_symbol_bar(
        self,
        symbol: str,
        contract: Any,
        engine_inst: Any,
        pool_usd: float,
        fallback_atr: float,
        pos: Optional[Dict[str, Any]],
        orders: List[Dict[str, Any]]
    ):
        """共用 K 棒策略評估器：強制僅評估已收盤 5m K 棒 (len-2)，且每 5 分鐘週期最多評估一次"""
        is_v12 = getattr(self, "strategy_version", "").startswith("v12")
        is_v11 = getattr(self, "strategy_version", "").startswith("v11")
        is_v13 = getattr(self, "strategy_version", "").startswith("v13")
        if is_v13 and symbol == "MNQ":
            # V13.0：MNQ 全面停用（全帳戶只行 MES/ES）
            return
        if (is_v11 or is_v12) and symbol == "MNQ" and hasattr(engine_inst, "is_enabled") and not engine_inst.is_enabled:
            # V11/V12 MNQ 預設休眠 (僅監控不開倉)
            return

        if float(getattr(self, "net_liquidation", 0.0) or 0.0) <= 0 or float(pool_usd or 0.0) <= 0:
            return
        if getattr(self, "market_data_status", "REAL_TIME") == "COMPETING_SESSION":
            return
        now_ts = time.time()

        # Display-only 遙測刷新 (2026-12-03)：有倉時 MTF 段會被閘門跳過，此方法令箱體/指標
        # 喺有倉期間都照樣更新；只更新顯示用快取，唔評估訊號、唔落單（內部每 300 秒先做一次）。
        self._refresh_1h_telemetry(symbol, contract)

        # -----------------------------------------------------------------
        # 1. 連輸風控熔斷檢查與跨日自動重設 (美東時間基準)
        # -----------------------------------------------------------------
        try:
            et_now = datetime.now(ZoneInfo("America/New_York"))
        except Exception:
            et_now = datetime.now()

        today_str = et_now.strftime("%Y-%m-%d")
        if getattr(self, "_last_circuit_reset_day", "") != today_str:
            self._last_circuit_reset_day = today_str
            self._consecutive_losses_today = 0
            self._daily_loss_circuit_until = 0.0
            self._daily_trading_halted = False
            logger.info(f"🔄 [每日風控重設] 新交易日 {today_str}，重設連續虧損計數與熔斷旗標")

        if getattr(self, "_daily_trading_halted", False):
            return

        circuit_until = getattr(self, "_daily_loss_circuit_until", 0.0)
        if now_ts < circuit_until:
            remain = int(circuit_until - now_ts)
            if (now_ts % 300.0) < 5.0:
                logger.warning(f"⏸️ [連輸避震冷卻中] 今日連輸 {getattr(self, '_consecutive_losses_today', 0)} 筆，冷卻保護中 (剩餘 {remain // 60} 分鐘)")
            return

        # -----------------------------------------------------------------
        # 2. 美盤開市避震鎖 (09:25–09:45 ET，自動處理夏令/冬令時)
        # - 09:25–09:30 ET：開市前競價洗盤期，暫停新開倉防滑價與秒斬
        # - 09:30–09:45 ET (開市頭 15 分鐘)：落注限 1 張；如有盈利則可加倉；虧損則限 1 張 / 清倉
        # -----------------------------------------------------------------
        cur_et_time = et_now.time()
        is_pre_open_freeze = dt_time(9, 25) <= cur_et_time < dt_time(9, 30)
        is_us_open_15m = dt_time(9, 30) <= cur_et_time < dt_time(9, 45)

        if is_pre_open_freeze:
            last_shock_log = getattr(self, "_last_shock_absorber_log_ts", {}).get(symbol, 0.0)
            if now_ts - last_shock_log > 300.0:
                if not hasattr(self, "_last_shock_absorber_log_ts"):
                    self._last_shock_absorber_log_ts = {}
                self._last_shock_absorber_log_ts[symbol] = now_ts
                logger.info(
                    f"🛡️ [美盤開市避震鎖] {symbol} 當前 ET 時間 {et_now.strftime('%H:%M:%S')} 處於美盤開市前競價期 (09:25–09:30 ET)，"
                    f"暫停新進場以防滑價與秒斬"
                )
            return

        has_pos = pos is not None and int(pos.get("contracts", 0)) > 0
        has_pending_entry = any(
            int(getattr(o, "parentId", 0) or (o.get("parentId", 0) if isinstance(o, dict) else 0) or 0) == 0
            for o in orders
        )

        # -----------------------------------------------------------------
        # 2a. V13.0 單倉優先權強制切換 (PREEMPT_AND_SWITCH) — 安全順序版
        # 新訊號出現時先武裝（舊倉保留），監聽即時報價觸及新倉 entry_limit_price
        # （300 秒內）；觸價後才撤舊單→市價平舊倉→驗證歸零→開新倉。
        # 300 秒內未觸價：放棄切換、保留舊倉。
        # 切換成功時新倉進場單已由 _v13_execute_preempt_switch 下發，
        # 本輪直接返回，避免 MTF 段重建設定而重複下單。
        # -----------------------------------------------------------------
        if is_v13 and has_pos and not has_pending_entry:
            if self._v13_poll_pending_preempt(symbol, now_ts):
                return
            if not self._v13_has_pending_preempt(symbol):
                self._v13_arm_preempt(symbol, pos, orders, engine_inst, pool_usd, now_ts)

        if is_us_open_15m:
            if has_pending_entry:
                return
            if has_pos:
                u_pnl = float(pos.get("unrealized_pnl", 0.0) or 0.0)
                if u_pnl <= 0:
                    # 虧損時嚴禁加倉 (虧損限 1 張 / 清倉)
                    return
                if is_v13:
                    # V13.0 單倉：嚴禁浮盈加倉（只允許優先權強切，見上方 _v13_arm_preempt）
                    return
                # 持倉浮盈時 (u_pnl > 0)：允許評估 K 棒加倉
            else:
                # 無持倉：允許評估 K 棒進場，下單時限制為 1 張
                pass
        else:
            # 常規時段：維持單部位防重複進場機制
            if has_pos or len(orders) > 0:
                if hasattr(self, "armed_setup"):
                    self.armed_setup[symbol] = None
                return

        if getattr(self, "enable_mtf", False):
            # =================================================================
            # 多時間架構 (MTF): 1H Setup + 5m Precision Trigger
            # =================================================================
            consec_losses = getattr(self, "_consecutive_losses_today", 0)
            setup = self.evaluate_1h_setup(symbol, contract, engine_inst, pool_usd, consec_losses)
            if not setup or not setup.get("is_armed"):
                macro = self.get_4h_macro_regime(contract, symbol)
                last_diag = getattr(self, "_last_scan_diag_ts", {}).get(symbol, 0.0)
                if now_ts - last_diag >= 300.0:
                    if not hasattr(self, "_last_scan_diag_ts"):
                        self._last_scan_diag_ts = {}
                    self._last_scan_diag_ts[symbol] = now_ts
                    logger.info(
                        f"⏳ [MTF 巡航掃描] {symbol} 1H 週期無開倉設定，持續掃描中 | "
                        f"4H趨勢: 做多={macro.get('long')}, 做空={macro.get('short')} | "
                        f"1H ADX: {macro.get('adx_1h', 0.0):.1f}"
                    )
                return

            if now_ts > setup.get("expiry_ts", 0.0):
                logger.info(f"⏰ [MTF 1H 武裝過期] {symbol} 1H Setup ({setup.get('rule_code')}) 已超逾 60 分鐘未獲 5m 觸發，解除武裝。")
                self.armed_setup[symbol] = None
                return

            if is_v11 or is_v12 or is_v13:
                # V11.0 / V12.0 / V13.0 5M 原價限價微結構：1H 確立訊號後以 1H 收盤價原價掛 Limit 單 (有效 300 秒，逾時撤單不追價)
                if not setup.get("order_placed"):
                    setup["order_placed"] = True
                    entry_p = self._round_to_tick(setup["setup_price"], 0.25)
                    sl_dist = float(setup["sl_dist"])
                    tp1_dist = float(setup["tp1_dist"])
                    tp2_dist = float(setup["tp2_dist"])
                    direction = setup["direction"]
                    sign = 1.0 if direction == Direction.LONG else -1.0
                    sl_p = self._round_to_tick(entry_p - sign * sl_dist, 0.25)
                    tp1_p = self._round_to_tick(entry_p + sign * tp1_dist, 0.25)
                    tp2_p = self._round_to_tick(entry_p + sign * tp2_dist, 0.25)

                    v_sig = TradeSignal(
                        timestamp=pd.to_datetime(setup["setup_time"]),
                        signal_type=setup["signal_type"],
                        direction=direction,
                        entry_price=entry_p,
                        sl_price=sl_p,
                        tp1_price=tp1_p,
                        tp2_price=tp2_p,
                        weighted_rr=2.5,
                        contracts=setup["contracts"],
                        momentum=MomentumSnapshot.STRONG,
                        entry_bar_body=0.0,
                        atr=setup["atr_1h"],
                    )
                    v_sig.runner_price = setup.get("runner_price")
                    v_sig.rule_code = setup.get("rule_code", "R2")
                    setattr(v_sig, "subsystem", setup.get("subsystem", "S1_V11_1_BOX"))
                    v_sig.sl_dist = sl_dist
                    v_sig.tp1_dist = tp1_dist
                    v_sig.tp2_dist = tp2_dist
                    v_sig.split_lots = setup["split_lots"]
                    setattr(v_sig, "routed_contracts", setup.get("routed_contracts"))
                    setattr(v_sig, "throttle_mult", setup.get("throttle_mult", 1.0))
                    setattr(v_sig, "order_type", setup.get("order_type", "LIMIT"))
                    setattr(v_sig, "timeout_seconds", setup.get("timeout_seconds", 300))

                    strat_tag = "V13.0" if is_v13 else ("V12.0" if is_v12 else "V11.0")
                    sub_info = f" ({v_sig.rule_code})" if (is_v12 or is_v13) else ""
                    logger.info(
                        f"🚀 [{strat_tag} 1H收盤限價掛單] {symbol}{sub_info} 依 1H 收盤價 {entry_p:.2f} 掛原價限價單 (有效 300 秒，逾時撤單不追價) | "
                        f"方向={direction.name} | SL={sl_p:.2f} | TP1={tp1_p:.2f} | TP2={tp2_p:.2f} | 口數={v_sig.contracts}"
                    )
                    self.place_v93_bracket_order(symbol, v_sig)
                return

            if not self._can_query_hist_bar(symbol, now_ts):
                return

            try:
                bars = self.ib.reqHistoricalData(
                    contract,
                    endDateTime='',
                    durationStr='2 D',
                    barSizeSetting='5 mins',
                    whatToShow='TRADES',
                    useRTH=False,
                    formatDate=2,
                    timeout=25
                )
                if not bars or len(bars) < 30:
                    self._record_hist_failure(symbol, now_ts)
                    return

                if hasattr(self, "_hist_fail_streak"):
                    self._hist_fail_streak[symbol] = 0
                if hasattr(self, "_last_hist_fail_ts"):
                    self._last_hist_fail_ts[symbol] = 0.0

                df = util.df(bars)
                if 'date' in df.columns:
                    df['date'] = pd.to_datetime(df['date'], utc=True)
                    df = df.set_index('date')

                last_idx = len(df) - 2
                bar_ts_str = str(df.index[last_idx])
                cur_bucket = int(now_ts // 300)
                if self._last_eval_bar_ts.get(symbol) == bar_ts_str:
                    if (now_ts % 300.0) >= 35.0 and hasattr(self, "_last_eval_bucket"):
                        self._last_eval_bucket[symbol] = cur_bucket
                    return
                self._last_eval_bar_ts[symbol] = bar_ts_str
                if hasattr(self, "_last_eval_bucket"):
                    self._last_eval_bucket[symbol] = cur_bucket

                ema20_5m = float(df['close'].ewm(span=20, adjust=False).mean().iloc[last_idx])
                c_5m = float(df['close'].iloc[last_idx])
                o_5m = float(df['open'].iloc[last_idx])
                prev_h_5m = float(df['high'].iloc[last_idx - 1])
                prev_l_5m = float(df['low'].iloc[last_idx - 1])
                setup_price = float(setup.get("setup_price", c_5m))
                atr_1h = float(setup.get("atr_1h", fallback_atr))

                is_triggered = False
                direction = setup["direction"]

                if direction == Direction.LONG:
                    bull_bar = c_5m > o_5m
                    trend_ok = (c_5m >= ema20_5m) or (c_5m > prev_h_5m)
                    not_chasing = (c_5m <= setup_price + 1.25 * atr_1h)
                    if bull_bar and trend_ok and not_chasing:
                        is_triggered = True
                    else:
                        logger.info(
                            f"⏳ [MTF 5m 等待觸發] {symbol} 1H 武裝 LONG ({setup['rule_code']}): "
                            f"5m陽燭={bull_bar} (C:{c_5m:.2f} > O:{o_5m:.2f}) | "
                            f"轉折={trend_ok} (EMA20:{ema20_5m:.2f}, 前高:{prev_h_5m:.2f}) | "
                            f"防追高={not_chasing} (現價:{c_5m:.2f}, 上限:{setup_price + 1.25 * atr_1h:.2f})"
                        )
                else:  # Direction.SHORT
                    bear_bar = c_5m < o_5m
                    trend_ok = (c_5m <= ema20_5m) or (c_5m < prev_l_5m)
                    not_chasing = (c_5m >= setup_price - 1.25 * atr_1h)
                    if bear_bar and trend_ok and not_chasing:
                        is_triggered = True
                    else:
                        logger.info(
                            f"⏳ [MTF 5m 等待觸發] {symbol} 1H 武裝 SHORT ({setup['rule_code']}): "
                            f"5m陰燭={bear_bar} (C:{c_5m:.2f} < O:{o_5m:.2f}) | "
                            f"轉折={trend_ok} (EMA20:{ema20_5m:.2f}, 前低:{prev_l_5m:.2f}) | "
                            f"防追低={not_chasing} (現價:{c_5m:.2f}, 下限:{setup_price - 1.25 * atr_1h:.2f})"
                        )

                if is_triggered:
                    entry_p = self._round_to_tick(c_5m)
                    sl_dist = float(setup["sl_dist"])
                    tp1_dist = float(setup["tp1_dist"])
                    tp2_dist = float(setup["tp2_dist"])

                    if direction == Direction.LONG:
                        sl_p = self._round_to_tick(entry_p - sl_dist)
                        tp1_p = self._round_to_tick(entry_p + tp1_dist)
                        tp2_p = self._round_to_tick(entry_p + tp2_dist)
                    else:
                        sl_p = self._round_to_tick(entry_p + sl_dist)
                        tp1_p = self._round_to_tick(entry_p - tp1_dist)
                        tp2_p = self._round_to_tick(entry_p - tp2_dist)

                    target_sig = TradeSignal(
                        timestamp=pd.to_datetime(bar_ts_str),
                        signal_type=setup["signal_type"],
                        direction=direction,
                        entry_price=entry_p,
                        sl_price=sl_p,
                        tp1_price=tp1_p,
                        tp2_price=tp2_p,
                        weighted_rr=2.5,
                        contracts=setup["contracts"],
                        momentum=MomentumSnapshot.STRONG,
                        entry_bar_body=abs(c_5m - o_5m),
                        atr=atr_1h,
                    )
                    target_sig.runner_price = None
                    target_sig.rule_code = f"{setup['rule_code']}_MTF5M"
                    setattr(target_sig, "subsystem", setup.get("subsystem", "S1_V11_1_BOX"))
                    setattr(target_sig, "routed_contracts", setup.get("routed_contracts"))
                    setattr(target_sig, "throttle_mult", setup.get("throttle_mult", 1.0))
                    target_sig.sl_dist = sl_dist
                    target_sig.tp1_dist = tp1_dist
                    target_sig.tp2_dist = tp2_dist
                    target_sig.split_lots = setup["split_lots"]

                    if is_us_open_15m:
                        if has_pos:
                            pos_dir = pos.get("direction", "LONG")
                            sig_dir = "LONG" if target_sig.direction == Direction.LONG else "SHORT"
                            if pos_dir != sig_dir:
                                logger.info(f"⏸️ [美盤開市避震] {symbol} 訊號方向 {sig_dir} 與現有持倉 {pos_dir} 相反，開市頭 15 分鐘不予逆向加倉")
                                return
                            logger.info(f"🚀 [美盤開市加倉] {symbol} 持倉浮盈 USD ${pos.get('unrealized_pnl', 0.0):.2f}，觸發順勢加倉 1 口")
                        else:
                            logger.info(f"🛡️ [美盤開市避震] {symbol} 開市頭 15 分鐘初次落注限制為 1 張")
                        target_sig.contracts = 1
                        target_sig.split_lots = (0, 1, 0)

                    logger.info(
                        f"🚀 [MTF 5m 精準入場觸發！] {symbol} {target_sig.rule_code} {direction.name} | "
                        f"入場現價={entry_p:.2f} | 1H ATR 止損價={sl_p:.2f} (SL距={sl_dist:.2f}) | "
                        f"TP1={tp1_p:.2f} | TP2={tp2_p:.2f} | 口數={target_sig.contracts}"
                    )

                    self.place_v93_bracket_order(symbol, target_sig)
                    self.armed_setup[symbol] = None
            except Exception as e:
                self._record_hist_failure(symbol, now_ts)
                logger.warning(f"MTF {symbol} 5m K 棒評估異常: {e}")
            return

        # -----------------------------------------------------------------
        # 單一時間架構 (Single Timeframe 5m fallback / baseline)
        # -----------------------------------------------------------------

        if not self._can_query_hist_bar(symbol, now_ts):
            return

        try:
            bars = self.ib.reqHistoricalData(
                contract,
                endDateTime='',
                durationStr='2 D',
                barSizeSetting='5 mins',
                whatToShow='TRADES',
                useRTH=False,
                formatDate=2,
                timeout=25
            )
            if not bars or len(bars) < 30:
                self._record_hist_failure(symbol, now_ts)
                return

            if hasattr(self, "_hist_fail_streak"):
                self._hist_fail_streak[symbol] = 0
            if hasattr(self, "_last_hist_fail_ts"):
                self._last_hist_fail_ts[symbol] = 0.0

            df = util.df(bars)
            if 'date' in df.columns:
                df['date'] = pd.to_datetime(df['date'], utc=True)
                df = df.set_index('date')
            df['atr14'] = calculate_atr(df, period=14).fillna(fallback_atr)
            df['atr'] = df['atr14']

            from mes_strategy.indicators import calculate_price_sortino
            df['price_sortino'] = calculate_price_sortino(df['close'], window=20).fillna(1.0)
            df['rvol'] = 1.0

            # 注入 4H 宏觀趨勢狀態 (4H_LOCK) 與 1H ADX
            macro = self.get_4h_macro_regime(contract, symbol)
            if macro.get("c", 0.0) > 0:
                df["ema20_4h"] = macro.get("e20", df["close"].iloc[-1])
                df["ema50_4h"] = macro.get("e50", df["close"].iloc[-1])
                df["ema200_4h"] = macro.get("e200", df["close"].iloc[-1])
                df["close_4h"] = macro.get("c", df["close"].iloc[-1])
            df["adx_1h"] = macro.get("adx_1h", 20.0)

            # 只評估倒數第二根「已收盤」5 分鐘 K 棒，避免盤中閃爍與止蝕後同根 K 棒重複進場
            last_idx = len(df) - 2
            bar_ts_str = str(df.index[last_idx])
            cur_bucket = int(now_ts // 300)
            if self._last_eval_bar_ts.get(symbol) == bar_ts_str:
                if (now_ts % 300.0) >= 35.0 and hasattr(self, "_last_eval_bucket"):
                    self._last_eval_bucket[symbol] = cur_bucket
                return
            self._last_eval_bar_ts[symbol] = bar_ts_str
            if hasattr(self, "_last_eval_bucket"):
                self._last_eval_bucket[symbol] = cur_bucket

            engine_inst.pending_limit_order = None
            consec_losses = getattr(self, "_consecutive_losses_today", 0)
            sig, pending = engine_inst.evaluate_bar(
                last_idx, df, pool_usd, 0.5, consecutive_losses=consec_losses
            )
            target_sig = sig or (pending.signal if pending else None)
            if target_sig:
                if is_us_open_15m:
                    if has_pos:
                        pos_dir = pos.get("direction", "LONG")
                        sig_dir = "LONG" if target_sig.direction == Direction.LONG else "SHORT"
                        if pos_dir != sig_dir:
                            logger.info(f"⏸️ [美盤開市避震] {symbol} 訊號方向 {sig_dir} 與現有持倉 {pos_dir} 相反，開市頭 15 分鐘不予逆向加倉")
                            return
                        logger.info(f"🚀 [美盤開市加倉] {symbol} 持倉浮盈 USD ${pos.get('unrealized_pnl', 0.0):.2f}，觸發順勢加倉 1 口")
                    else:
                        logger.info(f"🛡️ [美盤開市避震] {symbol} 開市頭 15 分鐘初次落注限制為 1 張")
                    target_sig.contracts = 1
                    target_sig.split_lots = (0, 1, 0)

                engine_inst.pending_limit_order = None
                self.place_v93_bracket_order(symbol, target_sig)
            else:
                self._log_bar_scan_diagnostics(symbol, df, last_idx, macro, now_ts)
        except Exception as e:
            self._record_hist_failure(symbol, now_ts)
            logger.warning(f"V9.3 {symbol} K 棒評估異常: {e}")

    def evaluate_v43_bar(self):
        """評估 V9.3 MES 策略 K 棒 (旗艦自適應擴口終極版)"""
        if not self.trading_enabled_global or not self.trading_enabled_v43:
            return
        if not self.contract_mes or not self.is_connected:
            return

        now = datetime.now()
        if self.last_bar_eval_v43 and (now - self.last_bar_eval_v43).total_seconds() < 25:
            return
        self.last_bar_eval_v43 = now

        pos_v43, _ = self.get_real_positions()
        orders_v43, _ = self.get_real_open_orders()
        self._evaluate_symbol_bar("MES", self.contract_mes, self.active_engine_mes, self.pool_v43_usd, 4.5, pos_v43, orders_v43)

    def evaluate_v50_bar(self):
        """評估 V9.3 MNQ 策略 K 棒 (旗艦自適應擴口終極版 + 40% 資金防飢餓校驗)"""
        if getattr(self, "strategy_version", "").startswith("v13"):
            return  # V13.0：MNQ 全面停用（全帳戶只行 MES/ES）
        if not self.trading_enabled_global or not self.trading_enabled_v50:
            return
        if not self.contract_mnq or not self.is_connected:
            return

        now = datetime.now()
        if self.last_bar_eval_v50 and (now - self.last_bar_eval_v50).total_seconds() < 25:
            return
        self.last_bar_eval_v50 = now

        _, pos_v50 = self.get_real_positions()
        _, orders_v50 = self.get_real_open_orders()
        self._evaluate_symbol_bar("MNQ", self.contract_mnq, self.active_engine_mnq, self.pool_v50_usd, 12.0, pos_v50, orders_v50)

    def _trim_position_to_one(self, symbol: str, pos: Dict[str, Any], trim_qty: int, reason: str = "週五收市盈利減倉") -> bool:
        """
        將持倉口數減去 trim_qty 口 (使部位降至目標口數，如 1 口)，並自動重整掛單
        """
        if not self.ib or not self.ib.isConnected() or trim_qty <= 0:
            return False

        contract = getattr(self, "contract_mes", None) if symbol == "MES" else getattr(self, "contract_mnq", None)
        if not contract:
            logger.warning(f"無法減倉 {symbol}: 合約尚未鎖定")
            return False

        direction = pos.get("direction", "LONG")
        flat_action = "SELL" if direction == "LONG" else "BUY"
        order = MarketOrder(flat_action, trim_qty)
        order.tif = "GTC"
        order.outsideRth = True
        order.orderRef = f"TRIM_{symbol}_{trim_qty}"

        logger.info(f"🛡️ [{reason}] 發送市價單 {flat_action} {symbol} {trim_qty} 口 (持倉原 {pos.get('contracts')} 口)...")
        try:
            trade = self.ib.placeOrder(contract, order)
            trade_order = getattr(trade, "order", None) if trade else None
            oid = getattr(order, "orderId", None) or (getattr(trade_order, "orderId", None) if trade_order else None)
            if oid and hasattr(self, "_order_exit_reasons"):
                exit_label = "🛡️ CME 週五收市盈利減倉 (Trim to 1)" if "週五" in reason else "🛡️ 開市避震虧損減倉 (Trim to 1)"
                self._order_exit_reasons[oid] = exit_label
                if hasattr(self, "_order_kinds"):
                    self._order_kinds[oid] = "EXIT"

            if hasattr(self.ib, "sleep"):
                self.ib.sleep(0.5)

            # 自動重整並裁撤超額止損/止盈單
            self.ensure_position_protection()
            return True
        except Exception as e:
            logger.error(f"[{reason}] 市價減倉失敗: {e}")
            return False

    def emergency_flat_symbol(self, symbol: str, reason: str = "手動平倉") -> Dict[str, Any]:
        """一鍵平倉指定標的 (MES / ES / MNQ) 並撤銷其所有掛單，附帶審計與日誌記錄"""
        if not self.ib or not self.ib.isConnected():
            logger.warning(f"無法平倉 {symbol}: 未連線至 IBKR")
            return {"status": "error", "message": "尚未連線至 IBKR"}

        try:
            if symbol == "MES":
                target_contract = getattr(self, "contract_mes", None)
            elif symbol == "ES":
                target_contract = getattr(self, "contract_es", None)
            else:
                target_contract = getattr(self, "contract_mnq", None)
            if not target_contract:
                logger.warning(f"無法平倉 {symbol}: 合約尚未鎖定")
                return {"status": "error", "message": f"{symbol} 合約尚未就緒"}

            logger.info(f"🛑 [{reason}] 正在清空 {symbol} 持倉並撤銷掛單...")
            target_con_id = getattr(target_contract, "conId", None)

            # 1. 撤銷該標的所有現存掛單
            cancelled_count = 0
            dead_ids = getattr(self, "_dead_order_ids", set())
            for t in self.ib.openTrades():
                sym_match = getattr(t.contract, "symbol", "") == symbol
                cid_match = target_con_id and getattr(t.contract, "conId", 0) == target_con_id
                if sym_match or cid_match:
                    oid = int(getattr(t.order, "orderId", 0) or 0)
                    perm_id = int(getattr(t.order, "permId", 0) or 0)
                    if oid in dead_ids or perm_id in dead_ids:
                        continue
                    try:
                        self.ib.cancelOrder(t.order)
                        cancelled_count += 1
                    except Exception as ce:
                        logger.warning(f"撤銷掛單異常: {ce}")

            if cancelled_count > 0:
                self.ib.sleep(0.3)

            # 2. 查詢當前持倉並發送市價反向平倉單
            executed_flat = False
            flat_details = []
            for p in self.ib.positions(self.account_id):
                sym_match = getattr(p.contract, "symbol", "") == symbol
                cid_match = target_con_id and getattr(p.contract, "conId", 0) == target_con_id
                if (sym_match or cid_match) and p.position != 0:
                    flat_action = "SELL" if p.position > 0 else "BUY"
                    flat_qty = abs(int(p.position))
                    mo = MarketOrder(flat_action, flat_qty)
                    mo.tif = "GTC"
                    mo.outsideRth = True
                    is_soft = ("防穿倉" in reason or "7007" in reason)
                    is_eod = ("週五收市" in reason or "EOD" in reason or "收市前" in reason)
                    if is_soft:
                        mo.orderRef = f"GUARD_{symbol}_SOFT_STOP"
                    elif is_eod:
                        mo.orderRef = f"EOD_{symbol}_FLAT"
                    else:
                        mo.orderRef = f"MANUAL_{symbol}_FLAT"

                    trade = self.ib.placeOrder(target_contract, mo)
                    trade_order = getattr(trade, "order", None) if trade else None
                    oid = getattr(mo, "orderId", None) or (getattr(trade_order, "orderId", None) if trade_order else None)
                    if oid:
                        if hasattr(self, "_order_kinds"):
                            self._order_kinds[oid] = "EXIT"
                        if hasattr(self, "_order_exit_reasons"):
                            if is_soft:
                                self._order_exit_reasons[oid] = "🚨 軟體防穿倉 (Soft Stop 7007)"
                            elif is_eod:
                                self._order_exit_reasons[oid] = "🛑 CME 週五收市虧損清倉 (Friday EOD Flat)"
                            else:
                                self._order_exit_reasons[oid] = "✋ 手動緊急平倉 (Manual Flat)"
                        if hasattr(self, "_order_rules") and hasattr(self, "_active_trade_meta"):
                            meta = self._active_trade_meta.get(symbol, {})
                            if meta.get("rule_desc"):
                                self._order_rules[oid] = meta["rule_desc"]
                    executed_flat = True
                    detail_str = f"{flat_action} {flat_qty} 口 {symbol} (原持倉: {p.position})"
                    flat_details.append(detail_str)
                    logger.info(f"[✓] 已發送市價平倉單: {detail_str}")

                    # 記錄至異常與審計日誌
                    self.incident_mgr.record_incident(
                        severity="WARNING",
                        category="TRADING",
                        code=8001,
                        message=f"[{reason}] 成功觸發市價強制平倉: {detail_str}，已同步撤銷 {cancelled_count} 筆掛單",
                        source="MANUAL_OVERRIDE",
                        details={"symbol": symbol, "action": flat_action, "shares": flat_qty, "reason": reason}
                    )

            if not executed_flat:
                logger.info(f"[{reason}] {symbol} 當前持倉為 0，已清理 {cancelled_count} 筆殘留掛單。")
                self.incident_mgr.record_incident(
                    severity="INFO",
                    category="TRADING",
                    code=8002,
                    message=f"[{reason}] {symbol} 當前持倉為 0，已撤銷 {cancelled_count} 筆殘留掛單",
                    source="MANUAL_OVERRIDE"
                )

            # 3. 立即刷新資金、行情與狀態檔案
            self.ib.sleep(0.5)
            self.sync_account_and_market()
            self.write_status_file()

            # 方案 C：自動推送手動平倉結果至 Telegram
            try:
                from telegram_notifier import notifier
                notifier.notify_manual_flat(
                    symbol=symbol,
                    cancelled_orders=cancelled_count,
                    details=flat_details,
                    reason=reason
                )
            except Exception:
                pass

            return {"status": "ok", "executed": executed_flat, "details": flat_details, "cancelled_orders": cancelled_count}

        except Exception as e:
            err = f"平倉 {symbol} 異常: {e}"
            logger.error(err)
            self.incident_mgr.record_incident(
                severity="ERROR",
                category="TRADING",
                code=8009,
                message=f"[{reason}] 執行平倉 {symbol} 失敗: {e}",
                source="MANUAL_OVERRIDE"
            )
            return {"status": "error", "message": err}

    def check_controls(self):
        """檢查前端與外部控制訊號（包含全局/單一策略啟閉與手動平倉）"""
        if os.path.exists(CONTROL_FILE):
            try:
                with open(CONTROL_FILE, "r", encoding="utf-8") as f:
                    ctrl = json.load(f)

                # 全局或單一策略開關
                self.trading_enabled_global = ctrl.get("trading_enabled", True)
                self.trading_enabled_v43 = ctrl.get("trading_enabled_v43", self.trading_enabled_global)
                self.trading_enabled_v50 = ctrl.get("trading_enabled_v50", self.trading_enabled_global)

                dirty = False
                # 全平 (MES + MNQ)
                if ctrl.get("emergency_flat", False):
                    self.emergency_flat_symbol("MES", reason="手動全局平倉")
                    self.emergency_flat_symbol("MNQ", reason="手動全局平倉")
                    ctrl["emergency_flat"] = False
                    dirty = True

                # 單平 MES (V4.3)
                if ctrl.get("emergency_flat_v43", False):
                    self.emergency_flat_symbol("MES", reason="手動平倉 V4.3 (MES)")
                    ctrl["emergency_flat_v43"] = False
                    dirty = True

                # 單平 MNQ (V5.0)
                if ctrl.get("emergency_flat_v50", False):
                    self.emergency_flat_symbol("MNQ", reason="手動平倉 V5.0 (MNQ)")
                    ctrl["emergency_flat_v50"] = False
                    dirty = True

                # 支援指定 symbol 平倉指令 (manual_close_symbol)
                manual_sym = ctrl.get("manual_close_symbol")
                if manual_sym:
                    if manual_sym in ("MES", "MNQ"):
                        self.emergency_flat_symbol(manual_sym, reason=f"手動單項平倉 ({manual_sym})")
                    elif manual_sym == "ALL":
                        self.emergency_flat_symbol("MES", reason="手動全部平倉")
                        self.emergency_flat_symbol("MNQ", reason="手動全部平倉")
                    ctrl["manual_close_symbol"] = None
                    dirty = True

                if dirty:
                    with open(CONTROL_FILE, "w", encoding="utf-8") as fw:
                        json.dump(ctrl, fw, indent=2, ensure_ascii=False)
            except Exception as e:
                logger.warning(f"讀取控制檔案異常: {e}")

    @staticmethod
    def _enrich_pos_with_orders(
        pos: Optional[Dict[str, Any]],
        orders: List[Dict[str, Any]],
        trade_meta: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """將實際 IBKR 掛單中的止損價與止盈價同步至持倉物件供儀表板顯示"""
        if not pos:
            return None
        direction = pos.get("direction", "LONG")
        exit_action = "SELL" if direction == "LONG" else "BUY"
        exit_orders = [o for o in orders if exit_action in o.get("action", "")]

        sl_prices = [float(o["price"]) for o in exit_orders if o.get("order_type") in ("STP", "STP PRT", "TRAIL") and o.get("price")]
        tp_prices = sorted(
            [float(o["price"]) for o in exit_orders if o.get("order_type") == "LMT" and o.get("price")],
            reverse=(direction == "SHORT")
        )
        if sl_prices:
            pos["current_sl"] = sl_prices[0]
        if len(tp_prices) >= 1:
            pos["tp1_price"] = tp_prices[0]
        if len(tp_prices) >= 2:
            pos["tp2_price"] = tp_prices[1]
        if trade_meta:
            pos["is_trailing_active"] = bool(trade_meta.get("be_active") or trade_meta.get("trailing_active"))
        return pos

    @staticmethod
    def _merge_with_historical_trades(live_trades: List[Dict[str, Any]], max_hist: int = 1000) -> List[Dict[str, Any]]:
        """將今日即時成交與 data/trades.jsonl 近期紀錄去重合併，使跨日持倉平倉時可對應原開倉單。"""
        base_dir = os.path.dirname(os.path.abspath(STATUS_FILE))
        hist_path = os.path.join(base_dir, "data", "trades.jsonl")
        seen_ids = set()
        merged: List[Dict[str, Any]] = []

        def _exec_key(rec: Dict[str, Any]) -> str:
            eid = str(rec.get("exec_id") or "").strip()
            if eid:
                return f"eid:{eid}"
            return f"{rec.get('timestamp','')}|{rec.get('symbol','')}|{rec.get('side','')}|{rec.get('price','')}|{rec.get('contracts', rec.get('shares', ''))}"

        for t in live_trades:
            k = _exec_key(t)
            if k not in seen_ids:
                seen_ids.add(k)
                merged.append(t)

        if os.path.exists(hist_path):
            try:
                with open(hist_path, "r", encoding="utf-8") as hf:
                    lines = hf.readlines()[-max_hist:]
                for raw in lines:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        rec = json.loads(raw)
                        if isinstance(rec, dict):
                            k = _exec_key(rec)
                            if k not in seen_ids:
                                seen_ids.add(k)
                                merged.append(rec)
                    except Exception:
                        continue
            except Exception:
                pass

        return merged

    def _build_live_telemetry(self) -> Dict[str, Any]:
        """構建實時策略偵測狀態與開平倉就緒矩陣 (供前端即時監控與決策透明化)"""
        m_price = self.price_mes if getattr(self, "price_mes", 0.0) > 0 else getattr(self, "price_es", 0.0)
        cached = getattr(self, "latest_telemetry_mes", {}) or {}
        if m_price <= 0:
            m_price = cached.get("market_price", 0.0)

        atr_val = cached.get("atr_1h", 15.0)
        adx_val = cached.get("adx_1h", 20.0)
        rsi2_val = cached.get("rsi2_1h", 50.0)
        b_high = cached.get("box_16h_high", m_price)
        b_low = cached.get("box_16h_low", m_price)

        has_valid_box = (b_high > b_low) and (m_price > 0)
        box_width = max(0.0, b_high - b_low) if has_valid_box else 0.0
        box_width_atr = round(box_width / max(1e-4, atr_val), 2) if has_valid_box else 0.0
        dist_to_low = round(m_price - b_low, 2) if has_valid_box else 0.0
        dist_to_high = round(b_high - m_price, 2) if has_valid_box else 0.0

        # 美東時間與盤後沉寂期 (16:00-19:59 ET) 檢查
        try:
            et_now = datetime.now(ZoneInfo("America/New_York"))
            et_str = et_now.strftime("%H:%M ET")
            cur_et_hour = et_now.hour
            is_dead_zone = (16 <= cur_et_hour <= 19)
        except Exception:
            et_str = "--:-- ET"
            is_dead_zone = False

        # S1 16H 箱體反轉就緒條件診斷
        # S1 進場條件：ADX <= 22.0，箱寬 >= 2.5x ATR，且觸及邊界 (做多: low <= b_low + 0.10*atr; 做空: high >= b_high - 0.10*atr)
        s1_adx_pass = adx_val <= 22.0
        s1_width_pass = (box_width_atr >= 2.5) and has_valid_box
        long_buffer = b_low + 0.10 * atr_val
        short_buffer = b_high - 0.10 * atr_val
        near_bottom = (m_price <= long_buffer) if has_valid_box else False
        near_top = (m_price >= short_buffer) if has_valid_box else False

        if not has_valid_box:
            s1_boundary_status = "等待 1H 歷史數據計算箱體"
            s1_boundary_pass = False
        elif near_bottom:
            s1_boundary_status = "觸及下邊界 (做多信號就緒區)"
            s1_boundary_pass = True
        elif near_top:
            s1_boundary_status = "觸及上邊界 (做空信號就緒區)"
            s1_boundary_pass = True
        else:
            s1_boundary_status = f"箱體內部浮動 (距下界 +{dist_to_low:.1f}點, 距上界 +{dist_to_high:.1f}點)"
            s1_boundary_pass = False

        s1_ready = s1_adx_pass and s1_width_pass and s1_boundary_pass and not is_dead_zone

        # S2 恐慌極值反彈就緒條件診斷 (Long Only)
        # S2 進場條件：日線多頭 (Close > EMA50)，1H RSI(2) <= 6.0，ADX >= 15.0，且為綠K確認
        s2_rsi_pass = rsi2_val <= 6.0
        s2_adx_pass = adx_val >= 15.0
        s2_ready = s2_rsi_pass and s2_adx_pass and not is_dead_zone

        # 當前持倉平倉條件狀態
        pos_v43, _ = self.get_real_positions() if self.is_connected else (None, None)
        active_pos = pos_v43 if (pos_v43 and pos_v43.get("contracts", 0) > 0) else None
        meta = getattr(self, "_active_trade_meta", {}).get("MES", {})

        pos_summary = {}
        if active_pos:
            entry_p = float(active_pos.get("entry_price", 0.0) or 0.0)
            u_pnl = float(active_pos.get("unrealized_pnl", 0.0) or 0.0)
            opened_at = meta.get("opened_at", 0.0)
            hold_hours = round((time.time() - opened_at) / 3600.0, 1) if opened_at > 0 else 0.0
            hours_left = max(0.0, round(36.0 - hold_hours, 1))

            tp1_p = float(meta.get("tp1") or 0.0)
            tp2_p = float(meta.get("tp2") or 0.0)
            cur_sl = float(meta.get("current_sl") or 0.0)

            pos_summary = {
                "has_position": True,
                "symbol": active_pos.get("symbol", "MES"),
                "direction": active_pos.get("direction", "LONG"),
                "contracts": active_pos.get("contracts", 1),
                "entry_price": entry_p,
                "current_price": m_price,
                "unrealized_pnl": u_pnl,
                "unrealized_pnl_hkd": round(u_pnl * self.usd_hkd_rate, 2),
                "hold_hours": hold_hours,
                "hours_until_time_stop": hours_left,
                "tp1_price": tp1_p,
                "tp2_price": tp2_p,
                "current_sl": cur_sl,
                "trailing_active": meta.get("trailing_active", False),
                "be_active": meta.get("be_active", False),
            }
        else:
            pos_summary = {
                "has_position": False,
                "status_text": "目前無持倉，雙引擎正全天候持續掃描 1H / 5M 結構"
            }

        # S3-F 高 ADX 衰竭＋雙向乖離回歸就緒條件診斷
        # 與 strategies/defense_champion_v13_0/v13_0_official_live.py 的
        # evaluate_v13_0_signals / build_dashboard_snapshot 同邏輯：
        # ADX > 22.0 方啟動 (與 S1 互斥)；S3-A 空頭衰竭 (-DI>+DI, ADX 上升, RSI2 6-20,
        # 綠K, 收盤 >=55%)；S3-D 乖離：ADX > 25 且價格跌破 EMA20-1.8×ATR (做多)
        # 或升破 EMA20+1.8×ATR (做空，亞盤跳過)；與 S2 互斥；沉寂期以該 1H K 線
        # 的美東小時判定 (與模組 evaluate 一致)。
        s3_has_data = all(
            k in cached for k in (
                "adx14_prev", "pdi14", "mdi14", "ema20_1h",
                "bar_1h_open", "bar_1h_high", "bar_1h_low", "bar_1h_close",
            )
        )
        adx_prev_val = float(cached.get("adx14_prev", adx_val))
        pdi_val = float(cached.get("pdi14", 0.0))
        mdi_val = float(cached.get("mdi14", 0.0))
        ema20_val = float(cached.get("ema20_1h", m_price))
        b_o = float(cached.get("bar_1h_open", m_price))
        b_h = float(cached.get("bar_1h_high", m_price))
        b_l = float(cached.get("bar_1h_low", m_price))
        b_c = float(cached.get("bar_1h_close", m_price))
        bar_et_hour = int(cached.get("bar_1h_et_hour", cur_et_hour))
        s3_is_asia = bool(cached.get("bar_1h_is_asia", (bar_et_hour >= 16 or bar_et_hour < 2)))
        bull_1d_val = bool(cached.get("bull_1d_ema50", True))
        s3_dead = bar_et_hour in (16, 17, 18, 19)

        b_rng = b_h - b_l
        b_cpos = (b_c - b_l) / b_rng if b_rng > 0 else 0.5
        b_green = b_c > b_o
        b_red = b_c < b_o
        adx_rising = adx_val > adx_prev_val

        s3_c1 = adx_val > 22.0
        s3a_ready = (mdi_val > pdi_val) and adx_rising and (6.0 < rsi2_val <= 20.0)
        low_band = ema20_val - 1.8 * atr_val
        high_band = ema20_val + 1.8 * atr_val
        dist_ema_low = round(b_l - low_band, 2)
        dist_ema_high = round(high_band - b_h, 2)
        s3d_ready = (adx_val > 25.0) and ((b_l < low_band) or (b_h > high_band and not s3_is_asia))
        # S2 完整觸發判定 (模組定義：日線多頭 + RSI2<=6 + ADX>=15 + 綠K + 收盤>=55%)
        s2_hit_full = bull_1d_val and (rsi2_val <= 6.0) and (adx_val >= 15.0) and b_green and (b_cpos >= 0.55) and (b_rng > 0)
        s3_c4 = (not s2_hit_full) and (not s3_dead) and ((b_green and b_cpos >= 0.55) or (b_red and b_cpos <= 0.45))
        # S3 實際觸發 (模組 evaluate 同邏輯，沉寂期不發訊號)
        s3a_long = s3_c1 and (not s2_hit_full) and (mdi_val > pdi_val) and adx_rising and (6.0 < rsi2_val <= 20.0) and b_green and (b_cpos >= 0.55) and (not s3_dead)
        s3b_long = s3_c1 and (not s2_hit_full) and (adx_val > 25.0) and (b_l < low_band) and b_green and (b_cpos >= 0.55) and (not s3_dead)
        s3c_short = s3_c1 and (not s2_hit_full) and (adx_val > 25.0) and (not s3_is_asia) and (b_h > high_band) and b_red and (b_cpos <= 0.45) and (not s3_dead)
        s3_trigger_dir = "LONG" if (s3a_long or s3b_long) else ("SHORT" if s3c_short else None)
        s3_triggered = s3_trigger_dir is not None
        active_sub = meta.get("subsystem") if isinstance(meta, dict) else None

        if not s3_has_data:
            s3_reason = "等待 1H 歷史數據計算 S3-F 衰竭指標。"
            s3_status_label = "⏳ 等待 1H 數據"
        elif s3_triggered:
            s3_reason = f"已觸發 S3-F {s3_trigger_dir} 訊號（優先序 #3），高 ADX 衰竭回歸啟動。"
            s3_status_label = f"🟢 S3-F {s3_trigger_dir} 訊號觸發！"
        elif active_sub == "S3_HIGH_ADX_EXHAUSTION":
            s3_reason = "S3-F 持倉運行中，依 36h 時間止損與梯次止賺管理。"
            s3_status_label = "🔵 S3-F 持倉運行中"
        elif s3_dead:
            s3_reason = f"目前為美東 {bar_et_hour:02d}:00 流動性黑洞（ET 16-19），暫停開倉。"
            s3_status_label = "⏸️ 盤後沉寂期"
        elif not s3_c1:
            s3_reason = f"1H ADX = {adx_val:.2f} (<= 22 盤整區)，S3-F 休眠並由 S1 箱體引擎主導。"
            s3_status_label = "🟡 高 ADX 監控中 (ADX<=22 休眠)"
        elif s2_hit_full:
            s3_reason = "與最高優先權 S2 同根觸發，依互斥規則自動讓位予 S2。"
            s3_status_label = "🟡 讓位予 S2 (互斥)"
        elif not (s3a_ready or s3d_ready):
            s3_reason = f"高 ADX 區間巡航中，尚未達空頭衰竭或 ±1.8×ATR 極端乖離（距下軌 {dist_ema_low:+.1f} / 距上軌 {dist_ema_high:+.1f} 點）。"
            s3_status_label = "🟡 高 ADX 巡航中"
        else:
            s3_reason = f"已達極值區，等待 1H K 線轉折確認（目前收盤位置 {b_cpos*100:.0f}%）。"
            s3_status_label = "🟡 等待轉折確認"

        s3_exhaustion = {
            "name": "S3-F 高 ADX 衰竭＋雙向乖離回歸引擎",
            "ready": bool(s3_triggered),
            "status_label": s3_status_label,
            "trigger_direction": s3_trigger_dir,
            "has_data": bool(s3_has_data),
            "adx_cond": {"target": "> 22.0", "current": round(adx_val, 2), "rising": bool(adx_rising), "pass": bool(s3_c1)},
            "exhaust_cond": {"target": "-DI>+DI, ADX↑, RSI2 6-20", "current": round(rsi2_val, 1), "pass": bool(s3a_ready)},
            "deviation_cond": {"target": "ADX>25, EMA20 ±1.8×ATR", "current": f"距下軌 {dist_ema_low:+.1f} / 上軌 {dist_ema_high:+.1f}", "dist_low": dist_ema_low, "dist_high": dist_ema_high, "pass": bool(s3d_ready)},
            "confirm_cond": {"target": "轉折K線 + 非S2重疊 + 非黑洞", "current": f"{'陽' if b_green else '陰'} {b_cpos*100:.0f}% | ET {bar_et_hour:02d}h", "pass": bool(s3_c4)},
            "unfilled_reason": s3_reason,
        }

        # ---- V13.0 優先權調度總覽 (Scheduler Overview) ----
        # 與 strategies/defense_champion_v13_0/v13_0_official_live.py 的
        # build_dashboard_snapshot() scheduler_summary 同義：
        # 當前持倉引擎、可被搶佔狀態、36h 倒數、總口數與 DD 減速閥、
        # 以及待觸價強切狀態。
        _sched_labels = {
            "S2_S2_1_PANIC": "🟢 S2 (#1 鎖定)",
            "S1_V11_1_BOX": "🔵 S1 (#2)",
            "S3_HIGH_ADX_EXHAUSTION": "🟣 S3-F (#3)",
        }
        _sched_short = {
            "S2_S2_1_PANIC": "S2",
            "S1_V11_1_BOX": "S1",
            "S3_HIGH_ADX_EXHAUSTION": "S3-F",
        }
        _sched_active_sub = meta.get("subsystem") if isinstance(meta, dict) else None
        _sched_has_pos = bool(active_pos)
        if _sched_has_pos and _sched_active_sub:
            _sched_opened_at = float(meta.get("opened_at", 0.0) or 0.0)
            if _sched_opened_at > 0:
                _sched_elapsed = round((time.time() - _sched_opened_at) / 3600.0, 1)
                _sched_remaining = round(max(0.0, 36.0 - _sched_elapsed), 1)
            else:
                _sched_elapsed = None
                _sched_remaining = None
            try:
                from strategies.defense_champion_v13_0.v13_0_official_live import get_priority_rank_map as _sched_prio_fn
                _sched_prio = _sched_prio_fn(getattr(getattr(self, "engine_v13_mes", None), "raw_cfg", None))
            except Exception:
                _sched_prio = {"S2_S2_1_PANIC": 1, "S1_V11_1_BOX": 2, "S3_HIGH_ADX_EXHAUSTION": 3}
            _sched_cur_rank = _sched_prio.get(_sched_active_sub, 99)
            _sched_higher = [_sched_short[k] for k, r in sorted(_sched_prio.items(), key=lambda kv: kv[1]) if r < _sched_cur_rank and k in _sched_short]
            _sched_preempt_txt = f"可被 {'/'.join(_sched_higher)} 強切" if _sched_higher else "最高優先鎖定"
        else:
            _sched_elapsed = None
            _sched_remaining = None
            _sched_preempt_txt = "—"
        _sched_mes_qty, _sched_es_qty = self._v13_get_mes_es_quantities()
        if _sched_mes_qty is None:
            _sched_mes_qty, _sched_es_qty = 0, 0
        _sched_micro = int(_sched_mes_qty) + int(_sched_es_qty) * 10
        _sched_routed = {}
        if _sched_es_qty > 0:
            _sched_routed["ES"] = int(_sched_es_qty)
        if _sched_mes_qty > 0:
            _sched_routed["MES"] = int(_sched_mes_qty)
        _sched_routed_txt = " + ".join(
            ([f"{_sched_routed['ES']} ES"] if "ES" in _sched_routed else []) +
            ([f"{_sched_routed['MES']} MES"] if "MES" in _sched_routed else [])
        ) or "—"
        _sched_pool_eq = float(getattr(self, "pool_v43_usd", 0.0) or 0.0)
        _sched_peak_eq = float(getattr(self, "peak_equity_usd", 0.0) or 0.0)
        _sched_eq_basis = _sched_pool_eq if _sched_pool_eq > 0 else float(getattr(self, "net_liquidation", 0.0) or 0.0)
        _sched_dd_pct = round(max(0.0, (_sched_peak_eq - _sched_eq_basis) / _sched_peak_eq * 100.0), 2) if _sched_peak_eq > 0 else 0.0
        try:
            from strategies.defense_champion_v13_0.v13_0_official_live import compute_drawdown_throttle_mult as _sched_thr_fn
            _sched_thr = _sched_thr_fn(_sched_eq_basis, _sched_peak_eq, getattr(getattr(self, "engine_v13_mes", None), "raw_cfg", None) or {})
        except Exception:
            _sched_thr = 1.0
        _sched_pending = None
        _sched_state = getattr(self, "_v13_pending_preempt", {}).get("MES")
        if _sched_state:
            _sched_pending = {
                "old_subsystem": _sched_state.get("old_subsystem"),
                "old_label": _sched_labels.get(_sched_state.get("old_subsystem"), _sched_state.get("old_subsystem")),
                "new_subsystem": _sched_state.get("new_subsystem"),
                "new_label": _sched_labels.get(_sched_state.get("new_subsystem"), _sched_state.get("new_subsystem")),
                "direction": _sched_state.get("direction"),
                "entry_limit_price": _sched_state.get("entry_limit_price"),
                "seconds_remaining": max(0, int(float(_sched_state.get("deadline_ts", 0.0)) - time.time())),
                "deadline_ts": _sched_state.get("deadline_ts"),
            }
        try:
            _sched_et_hour = int(cur_et_hour)
        except Exception:
            _sched_et_hour = -1
        scheduler_summary = {
            "mode": "V13_SINGLE_SLOT_PREEMPT",
            "priority_order_display": "S2 (#1) > S1 (#2) > S3-F (#3)",
            "active_subsystem": _sched_active_sub if _sched_has_pos else None,
            "active_label": _sched_labels.get(_sched_active_sub, "空倉") if (_sched_has_pos and _sched_active_sub) else "空倉",
            "active_direction": meta.get("direction") if _sched_has_pos else None,
            "preempt_status_text": _sched_preempt_txt,
            "hold_hours_elapsed": _sched_elapsed,
            "hold_hours_limit": 36.0,
            "hold_hours_remaining": _sched_remaining,
            "used_micro_lots": _sched_micro,
            "max_micro_lots_cap": 60,
            "routed_contracts": _sched_routed,
            "routed_text": _sched_routed_txt,
            "drawdown_pct": _sched_dd_pct,
            "throttle_pct": int(round(float(_sched_thr) * 100)),
            "pending_preempt": _sched_pending,
            "dead_zone_active": bool(is_dead_zone),
            "et_hour": _sched_et_hour,
        }

        return {
            "market_price": m_price,
            "scheduler": scheduler_summary,
            "et_time": et_str,
            "is_dead_zone": is_dead_zone,
            "dead_zone_desc": "⚠️ 美東盤後沉寂期 (16:00-19:59 ET) 暫不發出新進場" if is_dead_zone else "🟢 活躍交易時段 (允許正常開倉)",
            "indicators": {
                "atr_1h": round(atr_val, 2),
                "adx_1h": round(adx_val, 2),
                "rsi2_1h": round(rsi2_val, 2),
                "box_16h_high": round(b_high, 2),
                "box_16h_low": round(b_low, 2),
                "box_width_pts": round(box_width, 2),
                "box_width_atr": box_width_atr,
            },
            "s1_box": {
                "name": "S1 16H 箱體反轉引擎",
                "ready": s1_ready,
                "status_label": "🟢 條件齊備！準備開火" if s1_ready else ("⏸️ 盤後沉寂期" if is_dead_zone else "🟡 巡航等待中"),
                "adx_cond": {"target": "<= 22.0", "current": round(adx_val, 2), "pass": s1_adx_pass},
                "width_cond": {"target": ">= 2.5x ATR", "current": f"{box_width_atr:.1f}x", "pass": s1_width_pass},
                "boundary_cond": {"desc": s1_boundary_status, "pass": s1_boundary_pass, "target_long": round(long_buffer, 2), "target_short": round(short_buffer, 2)},
            },
            "s2_panic": {
                "name": "S2 恐慌極值反彈引擎 (做多)",
                "ready": s2_ready,
                "status_label": "🟢 恐慌信號觸發！準備反彈" if s2_ready else ("⏸️ 盤後沉寂期" if is_dead_zone else "🟡 常態監控中 (無恐慌拋售)"),
                "rsi2_cond": {"target": "<= 6.0", "current": round(rsi2_val, 2), "pass": s2_rsi_pass},
                "adx_cond": {"target": ">= 15.0", "current": round(adx_val, 2), "pass": s2_adx_pass},
                "macro_cond": {"desc": "日線 EMA50 多頭體系", "pass": True},
            },
            "s3_exhaustion": s3_exhaustion,
            "execution_rules": {
                "entry_mechanism": "1H 週期判定突破/反彈方向 ➔ 5M 讓價 1 Tick 限價單鎖定入場 (多單 Close+0.25 / 空單 Close−0.25，300 秒逾時不追價撤單)",
                "tp_levels": "TP1: +1.50R (減倉1/3，SL調至-0.20R) | TP2: +2.80R (減倉1/3，保本+0.75pt) | Runner: +4.00R (0.55 Trailing)",
                "stop_loss": "MES >= 4.0 點 (約 1.20x ATR 初始止蝕) ＋ 雙向防穿倉市價守護 (Code 7007)",
                "time_stop": "36 小時硬性超時止損 (持倉滿 36h 依市價平倉以釋放資金防悶磨)"
            },
            "position_status": pos_summary
        }

    def write_status_file(self):
        """實時將 6:4 資金池與雙策略實況寫入 trade_status.json"""
        pos_v43, pos_v50 = self.get_real_positions() if self.is_connected else (None, None)
        orders_v43, orders_v50 = self.get_real_open_orders() if self.is_connected else ([], [])
        meta_map = getattr(self, "_active_trade_meta", {})
        pos_v43 = self._enrich_pos_with_orders(pos_v43, orders_v43, meta_map.get("MES"))
        pos_v50 = self._enrich_pos_with_orders(pos_v50, orders_v50, meta_map.get("MNQ"))
        # V13 多腿持倉合計 (顯示用): MES + ES 兩腿合併計算總張數與總浮動損益。
        # 修正 active_position 只顯示單腿的問題 (get_real_positions 會以後者覆蓋前者)。
        if pos_v43:
            try:
                _legs = self.get_position_legs()
                _legs = [l for l in _legs if l.get("direction") == pos_v43.get("direction")]
                if _legs:
                    pos_v43["legs"] = _legs
                    pos_v43["total_contracts"] = sum(int(l.get("contracts", 0)) for l in _legs)
                    pos_v43["total_unrealized_pnl"] = round(sum(float(l.get("unrealized_pnl", 0.0)) for l in _legs), 2)
                    pos_v43["total_unrealized_pnl_hkd"] = round(sum(float(l.get("unrealized_pnl_hkd", 0.0)) for l in _legs), 2)
            except Exception as e:
                logger.warning(f"持倉分腿合計異常: {e}")
        trades_v43, trades_v50 = self.get_real_executions() if self.is_connected else ([], [])

        # 若官方 accountSummary/reqPnL 尚未回傳，改由即時持倉與今日成交紀錄加總并折算 HKD 補齊損益
        fx = self.usd_hkd_rate
        calc_unrealized = round(
            (pos_v43.get("total_unrealized_pnl", pos_v43.get("unrealized_pnl", 0.0)) if pos_v43 else 0.0) +
            (pos_v50.get("unrealized_pnl", 0.0) if pos_v50 else 0.0),
            2
        )
        calc_unrealized_hkd = round(calc_unrealized * fx, 2)
        # 計算由今日成交全量加總的備援已實現損益 (包含 MES/MNQ 全量成交)
        calc_realized = round(sum(float(t.get("realized_pnl", 0.0)) for t in (trades_v43 + trades_v50)), 2)
        calc_realized_hkd = round(calc_realized * fx, 2)

        # 已實現損益：優先採用 IBKR 官方帳本 $LEDGER-RealizedPnL (精準對齊官方結算)
        if self.realized_pnl_hkd != 0.0:
            display_realized_hkd = round(self.realized_pnl_hkd, 2)
            display_realized_usd = round(self.realized_pnl_usd if self.realized_pnl_usd != 0.0 else (self.realized_pnl_hkd / fx), 2)
        elif self.realized_pnl_usd != 0.0:
            display_realized_usd = round(self.realized_pnl_usd, 2)
            display_realized_hkd = round(self.realized_pnl_usd * fx, 2)
        elif self.realized_pnl != 0.0:
            if self.currency == "HKD":
                display_realized_hkd = round(self.realized_pnl, 2)
                display_realized_usd = round(self.realized_pnl / fx, 2)
            else:
                display_realized_usd = round(self.realized_pnl, 2)
                display_realized_hkd = round(self.realized_pnl * fx, 2)
        else:
            # 降級使用全量今日成交明細加總
            display_realized_usd = calc_realized
            display_realized_hkd = calc_realized_hkd

        display_futures_pnl_hkd = round(self.futures_pnl_hkd, 2) if self.futures_pnl_hkd != 0.0 else round(self.futures_pnl_usd * fx, 2)
        display_futures_pnl_usd = round(self.futures_pnl_usd, 2) if self.futures_pnl_usd != 0.0 else round(self.futures_pnl_hkd / fx, 2)

        if self.currency == "HKD":
            display_unrealized_hkd = self.unrealized_pnl if self.unrealized_pnl != 0.0 else calc_unrealized_hkd
        else:
            raw_u = self.unrealized_pnl if self.unrealized_pnl != 0.0 else calc_unrealized
            display_unrealized_hkd = round(raw_u * fx, 2)

        cur_positions = {
            "MES": int(pos_v43.get("contracts", 0)) if (pos_v43 and pos_v43.get("symbol") == "MES") else 0,
            "ES": int(pos_v43.get("contracts", 0)) if (pos_v43 and pos_v43.get("symbol") == "ES") else 0,
            "MNQ": int(pos_v50.get("contracts", 0)) if pos_v50 else 0,
        }
        all_recent_trades = sorted(
            trades_v43 + trades_v50,
            key=lambda x: x.get("timestamp", ""),
            reverse=True
        )
        merged_for_pairing = self._merge_with_historical_trades(all_recent_trades)
        paired_trades = pair_executions_fifo(merged_for_pairing, fx_rate=fx, current_positions=cur_positions)[:30]

        try:
            hkt_now_st = datetime.now(ZoneInfo("Asia/Hong_Kong"))
        except Exception:
            hkt_now_st = datetime.now()
        hm_hkt_st = hkt_now_st.hour * 60 + hkt_now_st.minute
        is_gw_st = (hm_hkt_st >= 1350 or hm_hkt_st < 240)
        consec_losses_st = getattr(self, "_consecutive_losses_today", 0)

        is_v12 = getattr(self, "strategy_version", "").startswith("v12")
        is_v11 = getattr(self, "strategy_version", "").startswith("v11")
        is_v13 = getattr(self, "strategy_version", "").startswith("v13")
        if is_v13:
            strategy_id = "v13.0"
            version_str = "v13.0 正式定版 (V13.0-2A) — 三引擎優先權強制切換單倉 S2 > S1 > S3-F ＋ 5M讓價1Tick限價 ＋ 36h時間止損 (CAGR 72.46%)"
            strategy_title = "V13.0 官方旗艦三引擎單倉實盤版 (V13.0-2A 單倉強制切換 S2 > S1 > S3-F ＋ 60 張硬鎖 ＋ 36h時間止損 ＋ 避開盤後沉寂期)"
        elif is_v12:
            strategy_id = "v12.1"
            version_str = "v12.1 正式定版 (V12.1-D) — 16H箱體 ＋ S2恐慌極值 ＋ 5M原價限價 ＋ 36h時間止損 (CAGR 70.1% 旗艦冠軍)"
            strategy_title = "V12.1 官方旗艦冠軍雙系統實盤版 (V12.1-D 高周轉 1.5R/2.8R/4.0R ＋ 36h時間止損 ＋ 避開盤後沉寂期)"
        elif is_v11:
            strategy_id = "v11.0"
            version_str = "v11.0 正式定版 — 高能真複利＋5M 原價限價版 (CAGR 57.3% 旗艦冠軍)"
            strategy_title = "V11.0 官方旗艦冠軍實盤版 (1H訊號＋5M原價限價＋真複利＋ES自動升級)"
        else:
            strategy_id = "v9.3"
            version_str = "v9.3 旗艦雙引擎整數自適應實盤版 (MES 60% + MNQ 40%)"
            strategy_title = "V9.3 旗艦雙引擎整數自適應實盤版 (Master Hybrid Live)"

        cur_eq = float(getattr(self, "equity_usd_total", 0.0) or 0.0)
        pk_eq = float(getattr(self, "peak_equity_usd", 0.0) or 0.0)
        throttle_mult = 1.0
        if is_v13 and getattr(self, "engine_v13_mes", None):
            if cur_eq > 0 and pk_eq > 0:
                try:
                    throttle_mult = self.engine_v13_mes.get_throttle_mult(cur_eq, pk_eq)
                except Exception:
                    throttle_mult = 1.0
        elif is_v12 and getattr(self, "engine_v12_mes", None):
            if cur_eq > 0 and pk_eq > 0:
                try:
                    throttle_mult = self.engine_v12_mes.get_throttle_mult(cur_eq, pk_eq)
                except Exception:
                    throttle_mult = 1.0
        elif is_v11 and getattr(self, "engine_v11_mes", None):
            if cur_eq > 0 and pk_eq > 0:
                try:
                    throttle_mult = self.engine_v11_mes.get_throttle_mult(cur_eq, pk_eq)
                except Exception:
                    throttle_mult = 1.0

        status = {
            "engine_version": VERSION,
            "mode": "V13_SINGLE_SLOT_PREEMPT" if is_v13 else ("V12_DUAL_SUBSYSTEM_TURBO" if is_v12 else ("V11_SINGLE_CORE_TURBO" if is_v11 else "DUAL_ENGINE_PARALLEL")),
            "version": version_str,
            "strategy_id": strategy_id,
            "strategy_title": strategy_title,
            "ibkr_connected": self.is_connected,
            "reconnecting": self.is_reconnecting,
            "reconnect_attempts": self.reconnect_attempts,
            "reconnect_delay": round(self.reconnect_delay, 1),
            "account_id": self.account_id if self.is_connected else "尚未連線",
            "currency": self.currency,
            "fx_rate_usd_hkd": round(fx, 4),
            "status_message": self.status_message,
            "market_schedule_open": not getattr(self, "market_paused", False),
            "market_schedule_status": "CLOSED" if getattr(self, "market_paused", False) else "OPEN",
            "last_update": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),

            # 資金高點與回撤減速閥 (V11.0 / V12.0)
            "peak_equity_usd": round(pk_eq, 2),
            "drawdown_throttle_mult": throttle_mult,
            "contract_es": getattr(self, "symbol_es", "ES (等待確認)") if getattr(self, "contract_es", None) else None,

            # 實時策略偵測與開平倉就緒矩陣
            "live_telemetry": self._build_live_telemetry(),

            # 美股黃金窗口 (22:30–04:00 HKT) 與連輸風控狀態
            "consecutive_losses_today": consec_losses_st,
            "is_golden_window": is_gw_st,
            "market_window_desc": (
                "🔥 美股黃金窗口 (22:30–04:00 HKT - 集中火力常規注碼)"
                if is_gw_st
                else "🛡️ 非黃金窗口 (暫停歐盤/尾盤重倉 - 注碼減半)"
            ),
            "consecutive_loss_status": (
                "⚠️ 連輸 >= 5 次 (強制限制 1 張)"
                if consec_losses_st >= 5
                else ("⚠️ 連輸 >= 3 次 (注碼強制減半)" if consec_losses_st >= 3 else "🟢 連輸風控正常 (常規注碼)")
            ),

            # 多時間架構 (MTF: 1H Setup + 5m Precision Trigger)
            "enable_mtf": getattr(self, "enable_mtf", True),
            "mtf_status": {
                "MES": (
                    {
                        "is_armed": True,
                        "rule_code": self.armed_setup["MES"].get("rule_code"),
                        "direction": getattr(self.armed_setup["MES"].get("direction"), "name", str(self.armed_setup["MES"].get("direction"))),
                        "setup_price": self.armed_setup["MES"].get("setup_price"),
                        "atr_1h": self.armed_setup["MES"].get("atr_1h"),
                        "sl_dist": self.armed_setup["MES"].get("sl_dist"),
                        "expiry_ts": self.armed_setup["MES"].get("expiry_ts"),
                    }
                    if getattr(self, "armed_setup", {}).get("MES")
                    else {"is_armed": False, "status": "1H 巡航等待中"}
                ),
                "MNQ": (
                    {
                        "is_armed": True,
                        "rule_code": self.armed_setup["MNQ"].get("rule_code"),
                        "direction": getattr(self.armed_setup["MNQ"].get("direction"), "name", str(self.armed_setup["MNQ"].get("direction"))),
                        "setup_price": self.armed_setup["MNQ"].get("setup_price"),
                        "atr_1h": self.armed_setup["MNQ"].get("atr_1h"),
                        "sl_dist": self.armed_setup["MNQ"].get("sl_dist"),
                        "expiry_ts": self.armed_setup["MNQ"].get("expiry_ts"),
                    }
                    if getattr(self, "armed_setup", {}).get("MNQ")
                    else {"is_armed": False, "status": "1H 巡航等待中"}
                ),
            },

            # 市場行情數據流狀態
            "market_data_type": self.market_data_type,
            "market_data_status": self.market_data_status,
            "market_data_desc": (
                "🔴 行情被他端搶佔 (10197 - 請關閉手機App/網頁Portal)"
                if self.market_data_status == "COMPETING_SESSION"
                else (
                    "🟢 實時報價 (Type 1)"
                    if self.market_data_status == "REAL_TIME"
                    else "🟡 延遲報價 (Type 3 - 待重啟 Gateway 刷新)"
                )
            ),

            # 全局帳戶總覽（提供精準 HKD 與 USD 雙幣對齊）
            "equity": self.net_liquidation,
            "cash_balance": self.cash_balance,
            "available_funds": self.available_funds,
            "margin_requirement": self.init_margin_req,
            "realized_pnl": display_realized_hkd,
            "realized_pnl_hkd": display_realized_hkd,
            "realized_pnl_usd": display_realized_usd,
            "futures_pnl_hkd": display_futures_pnl_hkd,
            "futures_pnl_usd": display_futures_pnl_usd,
            "unrealized_pnl": display_unrealized_hkd,
            "unrealized_pnl_hkd": display_unrealized_hkd,
            "unrealized_pnl_usd": calc_unrealized,

            # 資金調度池
            "capital_allocation": {
                "ratio_rule": "100% V13.0 單倉核心池 (MNQ 停用)" if is_v13 else ("100% V12.1 雙系統核心池 (MNQ 監控休眠)" if is_v12 else ("100% V11.0 核心池 (MNQ 監控休眠)" if is_v11 else "60% V9.3 (MES) : 40% V9.3 (MNQ) 優先權在 MES")),
                "total_equity_usd": round(self.equity_usd_total, 2),
                "peak_equity_usd": round(pk_eq, 2),
                "throttle_mult": throttle_mult,
                "v43_pool_usd": round(self.pool_v43_usd, 2),
                "v50_pool_usd": round(self.pool_v50_usd, 2),
                "mes_pool_usd": round(self.pool_v43_usd, 2),
                "mnq_pool_usd": round(self.pool_v50_usd, 2),
                "v43_weight_pct": 100 if (is_v11 or is_v12 or is_v13) else 60,
                "v50_weight_pct": 0 if (is_v11 or is_v12 or is_v13) else 40,
                "v43_priority": "ABSOLUTE_PRIORITY",
                "v50_priority": "DISABLED_V13" if is_v13 else ("SLEEPING_MODE" if (is_v11 or is_v12) else "ANTI_STARVATION_CONSTRAINED")
            },

            # V12.1 官方旗艦冠軍雙系統實況節點
            "v12": {
                "name": "V12.1 全天候雙系統旗艦冠軍實盤版 (V12.1-D 高周轉 16H箱體 ＋ 恐慌極值 ＋ 36h時間止損)",
                "strategy_id": "v12.1",
                "symbol": "MES",
                "active_contract": self.symbol_mes,
                "full_symbol": getattr(self, "symbol_es", "ES (等待確認)"),
                "trading_enabled": self.trading_enabled_global and self.trading_enabled_v43,
                "current_price": self.price_mes,
                "price_es": getattr(self, "price_es", 0.0),
                "peak_equity_usd": round(pk_eq, 2),
                "current_equity_usd": round(cur_eq, 2),
                "drawdown_throttle_mult": throttle_mult,
                "allocated_pool_usd": round(self.pool_v43_usd, 2),
                "mnq_status": "SLEEPING_MODE (休眠監控中，不開新倉)" if (is_v12 and self.engine_v12_mnq and not self.engine_v12_mnq.is_enabled) else "ACTIVE",
                "execution_mode": "5M 原價限價 (有效 300 秒，逾時撤單不追價 CANCEL_NO_CHASE)",
                "time_stop_hours": 36.0,
                "subsystems": {
                    "S1": "16H Box Reversal (LB 16, Buffer 0.10x ATR, ADX<=22.0, Box>=2.5x ATR)",
                    "S2": "Daily Bull Panic Rebound (Daily Close > EMA50, 1H RSI(2)<=6.0, ADX>=15.0, Long Only)"
                },
                "verified_10y_stats": {
                    "cagr": "70.08%",
                    "mdd": "8.52%",
                    "sharpe": 4.52,
                    "win_rate": "62.40%",
                    "fill_rate": "96.4%",
                    "profit_factor": 2.13,
                    "consecutive_win_years": "11/11 (100%)"
                },
                "active_position": pos_v43,
                "open_orders": orders_v43,
                "recent_trades": trades_v43[:40]
            },

            # V13.0 官方旗艦三引擎單倉實況節點
            "v13": {
                "name": "V13.0 正式定版三引擎單倉實盤版 (V13.0-2A S2 > S1 > S3-F 優先權強制切換 ＋ 60 張硬鎖 ＋ 36h時間止損)",
                "strategy_id": "v13.0",
                "symbol": "MES",
                "active_contract": self.symbol_mes,
                "full_symbol": getattr(self, "symbol_es", "ES (等待確認)"),
                "trading_enabled": self.trading_enabled_global and self.trading_enabled_v43,
                "current_price": self.price_mes,
                "price_es": getattr(self, "price_es", 0.0),
                "peak_equity_usd": round(pk_eq, 2),
                "current_equity_usd": round(cur_eq, 2),
                "drawdown_throttle_mult": throttle_mult,
                "allocated_pool_usd": round(self.pool_v43_usd, 2),
                "mnq_status": "DISABLED_V13 (MNQ 全面停用)" if is_v13 else "ACTIVE",
                "execution_mode": "5M 讓價 1 Tick 限價 (有效 300 秒，逾時撤單不追價 CANCEL_NO_CHASE)",
                "time_stop_hours": 36.0,
                "subsystems": {
                    "S1": "16H Box Reversal (LB 16, Buffer 0.10x ATR, ADX<=22.0, Box>=2.5x ATR)",
                    "S2": "Daily Bull Panic Rebound (Daily Close > EMA50, 1H RSI(2)<=6.0, ADX>=15.0, Long Only)",
                    "S3-F": "High ADX Exhaustion Fade (ADX>22, 雙向乖離回歸, 與 S1/S2 互斥)"
                },
                "verified_10y_stats": {
                    "cagr": "72.46%",
                    "mdd": "7.45%",
                    "sharpe": 4.35,
                    "win_rate": "61.18%",
                    "fill_rate": "99.6%",
                    "profit_factor": 1.99,
                    "consecutive_win_years": "11/11 (100%)"
                },
                "active_position": pos_v43,
                "open_orders": orders_v43,
                "recent_trades": trades_v43[:40]
            },

            # V11.0 官方旗艦定版實況節點
            "v11": {
                "name": "V11.0 官方旗艦冠軍實盤版 (5M 原價限價＋真複利＋ES自動升級)",
                "strategy_id": "v11.0",
                "symbol": "MES",
                "active_contract": self.symbol_mes,
                "full_symbol": getattr(self, "symbol_es", "ES (等待確認)"),
                "trading_enabled": self.trading_enabled_global and self.trading_enabled_v43,
                "current_price": self.price_mes,
                "price_es": getattr(self, "price_es", 0.0),
                "peak_equity_usd": round(pk_eq, 2),
                "current_equity_usd": round(cur_eq, 2),
                "drawdown_throttle_mult": throttle_mult,
                "allocated_pool_usd": round(self.pool_v43_usd, 2),
                "mnq_status": "SLEEPING_MODE (休眠監控中，不開新倉)" if (is_v11 and self.engine_v11_mnq and not self.engine_v11_mnq.is_enabled) else "ACTIVE",
                "execution_mode": "5M 原價限價 (有效 300 秒，逾時撤單不追價)",
                "verified_10y_stats": {
                    "cagr": "57.33%",
                    "mdd": "11.28%",
                    "sharpe": 2.86,
                    "win_rate": "60.04%",
                    "fill_rate": "96.3%",
                    "profit_factor": 1.93
                },
                "active_position": pos_v43,
                "open_orders": orders_v43,
                "recent_trades": trades_v43[:40]
            },

            # V9.3 MES 實況子樹 (兼容 v43 key 以免舊版前端讀取不到)
            "v43": {
                "name": "V13.0 官方三引擎單倉策略 (MES/ES 核心池)" if is_v13 else ("V12.1 官方雙系統旗艦冠軍策略 (MES/ES 核心池)" if is_v12 else ("V11.0 官方旗艦冠軍策略 (MES/ES 核心池)" if is_v11 else "V9.3 旗艦雙引擎整數自適應策略 (MES 60%)")),
                "strategy_id": strategy_id,
                "symbol": "MES",
                "active_contract": self.symbol_mes,
                "trading_enabled": self.trading_enabled_global and self.trading_enabled_v43,
                "current_price": self.price_mes,
                "bid": self.bid_mes,
                "ask": self.ask_mes,
                "allocated_pool_usd": round(self.pool_v43_usd, 2),
                "active_position": pos_v43,
                "open_orders": orders_v43,
                "recent_trades": trades_v43[:40]
            },

            # V9.3 MNQ 實況子樹 (兼容 v50 key 以免舊版前端讀取不到)
            "v50": {
                "name": "V13.0 MNQ 已停用 (不開新倉)" if is_v13 else ("V12.1 MNQ 監控休眠池 (不開新倉)" if is_v12 else ("V11.0 MNQ 監控休眠池 (不開新倉)" if is_v11 else "V9.3 旗艦雙引擎整數自適應策略 (MNQ 40%)")),
                "strategy_id": strategy_id,
                "symbol": "MNQ",
                "active_contract": self.symbol_mnq,
                "trading_enabled": (self.trading_enabled_global and self.trading_enabled_v50 and not (is_v11 or is_v12 or is_v13)),
                "current_price": self.price_mnq,
                "bid": self.bid_mnq,
                "ask": self.ask_mnq,
                "allocated_pool_usd": round(self.pool_v50_usd, 2),
                "active_position": pos_v50,
                "open_orders": orders_v50,
                "recent_trades": trades_v50[:40]
            },

            # V9.3 主視圖索引
            "v93": {
                "name": "V9.3 旗艦雙引擎整數自適應實盤版 (Master Hybrid Live)",
                "symbol_mes": self.symbol_mes,
                "symbol_mnq": self.symbol_mnq,
                "mes": pos_v43,
                "mnq": pos_v50
            },
            "v91": {
                "name": "V9.1 旗艦自適應擴口終極版 (相容備援)",
                "symbol_mes": self.symbol_mes,
                "symbol_mnq": self.symbol_mnq,
                "mes": pos_v43,
                "mnq": pos_v50
            },

            # 向下相容傳統儀表板單側視圖 (預設展示 MES 或活躍方)
            "active_contract": f"MES: {self.symbol_mes} | MNQ: {self.symbol_mnq}" + (f" | ES: {self.symbol_es}" if getattr(self, "contract_es", None) else ""),
            "trading_enabled": self.trading_enabled_global,
            "active_position": pos_v43 or pos_v50,
            "open_orders": orders_v43 + orders_v50,
            "recent_trades": all_recent_trades[:60],
            "paired_trades": paired_trades,
        }

        # 注入 Cloudflare 戶外隧道網址 (若在線)
        tunnel_file = os.path.join(CURRENT_DIR, "data", "tunnel_info.json")
        if os.path.exists(tunnel_file):
            try:
                with open(tunnel_file, "r", encoding="utf-8") as tf:
                    t_data = json.load(tf)
                    if t_data.get("status") == "ONLINE":
                        status["public_url"] = t_data.get("public_url")
                        status["public_mobile_url"] = t_data.get("mobile_url")
            except Exception:
                pass

        try:
            with open(STATUS_FILE, "w", encoding="utf-8") as f:
                json.dump(status, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"寫入狀態檔異常: {e}")

    @staticmethod
    def is_cme_market_open(now_et: Optional[datetime] = None) -> Tuple[bool, str]:
        """
        判斷 CME Globex (MES / MNQ) 是否處於交易時段 (美東時間 ET，自動處理夏令/冬令時)。
        交易時段：美東 週日 18:00 至 週五 17:00，週一至週四每日 17:00–18:00 為例行結算休市。
        """
        if os.getenv("ENABLE_MARKET_SCHEDULE", "true").strip().lower() in ("0", "false", "no"):
            return True, "24/7 全時段模式 (已關閉休市排程)"

        if now_et is None:
            now_et = datetime.now(ZoneInfo("America/New_York"))

        wd = now_et.weekday()  # 0=Mon ... 4=Fri, 5=Sat, 6=Sun
        hm = now_et.hour * 60 + now_et.minute

        if wd == 5:
            return False, "CME 週末休市中（美東週日 18:00 自動開市連線）"
        if wd == 6 and hm < 18 * 60:
            return False, "CME 週末休市中（美東今日 18:00 自動開市連線）"
        if wd == 4 and hm >= 17 * 60:
            return False, "CME 週末休市中（美東週日 18:00 自動開市連線）"
        if wd in (0, 1, 2, 3) and (17 * 60 <= hm < 18 * 60):
            return False, "CME 每日例行結算休市（美東 17:00–18:00，18:00 自動恢復連線）"

        return True, "CME 開市交易中"

    def check_eod_square_off(self):
        """
        CME 週五收市前自動保護機制 (Friday EOD Auto Square-Off & Profit Trimming)
        - 僅於星期五 (weekday == 4) 16:45–17:00 ET 執行；週一至週四不強制清倉，讓部位自然運行。
        - 1. 自動撤銷所有未成交之進場單 (防收市撮合殘單)
        - 2. 檢查持倉盈虧狀態：
             - 若該持倉有盈利 (unrealized_pnl > 0)：
               * 若持倉 > 1 張：減倉至持 1 張 (平倉多餘張數，保留 1 口底倉過週末)
               * 若持倉剛好 1 張：維持持倉 1 口過週末
             - 若該持倉處於虧損 (unrealized_pnl <= 0)：
               * 立即執行市價全平清倉 (emergency_flat_symbol)，徹底根除週末 48 小時跳空擴大虧損與保證金暴增
        """
        if not self.ib or not self.ib.isConnected():
            return

        try:
            now_et = datetime.now(ZoneInfo("America/New_York"))
        except Exception:
            now_et = datetime.now()

        weekday = now_et.weekday()  # 0=Mon ... 4=Fri, 5=Sat, 6=Sun
        cur_time = now_et.time()

        # 每日 18:00 開盤後重置清倉保護旗標
        if getattr(self, "_eod_squared_today", False) and cur_time >= dt_time(18, 0):
            self._eod_squared_today = False

        # 用戶明確指示：只應用於星期 5 (weekday == 4)
        if weekday != 4:
            return

        # 週五 16:45-17:00 ET 執行 (避開週末閉市前流動性枯竭)
        if not (dt_time(16, 45) <= cur_time < dt_time(17, 0)):
            return

        if getattr(self, "_eod_squared_today", False):
            return

        logger.info(f"🛡️ [CME 週五收市前保護] 觸發週五收市前保護機制 (當前 ET: {now_et.strftime('%H:%M:%S')})，檢查未成交單與持倉盈虧...")

        # 1. 撤銷所有未成交進場單
        for sym in ("MES", "MNQ"):
            trades = self._get_symbol_open_trades(sym)
            for t in trades:
                pid = int(getattr(t.order, "parentId", 0) or 0)
                oref = str(getattr(t.order, "orderRef", "") or "")
                otype = getattr(t.order, "orderType", "")
                if pid == 0 and ("_ENTRY_" in oref or otype == "LMT"):
                    self._cancel_trade_safely(t, sym, 7009, "CME 週五收市前自動撤銷未成交進場單")

        # 2. 檢查持倉並依盈虧執行「盈利減至 1 張，虧損清倉」
        pos_mes, pos_mnq = self.get_real_positions()
        targets = [("MES", pos_mes), ("MNQ", pos_mnq)]

        for sym, pos in targets:
            if not pos:
                continue
            qty = int(pos.get("contracts", 0))
            if qty <= 0:
                continue

            u_pnl = float(pos.get("unrealized_pnl", 0.0) or 0.0)
            direction = pos.get("direction", "LONG")

            if u_pnl > 0:
                # 盈利部位：減至持 1 張 (若 > 1 則減倉，若 == 1 則保留)
                if qty > 1:
                    trim_lots = qty - 1
                    logger.info(f"🛡️ [CME 週五盈利減倉] {sym} 浮盈 USD ${u_pnl:.2f}，現有 {qty} 口，減倉 {trim_lots} 口保留 1 口過週末")
                    self._trim_position_to_one(sym, pos, trim_lots, reason="CME 週五收市盈利減倉 (保留 1 口)")
                    if hasattr(self, "incident_mgr") and self.incident_mgr:
                        self.incident_mgr.record_incident(
                            severity="INFO",
                            category="TRADING",
                            code=7012,
                            message=f"CME 週五收市盈利部位減倉：{sym} 浮盈 USD ${u_pnl:.2f}，已平倉 {trim_lots} 口，保留 1 口過週末",
                            details={"symbol": sym, "retained_contracts": 1, "trimmed_contracts": trim_lots, "unrealized_pnl": u_pnl},
                            source="EOD_GUARDIAN"
                        )
                    try:
                        from telegram_notifier import notifier
                        notifier.send_message_async(
                            f"🛡️ <b>【CME 週五收市盈利減倉】</b>\n"
                            f"標的: <b>{sym}</b> ({direction})\n"
                            f"原持倉: {qty} 口 ➡️ <b>已平倉 {trim_lots} 口 (保留 1 口過週末)</b>\n"
                            f"浮動盈虧: <b>+USD ${u_pnl:.2f}</b>\n"
                            f"機制: 週五收市前鎖定大部盈利，保留單口趨勢底倉"
                        )
                    except Exception:
                        pass
                else:
                    logger.info(f"🛡️ [CME 週五盈利留倉] {sym} 浮盈 USD ${u_pnl:.2f} 且持倉已為 1 口，維持持倉留倉過週末")
                    if hasattr(self, "incident_mgr") and self.incident_mgr:
                        self.incident_mgr.record_incident(
                            severity="INFO",
                            category="TRADING",
                            code=7013,
                            message=f"CME 週五收市盈利部位維持 1 口留倉過週末：{sym} 浮盈 USD ${u_pnl:.2f}",
                            details={"symbol": sym, "contracts": 1, "unrealized_pnl": u_pnl},
                            source="EOD_GUARDIAN"
                        )
                    try:
                        from telegram_notifier import notifier
                        notifier.send_message_async(
                            f"🛡️ <b>【CME 週五收市盈利留倉】</b>\n"
                            f"標的: <b>{sym}</b> ({direction})\n"
                            f"持倉口數: <b>1 口 (維持留倉)</b>\n"
                            f"浮動盈虧: <b>+USD ${u_pnl:.2f}</b>\n"
                            f"機制: 持倉處於盈利狀態且僅持 1 口，符合週末留倉標準"
                        )
                    except Exception:
                        pass
            else:
                # 虧損部位 (u_pnl <= 0)：全平清倉避免週末跳空
                logger.warning(f"🛑 [CME 週五虧損清倉] {sym} 浮虧 USD ${u_pnl:.2f} (持倉 {qty} 口)，執行週五市價清倉保護")
                self.emergency_flat_symbol(sym, reason=f"CME 週五收市前虧損清倉保護 (浮虧 USD ${u_pnl:.2f})")
                if hasattr(self, "incident_mgr") and self.incident_mgr:
                    self.incident_mgr.record_incident(
                        severity="WARNING",
                        category="TRADING",
                        code=7010,
                        message=f"CME 週五收市前虧損清倉保護：{sym} 浮虧 USD ${u_pnl:.2f}，已市價全平清倉避免週末跳空與保證金暴增",
                        details={"symbol": sym, "closed_contracts": qty, "unrealized_pnl": u_pnl},
                        source="EOD_GUARDIAN"
                    )
                try:
                    from telegram_notifier import notifier
                    notifier.send_message_async(
                        f"🛑 <b>【CME 週五收市前虧損清倉】</b>\n"
                        f"標的: <b>{sym}</b> ({direction})\n"
                        f"平倉口數: <b>{qty} 口全平</b>\n"
                        f"浮動損益: <b>USD ${u_pnl:.2f}</b>\n"
                        f"機制: 週五收市前持倉未處於盈利狀態，強制清倉防範週末 48 小時跳空風險"
                    )
                except Exception:
                    pass

        self._eod_squared_today = True

    def run_loop(self):
        """雙引擎主輪詢循環，具備 CME 休市自動暫停/開市自動連線與斷線重連守護"""
        logger.info("======================================================================")
        logger.info(" 🏛️  AutoTrade 旗艦守護引擎啟動 (V9.3 Master Hybrid Live | 6:4 資金配置)")
        logger.info(" ⏰  4H 宏觀趨勢鎖定 (4H_LOCK) & 100% 整數口拆單矩陣 (1.55R/3.10R/5.50R)")
        logger.info(" 🛡️  CME 原生硬止損 (0.82x ATR) & 1H ADX 強趨勢保護已就緒")
        logger.info("======================================================================")

        self.market_paused = False

        while True:
            try:
                self.check_controls()
                self.check_eod_square_off()

                # 0. CME (MES/MNQ) 開休市排程檢查：休市自動暫停並斷線，開市自動恢復連線
                mkt_open, mkt_reason = self.is_cme_market_open()
                if not mkt_open:
                    if not self.market_paused:
                        self.market_paused = True
                        self.is_reconnecting = False
                        self.status_message = f"⏸️ {mkt_reason}"
                        logger.info(f"⏸️ [CME 休市排程] {mkt_reason}，暫停策略評估並斷開 IB Gateway 連線")
                        if self.ib and self.ib.isConnected():
                            try:
                                self.ib.disconnect()
                            except Exception:
                                pass
                        self.is_connected = False
                        try:
                            from telegram_notifier import notifier
                            notifier.send_message_async(
                                f"⏸️ <b>【AutoTrade 休市自動暫停】</b>\n{mkt_reason}"
                            )
                        except Exception:
                            pass
                    else:
                        self.status_message = f"⏸️ {mkt_reason}"

                    self.write_status_file()
                    time.sleep(30.0)
                    continue
                elif self.market_paused:
                    self.market_paused = False
                    self.reconnect_attempts = 0
                    self.reconnect_delay = 5.0
                    self.status_message = "🔔 CME 已開市，正在恢復連線..."
                    logger.info("🔔 [CME 開市排程] 市場已開市，自動恢復 IB Gateway 連線與雙策略交易！")
                    try:
                        from telegram_notifier import notifier
                        notifier.send_message_async(
                            "🔔 <b>【AutoTrade 開市自動恢復】</b>\nCME (MES/MNQ) 已開市，系統正自動連線並恢復雙策略守護！"
                        )
                    except Exception:
                        pass

                # 1. 檢查並維持 IBKR 連線 (自動再連線機制，帶退避保護)
                now = time.time()
                is_currently_connected = self.is_connected and self.ib and self.ib.isConnected()
                if not is_currently_connected:
                    self.is_connected = False
                    self.is_reconnecting = True
                    if now - self.last_reconnect_time >= self.reconnect_delay:
                        self.last_reconnect_time = now
                        self.reconnect_attempts += 1
                        logger.info(f"🔄 [自動重連] 正在嘗試第 {self.reconnect_attempts} 次自動重新連線 IB Gateway...")
                        success = self.try_connect()
                        if success:
                            logger.info("✅ [自動重連成功] 已順利恢復連線，繼續執行雙策略交易守護")
                        else:
                            # 漸進退避: 5s, 8s, 11s ... 最大 20s
                            self.reconnect_delay = min(self.reconnect_delay + 3.0, 20.0)

                # 2. 若已連線，同步全局資金與行情，檢查裸倉保護並評估雙策略
                if self.is_connected and self.ib and self.ib.isConnected():
                    self.ib.sleep(0.5)
                    self.sync_account_and_market()
                    # 搶線自癒檢查：若此前因搶線暫停，在此檢查其他裝置是否已退出並自動重啟交易
                    self.check_and_recover_competing_session()
                    self.ensure_position_protection()
                    # 先評估優先權最高的 V4.3
                    self.evaluate_v43_bar()
                    # 後評估受限的 V5.0
                    self.evaluate_v50_bar()
                else:
                    # 未連線狀態下亦進行搶線自癒巡檢與探測
                    self.check_and_recover_competing_session()

                # 3. 輸出狀態
                self.write_status_file()

                # 4. 方案 C：定時巡檢心跳推播 (預設每 60 分鐘向 Telegram 發送一次巡檢摘要)
                if now - getattr(self, "last_heartbeat_time", 0) >= 3600:
                    self.last_heartbeat_time = now
                    try:
                        from telegram_notifier import notifier
                        if os.path.exists(STATUS_FILE):
                            with open(STATUS_FILE, "r", encoding="utf-8") as sf:
                                cur_st = json.load(sf)
                            notifier.notify_heartbeat(cur_st)
                    except Exception:
                        pass

            except Exception as e:
                logger.error(f"雙引擎主循環異常: {e}")

            time.sleep(self.interval)


if __name__ == "__main__":
    # 自動清理舊守護進程，避免端口與 ClientId 衝突
    import subprocess
    my_pid = os.getpid()
    try:
        res = subprocess.run(["pgrep", "-f", "live_ibkr_dual_engine.py"], capture_output=True, text=True)
        if res.stdout:
            for pid_str in res.stdout.strip().split():
                p = int(pid_str)
                if p != my_pid:
                    try:
                        os.kill(p, 9)
                    except Exception:
                        pass
    except Exception:
        pass

    engine = LiveIBKRDualEngine(check_interval_sec=2.0)
    try:
        engine.run_loop()
    except KeyboardInterrupt:
        logger.info("\n[!] 收到終止信號，雙引擎程序已安全退出。")
