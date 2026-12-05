#!/usr/bin/env python3
"""Dry-run tests for the V13 safe-order preemption rework + scheduler object.
No live orders, no Gateway connection: drives the real adapter + v13 module +
the patched engine functions with a fake IB client.
Run on the VM: ./venv/bin/python3 test_v13_preempt.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["STRATEGY_VERSION"] = "v13"

import live_ibkr_dual_engine as eng_mod
from mes_strategy.strategy_models import Direction, SignalType
from types import SimpleNamespace

NOW = time.time()  # real clock: the engine/scheduler use time.time(), not a fake base

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}", flush=True)


# ------------------------------------------------------------------
# Fake IB (mimics the ib_async surface the engine uses)
# ------------------------------------------------------------------
class FakeTrade:
    def __init__(self, contract, order):
        self.contract = contract
        self.order = order
        self.orderStatus = SimpleNamespace(status="Submitted")


class FakeIB:
    def __init__(self):
        self._req_id = 1000
        self.trades = []
        self.book = {}          # symbol -> signed qty
        self.cancel_noop = False
        self.place_log = []
        self._client = SimpleNamespace(getReqId=self._next_id)

    @property
    def client(self):
        return self._client

    def _next_id(self):
        self._req_id += 1
        return self._req_id

    def isConnected(self):
        return True

    def positions(self, account=None):
        out = []
        for sym, qty in self.book.items():
            if qty != 0:
                mult = 50.0 if sym == "ES" else 5.0
                out.append(SimpleNamespace(
                    contract=SimpleNamespace(symbol=sym, conId=101 if sym == "MES" else 202),
                    position=qty, avgCost=7390.0 * mult))
        return out

    def openTrades(self):
        # ib_async openTrades(): only live (non-terminal) orders
        return [t for t in self.trades
                if t.orderStatus.status in ("Submitted", "PendingSubmit", "PreSubmitted", "ApiPending")]

    def trades_list(self):
        return list(self.trades)

    def placeOrder(self, contract, order):
        if not getattr(order, "orderId", None):
            order.orderId = self._next_id()
        trade = FakeTrade(contract, order)
        self.trades.append(trade)
        self.place_log.append((contract, order))
        if getattr(order, "orderType", "") == "MKT":
            qty = int(order.totalQuantity) * (1 if order.action == "BUY" else -1)
            self.book[contract.symbol] = self.book.get(contract.symbol, 0) + qty
            trade.orderStatus.status = "Filled"
        return trade

    def cancelOrder(self, order):
        if self.cancel_noop:
            return
        for t in self.trades:
            if t.order.orderId == order.orderId:
                t.orderStatus.status = "Cancelled"

    def sleep(self, sec):
        pass


def fake_contract(symbol):
    return SimpleNamespace(symbol=symbol, conId=101 if symbol == "MES" else 202,
                            secType="FUT", exchange="CME", currency="USD",
                            localSymbol=symbol + "Z6")


def add_attached_orders(fake, symbol, parent_id, tags=("SL", "TP1", "TP2", "RUNNER")):
    """Add live bracket-child orders (SL/TPs) for a leg, as if its entry already filled."""
    contract = fake_contract(symbol)
    for tag in tags:
        o = SimpleNamespace(
            orderId=fake._next_id(), permId=fake._next_id(), parentId=parent_id,
            action="SELL", orderType="STP" if tag == "SL" else "LMT",
            totalQuantity=1, lmtPrice=7400.0, auxPrice=7360.0, tif="GTC",
            outsideRth=True, transmit=True, orderRef=f"V13_{symbol}_{tag}",
            ocaGroup="", clientId=25)
        fake.trades.append(FakeTrade(contract, o))


def fresh_engine():
    E = eng_mod.LiveIBKRDualEngine()
    fake = FakeIB()
    E.ib = fake
    E.account_id = "DUR340589"
    E.is_connected = True
    E.contract_mes = fake_contract("MES")
    E.contract_es = fake_contract("ES")
    E.contract_mnq = fake_contract("MNQ")
    E.symbol_mes, E.symbol_es, E.symbol_mnq = "MESZ6", "ESZ6", "MNQZ6"
    E.price_mes, E.price_es, E.price_mnq = 7400.0, 7400.0, 27350.0
    E.net_liquidation = 1_000_000.0
    E.available_funds = 500_000.0
    E.currency = "HKD"
    E.usd_hkd_rate = 7.78
    E.pool_v43_usd = 130_790.08
    E.peak_equity_usd = 130_790.11
    E.latest_telemetry_mes = {}
    E.armed_setup = {}
    E._consecutive_losses_today = 0
    # sync/status writers touch IB + files; not under test here
    E.sync_account_and_market = lambda: None
    E.write_status_file = lambda: None
    return E, fake


def make_setup(subsystem, direction, price=7390.0, contracts=12):
    code = {"S2_S2_1_PANIC": "S2", "S1_V11_1_BOX": "S1",
            "S3_HIGH_ADX_EXHAUSTION": "S3-F"}.get(subsystem, "R2")
    return {
        "is_armed": True, "symbol": "MES", "direction": direction,
        "rule_code": code, "subsystem": subsystem,
        "signal_type": SignalType.RANGE_BOUNCE,
        "setup_price": price, "setup_time": "2026-12-02 05:00:00",
        "atr_1h": 20.0, "sl_dist": 24.0, "tp1_dist": 36.0, "tp2_dist": 67.2,
        "contracts": contracts, "split_lots": (3, 3, 6),
        "armed_ts": NOW, "expiry_ts": NOW + 3600.0,
        "routed_contracts": {"ES": 1, "MES": 2},
        "throttle_mult": 1.0, "order_type": "LIMIT", "timeout_seconds": 300,
        "runner_price": price + 96.0, "order_placed": False,
    }


def stage_holding(E, fake, subsystem, direction, mes_qty=2, es_qty=1, opened_hours_ago=14.5):
    """Stage an open position (book + meta + attached bracket children)."""
    sign = 1 if direction == "LONG" else -1
    fake.book = {}
    if mes_qty:
        fake.book["MES"] = sign * mes_qty
    if es_qty:
        fake.book["ES"] = sign * es_qty
    meta = {"direction": direction, "entry": 7390.0, "subsystem": subsystem,
            "opened_at": NOW - opened_hours_ago * 3600.0, "rule_desc": "test",
            "is_v13": True, "current_sl": 7366.0, "tp1": 7426.0, "tp2": 7457.2}
    E._active_trade_meta = {"MES": dict(meta)}
    if es_qty:
        E._active_trade_meta["ES"] = dict(meta)
    add_attached_orders(fake, "MES", parent_id=9001)
    if es_qty:
        add_attached_orders(fake, "ES", parent_id=9002)
    return {"contracts": mes_qty + es_qty * 10, "direction": direction, "symbol": "MES"}


def entry_orders(fake):
    return [(c, o) for (c, o) in fake.place_log
            if "_ENTRY_" in str(getattr(o, "orderRef", ""))]


def entry_totals(fake):
    """Total entry quantity per symbol (one entry parent per tranche)."""
    tot = {}
    for c, o in entry_orders(fake):
        tot[c.symbol] = tot.get(c.symbol, 0) + int(o.totalQuantity)
    return tot


# ==================================================================
# (a) S3-F holding + S2 signal, touch within 300s -> switch executes
# ==================================================================
E, fake = fresh_engine()
pos = stage_holding(E, fake, "S3_HIGH_ADX_EXHAUSTION", "SHORT", mes_qty=2, es_qty=1)
old_attached_a = [t for t in fake.trades
                  if str(getattr(t.order, "orderRef", "")).startswith("V13_")]
E.evaluate_1h_setup = lambda *a, **k: make_setup("S2_S2_1_PANIC", Direction.LONG, price=7390.0)
E.price_mes = 7400.0  # above the LONG limit: no touch yet
armed = E._v13_arm_preempt("MES", pos, [], E.active_engine_mes, 130_790.08, NOW)
check("(a1) arm S3-F->S2", armed and E._v13_has_pending_preempt("MES"),
      f"state={E._v13_pending_preempt.get('MES', {}).get('new_subsystem')}")
check("(a1b) old position untouched after arming",
      fake.book == {"MES": -2, "ES": -1} and len(entry_orders(fake)) == 0,
      f"book={fake.book}")
# price still above limit: poll must not execute
check("(a2) no touch at 7400 -> no switch",
      E._v13_poll_pending_preempt("MES", NOW + 60.0) is False
      and fake.book == {"MES": -2, "ES": -1},
      f"book={fake.book}")
# price touches the limit: LONG touches when price <= 7390
E.price_mes = 7389.0
book_at_new_entry = {}
orig_place = fake.placeOrder
def spy_place(contract, order):
    if "_ENTRY_" in str(getattr(order, "orderRef", "")):
        book_at_new_entry.update(fake.book)
    return orig_place(contract, order)
fake.placeOrder = spy_place
E.ib = fake
ok = E._v13_poll_pending_preempt("MES", NOW + 120.0)
check("(a3) touch executes switch", ok is True, f"poll={ok}")
check("(a4) net zero at switch point (old flat before new entry)",
      book_at_new_entry == {"MES": 0, "ES": 0}, f"book_at_entry={book_at_new_entry}")
new_entries = entry_orders(fake)
check("(a5) new bracket placed per trade plan (ES 1 + MES 2 @ 7390, one entry per tranche)",
      len(new_entries) == 3 and entry_totals(fake) == {"ES": 1, "MES": 2}
      and all(o.lmtPrice == 7390.0 for c, o in new_entries),
      f"entries={[(c.symbol, o.totalQuantity, o.lmtPrice, o.orderRef) for c, o in new_entries]}")
check("(a6) meta updated to S2",
      E._active_trade_meta.get("MES", {}).get("subsystem") == "S2_S2_1_PANIC",
      f"meta={E._active_trade_meta.get('MES', {}).get('subsystem')}")
check("(a7) pending cleared + 300s cooldown set",
      not E._v13_has_pending_preempt("MES")
      and E._v13_preempt_cooldown_until.get("MES", 0) == NOW + 120.0 + 300.0,
      f"cooldown_until={E._v13_preempt_cooldown_until.get('MES')}")
check("(a8) old attached orders all cancelled",
      len(old_attached_a) == 8
      and all(t.orderStatus.status == "Cancelled" for t in old_attached_a),
      f"old_attached={len(old_attached_a)} statuses={[t.orderStatus.status for t in old_attached_a]}")

# ==================================================================
# (b) Same setup, price never touches within 300s -> keep old, no orders
# ==================================================================
E, fake = fresh_engine()
pos = stage_holding(E, fake, "S3_HIGH_ADX_EXHAUSTION", "SHORT", mes_qty=2, es_qty=1)
E.evaluate_1h_setup = lambda *a, **k: make_setup("S2_S2_1_PANIC", Direction.LONG, price=7390.0)
E.price_mes = 7400.0
assert E._v13_arm_preempt("MES", pos, [], E.active_engine_mes, 130_790.08, NOW) is True
check("(b1) no touch for 300s -> poll at deadline abandons",
      E._v13_poll_pending_preempt("MES", NOW + 301.0) is False
      and not E._v13_has_pending_preempt("MES"))
check("(b2) old position kept intact, no new orders",
      fake.book == {"MES": -2, "ES": -1} and len(entry_orders(fake)) == 0
      and E._active_trade_meta.get("MES", {}).get("subsystem") == "S3_HIGH_ADX_EXHAUSTION",
      f"book={fake.book}")

# ==================================================================
# (c) Holding S2 + new S1 signal -> NO preemption
# ==================================================================
E, fake = fresh_engine()
pos = stage_holding(E, fake, "S2_S2_1_PANIC", "LONG", mes_qty=2, es_qty=1)
E.evaluate_1h_setup = lambda *a, **k: make_setup("S1_V11_1_BOX", Direction.LONG, price=7390.0)
check("(c) S2 holding + S1 signal -> no arm",
      E._v13_arm_preempt("MES", pos, [], E.active_engine_mes, 130_790.08, NOW) is False
      and not E._v13_has_pending_preempt("MES"))

# ==================================================================
# (d) Holding S1 + new S2 signal -> armed and executes on touch
# ==================================================================
E, fake = fresh_engine()
pos = stage_holding(E, fake, "S1_V11_1_BOX", "LONG", mes_qty=2, es_qty=1)
E.evaluate_1h_setup = lambda *a, **k: make_setup("S2_S2_1_PANIC", Direction.LONG, price=7390.0)
E.price_mes = 7400.0
check("(d1) arm S1->S2", E._v13_arm_preempt("MES", pos, [], E.active_engine_mes, 130_790.08, NOW) is True)
E.price_mes = 7390.0  # touch exactly at the limit (LONG: price <= limit)
check("(d2) touch at limit executes",
      E._v13_poll_pending_preempt("MES", NOW + 30.0) is True
      and E._active_trade_meta.get("MES", {}).get("subsystem") == "S2_S2_1_PANIC"
      and entry_totals(fake) == {"ES": 1, "MES": 2})

# ==================================================================
# (d3) Higher-priority signal replaces a pending preempt; lower does not
# ==================================================================
E, fake = fresh_engine()
pos = stage_holding(E, fake, "S3_HIGH_ADX_EXHAUSTION", "SHORT", mes_qty=2, es_qty=1)
E.evaluate_1h_setup = lambda *a, **k: make_setup("S1_V11_1_BOX", Direction.LONG, price=7390.0)
assert E._v13_arm_preempt("MES", pos, [], E.active_engine_mes, 130_790.08, NOW) is True
E.evaluate_1h_setup = lambda *a, **k: make_setup("S2_S2_1_PANIC", Direction.LONG, price=7385.0)
check("(d3a) higher-priority S2 replaces pending S1",
      E._v13_arm_preempt("MES", pos, [], E.active_engine_mes, 130_790.08, NOW + 10.0) is True
      and E._v13_pending_preempt["MES"]["new_subsystem"] == "S2_S2_1_PANIC"
      and E._v13_pending_preempt["MES"]["entry_limit_price"] == 7385.0)
E.evaluate_1h_setup = lambda *a, **k: make_setup("S3_HIGH_ADX_EXHAUSTION", Direction.LONG, price=7380.0)
check("(d3b) lower-priority S3 does not replace pending S2",
      E._v13_arm_preempt("MES", pos, [], E.active_engine_mes, 130_790.08, NOW + 20.0) is False
      and E._v13_pending_preempt["MES"]["new_subsystem"] == "S2_S2_1_PANIC")

# ==================================================================
# (e) Fault injection: cancel / flat / verify / new-order failures
# ==================================================================
def stage_armed(E, fake):
    pos = stage_holding(E, fake, "S3_HIGH_ADX_EXHAUSTION", "SHORT", mes_qty=2, es_qty=1)
    E.evaluate_1h_setup = lambda *a, **k: make_setup("S2_S2_1_PANIC", Direction.LONG, price=7390.0)
    E.price_mes = 7400.0
    assert E._v13_arm_preempt("MES", pos, [], E.active_engine_mes, 130_790.08, NOW) is True
    E.price_mes = 7389.0
    return pos

# (e1) cancel never confirms
E, fake = fresh_engine()
stage_armed(E, fake)
E._v13_wait_orders_terminal = lambda ids, timeout_sec=15.0: False
check("(e1) cancel failure -> abort, no new orders, old kept",
      E._v13_poll_pending_preempt("MES", NOW + 60.0) is False
      and len(entry_orders(fake)) == 0
      and fake.book == {"MES": -2, "ES": -1}
      and not E._v13_has_pending_preempt("MES"),
      f"book={fake.book}")

# (e2) flat failure
E, fake = fresh_engine()
stage_armed(E, fake)
E._v13_flat_mes_and_es = lambda reason: False
check("(e2) flat failure -> abort, no new orders, old kept",
      E._v13_poll_pending_preempt("MES", NOW + 60.0) is False
      and len(entry_orders(fake)) == 0
      and fake.book == {"MES": -2, "ES": -1}
      and not E._v13_has_pending_preempt("MES"),
      f"book={fake.book}")

# (e3) net not zero after flat
E, fake = fresh_engine()
stage_armed(E, fake)
E._v13_verify_net_zero = lambda timeout_sec=10.0: False
check("(e3) net-nonzero -> abort, no new orders (flat already done, account flat)",
      E._v13_poll_pending_preempt("MES", NOW + 60.0) is False
      and len(entry_orders(fake)) == 0
      and fake.book == {"MES": 0, "ES": 0}
      and not E._v13_has_pending_preempt("MES"),
      f"book={fake.book}")

# (e4) new order placement fails (margin guard style silent reject)
E, fake = fresh_engine()
stage_armed(E, fake)
E.place_v93_bracket_order = lambda symbol, signal: None
check("(e4) new-order failure -> no entries, account flat & safe",
      E._v13_poll_pending_preempt("MES", NOW + 60.0) is False
      and len(entry_orders(fake)) == 0
      and fake.book == {"MES": 0, "ES": 0}
      and not E._v13_has_pending_preempt("MES"),
      f"book={fake.book}")

# ==================================================================
# (f) Cooldown blocks an immediate re-switch after a successful one
# ==================================================================
E, fake = fresh_engine()
pos = stage_holding(E, fake, "S1_V11_1_BOX", "LONG", mes_qty=2, es_qty=1)
E.evaluate_1h_setup = lambda *a, **k: make_setup("S2_S2_1_PANIC", Direction.LONG, price=7390.0)
E.price_mes = 7400.0
assert E._v13_arm_preempt("MES", pos, [], E.active_engine_mes, 130_790.08, NOW) is True
E.price_mes = 7389.0
assert E._v13_poll_pending_preempt("MES", NOW + 30.0) is True
# simulate a fresh S1 position while the 300s cooldown is still active
E._active_trade_meta = {"MES": {"direction": "LONG", "entry": 7390.0,
                                "subsystem": "S1_V11_1_BOX", "opened_at": NOW,
                                "is_v13": True}}
E.evaluate_1h_setup = lambda *a, **k: make_setup("S2_S2_1_PANIC", Direction.LONG, price=7390.0)
check("(f) cooldown blocks re-arm within 300s of a switch",
      E._v13_arm_preempt("MES", {"contracts": 12}, [], E.active_engine_mes,
                         130_790.08, NOW + 60.0) is False
      and not E._v13_has_pending_preempt("MES"))
check("(f2) arm allowed again after cooldown expires",
      E._v13_arm_preempt("MES", {"contracts": 12}, [], E.active_engine_mes,
                         130_790.08, NOW + 331.0) is True)

# ==================================================================
# (g) Scheduler object values
# ==================================================================
E, fake = fresh_engine()
E.price_mes = 7395.75
tele = E._build_live_telemetry()
sc = tele.get("scheduler", {})
check("(g1) flat scheduler",
      sc.get("active_label") == "空倉" and sc.get("active_subsystem") is None
      and sc.get("preempt_status_text") == "—"
      and sc.get("hold_hours_elapsed") is None
      and sc.get("used_micro_lots") == 0 and sc.get("max_micro_lots_cap") == 60
      and sc.get("throttle_pct") == 100 and sc.get("pending_preempt") is None,
      f"scheduler={sc}")
stage_holding(E, fake, "S1_V11_1_BOX", "LONG", mes_qty=2, es_qty=1, opened_hours_ago=14.5)
E.price_mes = 7395.75
tele = E._build_live_telemetry()
sc = tele.get("scheduler", {})
check("(g2) holding S1: label/preempt/countdown/contracts",
      sc.get("active_label") == "🔵 S1 (#2)"
      and sc.get("preempt_status_text") == "可被 S2 強切"
      and abs(sc.get("hold_hours_elapsed", 0) - 14.5) < 0.05
      and sc.get("hold_hours_remaining") == 21.5
      and sc.get("used_micro_lots") == 12
      and sc.get("routed_contracts") == {"ES": 1, "MES": 2}
      and sc.get("routed_text") == "1 ES + 2 MES",
      f"scheduler={sc}")
E._active_trade_meta["MES"]["subsystem"] = "S3_HIGH_ADX_EXHAUSTION"
sc = E._build_live_telemetry().get("scheduler", {})
check("(g3) holding S3-F preemptible by S2/S1",
      sc.get("active_label") == "🟣 S3-F (#3)"
      and sc.get("preempt_status_text") == "可被 S2/S1 強切",
      f"preempt={sc.get('preempt_status_text')}")
E._active_trade_meta["MES"]["subsystem"] = "S2_S2_1_PANIC"
sc = E._build_live_telemetry().get("scheduler", {})
check("(g4) holding S2 top-priority locked",
      sc.get("active_label") == "🟢 S2 (#1 鎖定)"
      and sc.get("preempt_status_text") == "最高優先鎖定",
      f"preempt={sc.get('preempt_status_text')}")
# throttle tiers on pool basis (use 9% DD: exactly-8% sits on a float boundary,
# 7.9999999999999964 < 8.0, which the module correctly treats as tier 0)
E.pool_v43_usd = 130_790.11 * 0.91
sc = E._build_live_telemetry().get("scheduler", {})
check("(g5) DD 9% -> throttle 75%",
      sc.get("throttle_pct") == 75 and abs(sc.get("drawdown_pct", 0) - 9.0) < 0.01,
      f"dd={sc.get('drawdown_pct')} thr={sc.get('throttle_pct')}")
E.pool_v43_usd = 130_790.11 * 0.88
sc = E._build_live_telemetry().get("scheduler", {})
check("(g6) DD 12% -> throttle 50%",
      sc.get("throttle_pct") == 50 and abs(sc.get("drawdown_pct", 0) - 12.0) < 0.01,
      f"dd={sc.get('drawdown_pct')} thr={sc.get('throttle_pct')}")
E.pool_v43_usd = 130_790.08
# pending preempt surfaced in scheduler
E.evaluate_1h_setup = lambda *a, **k: make_setup("S2_S2_1_PANIC", Direction.LONG, price=7390.0)
E.price_mes = 7400.0
pos = {"contracts": 12, "direction": "LONG", "symbol": "MES"}
E._active_trade_meta = {"MES": {"direction": "LONG", "entry": 7390.0,
                                "subsystem": "S1_V11_1_BOX", "opened_at": NOW - 3600,
                                "is_v13": True}}
assert E._v13_arm_preempt("MES", pos, [], E.active_engine_mes, 130_790.08, NOW) is True
sc = E._build_live_telemetry().get("scheduler", {})
pp = sc.get("pending_preempt") or {}
check("(g7) pending preempt in scheduler",
      pp.get("old_subsystem") == "S1_V11_1_BOX"
      and pp.get("new_subsystem") == "S2_S2_1_PANIC"
      and pp.get("entry_limit_price") == 7390.0
      and 0 < pp.get("seconds_remaining", 0) <= 300,
      f"pending={pp}")

# ==================================================================
# (h) Call-site wiring through _evaluate_symbol_bar
# ==================================================================
E, fake = fresh_engine()
pos = stage_holding(E, fake, "S3_HIGH_ADX_EXHAUSTION", "SHORT", mes_qty=2, es_qty=1)
E.evaluate_1h_setup = lambda *a, **k: make_setup("S2_S2_1_PANIC", Direction.LONG, price=7390.0)
E.price_mes = 7400.0
E.net_liquidation = 1_000_000.0
E.market_data_status = "REAL_TIME"
E._daily_trading_halted = False
E._daily_loss_circuit_until = 0.0
E._evaluate_symbol_bar("MES", E.contract_mes, E.active_engine_mes, 130_790.08, 4.5,
                       {"contracts": 12, "direction": "SHORT", "symbol": "MES"}, [])
check("(h1) call site arms pending preempt, old kept",
      E._v13_has_pending_preempt("MES") and fake.book == {"MES": -2, "ES": -1}
      and len(entry_orders(fake)) == 0)
E.price_mes = 7389.0
E._evaluate_symbol_bar("MES", E.contract_mes, E.active_engine_mes, 130_790.08, 4.5,
                       {"contracts": 12, "direction": "SHORT", "symbol": "MES"}, [])
check("(h2) call site executes switch on touch and returns (no duplicate bracket)",
      E._active_trade_meta.get("MES", {}).get("subsystem") == "S2_S2_1_PANIC"
      and entry_totals(fake) == {"ES": 1, "MES": 2}
      and not E._v13_has_pending_preempt("MES"),
      f"entries={len(entry_orders(fake))} totals={entry_totals(fake)}")

# ==================================================================
print()
fails = [r for r in RESULTS if not r[1]]
print(f"TOTAL: {len(RESULTS) - len(fails)}/{len(RESULTS)} passed")
if fails:
    print("FAILURES:")
    for name, _, detail in fails:
        print(f"  - {name} {detail}")
    sys.exit(1)
print("ALL PREEMPT TESTS PASSED")
