# -*- coding: utf-8 -*-
"""合并原 05 每局换边与全自动放大器；一份小仓位候选版。"""
import math

ENABLED = True
STRATEGY = {
    "name": "05_审慎反应入场", "mode": "momentum", "stake": 1.0,
    "entry_start": 8, "entry_end": 50, "lookback": 8,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120, "min_entry_ask": 0.06, "max_entry_ask": 0.85,
    "max_spread": 0.06, "tp": None, "stop_loss": None,
    "exit_remaining": 45, "flip_multiple": 0.0, "flip_min_impulse": 9999,
    "min_score": 5.0, "take_profit": 0.20, "hard_stop": 0.25,
}


def _value(context, key):
    value = context.get(key)
    try:
        return float(value) if value is not None and math.isfinite(float(value)) else 0.0
    except (ValueError, TypeError):
        return 0.0


def decide(context):
    p, price = context["params"], context["price"]
    r5, r15, r30 = (price.change(n) for n in (5, 15, 30))
    score = (r5 or 0.0) * 1.8 + (r15 or 0.0) + (r30 or 0.0) * 0.55
    score += _value(context, "trend") * 0.20 + _value(context, "prior_trend") * 0.10
    score += _value(context, "distance") * 0.08
    if abs(score) < p["min_score"]:
        return None
    side = "up" if score > 0 else "down"
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    if ask is None or bid is None or not p["min_entry_ask"] <= ask <= p["max_entry_ask"]:
        return None
    if ask < bid or ask - bid > p["max_spread"]:
        return None
    return {"side": side, "hold_to_settlement": False, "reason": "reactive_score_filtered",
            "metadata": {"selection_score": score}}


def should_exit(context):
    p, profit = context["params"], context["net_profit"]
    if profit <= -p["hard_stop"]:
        return "reactive_hard_stop"
    if profit >= p["take_profit"]:
        return "reactive_take_profit"
    if context["remaining"] <= p["exit_remaining"]:
        return "reactive_time_exit"
    return None
