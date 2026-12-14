# -*- coding: utf-8 -*-
"""LGBM2B_中后段精准纯持有（API v3）：聚焦 120~270s 中后段定局窗口 + 赔率约束的纯持有变种。"""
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
    "name": "旧8.0_LGBM2B中后段精准纯持有",
    "series": "旧",
    "version": "1.0",
    "source_family": "LGBM2B_中后段精准纯持有",
    "category": "定价/现货",
    "mode": "momentum",
    "stake": 2.00,
    "entry_start": 120,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.22,
    "max_entry_ask": 0.80,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # 中后段精准纯持有参数
    "min_remaining": 35.0,
    "slippage_buffer": 0.01,
    "min_ev": 0.045,
    "lcb_kappa": 0.50,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
    "max_stake": 4.00,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
}


def decide(context):
    return _core.decide_x_strategy(context, mode="B1")
