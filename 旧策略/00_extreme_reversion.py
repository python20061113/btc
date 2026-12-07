# -*- coding: utf-8 -*-
"""极值回归：合并原 00 与 01 的回归分支。"""
ENABLED = True
STRATEGY = {
    "name": "00_极值确认回归", "mode": "reversal", "stake": 1.0,
    "entry_start": 25, "entry_end": 130, "lookback": 10,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 300, "min_entry_ask": 0.08, "max_entry_ask": 0.58,
    "max_spread": 0.04, "tp": None, "stop_loss": None,
    "exit_remaining": 100, "flip_multiple": 0.0, "flip_min_impulse": 9999,
    "entry_z": 2.0, "hard_stop": 0.17, "take_profit": 0.12,
}


def decide(context):
    p, price = context["params"], context["price"]
    z, r5, slope = price.zscore(90), price.change(5), price.slope(15)
    distance, impulse = context.get("distance"), context.get("impulse")
    if None in (z, r5, slope, distance, impulse) or abs(z) < p["entry_z"]:
        return None
    extreme = 1 if z > 0 else -1
    if min(distance * extreme, impulse * extreme) <= 0:
        return None
    if r5 * extreme >= 0 or slope * extreme >= 0:
        return None
    side = "down" if extreme > 0 else "up"
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    if ask is None or bid is None or not p["min_entry_ask"] <= ask <= p["max_entry_ask"]:
        return None
    if ask < bid or ask - bid > p["max_spread"]:
        return None
    return {"side": side, "reason": "confirmed_extreme_reversion", "metadata": {"entry_z": z}}


def should_exit(context):
    p, profit = context["params"], context["net_profit"]
    if profit <= -p["hard_stop"]:
        return "reversion_hard_stop"
    if profit >= p["take_profit"]:
        return "reversion_take_profit"
    return None
