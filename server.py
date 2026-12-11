#!/usr/bin/env python3
"""
server.py
輕量級 HTTP 控制與儀表板伺服器 (Lightweight HTTP Control & Dashboard Server)
支援靜態檔案存取及前端 POST /api/control 交易啟停與一鍵平倉控制
"""

import os
import sys
import time
import json
import math
import socket
import logging
import subprocess
import threading
import urllib.request
from http.server import HTTPServer, ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, quote
from datetime import datetime, date, timedelta, timezone

from report_and_incident_manager import IncidentManager, DailyReportGenerator

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKTEST_DIR = os.path.join(CURRENT_DIR, "backtest")
if os.path.isdir(BACKTEST_DIR) and BACKTEST_DIR not in sys.path:
    sys.path.insert(0, BACKTEST_DIR)

CONTROL_FILE = os.path.join(CURRENT_DIR, "trade_control.json")
TUNNEL_INFO_FILE = os.path.join(CURRENT_DIR, "data", "tunnel_info.json")

_WIDGET_HKT = timezone(timedelta(hours=8))
_WIDGET_TOKEN = os.getenv("WIDGET_TOKEN", "")
_WIDGET_CACHE_LOCK = threading.Lock()
_LAST_WIDGET_PAYLOAD = None


def _resolve_v14_file(filename: str) -> str:
    """Resolve V14 state/telemetry file across repo root, ~/v14_autotrade, and ./v14_autotrade."""
    candidates = [
        os.path.join(CURRENT_DIR, filename),
        os.path.join(os.path.expanduser("~"), "v14_autotrade", filename),
        os.path.join(CURRENT_DIR, "v14_autotrade", filename),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return candidates[0]


def _read_json_safe(path: str):
    """Read and parse JSON safely; return (data, ok) without raising."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), True
    except Exception:
        return None, False


def _parse_widget_pos(pos_dict, is_live: bool = False, open_pos_str: str = "FLAT"):
    """Normalize position direction (LONG/SHORT/FLAT) and integer quantity."""
    if isinstance(pos_dict, dict):
        try:
            side = int(pos_dict.get("side", 0))
        except (TypeError, ValueError):
            side = 0
        pos_label = "LONG" if side > 0 else ("SHORT" if side < 0 else "FLAT")
        if is_live:
            qty = int(pos_dict.get("qty_es", pos_dict.get("rem_es", 0)) or 0) * 10 + int(
                pos_dict.get("qty_mes", pos_dict.get("rem_mes", 0)) or 0
            )
        else:
            qty = int(pos_dict.get("rem", pos_dict.get("qty", 0)) or 0)
        return pos_label, max(0, qty)

    s = str(open_pos_str or "FLAT").upper()
    if "(1)" in s or "LONG" in s:
        return "LONG", 1
    if "(-1)" in s or "SHORT" in s:
        return "SHORT", 1
    return "FLAT", 0


def _normalize_pe_tier(gates: dict, live_row: dict):
    """Map PE-A tier number/label to (tier_name, multiplier)."""
    pe_label = str(gates.get("pe_label") or (live_row or {}).get("pe_tier") or "").upper()
    pe_num = gates.get("pe_tier")
    if pe_num == 0 or "PROBE" in pe_label:
        return "PROBE", 0.35
    if pe_num == 1 or "VERIFY" in pe_label:
        return "VERIFY", 0.65
    return "FULL", 1.0


def _summarize_diag_conds(conds) -> dict:
    """Summarize [label, bool] condition checklist into pass/total counts and missing labels."""
    if not isinstance(conds, list) or not conds:
        return {"pass": 0, "total": 0, "missing": []}
    passed = 0
    missing = []
    for item in conds:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            if bool(item[1]):
                passed += 1
            else:
                missing.append(str(item[0]))
    return {"pass": passed, "total": len(conds), "missing": missing[:3]}


def _build_widget_payload() -> dict:
    """Build read-only iOS Scriptable widget payload with cache fallback on read races."""
    global _LAST_WIDGET_PAYLOAD
    now_ts = int(time.time())

    lb_path = _resolve_v14_file("shadow_leaderboard.json")
    v15_tele = _resolve_v14_file("v15_telemetry.json")
    tele_path = v15_tele if os.path.exists(v15_tele) else _resolve_v14_file("v14_telemetry.json")
    shadow_state_path = os.getenv("SHADOW_STATE_FILE") or _resolve_v14_file("shadow_state.json")
    v15_state = _resolve_v14_file("v15_25_state.json")
    live_state_path = v15_state if os.path.exists(v15_state) else _resolve_v14_file("v14_0_o_state.json")
    trades_path = _resolve_v14_file("v14_trades.json")

    lb_data, lb_ok = _read_json_safe(lb_path)
    tele_data, tele_ok = _read_json_safe(tele_path)
    shadow_state, sh_ok = _read_json_safe(shadow_state_path)
    live_state, live_ok = _read_json_safe(live_state_path)
    trades_data, _ = _read_json_safe(trades_path)

    if not lb_ok and not sh_ok and not tele_ok:
        with _WIDGET_CACHE_LOCK:
            if _LAST_WIDGET_PAYLOAD is not None:
                return _LAST_WIDGET_PAYLOAD

    tele = tele_data if isinstance(tele_data, dict) else {}
    gates = tele.get("gates") if isinstance(tele.get("gates"), dict) else {}
    shadow_map = shadow_state if isinstance(shadow_state, dict) else {}
    live_map = live_state if isinstance(live_state, dict) else {}

    strategies = []
    live_row = None

    if isinstance(lb_data, list) and lb_data:
        for item in lb_data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("strategy", item.get("name", "UNKNOWN")))
            is_live = str(item.get("mode", "")).upper() == "LIVE" or bool(item.get("is_live", False))
            if is_live:
                live_row = item
                pos_dict = (tele.get("live") or {}).get("pos") or live_map.get("pos")
            else:
                pos_dict = (shadow_map.get(name) or {}).get("pos")
            pos_str, qty = _parse_widget_pos(pos_dict, is_live=is_live, open_pos_str=item.get("open_pos", "FLAT"))
            strategies.append({
                "name": name,
                "is_live": is_live,
                "equity": round(float(item.get("equity", 0.0) or 0.0), 2),
                "day_pnl": round(float(item.get("daily_pnl", item.get("day_pnl", 0.0)) or 0.0), 2),
                "pos": pos_str,
                "qty": qty,
            })
    else:
        if live_map or tele.get("live"):
            live_strat_name = str(live_map.get("strategy_name") or live_map.get("strategy") or "V15.25")
            live_eq = float((tele.get("live") or {}).get("equity") or live_map.get("peak_equity") or 0.0)
            st_eq = float(live_map.get("session_start_equity") or live_eq)
            pos_str, qty = _parse_widget_pos((tele.get("live") or {}).get("pos") or live_map.get("pos"), is_live=True)
            strategies.append({
                "name": live_strat_name,
                "is_live": True,
                "equity": round(live_eq, 2),
                "day_pnl": round(live_eq - st_eq, 2),
                "pos": pos_str,
                "qty": qty,
            })
        for sid, sdata in shadow_map.items():
            if not isinstance(sdata, dict):
                continue
            eq = float(sdata.get("eq", 0.0) or 0.0)
            day_start = float(sdata.get("day_start_eq", eq) or eq)
            pos_str, qty = _parse_widget_pos(sdata.get("pos"), is_live=False)
            strategies.append({
                "name": str(sdata.get("id", sid)),
                "is_live": False,
                "equity": round(eq, 2),
                "day_pnl": round(eq - day_start, 2),
                "pos": pos_str,
                "qty": qty,
            })

    strategies.sort(key=lambda x: (0 if x["is_live"] else 1))
    strategies = strategies[:6]

    updated_ts = None
    if isinstance(tele.get("updated_at_et"), str) and tele["updated_at_et"]:
        try:
            updated_ts = int(datetime.fromisoformat(tele["updated_at_et"]).timestamp())
        except Exception:
            updated_ts = None
    if updated_ts is None:
        for p in (tele_path, lb_path, shadow_state_path):
            try:
                updated_ts = int(os.path.getmtime(p))
                break
            except Exception:
                continue
    if updated_ts is None:
        updated_ts = now_ts

    pe_tier, pe_mult = _normalize_pe_tier(gates, live_row)
    live_dd_pct = round(float(gates.get("dd_pct", (live_row or {}).get("mdd_pct", 0.0)) or 0.0), 2)

    f5_raw = tele.get("f5") if isinstance(tele.get("f5"), dict) else {}
    f5_summary = {
        "atr": round(float(f5_raw.get("atr", 0.0) or 0.0), 2),
        "adx": round(float(f5_raw.get("adx", 0.0) or 0.0), 1),
        "rsi2": round(float(f5_raw.get("rsi2_prev", 0.0) or 0.0), 1),
        "ac": round(float(f5_raw.get("ac", 0.0) or 0.0), 2),
    }

    raw_live_pos = (tele.get("live") or {}).get("pos") or live_map.get("pos")
    live_pos_detail = None
    if isinstance(raw_live_pos, dict):
        pos_dir, pos_qty = _parse_widget_pos(raw_live_pos, is_live=True)
        live_pos_detail = {
            "sub": str(raw_live_pos.get("sub", "")),
            "side": pos_dir,
            "qty": pos_qty,
            "entry": round(float(raw_live_pos.get("entry", 0.0) or 0.0), 2),
            "sl": round(float(raw_live_pos.get("sl", 0.0) or 0.0), 2),
            "tp1": round(float(raw_live_pos.get("tp1", 0.0) or 0.0), 2),
            "tp2": round(float(raw_live_pos.get("tp2", 0.0) or 0.0), 2),
            "unreal_usd": round(float(raw_live_pos.get("unreal_usd", 0.0) or 0.0), 2),
            "remain_min": int(raw_live_pos.get("time_stop_in_min", 0) or 0),
        }

    diag_raw = tele.get("diag") if isinstance(tele.get("diag"), dict) else {}
    decision = {
        "signal": diag_raw.get("signal"),
        "reason": str(diag_raw.get("reason") or ""),
        "s1_long": _summarize_diag_conds(diag_raw.get("s1_long")),
        "s1_short": _summarize_diag_conds(diag_raw.get("s1_short")),
        "s3_long": _summarize_diag_conds(diag_raw.get("s3_long")),
        "s3_short": _summarize_diag_conds(diag_raw.get("s3_short")),
    }

    recent_trades = []
    if isinstance(trades_data, list):
        for tr in trades_data[:3]:
            if not isinstance(tr, dict):
                continue
            t_iso = tr.get("close_time") or tr.get("open_time") or ""
            time_hkt = ""
            if isinstance(t_iso, str) and t_iso:
                try:
                    time_hkt = datetime.fromisoformat(t_iso).astimezone(_WIDGET_HKT).strftime("%m/%d %H:%M")
                except Exception:
                    time_hkt = ""
            side_val = int(tr.get("side", 0) or 0)
            recent_trades.append({
                "strategy": str(tr.get("strategy", "")),
                "is_live": str(tr.get("mode", "")).upper() == "LIVE",
                "sub": str(tr.get("sub", "")),
                "side": "LONG" if side_val > 0 else ("SHORT" if side_val < 0 else "FLAT"),
                "qty": int(tr.get("qty_mes_eq", 0) or 0),
                "entry_px": round(float(tr.get("entry_px", 0.0) or 0.0), 2),
                "exit_px": round(float(tr.get("exit_px", 0.0) or 0.0), 2) if tr.get("exit_px") is not None else None,
                "pnl_usd": round(float(tr.get("pnl_usd", 0.0) or 0.0), 2),
                "status": str(tr.get("status", "CLOSED")),
                "reason": str(tr.get("reason", "")),
                "time_hkt": time_hkt,
            })

    payload = {
        "updated_at_hkt": datetime.fromtimestamp(updated_ts, _WIDGET_HKT).strftime("%H:%M"),
        "updated_ts": updated_ts,
        "deadzone": bool(gates.get("deadzone", False)),
        "daily_breaker": bool(gates.get("breaker_halted", False)),
        "pe_tier": pe_tier,
        "pe_mult": pe_mult,
        "live_dd_pct": live_dd_pct,
        "price": round(float(tele.get("price", 0.0) or 0.0), 2),
        "f5": f5_summary,
        "live_pos": live_pos_detail,
        "decision": decision,
        "recent_trades": recent_trades,
        "strategies": strategies,
    }
    with _WIDGET_CACHE_LOCK:
        _LAST_WIDGET_PAYLOAD = payload
    return payload

_AUDIT_JOB_LOCK = threading.Lock()
_AUDIT_JOB_STATE = {
    "status": "idle",
    "running": False,
    "started_at": None,
    "finished_at": None,
    "error": None,
    "result": None,
}

_VERSION_CACHE_LOCK = threading.Lock()
_VERSION_REMOTE_CACHE = {
    "fetched_at": 0.0,
    "latest_version": None,
    "latest_tag": None,
    "release_url": "https://github.com/larrywong69-art/ibkr-autotrade-dual-engine/releases",
    "error": None,
}


def _parse_semver(ver_str: str):
    cleaned = (ver_str or "").strip().lstrip("vV")
    parts = []
    for p in cleaned.split(".")[:3]:
        digits = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def get_version_info(base_dir=CURRENT_DIR, check_remote: bool = False, remote_fetcher=None):
    """回傳目前本機版本、Git 提交與可選的遠端最新版本檢查結果。"""
    version_file = os.path.join(base_dir, "VERSION")
    current_version = "9.9.0"
    if os.path.exists(version_file):
        try:
            with open(version_file, "r", encoding="utf-8") as vf:
                raw = vf.read().strip().lstrip("vV")
                if raw:
                    current_version = raw
        except Exception:
            pass

    commit = ""
    if os.path.isdir(os.path.join(base_dir, ".git")):
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=base_dir,
                capture_output=True,
                text=True,
                timeout=2,
            )
            if proc.returncode == 0:
                commit = proc.stdout.strip()
        except Exception:
            pass

    repo_url = "https://github.com/larrywong69-art/ibkr-autotrade-dual-engine"
    latest_version = None
    latest_tag = None
    release_url = f"{repo_url}/releases"
    remote_error = None

    if check_remote:
        now = time.time()
        with _VERSION_CACHE_LOCK:
            cached_fresh = (now - _VERSION_REMOTE_CACHE["fetched_at"] < 300) and _VERSION_REMOTE_CACHE["latest_version"]
            if cached_fresh and remote_fetcher is None:
                latest_version = _VERSION_REMOTE_CACHE["latest_version"]
                latest_tag = _VERSION_REMOTE_CACHE["latest_tag"]
                release_url = _VERSION_REMOTE_CACHE["release_url"]
                remote_error = _VERSION_REMOTE_CACHE["error"]

        if latest_version is None:
            try:
                if remote_fetcher is not None:
                    remote_raw = str(remote_fetcher()).strip().lstrip("vV")
                    latest_version = remote_raw or None
                    latest_tag = f"v{latest_version}" if latest_version else None
                else:
                    ver_url = "https://raw.githubusercontent.com/larrywong69-art/ibkr-autotrade-dual-engine/main/VERSION"
                    req = urllib.request.Request(ver_url, headers={"User-Agent": "AutoTrade-VersionCheck"})
                    with urllib.request.urlopen(req, timeout=4) as resp:
                        remote_raw = resp.read().decode("utf-8").strip().lstrip("vV")
                        if remote_raw:
                            latest_version = remote_raw
                            latest_tag = f"v{remote_raw}"
                            release_url = f"{repo_url}/releases/tag/{latest_tag}"
                if remote_fetcher is None:
                    with _VERSION_CACHE_LOCK:
                        _VERSION_REMOTE_CACHE.update({
                            "fetched_at": now,
                            "latest_version": latest_version,
                            "latest_tag": latest_tag,
                            "release_url": release_url,
                            "error": None,
                        })
            except Exception as exc:
                remote_error = str(exc)

    update_available = bool(
        latest_version and _parse_semver(latest_version) > _parse_semver(current_version)
    )

    return {
        "status": "ok",
        "version": current_version,
        "tag": f"v{current_version}",
        "commit": commit,
        "latest_version": latest_version,
        "latest_tag": latest_tag,
        "update_available": update_available,
        "repo_url": repo_url,
        "release_url": release_url,
        "update_command": "./update.sh --restart",
        "curl_update_command": "curl -fsSL https://raw.githubusercontent.com/larrywong69-art/ibkr-autotrade-dual-engine/main/update.sh | bash -s -- --restart",
        "remote_error": remote_error,
    }


def sanitize_json_value(value):
    """將 NaN / Infinity 轉為 None，避免瀏覽器 JSON.parse 拋出格式錯誤。"""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(v) for v in value]
    return value


def start_audit_job(params):
    """啟動背景雙層閉環巡檢任務，避免 Cloudflare Tunnel 長連線逾時返回 HTML。"""
    with _AUDIT_JOB_LOCK:
        if _AUDIT_JOB_STATE["running"]:
            return {
                "status": "running",
                "running": True,
                "already_running": True,
                "started_at": _AUDIT_JOB_STATE["started_at"],
                "message": "雙層閉環巡檢正在背景分析中，請稍候...",
            }
        started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _AUDIT_JOB_STATE.update({
            "status": "running",
            "running": True,
            "started_at": started_at,
            "finished_at": None,
            "error": None,
            "result": None,
        })

    def _worker():
        try:
            from daily_auto_audit_fixer import DailyAutoAuditFixer
            res = DailyAutoAuditFixer().run_daily_closed_loop(
                hours=int(params.get("hours", 24)),
                upload_gdrive=bool(params.get("upload_gdrive", True)),
                enable_ai_fix=bool(params.get("enable_ai_fix", True)),
                force_ai=bool(params.get("force_ai", False)),
                push_branch=bool(params.get("push_branch", True)),
                notify_telegram=bool(params.get("notify_telegram", True)),
            )
            with _AUDIT_JOB_LOCK:
                _AUDIT_JOB_STATE.update({
                    "status": res.get("status", "ok"),
                    "running": False,
                    "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "error": None,
                    "result": res,
                })
        except Exception as exc:
            with _AUDIT_JOB_LOCK:
                _AUDIT_JOB_STATE.update({
                    "status": "error",
                    "running": False,
                    "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "error": str(exc),
                    "result": None,
                })

    threading.Thread(target=_worker, name="ClosedLoopAuditWorker", daemon=True).start()
    return {
        "status": "running",
        "running": True,
        "already_running": False,
        "started_at": started_at,
        "message": "已啟動雙層閉環巡檢背景分析",
    }


def get_audit_job_status():
    """取得背景雙層閉環巡檢目前狀態或最近結果。"""
    with _AUDIT_JOB_LOCK:
        snapshot = dict(_AUDIT_JOB_STATE)
    if snapshot["status"] == "idle" and snapshot["result"] is None:
        try:
            from daily_auto_audit_fixer import DailyAutoAuditFixer
            latest = DailyAutoAuditFixer().get_latest_audit()
            if latest:
                snapshot["latest"] = latest
        except Exception:
            pass
    return snapshot


def _load_deduped_executions(base_dir: str = CURRENT_DIR):
    """載入並合併 trades.jsonl 與 trade_status.json 之去重成交紀錄與最新狀態快照。"""
    trades = []
    seen_ids = set()
    status_snapshot = {}

    trades_file = os.path.join(base_dir, "data", "trades.jsonl")
    if os.path.exists(trades_file):
        try:
            with open(trades_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    item = json.loads(line)
                    eid = item.get("exec_id") or item.get("position_id")
                    if eid:
                        seen_ids.add(eid)
                    trades.append(item)
        except Exception:
            pass

    status_file = os.path.join(base_dir, "trade_status.json")
    if os.path.exists(status_file):
        try:
            with open(status_file, "r", encoding="utf-8") as sf:
                status_snapshot = json.load(sf)
                for r in status_snapshot.get("recent_trades", []):
                    eid = r.get("exec_id") or r.get("position_id")
                    if eid and eid not in seen_ids:
                        seen_ids.add(eid)
                        trades.append(r)
        except Exception:
            pass

    return trades, status_snapshot


def build_pnl_summary(base_dir: str = CURRENT_DIR):
    """合併盈虧匯總：V13 成交流水（FIFO 配對，全部月份）+ V14 實盤 CSV。"""
    from live_ibkr_dual_engine import pair_executions_fifo
    from datetime import timezone, timedelta

    try:
        from zoneinfo import ZoneInfo
        et_now = datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        et_now = datetime.now(timezone.utc) - timedelta(hours=5)
    today_et = et_now.strftime("%Y-%m-%d")

    all_trades, status_snapshot = _load_deduped_executions(base_dir=base_dir)
    fx_rate = float(status_snapshot.get("fx_rate_usd_hkd") or 7.78)
    paired_groups = pair_executions_fifo(all_trades, fx_rate=fx_rate, current_positions={})

    v13_usd = 0.0
    v13_today_usd = 0.0
    v13_by_month = {}
    for grp in paired_groups:
        for co in (grp.get("close_orders") or []):
            try:
                pnl_u = float(co.get("pnl") or 0.0)
            except (TypeError, ValueError):
                continue
            close_date = str(co.get("timestamp") or "")[:10]
            v13_usd = round(v13_usd + pnl_u, 2)
            if len(close_date) == 10:
                v13_by_month[close_date[:7]] = round(v13_by_month.get(close_date[:7], 0.0) + pnl_u, 2)
                if close_date == today_et:
                    v13_today_usd = round(v13_today_usd + pnl_u, 2)

    def _sum_live_csv(csv_name):
        """Sum one live-trades CSV: (total, today, by_day)."""
        total = 0.0
        today_total = 0.0
        by_day = {}
        csv_path = os.path.join(base_dir, csv_name)
        if not os.path.exists(csv_path):
            csv_path = os.path.expanduser(os.path.join("~/v14_autotrade", csv_name))
        if not os.path.exists(csv_path):
            return total, today_total, by_day
        try:
            import csv as _csv
            with open(csv_path, "r", encoding="utf-8") as fh:
                for row in _csv.DictReader(fh):
                    exit_date = str(row.get("exit_time") or "")[:10]
                    if len(exit_date) != 10:
                        continue
                    try:
                        pnl_u = float(row.get("pnl_usd") or 0.0)
                    except (TypeError, ValueError):
                        continue
                    total = round(total + pnl_u, 2)
                    by_day[exit_date] = round(by_day.get(exit_date, 0.0) + pnl_u, 2)
                    if exit_date == today_et:
                        today_total = round(today_total + pnl_u, 2)
        except Exception:
            pass
        return total, today_total, by_day

    v14_usd, v14_today_usd, v14_by_day = _sum_live_csv("v14_0_o_live_trades.csv")
    v15_usd, v15_today_usd, v15_by_day = _sum_live_csv("v15_25_live_trades.csv")
    v16_usd, v16_today_usd, v16_by_day = _sum_live_csv("v16_0_dual_trades.csv")

    unreal_usd = 0.0
    equity_usd = None
    for _tele_name in ("v16_telemetry.json", "v14_telemetry.json"):
        try:
            tel_path = os.path.join(base_dir, _tele_name)
            if not os.path.exists(tel_path):
                continue
            with open(tel_path, "r", encoding="utf-8") as tf:
                tel = json.load(tf)
            live = tel.get("live") or {}
            if _tele_name.startswith("v16"):
                unreal_usd = 0.0
                for _pk in ("pos_a", "pos_b"):
                    _p = live.get(_pk) or {}
                    unreal_usd = round(unreal_usd + float(_p.get("unreal_usd") or 0.0), 2)
            else:
                pos = live.get("pos") or {}
                unreal_usd = round(float(pos.get("unreal_usd") or 0.0), 2)
            break
        except Exception:
            continue
    for _conn_name in ("v16_connection_status.json", "v14_connection_status.json"):
        try:
            conn_path = os.path.join(base_dir, _conn_name)
            if not os.path.exists(conn_path):
                continue
            with open(conn_path, "r", encoding="utf-8") as cf:
                conn = json.load(cf)
            equity_usd = (conn.get("paper_account") or {}).get("equity_usd")
            if equity_usd is None:
                equity_usd = conn.get("last_equity_usd")
            if equity_usd is not None:
                break
        except Exception:
            continue

    realized_usd = round(v13_usd + v14_usd + v15_usd + v16_usd, 2)
    today_usd = round(v13_today_usd + v14_today_usd + v15_today_usd + v16_today_usd, 2)
    return {
        "status": "ok",
        "as_of_et": today_et,
        "fx_rate_usd_hkd": round(fx_rate, 4),
        "realized_pnl_usd": realized_usd,
        "realized_pnl_hkd": round(realized_usd * fx_rate, 2),
        "today_realized_pnl_usd": today_usd,
        "today_realized_pnl_hkd": round(today_usd * fx_rate, 2),
        "unrealized_pnl_usd": unreal_usd,
        "unrealized_pnl_hkd": round(unreal_usd * fx_rate, 2),
        "v13_realized_pnl_usd": v13_usd,
        "v14_realized_pnl_usd": v14_usd,
        "v15_realized_pnl_usd": v15_usd,
        "v16_realized_pnl_usd": v16_usd,
        "v13_by_month": v13_by_month,
        "v14_by_day": v14_by_day,
        "v15_by_day": v15_by_day,
        "v16_by_day": v16_by_day,
        "equity_usd": equity_usd,
    }


def _merge_live_csv(days_map, ensure_day, available_months, target_month,
                   fx_rate, base_dir, csv_name, source_label, seen_keys):
    """Merge one live-trades CSV into the calendar days map.

    Same pattern as the original V14 step 1b. Dedupes on
    (exit_time, entry_px, exit_px, pnl_usd, side) so one trade recorded
    in two CSVs is only counted once.
    """
    csv_path = os.path.join(base_dir, csv_name)
    if not os.path.exists(csv_path):
        csv_path = os.path.expanduser(os.path.join("~/v14_autotrade", csv_name))
    if not os.path.exists(csv_path):
        return
    try:
        import csv as _csv
        preexisting_days = set(days_map.keys())
        with open(csv_path, "r", encoding="utf-8") as fh:
            for row in _csv.DictReader(fh):
                exit_date = str(row.get("exit_time") or "")[:10]
                if len(exit_date) != 10 or not exit_date.startswith(target_month):
                    continue
                try:
                    pnl_u = float(row.get("pnl_usd") or 0.0)
                except (TypeError, ValueError):
                    continue
                try:
                    side = int(float(row.get("side") or 0))
                except (TypeError, ValueError):
                    side = 0
                _key = (row.get("exit_time"), row.get("entry_px"), row.get("exit_px"), pnl_u, side)
                if _key in seen_keys:
                    continue
                seen_keys.add(_key)
                pnl_h = round(pnl_u * fx_rate, 2)
                entry = ensure_day(exit_date)
                entry["pnl_usd"] = round(entry["pnl_usd"] + pnl_u, 2)
                entry["pnl_hkd"] = round(entry["pnl_hkd"] + pnl_h, 2)
                entry["mes_pnl_hkd"] = round(entry["mes_pnl_hkd"] + pnl_h, 2)
                entry["closed_count"] += 1
                if pnl_u > 0:
                    entry["win_count"] += 1
                elif pnl_u < 0:
                    entry["loss_count"] += 1
                entry["source"] = source_label if exit_date not in preexisting_days else "mixed"
                entry["trades"].append({
                    "symbol": "ES/MES",
                    "direction": "LONG" if side > 0 else "SHORT",
                    "status": "CLOSED",
                    "contracts": row.get("lots_mes_eq") or row.get("lots") or 1,
                    "open_price": row.get("entry_px"),
                    "close_price": row.get("exit_px"),
                    "pnl_usd": round(pnl_u, 2),
                    "pnl_hkd": pnl_h,
                    "timestamp": row.get("exit_time", ""),
                })
                available_months.add(exit_date[:7])
    except Exception:
        pass


def build_daily_pnl_calendar(month_str: str = None, base_dir: str = CURRENT_DIR):
    """彙整歷史報告、成交流水配對與即時狀態為日曆式每日 HKD 盈虧數據。"""
    from live_ibkr_dual_engine import pair_executions_fifo

    target_month = (month_str or "").strip()
    if len(target_month) != 7 or "-" not in target_month:
        target_month = datetime.now().strftime("%Y-%m")

    all_trades, status_snapshot = _load_deduped_executions(base_dir=base_dir)
    fx_rate = float(status_snapshot.get("fx_rate_usd_hkd") or 7.78)
    cur_pos = {}
    v99 = status_snapshot.get("v99") or status_snapshot.get("v93") or {}
    mes_pos = v99.get("mes") or (status_snapshot.get("v43") or {}).get("active_position")
    mnq_pos = v99.get("mnq") or (status_snapshot.get("v50") or {}).get("active_position")
    cur_pos["MES"] = int(mes_pos.get("contracts", 0)) if isinstance(mes_pos, dict) else 0
    cur_pos["MNQ"] = int(mnq_pos.get("contracts", 0)) if isinstance(mnq_pos, dict) else 0
    paired_groups = pair_executions_fifo(all_trades, fx_rate=fx_rate, current_positions=cur_pos)

    days_map = {}
    available_months = set([datetime.now().strftime("%Y-%m"), target_month])

    def _ensure_day(d_str: str):
        if d_str not in days_map:
            days_map[d_str] = {
                "date": d_str,
                "pnl_usd": 0.0,
                "pnl_hkd": 0.0,
                "mes_pnl_hkd": 0.0,
                "mnq_pnl_hkd": 0.0,
                "closed_count": 0,
                "win_count": 0,
                "loss_count": 0,
                "open_count": 0,
                "source": "executions",
                "trades": [],
            }
        return days_map[d_str]

    # 1. 由 FIFO 配對成交組彙整每日平倉損益（依平倉日期入帳，已含雙邊手續費）
    for grp in paired_groups:
        close_orders = grp.get("close_orders") or []
        sym = str(grp.get("symbol") or "MES").upper()
        if not close_orders:
            open_date = str(grp.get("open_timestamp") or "")[:10]
            if len(open_date) == 10:
                available_months.add(open_date[:7])
                if open_date.startswith(target_month):
                    entry = _ensure_day(open_date)
                    entry["open_count"] += 1
                    entry["trades"].append({
                        "symbol": sym,
                        "direction": grp.get("direction", "LONG"),
                        "status": grp.get("status", "OPEN"),
                        "contracts": grp.get("contracts", 1),
                        "open_price": grp.get("open_price"),
                        "close_price": None,
                        "pnl_usd": 0.0,
                        "pnl_hkd": 0.0,
                        "timestamp": grp.get("open_timestamp", ""),
                    })
            continue

        # 將同一開倉單下的各平倉子單依其平倉日期彙整
        for co in close_orders:
            close_date = str(co.get("timestamp") or grp.get("open_timestamp") or "")[:10]
            if len(close_date) != 10:
                continue
            available_months.add(close_date[:7])
            if not close_date.startswith(target_month):
                continue
            entry = _ensure_day(close_date)
            pnl_u = float(co.get("pnl") or 0.0)
            pnl_h = float(co.get("pnl_hkd") if co.get("pnl_hkd") is not None else round(pnl_u * fx_rate, 2))
            entry["pnl_usd"] = round(entry["pnl_usd"] + pnl_u, 2)
            entry["pnl_hkd"] = round(entry["pnl_hkd"] + pnl_h, 2)
            if "MNQ" in sym:
                entry["mnq_pnl_hkd"] = round(entry["mnq_pnl_hkd"] + pnl_h, 2)
            else:
                entry["mes_pnl_hkd"] = round(entry["mes_pnl_hkd"] + pnl_h, 2)
            entry["closed_count"] += 1
            if pnl_u > 0:
                entry["win_count"] += 1
            elif pnl_u < 0:
                entry["loss_count"] += 1
            entry["trades"].append({
                "symbol": sym,
                "direction": grp.get("direction", "LONG"),
                "status": grp.get("status", "CLOSED"),
                "contracts": co.get("contracts", grp.get("contracts", 1)),
                "open_price": grp.get("open_price"),
                "close_price": co.get("close_price"),
                "pnl_usd": round(pnl_u, 2),
                "pnl_hkd": round(pnl_h, 2),
                "timestamp": co.get("timestamp", ""),
            })

    # 1b. 併入實盤已平倉紀錄（V14 / V15.25 / V16 CSV；V13 成交流水無此等資料）
    _seen_live_keys = set()
    for _csv_name, _src in (("v14_0_o_live_trades.csv", "v14_live"),
                            ("v15_25_live_trades.csv", "v15_live"),
                            ("v16_0_dual_trades.csv", "v16_live")):
        _merge_live_csv(days_map, _ensure_day, available_months, target_month,
                        fx_rate, base_dir, _csv_name, _src, _seen_live_keys)

    # 2. 若歷史某日已有每日結算報告但不在 trades.jsonl 中，補齊該日損益
    reports_dir = os.path.join(base_dir, "reports")
    if os.path.isdir(reports_dir):
        for fn in sorted(os.listdir(reports_dir)):
            if not (fn.startswith("daily_report_") and fn.endswith(".json")):
                continue
            d_str = fn[len("daily_report_"):-len(".json")]
            if len(d_str) != 10:
                continue
            available_months.add(d_str[:7])
            if not d_str.startswith(target_month) or d_str in days_map:
                continue
            try:
                with open(os.path.join(reports_dir, fn), "r", encoding="utf-8") as rf:
                    rep = json.load(rf)
                pnl_perf = rep.get("pnl_performance", {})
                sb = rep.get("strategy_breakdown", {})
                # total_realized_pnl 來自 IBKR commissionReport，已含雙邊手續費
                raw_usd = float(pnl_perf.get("total_realized_pnl") or pnl_perf.get("net_pnl") or 0.0)
                mes_usd = float((sb.get("v43_mes") or {}).get("realized_pnl") or 0.0)
                mnq_usd = float((sb.get("v50_mnq") or {}).get("realized_pnl") or 0.0)
                total_t = int(pnl_perf.get("total_trades") or 0)
                wins = int(pnl_perf.get("win_count") or 0)
                losses = int(pnl_perf.get("loss_count") or 0)
                if total_t > 0 or abs(raw_usd) > 1e-6:
                    entry = _ensure_day(d_str)
                    entry["pnl_usd"] = round(raw_usd, 2)
                    entry["pnl_hkd"] = round(raw_usd * fx_rate, 2)
                    entry["mes_pnl_hkd"] = round(mes_usd * fx_rate, 2)
                    entry["mnq_pnl_hkd"] = round(mnq_usd * fx_rate, 2)
                    entry["closed_count"] = max(total_t, wins + losses)
                    entry["win_count"] = wins
                    entry["loss_count"] = losses
                    entry["source"] = "daily_report"
            except Exception:
                pass

    # 3. 兜底保護：若全月尚無任何歷史報告或成交紀錄（例如極早期全新啟動），以 trade_status.json 即時損益補齊當日卡片
    status_date = str(status_snapshot.get("last_update") or "")[:10]
    if len(status_date) == 10 and status_date.startswith(target_month) and not days_map:
        live_r_hkd = float(status_snapshot.get("realized_pnl_hkd") if status_snapshot.get("realized_pnl_hkd") is not None else (status_snapshot.get("realized_pnl") or 0.0))
        if abs(live_r_hkd) > 1e-6:
            entry = _ensure_day(status_date)
            entry["pnl_hkd"] = round(live_r_hkd, 2)
            entry["pnl_usd"] = round(live_r_hkd / fx_rate, 2)
            entry["win_count"] = 1 if live_r_hkd > 0 else 0
            entry["loss_count"] = 1 if live_r_hkd < 0 else 0
            entry["source"] = "live_status"

    net_pnl_hkd = round(sum(d["pnl_hkd"] for d in days_map.values()), 2)
    net_pnl_usd = round(sum(d["pnl_usd"] for d in days_map.values()), 2)
    win_days = sum(1 for d in days_map.values() if d["pnl_hkd"] > 0)
    loss_days = sum(1 for d in days_map.values() if d["pnl_hkd"] < 0)
    total_closed = sum(d["closed_count"] for d in days_map.values())

    return {
        "status": "ok",
        "month": target_month,
        "fx_rate_usd_hkd": round(fx_rate, 4),
        "available_months": sorted(available_months, reverse=True),
        "monthly_summary": {
            "net_pnl_hkd": net_pnl_hkd,
            "net_pnl_usd": net_pnl_usd,
            "win_days": win_days,
            "loss_days": loss_days,
            "trading_days": win_days + loss_days,
            "total_closed_orders": total_closed,
        },
        "days": days_map,
    }

def get_access_pin():
    """取得設定的安全 PIN 碼 (公網遠端防護，支援 .env 即時熱載入)"""
    env_path = os.path.join(CURRENT_DIR, ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("WEB_ACCESS_PIN="):
                        val = line.split("=", 1)[1].strip()
                        if val:
                            return val
        except Exception:
            pass
    return os.getenv("WEB_ACCESS_PIN", "").strip() or "888888"

def get_tunnel_info():
    """取得當前 Cloudflare 穿透狀態 (隱私脫敏)"""
    if os.path.exists(TUNNEL_INFO_FILE):
        try:
            with open(TUNNEL_INFO_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                data.pop("pin", None)
                return data
        except Exception:
            pass
    return {"status": "OFFLINE", "public_url": None, "mobile_url": None}

def get_lan_ip():
    """獲取本機在區域網絡 (Wi-Fi/LAN) 的 IP 地址，供手機在同一個 Wi-Fi 下連線"""
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        return ip
    except Exception:
        return "127.0.0.1"
    finally:
        if s:
            s.close()

# 初始化控制狀態檔案
def get_control_state():
    if os.path.exists(CONTROL_FILE):
        try:
            with open(CONTROL_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"trading_enabled": True, "emergency_flat": False, "last_action": "start"}

def save_control_state(state):
    try:
        with open(CONTROL_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"Error saving control state: {e}")

class ControlDashboardHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=CURRENT_DIR, **kwargs)

    def is_authorized(self, payload=None) -> bool:
        """驗證遠端或公網操作者的安全 PIN 碼"""
        expected_pin = get_access_pin()
        if not expected_pin:
            return True

        # 1. 檢查 Header: X-Access-PIN
        req_pin = self.headers.get("X-Access-PIN")
        if req_pin and req_pin.strip() == expected_pin:
            return True

        # 2. 檢查 Header: Authorization: Bearer <pin>
        auth_hdr = self.headers.get("Authorization", "")
        if auth_hdr.startswith("Bearer "):
            token = auth_hdr[7:].strip()
            if token == expected_pin:
                return True

        # 3. 檢查 JSON payload
        if payload and isinstance(payload, dict):
            if str(payload.get("pin", "")).strip() == expected_pin:
                return True

        # 4. 檢查 Query String (?pin=...)
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if "pin" in qs and qs["pin"][0].strip() == expected_pin:
            return True

        # 5. 若來自外部 Cloudflare 穿透代理，強制需要 PIN 碼認證，不得以本機 IP 放行
        is_proxied = bool(self.headers.get("CF-Ray") or self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For"))
        if is_proxied:
            return False

        # 6. 安全內網與專用私網放行 (本機 127.0.0.1、Tailscale 100.64.0.0/10、LAN 192.168/10/172)
        client_ip = self.client_address[0]
        if client_ip in ("127.0.0.1", "::1", "localhost"):
            return True
        try:
            import ipaddress
            ip_obj = ipaddress.ip_address(client_ip)
            # 信任 Tailscale CGNAT 私網 (100.64.0.0/10) 與 RFC1918 局域網
            tailscale_net = ipaddress.ip_network("100.64.0.0/10")
            if ip_obj in tailscale_net or ip_obj.is_private or ip_obj.is_loopback:
                return True
        except Exception:
            pass

        return False

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def _send_json(self, status_code: int, payload: dict):
        """安全輸出標準 JSON（自動淨化 NaN/Infinity 並設定正確 Content-Type）。"""
        safe_payload = sanitize_json_value(payload)
        body = json.dumps(safe_payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _collect_recent_trades(self, limit: int = 50, symbol_filter: str = None):
        """整合 data/trades.jsonl 與 trade_status.json 最新成交紀錄"""
        trades, status_snapshot = _load_deduped_executions(base_dir=CURRENT_DIR)

        if symbol_filter:
            trades = [t for t in trades if symbol_filter.upper() in (t.get("symbol") or "").upper()]

        trades = sorted(trades, key=lambda x: x.get("timestamp", ""), reverse=True)[:limit]
        return trades, status_snapshot

    def _collect_diagnostics_inputs(self, limit_trades: int = 100, limit_incidents: int = 100, log_line_count: int = 200):
        """彙整最新成交、持倉快照、異常稽核與守護引擎尾部日誌"""
        trades, status_snapshot = self._collect_recent_trades(limit=limit_trades)
        incidents = IncidentManager().get_recent_incidents(limit=limit_incidents)
        log_lines = []
        log_path = os.path.join(CURRENT_DIR, "logs", "mes_dual_engine_live.log")
        if not os.path.exists(log_path):
            log_path = os.path.join(CURRENT_DIR, "mes_dual_engine_live.log")
        if os.path.exists(log_path):
            with open(log_path, "r", encoding="utf-8", errors="replace") as lf:
                log_lines = [line.rstrip("\n") for line in lf.readlines()[-log_line_count:]]
        return trades, incidents, status_snapshot, log_lines

    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)

        if parsed.path == "/api/widget_status":
            if _WIDGET_TOKEN:
                if self.headers.get("Authorization") != f"Bearer {_WIDGET_TOKEN}":
                    self._send_json(401, {"error": "unauthorized"})
                    return
            self._send_json(200, _build_widget_payload())
            return

        if parsed.path == "/api/auth/status":
            pin = get_access_pin()
            tunnel = get_tunnel_info()
            client_ip = self.client_address[0]
            is_proxied = bool(self.headers.get("CF-Ray") or self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For"))
            is_local = (client_ip in ("127.0.0.1", "::1", "localhost")) and not is_proxied
            resp = {
                "status": "ok",
                "pin_required": bool(pin),
                "is_localhost": is_local,
                "is_remote_tunnel": is_proxied,
                "tunnel": tunnel
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/tunnel_info":
            tunnel = get_tunnel_info()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(tunnel, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/control":
            state = get_control_state()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(state).encode("utf-8"))
            return

        if parsed.path == "/api/reports":
            req_date = query.get("date", [None])[0]
            gen = DailyReportGenerator()
            if req_date:
                rep = gen.get_report(req_date)
                if rep:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps(rep, ensure_ascii=False).encode("utf-8"))
                else:
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": f"找不到日期 {req_date} 之結算報告"}, ensure_ascii=False).encode("utf-8"))
            else:
                reports = gen.list_reports()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(reports, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/reports/latest":
            gen = DailyReportGenerator()
            rep = gen.get_latest_report()
            if rep:
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(rep, ensure_ascii=False).encode("utf-8"))
            else:
                self.send_response(404)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "尚未有可用的結算報告"}, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/three_in_one/status":
            status_path = os.path.join(CURRENT_DIR, "data", "three_in_one_status.json")
            if os.path.exists(status_path):
                try:
                    with open(status_path, "r", encoding="utf-8") as f:
                        st_data = json.load(f)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps(st_data, ensure_ascii=False).encode("utf-8"))
                    return
                except Exception as e:
                    pass
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "pending", "message": "尚未建立三合一同步數據"}, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/incidents":
            try:
                limit = int(query.get("limit", [50])[0])
            except ValueError:
                limit = 50
            category = query.get("category", [None])[0]
            severity = query.get("severity", [None])[0]
            req_date = query.get("date", [None])[0]

            mgr = IncidentManager()
            summary = mgr.get_incident_summary(req_date)
            incidents = mgr.get_recent_incidents(limit=limit, category=category, severity=severity, date_str=req_date)
            resp = {
                "status": "ok",
                "summary": summary,
                "incidents": incidents
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/trades":
            try:
                limit = int(query.get("limit", [50])[0])
            except ValueError:
                limit = 50
            symbol_filter = query.get("symbol", [None])[0]
            trades, _ = self._collect_recent_trades(limit=limit, symbol_filter=symbol_filter)

            resp = {
                "status": "ok",
                "count": len(trades),
                "trades": trades
            }
            self._send_json(200, resp)
            return

        if parsed.path == "/api/pnl/calendar":
            month_param = query.get("month", [None])[0]
            try:
                resp = build_daily_pnl_calendar(month_str=month_param, base_dir=CURRENT_DIR)
                self._send_json(200, resp)
            except Exception as e:
                self._send_json(500, {"status": "error", "message": f"讀取每日盈虧日曆失敗: {str(e)}"})
            return

        if parsed.path == "/api/pnl/summary":
            try:
                resp = build_pnl_summary(base_dir=CURRENT_DIR)
                self._send_json(200, resp)
            except Exception as e:
                self._send_json(500, {"status": "error", "message": f"讀取合併盈虧匯總失敗: {str(e)}"})
            return

        if parsed.path == "/api/dashboard":
            try:
                from v16_dashboard import build_dashboard_payload
                try:
                    merged = build_pnl_summary(base_dir=CURRENT_DIR)
                except Exception:
                    merged = None
                resp = build_dashboard_payload(base_dir=CURRENT_DIR, query=query, merged=merged)
                self._send_json(200, resp)
            except Exception as e:
                self._send_json(500, {"status": "error", "message": f"讀取 V16 監控台數據失敗: {str(e)}"})
            return


        if parsed.path == "/api/version":
            check_flag = str(query.get("check", ["0"])[0]).strip().lower() in ("1", "true", "yes")
            try:
                resp = get_version_info(base_dir=CURRENT_DIR, check_remote=check_flag)
                self._send_json(200, resp)
            except Exception as e:
                self._send_json(500, {"status": "error", "message": f"讀取版本資訊失敗: {str(e)}"})
            return

        if parsed.path == "/api/lan_info":
            lan_ip = get_lan_ip()
            port = self.server.server_port
            resp = {
                "status": "ok",
                "lan_ip": lan_ip,
                "port": port,
                "mobile_url": f"http://{lan_ip}:{port}/mobile.html",
                "desktop_url": f"http://{lan_ip}:{port}/dashboard.html"
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path in ("/mobile", "/mobile/"):
            self.send_response(302)
            self.send_header("Location", "/mobile.html")
            self.end_headers()
            return

        if parsed.path == "/api/diagnostics/download":
            download_type = str(query.get("type", ["trades"])[0]).lower().strip()
            if download_type not in ("trades", "incidents"):
                download_type = "trades"
            try:
                limit_trades = int(query.get("limit_trades", [100])[0])
            except ValueError:
                limit_trades = 100
            try:
                limit_incidents = int(query.get("limit_incidents", [100])[0])
            except ValueError:
                limit_incidents = 100
            try:
                log_line_count = int(query.get("log_lines", [200])[0])
            except ValueError:
                log_line_count = 200

            try:
                trades, incidents, status_snapshot, log_lines = self._collect_diagnostics_inputs(
                    limit_trades=limit_trades,
                    limit_incidents=limit_incidents,
                    log_line_count=log_line_count
                )
                from gdrive_report_manager import GoogleDriveReportManager
                gdrive_mgr = GoogleDriveReportManager()
                gen_info = gdrive_mgr.generate_diagnostics_files(
                    trades=trades,
                    incidents=incidents,
                    status_snapshot=status_snapshot,
                    log_lines=log_lines
                )
                if download_type == "incidents":
                    target_path = gen_info["incidents_csv_path"]
                    ascii_name = f"AutoTrade_incidents_{gen_info['ts_tag']}.csv"
                else:
                    target_path = gen_info["trades_csv_path"]
                    ascii_name = f"AutoTrade_trades_{gen_info['ts_tag']}.csv"

                content_type = "text/csv; charset=utf-8"
                utf8_name = quote(os.path.basename(target_path))

                with open(target_path, "rb") as df:
                    file_bytes = df.read()

                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Disposition", f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}")
                self.send_header("Content-Length", str(len(file_bytes)))
                self.end_headers()
                self.wfile.write(file_bytes)
            except Exception as e:
                resp = {"status": "error", "message": f"下載診斷報告失敗: {str(e)}"}
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/audit/latest":
            try:
                from daily_auto_audit_fixer import DailyAutoAuditFixer
                rep = DailyAutoAuditFixer().get_latest_audit()
                if rep:
                    self._send_json(200, rep)
                else:
                    self._send_json(404, {"status": "error", "message": "尚未有雙層閉環巡檢紀錄"})
            except Exception as e:
                self._send_json(500, {"status": "error", "message": str(e)})
            return

        if parsed.path == "/api/audit/status":
            try:
                self._send_json(200, get_audit_job_status())
            except Exception as e:
                self._send_json(500, {"status": "error", "running": False, "message": str(e)})
            return

        if parsed.path in ("/backtest", "/backtest/"):
            self.send_response(302)
            self.send_header("Location", "/backtest_lab.html")
            self.end_headers()
            return

        if parsed.path == "/api/strategies":
            try:
                from strategies.strategy_factory import list_strategies, get_hidden_builtins
                items = list_strategies()
                hidden = get_hidden_builtins()
                self._send_json(200, {"status": "ok", "strategies": items, "hidden_builtins": hidden})
            except Exception as e:
                self._send_json(500, {"status": "error", "message": str(e), "strategies": []})
            return

        if parsed.path == "/api/backtest/ibkr-cache-list":
            try:
                try:
                    from backtest.ibkr_history_downloader import list_cached_csvs
                except ImportError:
                    from ibkr_history_downloader import list_cached_csvs
                resp = {"status": "ok", "items": list_cached_csvs()}
                self.send_response(200)
            except Exception as e:
                resp = {"status": "error", "message": str(e), "items": []}
                self.send_response(500)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/backtest/cross-validation":
            cv_path = os.path.join(CURRENT_DIR, "reports", "backtests", "1m_vs_8y_cross_validation.json")
            if os.path.isfile(cv_path):
                try:
                    with open(cv_path, "r", encoding="utf-8") as f:
                        cv_data = json.load(f)
                    self._send_json(200, {"status": "ok", **cv_data})
                except Exception as e:
                    self._send_json(500, {"status": "error", "message": str(e)})
            else:
                self._send_json(404, {"status": "missing", "message": "尚未產生 1m 盲測交叉對比報告"})
            return

        # 預設首頁重新導向到 dashboard.html
        if parsed.path == "/" or parsed.path == "":
            self.send_response(302)
            self.send_header("Location", "/dashboard.html")
            self.end_headers()
            return

        # 靜態資源路由支援 (支援 web/、backtest/ 子目錄與根目錄兼容)
        clean_path = parsed.path.lstrip("/")
        candidate_paths = [
            os.path.join(CURRENT_DIR, "web", clean_path.replace("web/", "")),
            os.path.join(CURRENT_DIR, "backtest", clean_path.replace("backtest/", "")),
            os.path.join(CURRENT_DIR, clean_path),
        ]
        real_root = os.path.realpath(CURRENT_DIR)
        for candidate in candidate_paths:
            real_cand = os.path.realpath(candidate)
            hub_root = os.path.realpath(os.path.join(CURRENT_DIR, "..", "v14_autotrade"))
            if not (real_cand == real_root or real_cand.startswith(real_root + os.sep)
                    or real_cand == hub_root or real_cand.startswith(hub_root + os.sep)):
                continue
            if os.path.isfile(real_cand):
                mime = "text/plain"
                if candidate.endswith(".html"):
                    mime = "text/html; charset=utf-8"
                elif candidate.endswith(".json"):
                    mime = "application/json; charset=utf-8"
                    if candidate.endswith("manifest.json"):
                        mime = "application/manifest+json; charset=utf-8"
                elif candidate.endswith(".js"):
                    mime = "application/javascript; charset=utf-8"
                elif candidate.endswith(".css"):
                    mime = "text/css; charset=utf-8"
                elif candidate.endswith(".ico") or candidate.endswith(".png"):
                    mime = "image/png"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                with open(candidate, "rb") as f:
                    self.wfile.write(f.read())
                return

        super().do_GET()

    def do_HEAD(self):
        parsed = urlparse(self.path)
        clean_path = parsed.path.lstrip("/")
        candidate_paths = [
            os.path.join(CURRENT_DIR, "web", clean_path.replace("web/", "")),
            os.path.join(CURRENT_DIR, "backtest", clean_path.replace("backtest/", "")),
            os.path.join(CURRENT_DIR, clean_path),
        ]
        real_root = os.path.realpath(CURRENT_DIR)
        for candidate in candidate_paths:
            real_cand = os.path.realpath(candidate)
            hub_root = os.path.realpath(os.path.join(CURRENT_DIR, "..", "v14_autotrade"))
            if not (real_cand == real_root or real_cand.startswith(real_root + os.sep)
                    or real_cand == hub_root or real_cand.startswith(hub_root + os.sep)):
                continue
            if os.path.isfile(real_cand):
                mime = "text/plain"
                if candidate.endswith(".html"):
                    mime = "text/html; charset=utf-8"
                elif candidate.endswith(".json"):
                    mime = "application/json; charset=utf-8"
                elif candidate.endswith(".js"):
                    mime = "application/javascript; charset=utf-8"
                elif candidate.endswith(".css"):
                    mime = "text/css; charset=utf-8"
                elif candidate.endswith(".ico") or candidate.endswith(".png"):
                    mime = "image/png"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                return
        super().do_HEAD()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/reports/generate":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
            target_date = None
            try:
                payload = json.loads(post_data.decode("utf-8"))
                target_date = payload.get("date")
            except Exception:
                pass

            gen = DailyReportGenerator()
            md_file, json_file, rep_data = gen.generate_report(target_date)
            md_text = ""
            if os.path.exists(md_file):
                with open(md_file, "r", encoding="utf-8") as f:
                    md_text = f.read()

            resp = {
                "status": "ok",
                "message": f"成功生成 {rep_data['report_date']} 結算報告！",
                "report": rep_data,
                "markdown": md_text
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/three_in_one/generate":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
            target_date = None
            try:
                payload = json.loads(post_data.decode("utf-8"))
                target_date = payload.get("date")
            except Exception:
                pass
            try:
                from daily_three_in_one_report_generator import DailyThreeInOneReportGenerator
                gen = DailyThreeInOneReportGenerator()
                html_p, csv_p = gen.run(target_date=target_date, upload_gdrive=True)
                resp = {
                    "status": "ok",
                    "message": f"成功生成 {target_date or '今日'} 三合一對比報表並已上傳至 Google Drive！",
                    "html_file": html_p,
                    "csv_file": csv_p
                }
            except Exception as e:
                resp = {"status": "error", "message": str(e)}
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/reports/push_gdrive":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
            target_date = None
            try:
                payload = json.loads(post_data.decode("utf-8"))
                target_date = payload.get("date")
            except Exception:
                pass

            gen = DailyReportGenerator()
            if not target_date:
                latest = gen.get_latest_report()
                if latest:
                    target_date = latest["date"]
                else:
                    target_date = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")

            rep = gen.get_report(target_date)
            if not rep:
                # 若該日無報告，先生成報告
                md_file, json_file, rep_data = gen.generate_report(target_date, push_to_gdrive=True)
                rep = gen.get_report(target_date)

            try:
                from gdrive_report_manager import GoogleDriveReportManager
                gdrive_mgr = GoogleDriveReportManager()
                gdrive_res = gdrive_mgr.push_daily_report(rep["data"], force_reupload=True)
                rep["data"]["gdrive_sync"] = gdrive_res
                json_file = os.path.join(CURRENT_DIR, "reports", f"daily_report_{target_date}.json")
                md_file = os.path.join(CURRENT_DIR, "reports", f"daily_report_{target_date}.md")
                with open(json_file, "w", encoding="utf-8") as f:
                    json.dump(rep["data"], f, indent=2, ensure_ascii=False)
                new_md = gen._format_markdown_report(rep["data"])
                with open(md_file, "w", encoding="utf-8") as f:
                    f.write(new_md)
                rep["markdown"] = new_md

                resp = {
                    "status": "ok",
                    "message": f"成功推播 {target_date} 報告至 Google Drive！",
                    "gdrive": gdrive_res,
                    "report": rep["data"],
                    "markdown": new_md
                }
            except Exception as e:
                resp = {
                    "status": "error",
                    "message": f"Google Drive 推播失敗: {str(e)}"
                }

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/reports/sync_master_tracker":
            try:
                from gdrive_report_manager import GoogleDriveReportManager
                mgr = GoogleDriveReportManager()
                res = mgr.sync_master_tracker_to_gdrive()
                self._send_json(200, res)
            except Exception as e:
                self._send_json(500, {"status": "error", "message": f"同步累計追蹤總表失敗: {str(e)}"})
            return

        if parsed.path == "/api/diagnostics/export_gdrive":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
            limit_trades = 100
            limit_incidents = 100
            log_line_count = 200
            try:
                payload = json.loads(post_data.decode("utf-8"))
                limit_trades = int(payload.get("limit_trades", 100))
                limit_incidents = int(payload.get("limit_incidents", 100))
                log_line_count = int(payload.get("log_lines", 200))
            except Exception:
                pass

            try:
                trades, incidents, status_snapshot, log_lines = self._collect_diagnostics_inputs(
                    limit_trades=limit_trades,
                    limit_incidents=limit_incidents,
                    log_line_count=log_line_count
                )

                from gdrive_report_manager import GoogleDriveReportManager
                gdrive_mgr = GoogleDriveReportManager()
                resp = gdrive_mgr.export_diagnostics_to_gdrive(
                    trades=trades,
                    incidents=incidents,
                    status_snapshot=status_snapshot,
                    log_lines=log_lines
                )
            except Exception as e:
                resp = {
                    "status": "error",
                    "message": f"匯出診斷報告至 Google Drive 失敗: {str(e)}"
                }

            self._send_json(200, resp)
            return

        if parsed.path == "/api/incidents/ack":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(post_data.decode("utf-8"))
                if not isinstance(payload, dict):
                    payload = {}
            except Exception:
                payload = {}

            try:
                summary = IncidentManager().ack_incidents(
                    ack_total_count=payload.get("total_count"),
                    last_incident_id=payload.get("last_incident_id"),
                    last_timestamp=payload.get("last_timestamp"),
                )
                resp = {"status": "ok", "summary": summary}
                self._send_json(200, resp)
            except Exception as e:
                self._send_json(500, {"status": "error", "message": f"標記異常稽核已讀失敗: {e}"})
            return

        if parsed.path == "/api/audit/run":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(post_data.decode("utf-8"))
            except Exception:
                payload = {}

            if bool(payload.get("sync", False)):
                try:
                    from daily_auto_audit_fixer import DailyAutoAuditFixer
                    resp = DailyAutoAuditFixer().run_daily_closed_loop(
                        hours=int(payload.get("hours", 24)),
                        upload_gdrive=bool(payload.get("upload_gdrive", True)),
                        enable_ai_fix=bool(payload.get("enable_ai_fix", True)),
                        force_ai=bool(payload.get("force_ai", False)),
                        push_branch=bool(payload.get("push_branch", True)),
                        notify_telegram=bool(payload.get("notify_telegram", True)),
                    )
                    self._send_json(200, resp)
                except Exception as e:
                    self._send_json(500, {"status": "error", "message": f"雙層閉環巡檢失敗: {str(e)}"})
                return

            try:
                resp = start_audit_job(payload)
                self._send_json(202, resp)
            except Exception as e:
                self._send_json(500, {"status": "error", "message": f"無法啟動雙層閉環巡檢: {str(e)}"})
            return

        if parsed.path == "/api/auth/verify":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(post_data.decode("utf-8"))
            except Exception:
                payload = {}
            pin_input = str(payload.get("pin", "")).strip()
            expected_pin = get_access_pin()
            if pin_input == expected_pin:
                resp = {"status": "ok", "valid": True, "message": "PIN 碼驗證成功"}
                self.send_response(200)
            else:
                resp = {"status": "error", "valid": False, "message": "安全 PIN 碼不正確"}
                self.send_response(401)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/positions/close":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length)
            symbol = "ALL"
            reason = "WEB_MANUAL_CLOSE"
            payload = {}
            try:
                payload = json.loads(post_data.decode("utf-8"))
                symbol = payload.get("symbol", "ALL").upper()
                reason = payload.get("reason", "WEB_MANUAL_CLOSE")
            except Exception:
                pass

            # 驗證訪問 PIN 碼 (公網遠端防護)
            if not self.is_authorized(payload):
                self.send_response(401)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "error", "message": "未授權：請輸入正確的安全 PIN 碼以執行平倉操作"}, ensure_ascii=False).encode("utf-8"))
                return

            state = get_control_state()
            state["manual_close_symbol"] = symbol
            state["manual_close_reason"] = reason
            state["manual_close_timestamp"] = datetime.now().isoformat()
            state["last_action"] = f"manual_close_{symbol.lower()}"
            save_control_state(state)

            # 記錄審計日誌
            try:
                mgr = IncidentManager()
                strat = "ALL" if symbol == "ALL" else ("V4.3" if symbol == "MES" else "V5.0")
                mgr.log_incident(
                    incident_type="MANUAL_OVERRIDE",
                    message=f"[Web手動平倉指令] 用戶觸發手動平倉: {symbol} (原因: {reason})",
                    severity="WARNING",
                    code=8001,
                    strategy=strat,
                    details={"symbol": symbol, "reason": reason, "timestamp": datetime.now().isoformat()}
                )
            except Exception as e:
                print(f"Error logging incident: {e}")

            # 方案 C：自動推送手動平倉請求至 Telegram
            try:
                from telegram_notifier import notifier
                notifier.notify_manual_flat(
                    symbol=symbol,
                    cancelled_orders=0,
                    details=[f"來自遠端/網頁端指令 ({reason})"],
                    reason=f"遠端指令觸發 ({reason})"
                )
            except Exception as e:
                print(f"Telegram notify manual flat error: {e}")

            resp = {
                "status": "ok",
                "message": f"已發送 {symbol} 手動平倉指令至交易引擎",
                "symbol": symbol,
                "timestamp": datetime.now().isoformat()
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path in ("/api/system/control", "/api/system/restart"):
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length)
            payload = {}
            try:
                payload = json.loads(post_data.decode("utf-8")) if post_data else {}
            except Exception:
                pass

            if not self.is_authorized(payload):
                self.send_response(401)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "error", "message": "PIN 碼錯誤或未授權 (Unauthorized)"}).encode("utf-8"))
                return

            action = str(payload.get("action", "")).strip().lower()
            resp = {"status": "ok"}

            try:
                if action in ("gateway", "restart_gateway"):
                    # 重啟 IB Gateway Docker 容器
                    res = subprocess.run(["docker", "restart", "ibgateway"], capture_output=True, text=True, timeout=45)
                    if res.returncode == 0:
                        resp = {
                            "status": "ok",
                            "action": "restart_gateway",
                            "message": "IB Gateway 容器已成功重啟！IBC 正在重新登入與初始化 API 連線（約需 15-20 秒）。"
                        }
                    else:
                        resp = {
                            "status": "error",
                            "action": "restart_gateway",
                            "message": f"重啟 IB Gateway 容器失敗: {res.stderr or res.stdout}"
                        }

                elif action in ("hub", "restart_hub"):
                    # 重啟實盤交易 Hub (Tmux autotrade:2)
                    hub_cmd = "cd ~/v14_autotrade && ./venv/bin/python3 v9_13_hub_live.py --config v9_13_hub_config.json --deploy-config v9_13_hub_config.deploy.json"
                    subprocess.run(["tmux", "send-keys", "-t", "autotrade:2", "C-c"], capture_output=True)
                    time.sleep(1)
                    subprocess.run(["tmux", "send-keys", "-t", "autotrade:2", hub_cmd, "C-m"], capture_output=True)
                    resp = {
                        "status": "ok",
                        "action": "restart_hub",
                        "message": "實盤交易 Hub (V9.13) 重啟指令已發送至後台 (autotrade:2)，正在重新預熱指標並訂閱報價！"
                    }

                elif action in ("all", "restart_all"):
                    # 重啟 IB Gateway + Hub + Shadow
                    subprocess.run(["docker", "restart", "ibgateway"], capture_output=True, text=True, timeout=45)
                    hub_cmd = "cd ~/v14_autotrade && ./venv/bin/python3 v9_13_hub_live.py --config v9_13_hub_config.json --deploy-config v9_13_hub_config.deploy.json"
                    subprocess.run(["tmux", "send-keys", "-t", "autotrade:2", "C-c"], capture_output=True)
                    time.sleep(1)
                    subprocess.run(["tmux", "send-keys", "-t", "autotrade:2", hub_cmd, "C-m"], capture_output=True)
                    
                    # 檢查並確保 Shadow 窗口存在
                    shadow_check = subprocess.run(["tmux", "list-windows", "-t", "autotrade"], capture_output=True, text=True)
                    if "Shadow" not in shadow_check.stdout:
                        subprocess.run(["tmux", "new-window", "-t", "autotrade", "-n", "Shadow"], capture_output=True)
                    
                    shadow_cmd = "cd ~/v14_autotrade && ./venv/bin/python3 v17_shadow_hub_realtime.py --config v17_shadow_config.json"
                    subprocess.run(["tmux", "send-keys", "-t", "autotrade:Shadow", "C-c"], capture_output=True)
                    time.sleep(1)
                    subprocess.run(["tmux", "send-keys", "-t", "autotrade:Shadow", shadow_cmd, "C-m"], capture_output=True)
                    resp = {
                        "status": "ok",
                        "action": "restart_all",
                        "message": "全部交易服務 (Gateway + 實盤 Hub + 影子策略) 已成功發送重啟指令！"
                    }

                elif action in ("reboot_vm", "reboot"):
                    # 重啟整台雲端主機 (sudo reboot)
                    def _reboot_later():
                        time.sleep(1.5)
                        subprocess.run(["sudo", "reboot"])
                    threading.Thread(target=_reboot_later, daemon=True).start()
                    resp = {
                        "status": "ok",
                        "action": "reboot_vm",
                        "message": "⚠️ 雲端主機正在重啟 (Rebooting VM)... 預計 1 至 2 分鐘後重新上線，所有守護進程與隧道將自動恢復！"
                    }

                else:
                    resp = {
                        "status": "error",
                        "message": f"未知的控制動作: {action}。可用動作: gateway, hub, all, reboot_vm"
                    }
            except Exception as e:
                resp = {"status": "error", "message": f"執行控制動作異常: {str(e)}"}

            self.send_response(200 if resp.get("status") == "ok" else 500)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/control":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length)
            
            action = "toggle"
            payload = {}
            try:
                payload = json.loads(post_data.decode("utf-8"))
                action = payload.get("action", "toggle")
            except Exception:
                pass

            # 驗證訪問 PIN 碼 (公網遠端防護)
            if not self.is_authorized(payload):
                self.send_response(401)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "error", "message": "未授權：請輸入正確的安全 PIN 碼以執行控制操作"}, ensure_ascii=False).encode("utf-8"))
                return

            state = get_control_state()
            if action == "pause":
                state["trading_enabled"] = False
                state["last_action"] = "pause"
            elif action == "resume" or action == "start":
                state["trading_enabled"] = True
                state["last_action"] = "start"
            elif action == "toggle":
                state["trading_enabled"] = not state.get("trading_enabled", True)
                state["last_action"] = "start" if state["trading_enabled"] else "pause"
            elif action == "flat":
                state["emergency_flat"] = True
                state["last_action"] = "flat"
            elif action == "pause_v43":
                state["trading_enabled_v43"] = False
                state["last_action"] = "pause_v43"
            elif action == "start_v43":
                state["trading_enabled_v43"] = True
                state["last_action"] = "start_v43"
            elif action == "flat_v43":
                state["emergency_flat_v43"] = True
                state["last_action"] = "flat_v43"
            elif action == "pause_v50":
                state["trading_enabled_v50"] = False
                state["last_action"] = "pause_v50"
            elif action == "start_v50":
                state["trading_enabled_v50"] = True
                state["last_action"] = "start_v50"
            elif action == "flat_v50":
                state["emergency_flat_v50"] = True
                state["last_action"] = "flat_v50"

            save_control_state(state)

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            resp = {
                "status": "ok",
                "trading_enabled": state.get("trading_enabled", True),
                "trading_enabled_v43": state.get("trading_enabled_v43", True),
                "trading_enabled_v50": state.get("trading_enabled_v50", True),
                "emergency_flat": state.get("emergency_flat", False),
                "last_action": state.get("last_action", "")
            }
            self.wfile.write(json.dumps(resp).encode("utf-8"))
            return

        if parsed.path == "/api/backtest/run":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(post_data.decode("utf-8"))
            except Exception:
                payload = {}

            try:
                try:
                    from backtest.backtest_engine import run_multi_strategy_backtest_api
                except ImportError:
                    from backtest_engine import run_multi_strategy_backtest_api
                resp = run_multi_strategy_backtest_api(payload)
                self.send_response(200)
            except Exception as e:
                resp = {"status": "error", "message": f"回測執行異常: {e}"}
                self.send_response(500)

            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/backtest/export-gdrive":
            try:
                try:
                    from backtest.backtest_engine import export_backtest_to_gdrive
                except ImportError:
                    from backtest_engine import export_backtest_to_gdrive
                resp = export_backtest_to_gdrive()
                self.send_response(200)
            except Exception as e:
                resp = {"status": "error", "message": f"報告匯出異常: {e}"}
                self.send_response(500)

            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/backtest/update-data":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(post_data.decode("utf-8"))
            except Exception:
                payload = {}

            try:
                try:
                    from backtest.ibkr_history_downloader import one_click_update_data
                except ImportError:
                    from ibkr_history_downloader import one_click_update_data
                sym = str(payload.get("symbol", "ES")).upper().strip()
                tf = str(payload.get("timeframe", "1h")).lower().strip()
                force_vm = bool(payload.get("force_vm", False))
                resp = one_click_update_data(symbol=sym, timeframe=tf, force_vm=force_vm)
                self.send_response(200)
            except Exception as e:
                resp = {"status": "error", "message": f"一鍵更新失敗: {e}"}
                self.send_response(500)

            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/backtest/ibkr-download":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(post_data.decode("utf-8"))
            except Exception:
                payload = {}

            try:
                try:
                    from backtest.ibkr_history_downloader import download_ibkr_history_to_csv, download_multi_chunks
                except ImportError:
                    from ibkr_history_downloader import download_ibkr_history_to_csv, download_multi_chunks
                port_val = payload.get("port")
                chunks = int(payload.get("chunks", 1))
                sym = str(payload.get("symbol", "MES")).upper().strip()
                tf = str(payload.get("timeframe", "1h")).lower().strip()
                dur = str(payload.get("duration", "1 Y")).strip()
                delay = float(payload.get("delay", 8.0))
                cont = bool(payload.get("continue_from_cache", False))

                if chunks > 1:
                    resp = download_multi_chunks(
                        symbol=sym,
                        timeframe=tf,
                        total_chunks=chunks,
                        chunk_duration=dur,
                        port=int(port_val) if port_val else None,
                        pacing_delay_sec=delay,
                        continue_from_cache=cont
                    )
                else:
                    resp = download_ibkr_history_to_csv(
                        symbol=sym,
                        timeframe=tf,
                        duration=dur,
                        port=int(port_val) if port_val else None
                    )
                self.send_response(200)
            except Exception as e:
                resp = {"status": "error", "message": f"IBKR 下載異常: {e}"}
                self.send_response(500)

            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path in ("/api/strategies/add", "/api/strategies/delete", "/api/strategies/restore"):
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(post_data.decode("utf-8"))
            except Exception:
                payload = {}

            try:
                from strategies.strategy_factory import (
                    add_custom_strategy,
                    delete_strategy,
                    restore_builtin_strategies,
                    list_strategies,
                    get_hidden_builtins,
                )
                extra: Dict[str, Any] = {}
                if parsed.path == "/api/strategies/add":
                    extra["added"] = add_custom_strategy(payload)
                elif parsed.path == "/api/strategies/delete":
                    extra["result"] = delete_strategy(payload.get("id", ""))
                elif parsed.path == "/api/strategies/restore":
                    extra["restored_count"] = restore_builtin_strategies()

                self._send_json(200, {
                    "status": "ok",
                    "strategies": list_strategies(),
                    "hidden_builtins": get_hidden_builtins(),
                    **extra,
                })
            except ValueError as ve:
                self._send_json(400, {"status": "error", "message": str(ve)})
            except Exception as e:
                self._send_json(500, {"status": "error", "message": f"策略管理異常: {e}"})
            return

        self.send_error(404, "Endpoint Not Found")

    def log_message(self, format, *args):
        # 避免洗版終端機日誌
        try:
            msg = format % args
            if any(k in msg for k in ("/api/control", "trade_status.json", "/api/incidents", "/api/reports")):
                return
        except Exception:
            pass
        super().log_message(format, *args)


def run_server(port=8080):
    server_address = ("0.0.0.0", port)
    server_cls = ThreadingHTTPServer if "ThreadingHTTPServer" in globals() else HTTPServer
    try:
        httpd = server_cls(server_address, ControlDashboardHandler)
    except OSError:
        fallback_port = 8088 if port != 8088 else 8080
        print(f"[Dashboard Server] 端口 {port} 被佔用，改用備用端口 http://0.0.0.0:{fallback_port}/")
        server_address = ("0.0.0.0", fallback_port)
        httpd = server_cls(server_address, ControlDashboardHandler)
        port = fallback_port

    lan_ip = get_lan_ip()
    print(f"[Dashboard Server] 正在監聽本機: http://localhost:{port}/")
    print(f"[Dashboard Server] 區域網電腦連線: http://{lan_ip}:{port}/dashboard.html")
    print(f"[Mobile Monitoring] 手機瀏覽器連線: http://{lan_ip}:{port}/mobile.html")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[Dashboard Server] 伺服器安全關閉")
        httpd.server_close()

if __name__ == "__main__":
    port = 8080
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass
    run_server(port)
