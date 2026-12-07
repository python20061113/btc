# -*- coding: utf-8 -*-
"""每局反应换边：每个完整局必入一次，盈利0.2退出，错误时只换边一次。"""
ENABLED = True

STRATEGY = {
    "name": "05_每局必入反应换边", "mode": "momentum", "stake": 1.0,
    "entry_start": 3, "entry_end": 45, "lookback": 8,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120, "max_entry_ask": 0.999, "min_entry_ask": 0.001,
    "max_spread": 1.0, "tp": None, "exit_remaining": 45,
    "stop_loss": None,
    # 模拟器已有的原子换边流程：先买对家，成交后再卖原仓；每局最多一次。
    "flip_multiple": 1.0, "flip_min_impulse": 3.0,
    "take_profit": 0.20,
}


def _value(context, key):
    value = context.get(key)
    return float(value) if value is not None else 0.0


def decide(context):
    price = context["price"]
    r5, r15, r30 = price.change(5), price.change(15), price.change(30)
    # 多周期加权，只负责选相对更合理的一侧，不用阈值拒绝整局。
    score = (r5 or 0.0) * 1.8 + (r15 or 0.0) + (r30 or 0.0) * 0.55
    score += _value(context, "trend") * 0.20 + _value(context, "prior_trend") * 0.10
    score += _value(context, "distance") * 0.08
    preferred = "up" if score > 0 else "down" if score < 0 else None

    candidates = []
    for side in ("up", "down"):
        ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
        if ask is None or bid is None:
            continue
        if context["params"]["min_entry_ask"] <= ask <= context["params"]["max_entry_ask"] and ask - bid <= context["params"]["max_spread"]:
            candidates.append((side, ask))
    if not candidates:
        return None
    sides = {side for side, _ in candidates}
    side = preferred if preferred in sides else min(candidates, key=lambda item: item[1])[0]
    return {"side": side, "hold_to_settlement": False, "reason": "mandatory_round_entry",
            "metadata": {"selection_score": score}}


def should_exit(context):
    if context["net_profit"] >= context["params"]["take_profit"]:
        return "mandatory_take_profit_0.20"
    if context["remaining"] <= context["params"]["exit_remaining"]:
        return "mandatory_time_exit"
    return None
