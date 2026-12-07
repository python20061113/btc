# -*- coding: utf-8 -*-
"""10_公允价值偏离狙击"""
ENABLED = True

STRATEGY = {
    "name": "10_公允价值偏离狙击", "mode": "momentum",
    "stake": 1.0,
    "entry_start": 90, "entry_end": 240,   # 偏后期，前3分钟公允价值模型更可靠
    "lookback": 15, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.78, "min_entry_ask": 0.20, "max_spread": 0.05,
    "tp": None, "exit_remaining": 40, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,

    "fair_value_gap": 0.10,      # 理论价 - 市场ask 的最小偏离
    "dynamic_stop_ratio": 0.85   # 公允价值跌破入场成本*此比例时止损
}


def _estimate_fair_value(context):
    """简易 Black-Scholes 思路：用距离/波动率估算方向概率"""
    distance = context.get("distance")
    sigma = context.get("volatility_per_s")
    remaining = context.get("remaining")
    if distance is None or sigma is None or sigma <= 0 or remaining is None or remaining <= 0:
        return None
    import math
    z = distance / (sigma * math.sqrt(remaining))
    # 正态CDF近似
    prob_up = 0.5 * (1 + math.erf(z / math.sqrt(2)))
    return prob_up


def decide(context):
    if context.get("position"):
        return None

    p = context["params"]
    prob_up = _estimate_fair_value(context)
    if prob_up is None:
        return None

    # 1. 判断哪边被低估
    up_ask = context.get("up_ask")
    down_ask = context.get("down_ask")
    if up_ask is None or down_ask is None:
        return None

    fair_up = prob_up
    fair_down = 1.0 - prob_up

    candidates = []
    if fair_up - up_ask >= p["fair_value_gap"]:
        candidates.append(("up", up_ask, fair_up))
    if fair_down - down_ask >= p["fair_value_gap"]:
        candidates.append(("down", down_ask, fair_down))

    if not candidates:
        return None

    side, ask, fair = max(candidates, key=lambda x: x[2] - x[1])

    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]):
        return None
    bid = context.get(side + "_bid")
    if bid is None or ask - bid > p["max_spread"]:
        return None

    return {"side": side, "hold_to_settlement": False,
            "reason": "fair_value_gap_snipe",
            "metadata": {"fair": round(fair, 3), "ask": round(ask, 3)}}


def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    position = context.get("position") or {}
    meta = position.get("metadata") or {}
    entry_ask = meta.get("ask") if meta else None

    # 动态止损：公允价值跌回入场成本以下一定比例
    if entry_ask is not None:
        current_fair = _estimate_fair_value(context)
        side = position.get("side")
        if current_fair is not None and side:
            fair_for_side = current_fair if side == "up" else (1.0 - current_fair)
            if fair_for_side < entry_ask * p["dynamic_stop_ratio"]:
                return "fair_value_dropped"

    if profit >= 0.22:
        return "fair_value_converged"
    if context["remaining"] <= p["exit_remaining"]:
        return "time_exit_with_profit" if profit > 0 else "mandatory_time_exit"
    return None