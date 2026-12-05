#!/usr/bin/env python3
"""Import + wiring check for the patched dual engine. No live loop, no IB connection."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["STRATEGY_VERSION"] = os.environ.get("STRATEGY_VERSION", "v13")

import live_ibkr_dual_engine as eng_mod

print("module imported, VERSION:", eng_mod.VERSION, flush=True)
E = eng_mod.LiveIBKRDualEngine()
print("strategy_version:", E.strategy_version, flush=True)
print("engine_v13_mes:", type(E.engine_v13_mes).__name__ if E.engine_v13_mes else None, flush=True)
print("engine_v13_mnq:", E.engine_v13_mnq, flush=True)
print("engine_v12_mes:", E.engine_v12_mes, flush=True)
print("engine_v12_mnq:", E.engine_v12_mnq, flush=True)
print("engine_v11_mes:", E.engine_v11_mes, flush=True)
print("engine_v11_mnq:", E.engine_v11_mnq, flush=True)
print("active_engine_mes:", type(E.active_engine_mes).__name__ if E.active_engine_mes else None, flush=True)
print("active_engine_mnq:", E.active_engine_mnq, flush=True)
if E.engine_v13_mes is not None:
    print("v13 mes is_enabled:", E.engine_v13_mes.is_enabled, flush=True)
    print("v13 mes version:", E.engine_v13_mes.version, flush=True)
    print("v13 mes priority_order:", E.engine_v13_mes.priority_order, flush=True)
print("has _v13_arm_preempt:", hasattr(E, "_v13_arm_preempt"), flush=True)
print("has _v13_flat_mes_and_es:", hasattr(E, "_v13_flat_mes_and_es"), flush=True)
print("has _has_es_position:", hasattr(E, "_has_es_position"), flush=True)
# _v13_arm_preempt guard checks (no IB needed — all return False before any IB call)
print("preempt no-meta:", E._v13_arm_preempt("MES", {"contracts": 5}, [], E.active_engine_mes, 1_000_000, 0.0), flush=True)
print("preempt MNQ symbol:", E._v13_arm_preempt("MNQ", {"contracts": 5}, [], E.active_engine_mes, 1_000_000, 0.0), flush=True)
print("preempt no-pos:", E._v13_arm_preempt("MES", {"contracts": 0}, [], E.active_engine_mes, 1_000_000, 0.0), flush=True)
print("preempt with orders:", E._v13_arm_preempt("MES", {"contracts": 5}, [{"parentId": 0}], E.active_engine_mes, 1_000_000, 0.0), flush=True)
# evaluate_v50_bar must no-op under v13 (it returns before touching IB)
E.evaluate_v50_bar()
print("evaluate_v50_bar under v13: returned without error (MNQ disabled)", flush=True)
print("WIRING CHECK DONE", flush=True)
sys.exit(0)
