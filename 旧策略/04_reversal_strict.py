# -*- coding: utf-8 -*-
"""提高距离、冲量和盘口要求，减少出手，观察胜率与回撤是否改善。"""
ENABLED = True

STRATEGY = {
    "name": "04_严格高质量反向",
    "mode": "reversal",
    "stake": 2.0,
    "entry_start": 30,
    "entry_end": 100,
    "lookback": 15,
    "min_speed": 1.20,
    "min_impulse": 25,
    "min_distance": 80,
    "trend_lookback": 300,
    "max_entry_ask": 0.55,
    "min_entry_ask": 0.08,
    "max_spread": 0.04,
    "tp": 0.20,
    "exit_remaining": 120,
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
    return "down" if impulse > 0 else "up"


def should_exit(context):
    if context["net_profit"] >= context["params"]["tp"]:
        return "take_profit"
    return None
