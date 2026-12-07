# -*- coding: utf-8 -*-
"""结构回撤 V2：回撤结束后的5/15秒均已恢复趋势方向才入场。"""
ENABLED = True
STRATEGY = {
    "name": "03_结构回撤波段V2", "mode": "momentum", "stake": 0.5,
    "entry_start": 65, "entry_end": 135, "lookback": 15,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 300, "min_entry_ask": 0.15, "max_entry_ask": 0.62,
    "max_spread": 0.025, "tp": None, "stop_loss": None,
    "exit_remaining": 105, "flip_multiple": 0.0, "flip_min_impulse": 9999,
    "min_distance_usd": 12.0, "min_impulse_sigma": 0.45,
    "hard_stop": 0.11, "take_profit": 0.07,
    "trail_activate": 0.045, "trail_giveback": 0.025,
}


def _sign(x):
    return 1 if x is not None and x > 0 else -1 if x is not None and x < 0 else 0


def decide(context):
    p, price = context["params"], context["price"]
    r5, r15, r30, r60 = (price.change(n) for n in (5, 15, 30, 60))
    slope, percentile = price.slope(60), price.percentile(window_seconds=90)
    if None in (r5, r15, r30, r60, slope, percentile):
        return None
    direction = _sign(r60)
    if not direction or any(_sign(x) != direction for x in (r5, r15, r30, slope, context.get("distance"))):
        return None
    sigma = context.get("volatility_per_s") or 1.0
    if abs(context.get("distance")) < p["min_distance_usd"]:
        return None
    if r15 * direction < p["min_impulse_sigma"] * sigma * (15 ** 0.5):
        return None
    # 只在区间中部恢复时进场，不追已到极值的价格。
    if not 0.30 <= percentile <= 0.70:
        return None
    if price.direction_changes(45, deadband=0.5) > 6:
        return None
    side = "up" if direction > 0 else "down"
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    if ask is None or bid is None or not p["min_entry_ask"] <= ask <= p["max_entry_ask"]:
        return None
    if ask < bid or ask - bid > p["max_spread"]:
        return None
    book = context.get("book")
    if book is not None and book.imbalance(side) is not None and book.imbalance(side) < 0.0:
        return None
    return {"side": side, "reason": "pullback_resumption", "metadata": {"percentile": percentile}}


def should_exit(context):
    p, profit = context["params"], context["net_profit"]
    if profit <= -p["hard_stop"]:
        return "swing_hard_stop"
    if profit >= p["take_profit"]:
        return "swing_take_profit"
    peak = context.get("peak_net_profit")
    if peak is not None and peak >= p["trail_activate"] and peak - profit >= p["trail_giveback"]:
        return "swing_trailing_exit"
    position = context.get("position") or {}
    direction = 1 if position.get("side") == "up" else -1 if position.get("side") == "down" else 0
    distance = context.get("distance")
    if direction and distance is not None and distance * direction <= 0:
        return "swing_target_crossed"
    return None
