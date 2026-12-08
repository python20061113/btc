# -*- coding: utf-8 -*-
"""LGBM4_Bellman风险厌恶_M2（API v3）：浅树方案 B 残差 GBDT + Platt-Tau 校准定价 + 0.25 凯利 + 日内预算耦合 CARA Bellman 最优停时（M2）。"""
import importlib.util
import sys
from pathlib import Path

_CORE_NAME = "_x9_x12_core"


def _load_core():
    core_path = Path(__file__).resolve().with_name("_x9_x12_core.py")
    if not core_path.is_file():
        raise FileNotFoundError(f"缺少共享核心文件: {core_path}")
    mtime = core_path.stat().st_mtime
    cached = sys.modules.get(_CORE_NAME)
    if (
        cached is not None
        and getattr(cached, "__file__", None) == str(core_path)
        and getattr(cached, "_core_mtime", None) == mtime
        and callable(getattr(cached, "decide_x_strategy", None))
        and callable(getattr(cached, "should_exit_bellman", None))
    ):
        return cached
    spec = importlib.util.spec_from_file_location(_CORE_NAME, str(core_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载共享核心模块: {core_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_CORE_NAME] = mod
    try:
        spec.loader.exec_module(mod)
        if not callable(getattr(mod, "decide_x_strategy", None)):
            raise ImportError(f"{core_path.name} 缺少 decide_x_strategy")
        mod._core_mtime = mtime
    except Exception:
        sys.modules.pop(_CORE_NAME, None)
        raise
    return mod


_core = _load_core()

ENABLED = True

STRATEGY = {
    "name": "LGBM4_Bellman风险厌恶_M2",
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
    # M2 定价与风险厌恶 CARA Bellman 参数
    "min_remaining": 25.0,
    "slippage_buffer": 0.01,
    "min_ev": 0.040,
    "lcb_kappa": 0.50,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 100.0,
    "max_stake": 5.00,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
    "cara_gamma": 0.35,
    "min_hold_seconds": 15.0,
    "exit_ucb_kappa": 0.50,
    "bellman_min_advantage": 0.012,
}


def decide(context):
    return _core.decide_x_strategy(context, mode="M2")


def should_exit(context):
    return _core.should_exit_bellman(context, risk_averse=True)
