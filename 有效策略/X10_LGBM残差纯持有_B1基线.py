# -*- coding: utf-8 -*-
"""X10_LGBM残差纯持有_B1基线（API v3）：残差 GBDT 集成 + 分段概率校准 + LCB + 0.25 凯利纯持有（消融对照 B1）。"""
import importlib.util
import sys
from pathlib import Path

_CORE_NAME = "_x9_x12_core"
if _CORE_NAME in sys.modules:
    _core = sys.modules[_CORE_NAME]
else:
    _spec = importlib.util.spec_from_file_location(_CORE_NAME, str(Path(__file__).resolve().with_name("_x9_x12_core.py")))
    _core = importlib.util.module_from_spec(_spec)
    sys.modules[_CORE_NAME] = _core
    _spec.loader.exec_module(_core)

ENABLED = True

STRATEGY = {
    "name": "X10_LGBM残差纯持有_B1基线",
    "mode": "momentum",
    "stake": 2.50,
    "entry_start": 30,
    "entry_end": 275,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.15,
    "max_entry_ask": 0.85,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # B1 残差 LGBM + 凯利参数
    "min_remaining": 25.0,
    "slippage_buffer": 0.01,
    "min_ev": 0.040,
    "lcb_kappa": 0.50,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 100.0,
    "max_stake": 5.00,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
}


def decide(context):
    return _core.decide_x_strategy(context, mode="B1")
