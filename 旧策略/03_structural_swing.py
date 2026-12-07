# -*- coding: utf-8 -*-
"""二分钟结构波段：忽略首分钟，在持续方向的回撤结束处入场。"""
ENABLED = True

STRATEGY = {
    "name": "03_二分钟结构波段", "mode": "momentum", "stake": 1.0,
    "entry_start": 60, "entry_end": 150, "lookback": 15,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 300, "max_entry_ask": 0.66, "min_entry_ask": 0.15,
    "max_spread": 0.04, "tp": None, "exit_remaining": 95,
    "stop_loss": None, "flip_multiple": 0, "flip_min_impulse": 9999,
    "trail_activation": 0.09, "trail_giveback": 0.045, "hard_stop": 0.20,
}


def _sign(value):
    return 1 if value is not None and value > 0 else -1 if value is not None and value < 0 else 0


def decide(context):
    p, price = context["params"], context["price"]
    r5, r15, r30, r60 = (price.change(n) for n in (5, 15, 30, 60))
    slope = price.slope(60)
    percentile = price.percentile(window_seconds=90)
    if None in (r5, r15, r30, r60, slope, percentile) or not r60:
        return None
    direction = _sign(r60)
    if _sign(r30) != direction or _sign(slope) != direction or _sign(context.get("distance")) != direction:
        return None
    # 15秒仍体现回撤，5秒已重新转回主趋势，形成可验证的局部低/高点。
    sigma = context.get("volatility_per_s") or 1.0
    if r15 * direction > 0.25 * sigma * (15 ** 0.5) or r5 * direction <= 0:
        return None
    if direction > 0 and percentile > 0.78:
        return None
    if direction < 0 and percentile < 0.22:
        return None
    if price.direction_changes(45, deadband=0.5) > 8:
        return None
    side = "up" if direction > 0 else "down"
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    if ask is None or bid is None or not p["min_entry_ask"] <= ask <= p["max_entry_ask"] or ask - bid > p["max_spread"]:
        return None
    if context["book"].imbalance(side) < -0.25:
        return None
    return {"side": side, "reason": "confirmed_structural_pullback",
            "metadata": {"percentile": percentile, "slope": slope}}


def should_exit(context):
    p, profit, peak = context["params"], context["net_profit"], context.get("peak_net_profit")
    if profit <= -p["hard_stop"]:
        return "structural_hard_stop"
    if peak is not None and peak >= p["trail_activation"] and profit <= peak - p["trail_giveback"]:
        return "structural_trailing_exit"
    if profit >= 0.18:
        return "structural_take_profit"
    if context["remaining"] <= p["exit_remaining"]:
        return "structural_time_exit"
    return None
