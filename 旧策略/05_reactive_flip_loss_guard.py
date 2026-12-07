# -*- coding: utf-8 -*-
"""05 策略层风控候选版：保留原入场评分，限制投入和单局亏损。

只依赖现有 STRATEGY / decide / should_exit 接口。阈值需用历史回测验证。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "05_反应换边限损版", "mode": "momentum", "stake": 1.0,
    "entry_start": 3, "entry_end": 45, "lookback": 8,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120,
    "min_entry_ask": 0.03, "max_entry_ask": 0.90,
    "max_spread": 0.06, "tp": None, "stop_loss": None,
    "exit_remaining": 120,
    # 首仓 1 U，最多再买 1 U 对家；不再使用 3 U + 3 U。
    "flip_multiple": 1.0, "flip_min_impulse": 3.0,
    "take_profit": 0.20,
    "loss_per_usdt": 0.30,
    "max_loss": 0.55,
}


def _value(context, key):
    value = context.get(key)
    try:
        number = float(value)
        return number if math.isfinite(number) else 0.0
    except (TypeError, ValueError):
        return 0.0


def decide(context):
    """保持原 05 的方向评分，不用新的分数门槛筛掉整局。"""
    price, p = context["price"], context["params"]
    r5, r15, r30 = price.change(5), price.change(15), price.change(30)
    score = (r5 or 0.0) * 1.8 + (r15 or 0.0) + (r30 or 0.0) * 0.55
    score += _value(context, "trend") * 0.20 + _value(context, "prior_trend") * 0.10
    score += _value(context, "distance") * 0.08
    preferred = "up" if score > 0 else "down" if score < 0 else None

    candidates = []
    for side in ("up", "down"):
        ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
        if ask is None or bid is None:
            continue
        if p["min_entry_ask"] <= ask <= p["max_entry_ask"] and 0 <= ask - bid <= p["max_spread"]:
            candidates.append((side, ask))
    if not candidates:
        return None
    sides = {side for side, _ in candidates}
    side = preferred if preferred in sides else min(candidates, key=lambda item: item[1])[0]
    return {"side": side, "hold_to_settlement": False, "reason": "reactive_flip_loss_guard",
            "metadata": {"selection_score": score}}


def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    # gross_cost 是累计买入金额；换边后允许的亏损略增加，但总上限 0.55 U。
    cost = context.get("gross_cost") or p["stake"]
    loss_limit = min(p["max_loss"], p["loss_per_usdt"] * cost)
    if profit <= -loss_limit:
        return "reactive_loss_guard"
    if profit >= p["take_profit"]:
        return "reactive_take_profit"
    if context["remaining"] <= p["exit_remaining"]:
        return "reactive_early_time_exit"
    return None
