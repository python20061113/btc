# -*- coding: utf-8 -*-
"""只做短时冲量相对目标距离足够大的过冲，避免缓慢单边走势中过早抄反向。"""
ENABLED = True

STRATEGY = {
    "name": "05_过冲比例反向",
    "mode": "reversal",
    "stake": 2.0,
    "entry_start": 20,
    "entry_end": 110,
    "lookback": 12,
    "min_speed": 0.90,
    "min_impulse": 14,
    "min_distance": 45,
    "min_impulse_distance_ratio": 0.24,
    "trend_lookback": 240,
    "max_entry_ask": 0.60,
    "min_entry_ask": 0.07,
    "max_spread": 0.05,
    "tp": 0.20,
    "exit_remaining": 105,
    "stop_loss": None,
    "flip_multiple": 0,
    "flip_min_impulse": 15,
}


def decide(context):
    p = context["params"]
    distance, impulse, speed = context["distance"], context["impulse"], context["speed"]
    if abs(distance) < p["min_distance"] or abs(impulse) < p["min_impulse"] or abs(speed) < p["min_speed"]:
        return None
    if distance * impulse <= 0:
        return None
    if abs(impulse) / abs(distance) < p["min_impulse_distance_ratio"]:
        return None
    return "down" if impulse > 0 else "up"


def should_exit(context):
    if context["net_profit"] >= context["params"]["tp"]:
        return "take_profit"
    return None
