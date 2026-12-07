# -*- coding: utf-8 -*-
"""极值回归：只在统计极端开始回头时反向入场，避免单凭冲量猜顶底。"""
ENABLED = True

STRATEGY = {
    "name": "00_极值转折回归",
    "mode": "reversal",
    "stake": 1.0,
    "entry_start": 25,
    "entry_end": 130,
    "lookback": 10,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "trend_lookback": 300,
    "max_entry_ask": 0.58,
    "min_entry_ask": 0.08,
    "max_spread": 0.045,
    "tp": None,
    "exit_remaining": 100,
    "stop_loss": None,
    "flip_multiple": 0,
    "flip_min_impulse": 9999,
    "entry_z": 1.90,
    "hard_stop": 0.17,
}


def decide(context):
    p = context["params"]
    distance, impulse = context.get("distance"), context.get("impulse")
    z = context["price"].zscore(90)
    r5 = context["price"].change(5)
    if distance is None or impulse is None or z is None or r5 is None or abs(z) < p["entry_z"]:
        return None
    extreme = 1 if z > 0 else -1
    # 大周期仍处于极端一侧，但5秒价格已经开始回头。
    if distance * extreme <= 0 or impulse * extreme <= 0 or r5 * extreme >= 0:
        return None
    side = "down" if extreme > 0 else "up"
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    if ask is None or bid is None or not p["min_entry_ask"] <= ask <= p["max_entry_ask"] or ask - bid > p["max_spread"]:
        return None
    return {"side": side, "reason": "extreme_turn_reversion", "metadata": {"entry_z": z}}


def should_exit(context):
    p = context["params"]
    remaining = context["remaining"]
    threshold = 0.14 if remaining > 180 else 0.11 if remaining > 120 else 0.08
    if context["net_profit"] >= threshold:
        return "extreme_reversion_take_profit"
    if context["net_profit"] <= -p["hard_stop"]:
        return "extreme_reversion_risk_exit"
    return None
