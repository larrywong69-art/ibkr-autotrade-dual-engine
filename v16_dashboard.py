#!/usr/bin/env python3
"""v16_dashboard.py — /api/dashboard builder for the V16 six-block monitor.

Reads ONLY files the hubs write (no invented data):
  V16 live hub : v16_0_dual_config.json (+ deploy overrides), v16_telemetry.json,
                 v16_connection_status.json, v16_leaderboard.json,
                 v16_0_dual_state.json, v16_0_dual_trades.csv
  Shadow hub   : shadow_leaderboard.json, shadow_state.json, shadow_all_trades.csv
  Legacy       : trade_status.json (FX rate only)

Every read is guarded: a missing file yields null/empty fields, never an
exception. Before the V16 cutover the V16 files do not exist yet and the
payload reports hub_live=false so the frontend can show a "not live yet"
state instead of crashing.
"""

import csv
import json
import math
import os
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - EST fallback
    ET = timezone(timedelta(hours=-5))

SPEC_BENCHMARK_MONTHLY_WR_PCT = 80.8
STALE_AFTER_S = 600
BREAK_HOUR_ET = 17


# ---------------------------------------------------------------- helpers
def _resolve(base_dir, filename):
    """Same lookup order as server._resolve_v14_file."""
    candidates = [
        os.path.join(base_dir, filename),
        os.path.join(os.path.expanduser("~"), "v14_autotrade", filename),
        os.path.join(base_dir, "v14_autotrade", filename),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return candidates[0]


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), True
    except Exception:
        return None, False


def _read_csv_rows(path):
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))
    except Exception:
        return []


