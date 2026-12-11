import os
import sys
WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

import pandas as pd
from strategies.strategy_factory import STRATEGY_REGISTRY
from backtest.backtest_engine import (
    _add_indicators, _add_multi_timeframe_indicators, _load_intraday_microstructure,
    run_single_strategy_backtest
)
from ibkr_history_downloader import get_cache_path

csv_path = get_cache_path('ES', '1h')
df_raw = pd.read_csv(csv_path, index_col=0, parse_dates=True).sort_index()
s_dt = pd.to_datetime('2024-12-08')
e_dt = pd.to_datetime('2026-12-08')
df_sub = df_raw[(df_raw.index >= s_dt) & (df_raw.index <= e_dt)].copy()
df_enriched = _add_multi_timeframe_indicators(_add_indicators(df_sub), symbol='MES')
micro = _load_intraday_microstructure('MES', df_enriched.index[0], df_enriched.index[-1])

params = {
    'symbol': 'MES',
    'initial_capital': 30000.0,
    'point_multiplier': 5.0,
    'commission_per_side': 0.62,
    'slippage_points': 0.25,
    'margin_per_contract': 2400.0,
    'max_contracts_cap': 60,
    'risk_multiplier': 1.0,
    'strict_realistic_mode': True,
    'limit_penetration_fill': True,
    'enable_roll_friction': True,
    'check_margin_liquidation': True,
    'oos_ratio': 0.30,
    'entry_slippage_points': 0.25
}

test_cfg = dict(STRATEGY_REGISTRY['v11.1'])
test_cfg['id'] = 'verify_50cagr'
test_cfg['is_custom'] = True
test_cfg['base_template'] = 'S1_BOX'
test_cfg['risk_pct_per_trade'] = 0.025
test_cfg['max_micro_contracts_cap'] = 60
STRATEGY_REGISTRY['verify_50cagr'] = test_cfg

res = run_single_strategy_backtest(df_enriched, variant='verify_50cagr', params=params, micro=micro)
m = res['metrics']
print(f"Base 2.5%: Profit: ${m['net_profit']:,.2f}, Return: {m['total_return_pct']:.2f}%, CAGR: {m['cagr_pct']:.2f}%, Sharpe: {m['sharpe_ratio']:.2f}, MDD: {m['max_drawdown_pct']:.2f}%")

print("\n--- S1_BOX Risk Curve with Loss Brake ---")
for r in [0.015, 0.018, 0.020, 0.022, 0.024, 0.025, 0.026]:
    c = dict(test_cfg)
    sid = f"s1_r_{int(r*1000)}"
    c['id'] = sid
    c['risk_pct_per_trade'] = r
    c['consecutive_loss_brake'] = True
    STRATEGY_REGISTRY[sid] = c
    res = run_single_strategy_backtest(df_enriched, variant=sid, params=params, micro=micro)
    m = res['metrics']
    print(f"Risk {r*100:.1f}% -> NetProfit: ${m['net_profit']:>10,.2f}, Return: {m['total_return_pct']:>7.2f}%, CAGR: {m['cagr_pct']:>6.2f}%, Sharpe: {m['sharpe_ratio']:>5.2f}, MDD: {m['max_drawdown_pct']:>6.2f}%")



