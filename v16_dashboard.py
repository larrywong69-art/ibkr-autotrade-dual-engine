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
        tp_r = list(e_cfg.get("tp_r_levels") or [])
        be_r = float(e_cfg.get("be_trigger_r") or 0.0)
        entry = float(pos["entry"])
        side = int(pos["side"])
        tp1 = float(pos["tp1"])
        r = abs(tp1 - entry) / float(tp_r[0]) if tp_r and float(tp_r[0]) else 0.0
        be_px = round(entry + side * be_r * r, 2) if r > 0 else None
        lots = int(pos.get("qty_es") or 0) * 10 + int(pos.get("qty_mes") or 0)
        unreal = float(pos.get("unreal_usd") or 0.0)
        unreal_r = round(unreal / (r * lots * 5.0), 2) if r > 0 and lots > 0 else None
    except Exception:
        be_px, r, lots, unreal_r = None, 0.0, 0, None
    return {
        "rule": pos.get("rule"),
        "side": "LONG" if int(pos.get("side") or 0) > 0 else "SHORT",
        "side_n": int(pos.get("side") or 0),
        "entry": pos.get("entry"),
        "qty_es": pos.get("qty_es"),
        "qty_mes": pos.get("qty_mes"),
        "lots_mes_eq": lots,
        "sl": pos.get("sl"),
        "be_px": be_px,
        "be_trigger_r": e_cfg.get("be_trigger_r"),
        "tp1": pos.get("tp1"),
        "tp2": pos.get("tp2"),
        "tp3": pos.get("tp3"),
        "tp1_hit": bool(pos.get("tp1_hit")),
        "tp2_hit": bool(pos.get("tp2_hit")),
        "be_hit": bool(pos.get("be_hit")),
        "entry_time": pos.get("entry_time"),
        "time_stop_in_min": pos.get("time_stop_in_min"),
        "time_stop_hours": e_cfg.get("time_stop_hours"),
        "unreal_usd": pos.get("unreal_usd"),
        "unreal_r": unreal_r,
        "r_dist": round(r, 2) if r else None,
        "filled": bool(pos.get("filled")),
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
        # The hub does NOT persist 1H pivot prices, retracement % or the
        # impulse/pullback velocity ratio anywhere (telemetry carries only the
        # armed edge/SL/TTL). These fields are therefore honestly null; the
        # frontend shows them as unavailable instead of inventing values.
        "pivot_high": None,
        "pivot_low": None,
        "swing_pts": None,
        "retracement_pct": None,
        "vel_ratio_live": None,
        "edge": b.get("edge"),
        "sl_ref": b.get("sl_ref"),
        "dir": b.get("dir"),
        "ttl_min": b.get("ttl_min"),
        "est_lots_mes_eq": None,
        "est_es": None,
        "est_mes": None,
        "est_r_dist": None,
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
    return view


def build_dashboard_payload(base_dir, query=None, merged=None):
    """Build the single /api/dashboard payload from hub files in base_dir."""
    query = query or {}
    now_et = _et_now()
    cfg, cfg_ok = _read_json(_resolve(base_dir, "v16_0_dual_config.json"))
    if not isinstance(cfg, dict):
        cfg = {}
    deploy, _ = _read_json(_resolve(base_dir, "v16_0_dual_config.deploy.json"))
    if not isinstance(deploy, dict):
        deploy = {}
    tele, tele_ok = _read_json(_resolve(base_dir, "v16_telemetry.json"))
    if not isinstance(tele, dict):
        tele = {}
    conn, _ = _read_json(_resolve(base_dir, "v16_connection_status.json"))
    if not isinstance(conn, dict):
        conn = {}
    state, _ = _read_json(_resolve(base_dir, "v16_0_dual_state.json"))
    if not isinstance(state, dict):
        state = {}
    lb, _ = _read_json(_resolve(base_dir, "v16_leaderboard.json"))
    if not isinstance(lb, list):
        lb = []
    shadow_lb, _ = _read_json(_resolve(base_dir, "shadow_leaderboard.json"))
    if not isinstance(shadow_lb, list):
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
    hub_live = tele_ok and bool(tele.get("bar_5m"))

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
    gw = conn.get("gateway") or {}
    acct_conn = conn.get("paper_account") or {}
    price = tele.get("price")
    front = _front_contract(now_et, roll_days=int((cfg.get("ibkr") or {}).get("roll_days_before_expiry") or 5))

    # ---- account (live values only; available funds / margin are NOT
    # published by the hub, so they are null instead of frozen figures)
    live = tele.get("live") or {}
    gates = tele.get("gates") or {}
    equity = live.get("equity")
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

    # ---- positions
    ea = cfg.get("engine_a_v1525") or {}
    eb = cfg.get("engine_b_pa1h") or {}
    positions = []
    for key, e_cfg, eng in (("pos_a", ea, "A"), ("pos_b", eb, "B")):
        pv = _pos_view(live.get(key), e_cfg, price)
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
        if not isinstance(row, dict) or row.get("mode") != "SHADOW":
            continue
        name = row.get("strategy") or ""
        st = shadow_state.get(name) or {}
        init = st.get("init_eq")
        shadows.append({
            "strategy": name,
            "mode": "SHADOW",
            "equity": row.get("equity"),
            "init_equity": init,
            "init_equity_source": "shadow_state" if init is not None else "unknown",
            "total_ret_pct": row.get("total_ret_pct"),
            "daily_pnl": row.get("daily_pnl"),
            "monthly_pnl": monthly_by_strat.get(name, 0.0),
            "mdd_pct": row.get("mdd_pct"),
            "trades": row.get("trades"),
            "wr_pct": row.get("wr_pct"),
            "pf": row.get("pf"),
            "open_pos": row.get("open_pos") or "FLAT",
            "last_5m_ts": row.get("last_5m_ts"),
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

    engines = [
        _engine_a_view(cfg, tele, now_et),
        _engine_b_view(cfg, tele, state, equity, throttle, now_et),
    ]

    return {
        "meta": {
            "strategy_name": cfg.get("strategy_name") or "V16.0_DUAL_ENGINE_OFFICIAL",
            "version": cfg.get("version") or "",
            "config_source": "v16_0_dual_config.json",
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
