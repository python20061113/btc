# -*- coding: utf-8 -*-
"""趋势盘口共识 V2：价格多周期与盘口必须同向。"""
import math

ENABLED = True
STRATEGY = {
    "name": "01_趋势盘口共识V2", "mode": "momentum", "stake": 0.5,
    "entry_start": 30, "entry_end": 125, "lookback": 15,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 180, "min_entry_ask": 0.12, "max_entry_ask": 0.64,
    "max_spread": 0.025, "tp": None, "stop_loss": None,
    "exit_remaining": 100, "flip_multiple": 0.0, "flip_min_impulse": 9999,
    "min_move_sigma": 0.85, "min_distance_usd": 15.0,
    "min_imbalance": 0.02, "min_ofi_fast": 0.10, "min_ofi_slow": 0.05,
    "take_profit": 0.08, "hard_stop": 0.12,
    "trail_activate": 0.05, "trail_giveback": 0.03,
}


def _sign(value):
    return 1 if value is not None and value > 0 else -1 if value is not None and value < 0 else 0


def _book_value(book, method, *args):
    fn = getattr(book, method, None)
    if not callable(fn):
        return None
    value = fn(*args)
    return value if isinstance(value, (int, float)) and math.isfinite(value) else None


def decide(context):
    p, price = context["params"], context["price"]
    r5, r15, r30, r60 = (price.change(n) for n in (5, 15, 30, 60))
    distance = context.get("distance")
    if None in (r5, r15, r30, r60, distance):
        return None
    trend = context.get("trend")
    direction = _sign(r60)
    # 拒绝“多数票”式的勉强信号；可用周期必须全部同向。
    if not direction or any(_sign(value) != direction for value in (r5, r15, r30, trend, distance)):
        return None
    if distance * direction < p["min_distance_usd"]:
        return None
    sigma = context.get("volatility_per_s")
    if sigma is not None and sigma > 0 and abs(r30) < p["min_move_sigma"] * sigma * math.sqrt(30):
        return None
    side = "up" if direction > 0 else "down"
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    if ask is None or bid is None or not p["min_entry_ask"] <= ask <= p["max_entry_ask"]:
        return None
    if ask < bid or ask - bid > p["max_spread"]:
        return None
    book = context.get("book")
    if book is not None:
        imbalance = _book_value(book, "imbalance", side)
        fast = _book_value(book, "order_flow_imbalance", side, 10)
        slow = _book_value(book, "order_flow_imbalance", side, 30)
        if imbalance is not None and imbalance < p["min_imbalance"]:
            return None
        if fast is not None and fast < p["min_ofi_fast"]:
            return None
        if slow is not None and slow < p["min_ofi_slow"]:
            return None
    return {"side": side, "reason": "strict_trend_book_consensus", "metadata": {"direction": direction}}


def should_exit(context):
    p, profit = context["params"], context["net_profit"]
    if profit <= -p["hard_stop"]:
        return "trend_hard_stop"
    if profit >= p["take_profit"]:
        return "trend_take_profit"
    peak = context.get("peak_net_profit")
    if peak is not None and peak >= p["trail_activate"] and peak - profit >= p["trail_giveback"]:
        return "trend_trailing_exit"
    position = context.get("position") or {}
    direction = 1 if position.get("side") == "up" else -1 if position.get("side") == "down" else 0
    distance = context.get("distance")
    if direction and distance is not None and distance * direction <= 0:
        return "trend_target_crossed"
    return None
