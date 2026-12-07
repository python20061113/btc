# -*- coding: utf-8 -*-
"""API v2 模板；下划线开头，不会被加载为策略。"""
import numpy as np
from scipy import stats

ENABLED = True

STRATEGY = {
    "name": "示例_v2_NumPy概率策略",
    "mode": "momentum",
    "stake": 1.0,
    "entry_start": 60,
    "entry_end": 240,
    "lookback": 15,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "trend_lookback": 300,
    "min_entry_ask": 0.05,
    "max_entry_ask": 0.90,
    "max_spread": 0.05,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 20,
    "flip_multiple": 0,
    "flip_min_impulse": 9999,
    "requires_round_history": True,
    "stability_lookback_seconds": 3600,
    "continuous_lookback_seconds": 120,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 5,
}


def decide(context):
    """只演示正确接口，不代表可盈利结论。"""
    values = np.asarray(context["price"].values(120), dtype=float)
    distance = context.get("distance")
    if values.size < 30 or distance is None or distance == 0:
        return None

    side = "up" if distance > 0 else "down"
    spread = context["book"].spread(side)
    if spread is None or spread > 0.05:
        return None

    x = np.arange(values.size, dtype=float)
    regression = stats.linregress(x, values)
    direction = 1 if regression.slope > 0 else -1 if regression.slope < 0 else 0
    expected = 1 if side == "up" else -1
    if direction != expected or regression.pvalue > 0.05:
        return None

    stability = context["rounds"].stability(
        context["elapsed"], lookback_seconds=3600,
        direction=expected, min_abs_distance=abs(distance) * 0.5,
    )
    probability = stability["probability"]
    if probability is None or stability["total"] < 5 or probability < 0.65:
        return None

    context["state"]["continuous"]["last_probability"] = probability
    context["state"]["round"]["entry_probability"] = probability
    return {
        "side": side,
        "amount": 1.0,
        "hold_to_settlement": False,
        "reason": "trend_and_prior_round_probability",
        "metadata": {"probability": probability, "pvalue": regression.pvalue},
    }


def should_exit(context):
    if context["net_profit"] >= 0.20:
        return {"action": "sell", "reason": "take_profit_020"}
    if context["net_profit"] <= -0.25:
        return {"action": "sell", "reason": "model_stop"}
    if not context["data_quality"]["ready"]:
        # 数据恢复后的预热期不使用趋势/概率信号退出。
        return None
    if context["position"]["drawdown_from_peak"] >= 0.12:
        return {"action": "sell", "reason": "trailing_drawdown"}
    return None
