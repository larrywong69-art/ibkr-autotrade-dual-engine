#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoTrade V12.0 全天候雙系統正式版策略套件 (Production Champion)
V11.1 (16H 箱體反彈) + S2.1 (S2-R2 恐慌極值反彈)
"""

from .v12_0_official_live import (
    round_tick,
    load_v12_config,
    split_dynamic_tranches,
    route_micro_to_full_contracts,
    compute_drawdown_throttle_mult,
    evaluate_v12_signals,
    build_v12_trade_plan
)
from .strategy import StrategyEngineV12, CONFIG

__all__ = [
    "StrategyEngineV12",
    "CONFIG",
    "round_tick",
    "load_v12_config",
    "split_dynamic_tranches",
    "route_micro_to_full_contracts",
    "compute_drawdown_throttle_mult",
    "evaluate_v12_signals",
    "build_v12_trade_plan",
]
