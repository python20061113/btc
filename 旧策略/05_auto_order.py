# -*- coding: utf-8 -*-
"""正期望候选自动抢单。

只在“保守胜率 - 含手续费盈亏平衡胜率”仍有足够安全边际时买入，
然后持有到结算。会有很多局不交易。这不是对未来盈利的保证。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "05_正期望自动抢单V2", "mode": "late_hold", "stake": 0.5,
    "entry_start": 220, "entry_end": 260, "lookback": 15,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 300,
    "min_entry_ask": 0.18, "max_entry_ask": 0.74,
    "max_spread": 0.02, "tp": None, "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0, "flip_min_impulse": 9999.0,
    "requires_round_history": True,
    "stability_lookback_seconds": 86400,
    "min_history_rounds": 25,
    "min_distance_usd": 18.0,
    "distance_sigma": 0.60,
    "min_edge": 0.09,
    "probability_haircut": 0.05,
    "confidence_z": 1.645,
    "take_profit": 0.08,
    "hard_stop": 0.16,
    "trail_activate": 0.05,
    "trail_giveback": 0.03,
    "invalidation_sigma": 0.22,
}


def _finite(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def _cdf(value):
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def _wilson_lower(wins, total, z):
    """保守胜率下界；加一胜一负的弱先验，防止小样本过信。"""
    n = total + 2.0
    probability = (wins + 1.0) / n
    z2 = z * z
    denominator = 1.0 + z2 / n
    center = probability + z2 / (2.0 * n)
    margin = z * math.sqrt(probability * (1.0 - probability) / n + z2 / (4.0 * n * n))
    return (center - margin) / denominator


def decide(context):
    p = context["params"]
    distance = context.get("distance")
    remaining = context.get("remaining")
    sigma = context.get("volatility_per_s")
    fees = context.get("fees")
    if not all(_finite(v) for v in (distance, remaining, sigma)):
        return None
    if distance == 0 or remaining <= 0 or sigma <= 0 or fees is None:
        return None

    direction = 1 if distance > 0 else -1
    required_distance = max(
        p["min_distance_usd"],
        p["distance_sigma"] * sigma * math.sqrt(remaining),
    )
    if abs(distance) < required_distance:
        return None

    side = "up" if direction > 0 else "down"
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid):
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"]:
        return None
    if ask < bid or ask - bid > p["max_spread"]:
        return None

    break_even = fees.break_even_probability(ask)
    if not _finite(break_even):
        return None

    elapsed = context.get("elapsed")
    rows = context["rounds"].at_elapsed(elapsed, p["stability_lookback_seconds"])
    comparable = [
        row for row in rows
        if row["lead"] == direction and abs(row["distance"]) >= abs(distance)
    ]
    if len(comparable) < p["min_history_rounds"]:
        return None
    wins = sum(bool(row["stable"]) for row in comparable)
    empirical_low = _wilson_lower(wins, len(comparable), p["confidence_z"])

    diffusion = _cdf(abs(distance) / max(sigma * math.sqrt(remaining), 1e-9))
    model_probability = max(0.5, diffusion - p["probability_haircut"])
    conservative_probability = min(empirical_low, model_probability)
    edge = conservative_probability - break_even
    if edge < p["min_edge"]:
        return None

    recent = context["price"].change(10)
    if _finite(recent) and recent * direction < -0.75 * sigma * math.sqrt(10.0):
        return None

    book = context.get("book")
    if book is not None:
        imbalance = book.imbalance(side)
        if _finite(imbalance) and imbalance < 0.0:
            return None

    return {
        "side": side,
        "amount": p["stake"],
        "hold_to_settlement": False,
        "reason": "positive_expected_value_filter",
        "metadata": {
            "estimated_probability": conservative_probability,
            "break_even_probability": break_even,
            "estimated_edge": edge,
            "history_total": len(comparable),
            "history_wins": wins,
            "entry_direction": direction,
        },
    }


def should_exit(context):
    """先修正全亏的尾部风险，同时保留优势持续时的结算收益。"""
    p = context["params"]
    profit = context["net_profit"]
    peak = context.get("peak_net_profit")
    if profit <= -p["hard_stop"]:
        return "pev_hard_stop"
    if profit >= p["take_profit"]:
        return "pev_take_profit"
    if _finite(peak) and peak >= p["trail_activate"] and peak - profit >= p["trail_giveback"]:
        return "pev_trailing_exit"

    position = context.get("position") or {}
    side = position.get("side")
    direction = 1 if side == "up" else -1 if side == "down" else 0
    distance = context.get("distance")
    remaining = context.get("remaining")
    sigma = context.get("volatility_per_s")
    if direction and _finite(distance):
        # 参考价穿过本局目标线，原始胜负逻辑已失效。
        if distance * direction <= 0:
            return "pev_target_crossed"
        if _finite(remaining) and _finite(sigma) and sigma > 0:
            minimum = p["invalidation_sigma"] * sigma * math.sqrt(max(remaining, 1.0))
            if distance * direction < minimum:
                return "pev_edge_invalidated"
    return None
