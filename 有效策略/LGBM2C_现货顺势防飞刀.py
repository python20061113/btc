# -*- coding: utf-8 -*-
"""LGBM2C_现货顺势防飞刀（API v3）：要求币安现货基差/10s动量/订单流同向确认（单边急跌急涨不接飞刀）的纯持有变种。"""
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
    "name": "LGBM2C_现货顺势防飞刀",
    "mode": "momentum",
    "stake": 2.50,
    "entry_start": 45,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.20,
    "max_entry_ask": 0.82,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # 现货顺势防飞刀纯持有参数
    "min_remaining": 35.0,
    "slippage_buffer": 0.01,
    "min_ev": 0.045,
    "lcb_kappa": 0.50,
    "kelly_fraction": 0.28,
    "kelly_bankroll": 25.0,
    "max_stake": 5.00,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
    "require_spot_alignment": True,
    "min_align_basis_z": -0.20,
    "min_align_mom_10": -0.30,
    "min_align_ofi_10": -0.35,
    # 融合 v13 无量纲路径稳定度因子（锯齿局提高 EV 门槛并降仓，稳态局适度加权）
    "use_path_stability": True,
    "choppy_extra_ev": 0.020,
    "choppy_stake_mult": 0.70,
    "stable_stake_mult": 1.15,
}


def decide(context):
    return _core.decide_x_strategy(context, mode="B1")
