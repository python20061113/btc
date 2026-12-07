# -*- coding: utf-8 -*-
"""尾盘持有：保留历史样本门槛；无历史时宁可不交易。"""
import math

ENABLED = True
STRATEGY = {
    "name": "04_尾盘概率优势", "mode": "late_hold", "stake": 1.0,
    "entry_start": 185, "entry_end": 245, "lookback": 15,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 300, "min_entry_ask": 0.20, "max_entry_ask": 0.92,
    "max_spread": 0.04, "tp": None, "stop_loss": None,
    "exit_remaining": 0, "flip_multiple": 0.0, "flip_min_impulse": 9999,
    "requires_round_history": True, "stability_lookback_seconds": 3600,
    "min_history_rounds": 6, "min_distance_percentile": 0.55,
    "min_conservative_probability": 0.62, "min_edge": 0.025,
}


def _cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def decide(context):
    p, distance = context["params"], context.get("distance")
    sigma, remaining = context.get("volatility_per_s"), context.get("remaining")
    fees, history = context.get("fees"), context.get("recent_rounds") or []
    if distance is None or distance == 0 or sigma is None or sigma <= 0 or remaining is None or remaining <= 0 or fees is None:
        return None
    direction = 1 if distance > 0 else -1
    same = [row for row in history if row.get("lead") == direction and row.get("distance") is not None and row.get("stable") is not None]
    if len(same) < p["min_history_rounds"]:
        return None
    current = abs(distance)
    percentile = sum(abs(row["distance"]) <= current for row in same) / len(same)
    if percentile < p["min_distance_percentile"]:
        return None
    wins, count = sum(bool(row["stable"]) for row in same), len(same)
    posterior = (wins + 2.0) / (count + 4.0)
    uncertainty = math.sqrt(posterior * (1.0 - posterior) / (count + 5.0))
    empirical_low = posterior - 0.75 * uncertainty
    diffusion = _cdf(current / max(sigma * math.sqrt(remaining), 1e-9))
    conservative = min(empirical_low, diffusion)
    if conservative < p["min_conservative_probability"]:
        return None
    side = "up" if direction > 0 else "down"
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    if ask is None or bid is None or not p["min_entry_ask"] <= ask <= p["max_entry_ask"]:
        return None
    if ask < bid or ask - bid > p["max_spread"]:
        return None
    break_even = fees.break_even_probability(ask)
    if break_even is None or conservative - break_even < p["min_edge"]:
        return None
    shock = context["price"].change(15)
    if shock is not None and abs(shock) > 1.8 * sigma * math.sqrt(15):
        return None
    return {"side": side, "hold_to_settlement": True, "reason": "late_probability_edge",
            "metadata": {"probability": conservative, "break_even": break_even, "history": count}}