def _parse_et(value):
    """Parse an ISO timestamp into an aware ET datetime; None on failure."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ET)
        return dt.astimezone(ET)
    except Exception:
        return None


def _et_now():
    return datetime.now(ET)


def _fmt_money(value, decimals=2):
    if value is None:
        return None
    try:
        return round(float(value), decimals)
    except Exception:
        return None


def _session_label(hours):
    """Format active ET hours like [22,23,0..8] as '22:00 – 08:59 ET'."""
    try:
        hs = sorted({int(h) for h in hours})
        if not hs:
            return ""
        if len(hs) == 24:
            return "00:00 – 23:59 ET"
        missing = [h for h in range(24) if h not in hs]
        start = (missing[-1] + 1) % 24
        end = (missing[0] - 1) % 24
        return "%02d:00 – %02d:59 ET" % (start, end)
    except Exception:
        return ""


def _front_contract(now_et, roll_days=5):
    """Derive the CME ES front month from the documented roll rule.

    Rule (matches the hub's _resolve_front): front = first quarterly expiry
    (third Friday of Mar/Jun/Sep/Dec) with last-trade date >= now + roll_days.
    DERIVED, not read from a hub file — the hub does not persist the resolved
    contract symbol anywhere. Callers must surface the derived flag.
    """
    months = {3: "H", 6: "M", 9: "U", 12: "Z"}
    cut = (now_et + timedelta(days=roll_days)).date()
    for year in (now_et.year, now_et.year + 1):
        for m in (3, 6, 9, 12):
            # third Friday of the month
            first = datetime(year, m, 1).date()
            # Friday == weekday 4; days to first Friday, then +14
            first_fri = first + timedelta(days=(4 - first.weekday()) % 7)
            expiry = first_fri + timedelta(days=14)
            if expiry >= cut:
                code = "%s%d" % (months[m], year % 10)
                roll_date = expiry - timedelta(days=roll_days)
                return {
                    "symbol_es": "ES" + code,
                    "symbol_mes": "MES" + code,
                    "expiry": expiry.isoformat(),
                    "roll_date": roll_date.isoformat(),
                    "roll_in_days": max(0, (roll_date - now_et.date()).days),
                    "derived": True,
                    "derived_rule": "third-Friday quarterly expiry, roll %d days before" % roll_days,
                }
    return {"symbol_es": None, "symbol_mes": None, "derived": True}


# ---------------------------------------------------------------- trades
def _norm_side(raw):
    s = str(raw or "").strip().upper()
    if s in ("1", "LONG", "BUY"):
        return 1, "LONG"
    if s in ("-1", "SHORT", "SELL"):
        return -1, "SHORT"
    try:
        v = int(float(raw))
        return (1, "LONG") if v > 0 else (-1, "SHORT")
    except Exception:
        return 0, ""


def load_v16_trades(base_dir):
    """Read v16_0_dual_trades.csv into normalized trade dicts (exit desc)."""
    path = _resolve(base_dir, "v16_0_dual_trades.csv")
    rows = _read_csv_rows(path)
    trades = []
    for r in rows:
        try:
            exit_dt = _parse_et(r.get("exit_time"))
            entry_dt = _parse_et(r.get("entry_time"))
            pnl = float(r.get("pnl_usd") or 0.0)
            lots = int(float(r.get("lots_mes_eq") or 0))
            r_dist = float(r.get("r_dist") or 0.0)
        except Exception:
            continue
        if exit_dt is None:
            continue
        side_n, side_s = _norm_side(r.get("side"))
        r_mult = None
        if r_dist > 0 and lots > 0:
            r_mult = round(pnl / (r_dist * lots * 5.0), 2)
        trades.append({
            "strategy": r.get("strategy") or "V16.0_DUAL_ENGINE_OFFICIAL",
            "engine": str(r.get("engine") or "").strip().upper() or "?",
            "rule": r.get("rule") or "",
            "side": side_s,
            "side_n": side_n,
            "entry_time": r.get("entry_time") or "",
            "exit_time": r.get("exit_time") or "",
            "entry_dt": entry_dt,
            "exit_dt": exit_dt,
            "lots_mes_eq": lots,
            "entry_px": _fmt_money(r.get("entry_px")),
            "exit_px": _fmt_money(r.get("exit_px")),
            "r_dist": r_dist,
            "pnl_usd": round(pnl, 2),
            "r_mult": r_mult,
            "reason": r.get("reason") or "",
            "equity_after": _fmt_money(r.get("equity_after")),
        })
    trades.sort(key=lambda t: t["exit_dt"], reverse=True)
    return trades


def _session_bucket(entry_dt):
    if entry_dt is None:
        return "OTHER"
    h = entry_dt.hour
    if h in (18, 19, 20, 21, 22, 23, 0, 1):
        return "ASIA_NIGHT"
    if 2 <= h <= 8:
        return "EU_LDN"
    return "OTHER"


def pnl_analytics(trades, init_equity):
    """Aggregate block-6 analytics from the V16 live trades CSV only."""
    n = len(trades)
    wins = [t for t in trades if t["pnl_usd"] > 0]
    losses = [t for t in trades if t["pnl_usd"] < 0]
    cum = round(sum(t["pnl_usd"] for t in trades), 2)
    init = float(init_equity or 30000.0)
    final_eq = None
    if trades:
        # equity_after of the most recent trade (trades are exit-desc)
        final_eq = trades[0].get("equity_after")
    if final_eq is None:
        final_eq = round(init + cum, 2)
    total_ret = round((final_eq / init - 1.0) * 100, 2) if init > 0 else 0.0

    # equity curve (chronological) + drawdown
    curve = []
    peak = init
    max_dd = 0.0
    eq = init
    for t in sorted(trades, key=lambda x: x["exit_dt"]):
        eq = round(eq + t["pnl_usd"], 2)
        peak = max(peak, eq)
        dd = round((peak - eq) / peak * 100, 2) if peak > 0 else 0.0
        max_dd = max(max_dd, dd)
        curve.append({
            "t": t["exit_time"],
            "total": eq,
            "a": None,
            "b": None,
            "dd_pct": dd,
        })
    # per-engine cumulative overlays
    run = {"A": init, "B": init}
    idx = {}
    for i, t in enumerate(sorted(trades, key=lambda x: x["exit_dt"])):
        run[t["engine"]] = round(run.get(t["engine"], init) + t["pnl_usd"], 2)
        idx[i] = dict(run)
    for i, pt in enumerate(curve):
        pt["a"] = idx.get(i, {}).get("A")
        pt["b"] = idx.get(i, {}).get("B")

    # CAGR / Calmar from the realised trade span. Annualising a span shorter
    # than 30 days produces absurd numbers (e.g. +1% in a day -> +3800%),
    # so live CAGR/Calmar are only reported once >= 30 days of live history
    # exist; before that the frontend shows the backtest benchmark instead.
    cagr = None
    calmar = None
    if n >= 2 and init > 0:
        span_days = (trades[0]["exit_dt"].date() - trades[-1]["exit_dt"].date()).days
        if span_days >= 30 and final_eq > 0:
            cagr = round(((final_eq / init) ** (365.0 / span_days) - 1.0) * 100, 2)
            if max_dd > 0:
                calmar = round((cagr / max_dd), 2)

    # monthly bars + monthly win rate
    months = {}
    for t in trades:
        m = t["exit_dt"].strftime("%Y-%m")
        months.setdefault(m, {"month": m, "pnl_usd": 0.0, "trades": 0, "wins": 0})
        months[m]["pnl_usd"] = round(months[m]["pnl_usd"] + t["pnl_usd"], 2)
        months[m]["trades"] += 1
        if t["pnl_usd"] > 0:
            months[m]["wins"] += 1
    monthly = []
    for m in sorted(months):
        d = months[m]
        d["wr_pct"] = round(d["wins"] / d["trades"] * 100, 2) if d["trades"] else 0.0
        monthly.append(d)
    win_months = sum(1 for d in monthly if d["pnl_usd"] > 0)
    monthly_wr = round(win_months / len(monthly) * 100, 2) if monthly else None

    avg_win = round(sum(t["pnl_usd"] for t in wins) / len(wins), 2) if wins else None
    avg_loss = round(sum(t["pnl_usd"] for t in losses) / len(losses), 2) if losses else None
    r_vals = [t["r_mult"] for t in trades if t["r_mult"] is not None]
    avg_r = round(sum(r_vals) / len(r_vals), 3) if r_vals else None
    gw = sum(t["pnl_usd"] for t in wins)
    gl = -sum(t["pnl_usd"] for t in losses)
    pf = round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0)

    def _attr(keyfn):
        out = {}
        for t in trades:
            k = keyfn(t)
            d = out.setdefault(k, {"trades": 0, "wins": 0, "pnl_usd": 0.0, "r_sum": 0.0, "r_n": 0})
            d["trades"] += 1
            d["pnl_usd"] = round(d["pnl_usd"] + t["pnl_usd"], 2)
            if t["pnl_usd"] > 0:
                d["wins"] += 1
            if t["r_mult"] is not None:
                d["r_sum"] += t["r_mult"]
                d["r_n"] += 1
        for d in out.values():
            d["wr_pct"] = round(d["wins"] / d["trades"] * 100, 2) if d["trades"] else 0.0
            d["avg_r"] = round(d["r_sum"] / d["r_n"], 3) if d["r_n"] else None
            del d["r_sum"], d["r_n"]
        return out

    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "cumulative_net_usd": cum,
        "final_equity_usd": final_eq,
        "init_equity_usd": init,
        "total_return_pct": total_ret,
        "cagr_pct": cagr,
        "calmar": calmar,
        "max_dd_pct": round(max_dd, 2),
        "monthly_win_rate_pct": monthly_wr,
        "monthly_win_rate_benchmark_pct": SPEC_BENCHMARK_MONTHLY_WR_PCT,
        "avg_win_usd": avg_win,
        "avg_loss_usd": avg_loss,
        "avg_r": avg_r,
        "profit_factor": pf,
        "equity_curve": curve,
        "monthly": monthly,
        "attribution": {
            "by_engine": _attr(lambda t: ("A" if t["engine"] == "A" else ("B" if t["engine"] == "B" else t["engine"]))),
            "by_session": _attr(lambda t: _session_bucket(t["entry_dt"])),
            "by_year": _attr(lambda t: t["exit_dt"].strftime("%Y")),
        },
    }


# ---------------------------------------------------------------- payload
def _pos_view(pos, e_cfg, price):
    """Enrich a _pos_detail dict with BE price / R multiple (derived)."""
    if not pos:
        return None
    try:
        tp_r = list(e_cfg.get("tp_r_levels") or [1.5, 3.0, 5.5])
        be_r = float(e_cfg.get("be_trigger_r") or 1.5)
        entry = float(pos["entry"])
        side = int(pos["side"])
        tp1 = float(pos.get("tp1") or 0.0)
        
        # Check if R distance is explicitly recorded in pos (e.g. V9.13)
        if pos.get("r") is not None and float(pos["r"]) > 0:
            r = float(pos["r"])
        elif tp1 > 0 and tp_r and float(tp_r[0]) > 0:
            r = abs(tp1 - entry) / float(tp_r[0])
        else:
            r = 0.0

        be_px = round(entry + side * be_r * r, 2) if r > 0 else None
        
        # Quantity calculation handling both ES/MES and remaining positions
        lots = int(pos.get("lots_mes_eq") or 0)
        if lots <= 0:
            es = int(pos.get("qty_es") or pos.get("rem_es") or pos.get("init_es") or 0)
            mes = int(pos.get("qty_mes") or pos.get("rem_mes") or pos.get("init_mes") or 0)
            lots = es * 10 + mes
        
        # Unrealized PnL calculation with live price fallback
        if pos.get("unreal_usd") is not None:
            unreal = float(pos["unreal_usd"])
        elif price is not None and entry > 0 and lots > 0:
            unreal = round((float(price) - entry) * side * lots * 5.0, 2)
        else:
            unreal = 0.0

        unreal_r = round(unreal / (r * lots * 5.0), 2) if (r > 0 and lots > 0) else None
    except Exception:
        be_px, r, lots, unreal_r, unreal = None, 0.0, 0, None, 0.0

    return {
        "rule": pos.get("rule"),
        "side": "LONG" if int(pos.get("side") or 0) > 0 else "SHORT",
        "side_n": int(pos.get("side") or 0),
        "entry": pos.get("entry"),
        "qty_es": pos.get("qty_es") or pos.get("rem_es") or (lots // 10),
        "qty_mes": pos.get("qty_mes") or pos.get("rem_mes") or (lots % 10),
        "lots_mes_eq": lots,
        "sl": pos.get("sl"),
        "be_px": be_px,
        "be_trigger_r": e_cfg.get("be_trigger_r") or 1.5,
        "tp1": pos.get("tp1"),
        "tp2": pos.get("tp2"),
        "tp3": pos.get("tp3"),
        "tp1_hit": bool(pos.get("tp1_hit")),
        "tp2_hit": bool(pos.get("tp2_hit")),
        "be_hit": bool(pos.get("be_hit")),
        "entry_time": pos.get("entry_time"),
        "time_stop_in_min": pos.get("time_stop_in_min"),
        "time_stop_hours": e_cfg.get("time_stop_hours") or 36.0,
        "unreal_usd": unreal,
        "unreal_r": unreal_r,
        "r_dist": round(r, 2) if r else None,
        "filled": bool(pos.get("filled", True)),
    }


def _load_active_config(base_dir, tele):
    """Dynamically determine and load the active strategy configuration.

    Prefers V9.13 Champion Hub config when running V9.13, falls back to V16
    or any available configuration file on the system.
    """
    strat = str((tele or {}).get("strategy") or "").upper()
    v913_cfg_path = _resolve(base_dir, "v9_13_hub_config.json")
    v16_cfg_path = _resolve(base_dir, "v16_0_dual_config.json")

    # Prefer V9.13 if indicated by telemetry or if only V9.13 config exists
    prefer_v913 = ("V9" in strat or "9.13" in strat) or (os.path.exists(v913_cfg_path) and not os.path.exists(v16_cfg_path))

    if prefer_v913:
        cfg, cfg_ok = _read_json(v913_cfg_path)
        deploy, _ = _read_json(_resolve(base_dir, "v9_13_hub_config.deploy.json"))
        source_name = "v9_13_hub_config.json"
        if not isinstance(cfg, dict):
            cfg, cfg_ok = _read_json(v16_cfg_path)
            deploy, _ = _read_json(_resolve(base_dir, "v16_0_dual_config.deploy.json"))
            source_name = "v16_0_dual_config.json"
    else:
        cfg, cfg_ok = _read_json(v16_cfg_path)
        deploy, _ = _read_json(_resolve(base_dir, "v16_0_dual_config.deploy.json"))
        source_name = "v16_0_dual_config.json"
        if not isinstance(cfg, dict):
            cfg, cfg_ok = _read_json(v913_cfg_path)
            deploy, _ = _read_json(_resolve(base_dir, "v9_13_hub_config.deploy.json"))
            source_name = "v9_13_hub_config.json"

    if not isinstance(cfg, dict):
        cfg = {}
    if not isinstance(deploy, dict):
        deploy = {}
    return cfg, deploy, cfg_ok, source_name


def _engine_v913_a_view(cfg, tele, state, now_et):
    """Build dynamic decision matrix for V9.13 Engine A: S1_16H_BOX_BOUNCE (Dual-Direction All-Session)."""
    ea = cfg.get("engine_a_s1box") or {}
    b1h = (tele or {}).get("bar_1h") or {}
    gates_data = (tele or {}).get("gates") or {}
    active_setups = (tele or {}).get("active_setups") or {}
    setup_a = active_setups.get("A") or (state or {}).get("active_setup_a")
    open_pos = ((tele or {}).get("open_positions") or {}).get("A") or (state or {}).get("pos_a")

    atr = float(b1h.get("atr") or 0.0)
    adx = float(b1h.get("adx") or 0.0)
    box16 = float(b1h.get("box16") or 0.0)
    bl16 = float(b1h.get("bl16") or 0.0)
    bh16 = float(b1h.get("bh16") or 0.0)
    is_asia = bool(b1h.get("is_asia", now_et.hour in {18, 19, 20, 21, 22, 23, 0, 1, 2}))
    is_golden = (now_et.hour > 9 or (now_et.hour == 9 and now_et.minute >= 30)) and now_et.hour < 16
    min_sl_pts = 7.0 if is_golden else 5.5

    skip_asia_short = bool(ea.get("skip_asia_short", False))
    adx_max = float(ea.get("adx_max") or 22.0)
    min_box_atr = float(ea.get("min_box_width_atr") or 2.5)
    edge_buf = float(ea.get("edge_buffer_atr", 0.10)) * atr if atr > 0 else 0.0

    gate_adx_ok = (adx <= adx_max) if adx > 0 else False
    gate_box_ok = (box16 >= min_box_atr * atr) if (atr > 0 and box16 > 0) else False
    short_allowed = (not skip_asia_short) or (not is_asia)

    session_gate_val = "24H 雙向多空全開 (未設亞盤禁空)" if not skip_asia_short else ("亞洲盤 (禁做空)" if is_asia else "歐美盤 (多空全開)")
    session_gate_label = "時段風控 (全時段開放做空)" if not skip_asia_short else "時段風控 (亞洲盤 18:00-02:00 禁做空)"

    gates = [
        {
            "name": "adx_regime",
            "label": "震盪 ADX 濾網 (≤ %.1f)" % adx_max,
            "ok": gate_adx_ok,
            "val": ("ADX %.2f" % adx) if adx > 0 else "計算中",
            "value": ("ADX %.2f" % adx) if adx > 0 else "計算中",
            "threshold": "≤ %.1f" % adx_max,
        },
        {
            "name": "box_width",
            "label": "箱體寬度 (≥ %.1f×ATR)" % min_box_atr,
            "ok": gate_box_ok,
            "val": ("%.2f pt (%.2f×ATR)" % (box16, (box16 / atr if atr > 0 else 0.0))) if box16 > 0 else "計算中",
            "value": ("%.2f pt (%.2f×ATR)" % (box16, (box16 / atr if atr > 0 else 0.0))) if box16 > 0 else "計算中",
            "threshold": ("≥ %.2f pt" % (min_box_atr * atr)) if atr > 0 else "≥ 2.5×ATR",
        },
        {
            "name": "session_asia",
            "label": session_gate_label,
            "ok": short_allowed,
            "val": session_gate_val,
            "value": session_gate_val,
            "threshold": "全時段允許做多與做空" if not skip_asia_short else "非亞洲盤允許做空",
        },
        {
            "name": "spread_sl",
            "label": "時段底線止損 (黃金 7.0pt / 平時 5.5pt)",
            "ok": True,
            "val": "黃金時段 7.0 pt" if is_golden else "離峰時段 5.5 pt",
            "value": "黃金時段 7.0 pt" if is_golden else "離峰時段 5.5 pt",
            "threshold": "≥ %.1f pt" % min_sl_pts,
        },
    ]

    status = "scanning"
    if gates_data.get("breaker_halted"):
        status = "breaker_halted"
    elif open_pos:
        status = "in_position"
    elif setup_a:
        status = "armed"
    elif gate_adx_ok and gate_box_ok:
        status = "active"
    else:
        status = "scanning"

    long_trigger = round(bl16 + edge_buf, 2) if bl16 > 0 else None
    short_trigger = round(bh16 - edge_buf, 2) if (bh16 > 0 and short_allowed) else None

    triggers = {
        "long_trigger_px": long_trigger,
        "short_trigger_px": short_trigger,
        "short_allowed": short_allowed,
        "box_low": round(bl16, 2) if bl16 > 0 else None,
        "box_high": round(bh16, 2) if bh16 > 0 else None,
        "box_width_pts": round(box16, 2) if box16 > 0 else None,
        "box_width_atr": round(box16 / atr, 2) if atr > 0 else None,
        "active_setup": setup_a,
        "pills": [
            {"label": "箱底做多", "value": ("≤ %.2f (觸底反彈)" % long_trigger) if long_trigger else "計算中", "color": "g"},
            {"label": "箱頂做空", "value": (("≥ %.2f (觸頂回落)" % short_trigger) if short_allowed else "亞盤禁空鎖定") if short_trigger else "計算中", "color": "r" if short_allowed else "n"},
            {"label": "箱體寬度", "value": ("%.2f pt (%.1f×ATR)" % (box16, box16 / atr if atr > 0 else 0)) if box16 > 0 else "—", "color": "s"},
            {"label": "時段權限", "value": "24H 全時段雙向" if not skip_asia_short else ("歐美多空全開" if not is_asia else "亞盤禁空"), "color": "g" if short_allowed else "a"},
        ]
    }

    return {
        "id": "engine_a_s1box",
        "engine": "A",
        "name": ea.get("name", "S1_16H_BOX_BOUNCE"),
        "label": "Engine A · S1 16H箱體反彈 (全時段雙向)",
        "tf": "1H 箱體 + 1M 觸碰",
        "signal_tf_minutes": ea.get("signal_tf_minutes", 60),
        "session_et": "24H 全時段雙向 (多空全開)" if not skip_asia_short else "24H 全天候 (亞盤禁空)",
        "active_hours_et": list(range(24)),
        "enabled": bool(ea.get("enabled", True)),
        "status": status,
        "gates": gates,
        "triggers": triggers,
        "tp_r_levels": ea.get("tp_r_levels") or [1.5, 3.0, 5.5],
        "be_trigger_r": 1.5,
        "be_offset_pts": 0.75,
        "min_sl_pts": min_sl_pts,
        "risk_pct": ea.get("risk_pct", 0.025),
        "time_stop_hours": ea.get("time_stop_hours", 36.0),
        "next_long_px": triggers["long_trigger_px"],
        "next_short_px": triggers["short_trigger_px"],
        "short_allowed": triggers["short_allowed"],
    }


def _engine_v913_b_view(cfg, tele, state, now_et):
    """Build dynamic decision matrix for V9.13 Engine B: S2_PANIC_AND_REVERSE (Dual-Direction All-Session)."""
    eb = cfg.get("engine_b_s2panic") or {}
    b1h = (tele or {}).get("bar_1h") or {}
    gates_data = (tele or {}).get("gates") or {}
    active_setups = (tele or {}).get("active_setups") or {}
    setup_b = active_setups.get("B") or (state or {}).get("active_setup_b")
    open_pos = ((tele or {}).get("open_positions") or {}).get("B") or (state or {}).get("pos_b")

    atr = float(b1h.get("atr") or 0.0)
    adx = float(b1h.get("adx") or 0.0)
    rsi2 = float(b1h.get("rsi2") or 50.0)
    cpos = float(b1h.get("cpos") or 0.5)
    bull_1d = bool(b1h.get("bull_1d_ema50", True))
    is_golden = (now_et.hour > 9 or (now_et.hour == 9 and now_et.minute >= 30)) and now_et.hour < 16
    min_sl_pts = 7.0 if is_golden else 5.5

    min_adx = float(eb.get("min_adx") or 15.0)
    rsi2_max_long = float(eb.get("rsi_oversold_long", eb.get("rsi2_max", 6.0)))
    rsi2_min_short = float(eb.get("rsi_overbought_short", 94.0))
    min_cpos_long = float(eb.get("cpos_long_min", eb.get("min_cpos", 0.55)))
    max_cpos_short = float(eb.get("cpos_short_max", 0.45))
    require_daily_bull = bool(eb.get("require_daily_bull", False))
    enable_reverse_short = bool(eb.get("enable_reverse_short", True))
    require_bear_for_short = bool(eb.get("require_daily_bear_for_short", False))

    gate_adx_ok = (adx >= min_adx) if adx > 0 else False
    gate_long_cond = (rsi2 <= rsi2_max_long) and (cpos >= min_cpos_long)
    gate_short_cond = (rsi2 >= rsi2_min_short) and (cpos <= max_cpos_short)

    short_allowed = enable_reverse_short and (not require_bear_for_short or not bull_1d)
    long_allowed = (not require_daily_bull or bull_1d)

    gates = [
        {
            "name": "adx_trend",
            "label": "動能強度 1H ADX (≥ %.1f)" % min_adx,
            "ok": gate_adx_ok,
            "val": ("ADX %.2f" % adx) if adx > 0 else "計算中",
            "value": ("ADX %.2f" % adx) if adx > 0 else "計算中",
            "threshold": "≥ %.1f" % min_adx,
        },
        {
            "name": "long_panic_setup",
            "label": "多頭超賣抄底 (1H RSI2 ≤ %.1f 且 CPOS ≥ %.2f)" % (rsi2_max_long, min_cpos_long),
            "ok": gate_long_cond,
            "val": "RSI2 %.2f · CPOS %.2f" % (rsi2, cpos),
            "value": "RSI2 %.2f · CPOS %.2f" % (rsi2, cpos),
            "threshold": "RSI2 ≤ %.1f & CPOS ≥ %.2f" % (rsi2_max_long, min_cpos_long),
        },
        {
            "name": "short_exhaust_setup",
            "label": "空頭衰竭放空 (1H RSI2 ≥ %.1f 且 CPOS ≤ %.2f)" % (rsi2_min_short, max_cpos_short),
            "ok": gate_short_cond,
            "val": "RSI2 %.2f · CPOS %.2f" % (rsi2, cpos),
            "value": "RSI2 %.2f · CPOS %.2f" % (rsi2, cpos),
            "threshold": "RSI2 ≥ %.1f & CPOS ≤ %.2f" % (rsi2_min_short, max_cpos_short),
        },
        {
            "name": "regime_support",
            "label": "大局背景與雙向支援 (Daily EMA50)",
            "ok": True,
            "val": ("多頭趨勢 (Close > EMA50 · 抄底: S2_PANIC_LONG)" if bull_1d else "空頭趨勢 (Close ≤ EMA50 · 抄底: S2_PANIC_REV_BEAR_LONG 逆勢抄底)") + (" · 放空: S2_PANIC_REV_SHORT" if short_allowed else " · 放空鎖定"),
            "value": ("多頭趨勢 (Close > EMA50 · 抄底: S2_PANIC_LONG)" if bull_1d else "空頭趨勢 (Close ≤ EMA50 · 抄底: S2_PANIC_REV_BEAR_LONG 逆勢抄底)") + (" · 放空: S2_PANIC_REV_SHORT" if short_allowed else " · 放空鎖定"),
            "threshold": "全時段雙向支援",
        },
        {
            "name": "spread_sl",
            "label": "時段底線止損 (黃金 7.0pt / 平時 5.5pt)",
            "ok": True,
            "val": "黃金時段 7.0 pt" if is_golden else "離峰時段 5.5 pt",
            "value": "黃金時段 7.0 pt" if is_golden else "離峰時段 5.5 pt",
            "threshold": "≥ %.1f pt" % min_sl_pts,
        },
    ]

    status = "scanning"
    if gates_data.get("breaker_halted"):
        status = "breaker_halted"
    elif open_pos:
        status = "in_position"
    elif setup_b:
        status = "armed"
    elif gate_adx_ok and (gate_long_cond or gate_short_cond):
        status = "active"
    else:
        status = "scanning"

    triggers = {
        "mode": "DUAL_DIRECTION_ALL_SESSION",
        "active_setup": setup_b,
        "pills": [
            {"label": "做多抄底門檻", "value": "RSI(2) ≤ %.1f + CPOS ≥ %.2f (長下影收陽)" % (rsi2_max_long, min_cpos_long), "color": "g"},
            {"label": "做空放空門檻", "value": "RSI(2) ≥ %.1f + CPOS ≤ %.2f (長上影收陰)" % (rsi2_min_short, max_cpos_short), "color": "r" if short_allowed else "n"},
            {"label": "動能強度濾網", "value": "1H ADX ≥ %.1f" % min_adx, "color": "s"},
            {"label": "交易時段", "value": "24H 全時段雙向 (多空全開)", "color": "g"},
        ]
    }

    return {
        "id": "engine_b_s2panic",
        "engine": "B",
        "name": eb.get("name", "S2_PANIC_AND_REVERSE"),
        "label": "Engine B · S2 恐慌抄底與超買放空 (全時段雙向)",
        "tf": "1H 恐慌/衰竭反轉 + 1M 進場",
        "signal_tf_minutes": eb.get("signal_tf_minutes", 60),
        "session_et": "24H 全時段雙向 (多空全開)",
        "active_hours_et": list(range(24)),
        "enabled": bool(eb.get("enabled", True)),
        "status": status,
        "gates": gates,
        "triggers": triggers,
        "tp_r_levels": eb.get("tp_r_levels") or [1.5, 3.0, 5.5],
        "be_trigger_r": 1.5,
        "be_offset_pts": 0.75,
        "min_sl_pts": min_sl_pts,
        "risk_pct": eb.get("risk_pct", 0.025),
        "time_stop_hours": eb.get("time_stop_hours", 36.0),
        "short_allowed": short_allowed,
    }


def _engine_a_view(cfg, tele, now_et):
    ea = cfg.get("engine_a_v1525") or {}
    f5 = (tele or {}).get("f5") or {}
    diag = (tele or {}).get("diag") or {}
    gates = (tele or {}).get("gates") or {}
    view = {
        "id": "engine_a_v1525",
        "label": "Engine A · V15.25 短線均值回歸",
        "name": ea.get("name"),
        "tf": "5M",
        "signal_tf_minutes": ea.get("signal_tf_minutes"),
        "session_et": _session_label(ea.get("active_hours_et") or []),
        "active_hours_et": ea.get("active_hours_et") or [],
        "enabled": bool(ea.get("enabled", True)),
        "tp_r_levels": ea.get("tp_r_levels") or [],
        "be_trigger_r": ea.get("be_trigger_r"),
        "be_offset_pts": ea.get("be_offset_pts"),
        "min_sl_pts": ea.get("min_sl_pts"),
        "max_bar_atr": ea.get("max_bar_atr"),
        "adx_min": ea.get("adx_min"),
        "adx_max": ea.get("adx_max"),
        "ac_max": ea.get("ac_max"),
        "ema20_ext_atr": ea.get("ema20_ext_atr"),
        "risk_pct": ea.get("risk_pct"),
        "time_stop_hours": ea.get("time_stop_hours"),
        "status": "unknown",
        "gates": [],
        "next_long_px": None,
        "next_short_px": None,
        "short_allowed": None,
        "cool_long_min": None,
        "cool_short_min": None,
    }
    if f5:
        hr = f5.get("hr")
        view["status"] = "active" if hr in set(ea.get("active_hours_et") or []) else "dormant"
        # Enrich each gate with its live value (frontend shows label + value + ok).
        try:
            atr_v = float(f5.get("atr") or 0.0)
            adx_v = float(f5.get("adx") or 0.0)
            bar_atr_v = float(f5.get("bar_atr") or 0.0)
            ac_v = float(f5.get("ac") or 0.0)
            ema20_v = float(f5.get("ema20") or 0.0)
            dist_atr = None
            if atr_v > 0:
                px = tele.get("price")
                if px is not None:
                    dist_atr = round((float(px) - ema20_v) / atr_v, 2)
        except Exception:
            atr_v = adx_v = bar_atr_v = ac_v = 0.0
            dist_atr = None
        for label, ok in (diag.get("engine_a_gates") or []):
            val = ""
            if "活躍時段" in label:
                val = "ET %02d:00" % (hr if isinstance(hr, int) else 0)
            elif "單根" in label:
                val = "%.2f×ATR" % bar_atr_v
            elif "ADX" in label:
                val = "%.2f" % adx_v
            elif "自相關" in label:
                val = "%.3f" % ac_v
            elif "EMA20" in label:
                val = ("%.2f×ATR" % dist_atr) if dist_atr is not None else ""
            elif "ATR" in label:
                val = "%.2f pt" % atr_v
            view["gates"].append({"label": label, "ok": bool(ok), "value": val})
        try:
            ema20 = float(f5["ema20"])
            atr = float(f5["atr"])
            ext = float(ea.get("ema20_ext_atr") or 1.8)
            view["next_long_px"] = round(ema20 - ext * atr, 2)
            view["next_short_px"] = round(ema20 + ext * atr, 2)
            # short filter uses the live price (telemetry f5 has no close field)
            px = tele.get("price")
            if px is None:
                px = f5.get("c")
            ema50 = float(f5["ema50"])
            ema200 = float(f5["ema200"])
            view["short_allowed"] = not ((float(px) > ema200) and (ema50 > ema200))
        except Exception:
            pass
        for key, out in (("cool_long_until", "cool_long_min"), ("cool_short_until", "cool_short_min")):
            raw = gates.get(key)
            dt = _parse_et(raw) if raw else None
            if dt and dt > now_et:
                view[out] = max(0, int((dt - now_et).total_seconds() // 60))
    if gates.get("breaker_halted"):
        view["status"] = "breaker_halted"

    view["triggers"] = {
        "long_trigger_px": view.get("next_long_px"),
        "short_trigger_px": view.get("next_short_px"),
        "short_allowed": view.get("short_allowed"),
        "pills": [
            {"label": "做多觸發", "value": ("≤ %.2f" % view["next_long_px"]) if view.get("next_long_px") else "—", "color": "g"},
            {"label": "做空觸發", "value": (("≥ %.2f" % view["next_short_px"]) if view.get("short_allowed") else "做空鎖定") if view.get("next_short_px") else "—", "color": "r" if view.get("short_allowed") else "n"},
            {"label": "做空權限", "value": "允許做空" if view.get("short_allowed") else "做空鎖定（只做多）", "color": "g" if view.get("short_allowed") else "r"},
        ]
    }
    return view


def _engine_b_view(cfg, tele, state, equity, throttle, now_et):
    eb = cfg.get("engine_b_pa1h") or {}
    diag = (tele or {}).get("diag") or {}
    b = diag.get("engine_b") or {}
    setup_state = (state or {}).get("active_setup_b") or {}
    status = b.get("status") or ("armed" if setup_state else "scanning")
    view = {
        "id": "engine_b_pa1h",
        "label": "Engine B · R1_FIB618 趨勢回調",
        "name": eb.get("name"),
        "tf": "1H 訊號 + 1M 掛單",
        "signal_tf_minutes": eb.get("signal_tf_minutes"),
        "session_et": _session_label(eb.get("active_hours_et") or []),
        "active_hours_et": eb.get("active_hours_et") or [],
        "enabled": bool(eb.get("enabled", True)),
        "tp_r_levels": eb.get("tp_r_levels") or [],
        "be_trigger_r": eb.get("be_trigger_r"),
        "be_offset_pts": eb.get("be_offset_pts"),
        "min_sl_pts": eb.get("min_sl_pts"),
        "max_sl_atr_mult": eb.get("max_sl_atr_mult"),
        "fib_entry_level": eb.get("fib_entry_level"),
        "ret_min": eb.get("ret_min"),
        "ret_max": eb.get("ret_max"),
        "min_impulse_atr": eb.get("min_impulse_atr"),
        "vel_ratio": eb.get("vel_ratio"),
        "pivot_lr": eb.get("pivot_lr"),
        "setup_ttl_minutes": eb.get("setup_ttl_minutes"),
        "risk_pct": eb.get("risk_pct"),
        "time_stop_hours": eb.get("time_stop_hours"),
        "status": status,
        "pivot_high": b.get("pivot_high"),
        "pivot_low": b.get("pivot_low"),
        "prev_1h_low": b.get("prev_1h_low"),
        "prev_1h_high": b.get("prev_1h_high"),
        "break_1h_ok": b.get("break_1h_ok"),
        "swing_pts": b.get("swing_pts"),
        "retracement_pct": b.get("retracement_pct"),
        "vel_ratio_live": b.get("vel_ratio_live"),
        "extreme": b.get("extreme"),
        "edge": b.get("edge"),
        "sl_ref": b.get("sl_ref"),
        "dir": b.get("dir"),
        "ttl_min": b.get("ttl_min"),
        "est_lots_mes_eq": None,
        "est_es": None,
        "est_mes": None,
        "est_r_dist": None,
        "gates": [],
        "triggers": {},
    }
    if status == "armed" and view["edge"] is not None and view["sl_ref"] is not None:
        try:
            edge = float(view["edge"])
            sl_ref = float(view["sl_ref"])
            r_dist = max(float(eb.get("min_sl_pts") or 4.5), abs(edge - sl_ref))
            atr_1h = setup_state.get("atr_1h")
            ok = True
            if atr_1h:
                ok = r_dist <= float(eb.get("max_sl_atr_mult") or 6.0) * float(atr_1h)
            if ok and equity:
                lots = int(float(equity) * float(eb.get("risk_pct") or 0.025) * float(throttle or 1.0) / (r_dist * 5.0))
                lots = max(0, min(int((cfg.get("portfolio_risk") or {}).get("max_mes_equiv_lots_per_engine") or 60), lots))
                view["est_r_dist"] = round(r_dist, 2)
                view["est_lots_mes_eq"] = lots
                view["est_es"] = lots // 10
                view["est_mes"] = lots % 10
        except Exception:
            pass

    # Populate fallback gates and triggers for schema compliance
    piv_str = ("高 %.2f / 低 %.2f" % (view["pivot_high"], view["pivot_low"])) if (view["pivot_high"] and view["pivot_low"]) else "掃描中"
    brk_ok = bool(view.get("break_1h_ok"))
    brk_str = "已破前 1H 極值 ✓" if brk_ok else "等待 1H 轉折破位"
    ret_pct = view.get("retracement_pct")
    ret_ok = bool(ret_pct is not None and 50.0 <= ret_pct <= 72.0)
    ret_str = ("%.1f%%" % ret_pct) if ret_pct is not None else "待觸發 (50%-72%)"

    view["gates"] = [
        {"name": "pivot", "label": "最近因果樞軸 (L=3, R=3)", "ok": view["pivot_high"] is not None, "val": piv_str, "value": piv_str},
        {"name": "break_1h", "label": "1H 轉折破位啟用 5M 確認", "ok": brk_ok, "val": brk_str, "value": brk_str},
        {"name": "retracement", "label": "浪幅回調比例 (50% – 72%)", "ok": ret_ok, "val": ret_str, "value": ret_str},
    ]
    view["triggers"] = {
        "edge": view.get("edge"),
        "sl_ref": view.get("sl_ref"),
        "pills": [
            {"label": "樞軸狀態", "value": piv_str, "color": "s"},
            {"label": "回調比例", "value": ret_str, "color": "a" if ret_ok else "n"},
        ]
    }
    return view


def build_dashboard_payload(base_dir, query=None, merged=None):
    """Build the single /api/dashboard payload from hub files in base_dir."""
    query = query or {}
    now_et = _et_now()
    tele, tele_ok = _read_json(_resolve(base_dir, "v16_telemetry.json"))
    if not isinstance(tele, dict):
        tele = {}

    cfg, deploy, cfg_ok, config_source = _load_active_config(base_dir, tele)
    conn, _ = _read_json(_resolve(base_dir, "v16_connection_status.json"))
    if not isinstance(conn, dict):
        conn = {}
    state, _ = _read_json(_resolve(base_dir, "v16_0_dual_state.json"))
    if not isinstance(state, dict):
        state = {}
    lb, _ = _read_json(_resolve(base_dir, "v16_leaderboard.json"))
    if isinstance(lb, dict):
        lb = [lb]
    elif not isinstance(lb, list):
        lb = []
    shadow_lb, _ = _read_json(_resolve(base_dir, "shadow_leaderboard.json"))
    if isinstance(shadow_lb, dict):
        if "leaderboard" in shadow_lb and isinstance(shadow_lb["leaderboard"], list):
            shadow_lb = shadow_lb["leaderboard"]
        elif "shadows" in shadow_lb and isinstance(shadow_lb["shadows"], list):
            shadow_lb = shadow_lb["shadows"]
        else:
            shadow_lb = [shadow_lb]
    elif not isinstance(shadow_lb, list):
        shadow_lb = []
    shadow_state, _ = _read_json(_resolve(base_dir, "shadow_state.json"))
    if not isinstance(shadow_state, dict):
        shadow_state = {}
    shadow_trades = _read_csv_rows(_resolve(base_dir, "shadow_all_trades.csv"))
    trades = load_v16_trades(base_dir)

    files_present = {
        "config": cfg_ok,
        "telemetry": tele_ok,
        "connection_status": bool(conn),
        "state": bool(state),
        "leaderboard": bool(lb),
        "shadow_leaderboard": bool(shadow_lb),
        "trades_csv": os.path.exists(_resolve(base_dir, "v16_0_dual_trades.csv")),
    }
    hub_live = tele_ok and bool(tele.get("bar_5m") or tele.get("bar_1m") or tele.get("price"))

    # ---- connection / staleness
    # data_age_s measures the telemetry FILE's freshness (updated_at_et,
    # wall-clock write time) — 0-60s when the hub writes every 1M bar.
    # Fall back to the 5M bar time for older telemetry files.
    bar_5m_dt = _parse_et((tele.get("bar_5m") or (conn.get("data_feed") or {}).get("last_5m_bar_et")))
    upd_dt = _parse_et(tele.get("updated_at_et"))
    data_age_s = None
    if upd_dt:
        data_age_s = max(0, int((now_et - upd_dt).total_seconds()))
    elif bar_5m_dt:
        data_age_s = max(0, int((now_et - bar_5m_dt).total_seconds()))
    stale = bool(hub_live and data_age_s is not None and data_age_s > STALE_AFTER_S and now_et.hour != BREAK_HOUR_ET)
    # 1M last-update: the hub now timestamps the 1M close (tele bar_1m);
    # fall back to flooring the 5M bar time for older telemetry files.
    # 1H is still derived from the 5M bar.
    last_1m_et = last_1h_et = None
    bar_1m_dt = _parse_et(tele.get("bar_1m"))
    if bar_1m_dt:
        last_1m_et = bar_1m_dt.replace(second=0, microsecond=0).isoformat()
    elif bar_5m_dt:
        last_1m_et = bar_5m_dt.replace(second=0, microsecond=0).isoformat()
    if bar_5m_dt:
        last_1h_et = bar_5m_dt.replace(minute=0, second=0, microsecond=0).isoformat()
    gw = conn.get("gateway")
    if not isinstance(gw, dict):
        is_conn = bool(conn.get("connected"))
        gw = {
            "host": conn.get("host", "127.0.0.1"),
            "port": conn.get("port", (deploy.get("ibkr") or {}).get("port", 4004)),
            "connected": is_conn,
            "connected_since_et": conn.get("connected_since"),
            "last_disconnect_at_et": conn.get("last_disconnect_at"),
            "disconnect_count": conn.get("disconnect_count", 0),
            "last_error": conn.get("last_error"),
        }
        acct_conn = {
            "connected": is_conn,
            "account_id": conn.get("account_id") or (deploy.get("ibkr") or {}).get("account_id") or "",
            "equity_usd": conn.get("last_equity_usd"),
        }
    else:
        acct_conn = conn.get("paper_account") or {}
    price = tele.get("price")
    front = _front_contract(now_et, roll_days=int((cfg.get("ibkr") or {}).get("roll_days_before_expiry") or 5))

    # ---- account (live values only; available funds / margin are NOT
    # published by the hub, so they are null instead of frozen figures)
    live = tele.get("live") or {}
    gates = tele.get("gates") or {}
    equity = live.get("equity")
    if equity is None:
        equity = tele.get("equity")
    if equity is None:
        equity = acct_conn.get("equity_usd")
    peak = state.get("peak_equity")
    if peak is None and equity is not None:
        peak = equity
    dd_pct = gates.get("dd_pct")
    if dd_pct is None and peak and equity:
        dd_pct = round((float(peak) - float(equity)) / float(peak) * 100, 2) if float(peak) > 0 else 0.0
    throttle = gates.get("throttle")
    today_str = now_et.strftime("%Y-%m-%d")
    today_real = round(sum(t["pnl_usd"] for t in trades if t["exit_dt"].strftime("%Y-%m-%d") == today_str), 2)
    unreal = 0.0
    for pos in (live.get("pos_a"), live.get("pos_b")):
        if isinstance(pos, dict):
            try:
                unreal += float(pos.get("unreal_usd") or 0.0)
            except Exception:
                pass
    unreal = round(unreal, 2)
    fx = 7.78
    try:
        ts, _ok = _read_json(_resolve(base_dir, "trade_status.json"))
        if isinstance(ts, dict) and ts.get("fx_rate_usd_hkd"):
            fx = float(ts["fx_rate_usd_hkd"])
    except Exception:
        pass

    pr = cfg.get("portfolio_risk") or {}
    breaker_pct = deploy.get("daily_loss_breaker_pct", pr.get("daily_loss_breaker_pct"))
    init_eq = state.get("init_equity") or (cfg.get("verified_1m_metrics") or {}).get("initial_equity_usd") or 30000.0
    analytics = pnl_analytics(trades, init_eq)

    # ---- positions & active strategy detection
    ea = cfg.get("engine_a_s1box") or cfg.get("engine_a_v1525") or {}
    eb = cfg.get("engine_b_s2panic") or cfg.get("engine_b_pa1h") or {}
    is_v913 = ("engine_a_s1box" in cfg or "engine_b_s2panic" in cfg or "V9" in cfg.get("strategy_name", "") or "9.13" in cfg.get("strategy_name", "") or "V9" in tele.get("strategy", ""))

    open_pos_dict = tele.get("open_positions") or {}
    pos_a_raw = open_pos_dict.get("A") or live.get("pos_a") or state.get("pos_a")
    pos_b_raw = open_pos_dict.get("B") or live.get("pos_b") or state.get("pos_b")

    positions = []
    for pos_raw, e_cfg, eng in ((pos_a_raw, ea, "A"), (pos_b_raw, eb, "B")):
        pv = _pos_view(pos_raw, e_cfg, price)
        if pv:
            pv["engine"] = eng
            positions.append(pv)

    # ---- shadows (mode == SHADOW only; the live row comes from v16 lb)
    month_str = now_et.strftime("%Y-%m")
    monthly_by_strat = {}
    recent_by_strat = {}
    for r in shadow_trades:
        try:
            strat = r.get("strategy") or ""
            exit_dt = _parse_et(r.get("exit_time"))
            if exit_dt is None:
                continue
            pnl = float(r.get("pnl_usd") or 0.0)
            if exit_dt.strftime("%Y-%m") == month_str:
                monthly_by_strat[strat] = round(monthly_by_strat.get(strat, 0.0) + pnl, 2)
            recent_by_strat.setdefault(strat, []).append({
                "entry_time": r.get("entry_time") or "",
                "exit_time": r.get("exit_time") or "",
                "sub": r.get("sub") or "",
                "side": r.get("side") or "",
                "lots_mes_eq": r.get("lots_mes_eq"),
                "entry_px": r.get("entry_px"),
                "exit_px": r.get("exit_px"),
                "pnl_usd": round(pnl, 2),
                "reason": r.get("reason") or "",
            })
        except Exception:
            continue
    for strat in recent_by_strat:
        recent_by_strat[strat].sort(key=lambda x: x["exit_time"], reverse=True)
        recent_by_strat[strat] = recent_by_strat[strat][:5]
    shadows = []
    for row in shadow_lb:
        if not isinstance(row, dict) or row.get("mode") not in ("SHADOW", None, ""):
            continue
        name = row.get("strategy") or ""
        st = shadow_state.get(name) or {}
        init = row.get("init_equity") if row.get("init_equity") is not None else st.get("init_eq")
        mdd = row.get("max_dd_pct") if row.get("max_dd_pct") is not None else row.get("mdd_pct")
        wr = row.get("win_rate_pct") if row.get("win_rate_pct") is not None else row.get("wr_pct")
        pf = row.get("profit_factor") if row.get("profit_factor") is not None else row.get("pf")
        shadows.append({
            "strategy": name,
            "name": row.get("name") or name,
            "rank": row.get("rank"),
            "mode": "SHADOW",
            "equity": row.get("equity"),
            "init_equity": init,
            "init_equity_source": "shadow_state" if st.get("init_eq") is not None else ("leaderboard" if row.get("init_equity") is not None else "unknown"),
            "total_ret_pct": row.get("total_ret_pct"),
            "daily_pnl": row.get("daily_pnl", 0.0),
            "monthly_pnl": monthly_by_strat.get(name, 0.0),
            "mdd_pct": mdd,
            "trades": row.get("trades"),
            "wr_pct": wr,
            "pf": pf,
            "open_pos": row.get("open_pos") or "FLAT",
            "last_5m_ts": row.get("last_5m_ts") or row.get("updated_at"),
            "recent": recent_by_strat.get(name, []),
            "recent_trades": recent_by_strat.get(name, []),
        })

    live_row = lb[0] if lb else None

    # ---- trades: filter + paginate
    f_engine = str((query.get("engine") or ["all"])[0] if isinstance(query.get("engine"), list) else (query.get("engine") or "all")).upper()
    f_dir = str((query.get("direction") or ["all"])[0] if isinstance(query.get("direction"), list) else (query.get("direction") or "all")).upper()
    f_res = str((query.get("result") or ["all"])[0] if isinstance(query.get("result"), list) else (query.get("result") or "all")).lower()
    try:
        page = max(1, int((query.get("page") or ["1"])[0] if isinstance(query.get("page"), list) else (query.get("page") or 1)))
    except Exception:
        page = 1
    try:
        per_page = int((query.get("per_page") or ["15"])[0] if isinstance(query.get("per_page"), list) else (query.get("per_page") or 15))
    except Exception:
        per_page = 15
    per_page = max(1, min(50, per_page))
    filtered = trades
    if f_engine in ("A", "B"):
        filtered = [t for t in filtered if t["engine"] == f_engine]
    if f_dir in ("LONG", "SHORT"):
        filtered = [t for t in filtered if t["side"] == f_dir]
    if f_res == "win":
        filtered = [t for t in filtered if t["pnl_usd"] > 0]
    elif f_res == "loss":
        filtered = [t for t in filtered if t["pnl_usd"] < 0]
    total = len(filtered)
    pages = max(1, math.ceil(total / per_page))
    page = min(page, pages)
    rows = filtered[(page - 1) * per_page:page * per_page]
    pub_rows = [{
        "entry_time": t["entry_time"], "exit_time": t["exit_time"],
        "engine": t["engine"], "rule": t["rule"], "side": t["side"],
        "lots_mes_eq": t["lots_mes_eq"], "entry_px": t["entry_px"],
        "exit_px": t["exit_px"], "r_dist": t["r_dist"],
        "pnl_usd": t["pnl_usd"], "r_mult": t["r_mult"], "reason": t["reason"],
    } for t in rows]

    if is_v913:
        engines = [
            _engine_v913_a_view(cfg, tele, state, now_et),
            _engine_v913_b_view(cfg, tele, state, now_et),
        ]
    else:
        engines = [
            _engine_a_view(cfg, tele, now_et),
            _engine_b_view(cfg, tele, state, equity, throttle, now_et),
        ]

    return {
        "meta": {
            "strategy_name": cfg.get("strategy_name") or tele.get("strategy") or "V9.13_CHAMPION_DUAL_LIVE",
            "version": cfg.get("version") or tele.get("version") or "",
            "config_source": config_source,
            "daily_loss_breaker_pct": breaker_pct,
            "hub_live": hub_live,
            "generated_at_et": now_et.isoformat(),
            "data_age_s": data_age_s,
            "stale": stale,
            "files_present": files_present,
        },
        "connection": {
            "gateway": {
                "host": gw.get("host", "127.0.0.1"),
                "port": gw.get("port", (deploy.get("ibkr") or {}).get("port", 4004)),
                "connected": bool(gw.get("connected")),
                "connected_since_et": gw.get("connected_since_et"),
                "last_disconnect_at_et": gw.get("last_disconnect_at_et"),
                "disconnect_count": gw.get("disconnect_count", 0),
                "last_error": gw.get("last_error"),
            },
            "account_connected": bool(acct_conn.get("connected")),
            "account_id": acct_conn.get("account_id") or (deploy.get("ibkr") or {}).get("account_id") or "",
            "client_id": (deploy.get("ibkr") or {}).get("client_id"),
            "data_feed": {
                "last_5m_bar_et": (tele.get("bar_5m") or (conn.get("data_feed") or {}).get("last_5m_bar_et")),
                "last_1m_bar_et": last_1m_et,
                "last_1h_bar_et": last_1h_et,
            },
            "front_contract": front,
        },
        "account": {
            "equity_usd": equity,
            "available_funds_usd": None,
            "margin_usd": None,
            "peak_equity_usd": peak,
            "dd_pct": dd_pct,
            "throttle": throttle,
            "throttle_label": ("正常 1.00x" if throttle in (1.0, 1) else ("降檔 0.50x @8%" if throttle == 0.5 else ("降檔 0.25x @12%" if throttle == 0.25 else str(throttle)))),
            "today_realized_usd": today_real,
            "today_realized_hkd": round(today_real * fx, 2),
            "unrealized_usd": unreal,
            "risk_pct": (ea.get("risk_pct") if ea.get("risk_pct") == eb.get("risk_pct") else None) or ea.get("risk_pct"),
            "max_mes_equiv_lots": pr.get("max_mes_equiv_lots_per_engine"),
            "fx_rate_usd_hkd": fx,
            "breaker_halted": bool(gates.get("breaker_halted")),
            "daily_pnl_mtm_usd": (live_row or {}).get("daily_pnl"),
        },
        "engines": engines,
        "positions": positions,
        "price": price,
        "live_row": live_row,
        "shadows": shadows,
        "trades": {
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": pages,
            "filters": {"engine": f_engine, "direction": f_dir, "result": f_res},
            "filter_counts": {
                "by_engine": {"A": sum(1 for t in trades if t["engine"] == "A"), "B": sum(1 for t in trades if t["engine"] == "B")},
                "by_result": {"win": sum(1 for t in trades if t["pnl_usd"] > 0), "loss": sum(1 for t in trades if t["pnl_usd"] < 0)},
            },
            "rows": pub_rows,
        },
        "pnl": analytics,
        "benchmark": cfg.get("verified_1m_metrics") or {},
        "merged": merged,
    }
