# -*- coding: utf-8 -*-
"""09_盘口OFI压力失衡狙击"""

ENABLED = True

STRATEGY = {
    "name": "09_盘口OFI压力失衡狙击",
    "mode": "momentum",
    "stake": 1.0,
    "entry_start": 10, "entry_end": 220,
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.82, "min_entry_ask": 0.15, "max_spread": 0.04,
    "tp": None, "exit_remaining": 45, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,

    "ofi_fast_window": 10,
    "ofi_slow_window": 30,
    "min_ofi_fast": 0.60,
    "min_ofi_acceleration": 0.20,
    "max_price_lag_gap": 0.06
}

def decide(context):
    if context.get("position"):
        return None

    book = context["book"]
    p = context["params"]

    fast_up = book.order_flow_imbalance("up", window_seconds=p["ofi_fast_window"])
    slow_up = book.order_flow_imbalance("up", window_seconds=p["ofi_slow_window"])
    fast_down = book.order_flow_imbalance("down", window_seconds=p["ofi_fast_window"])
    slow_down = book.order_flow_imbalance("down", window_seconds=p["ofi_slow_window"])

    if None in (fast_up, slow_up, fast_down, slow_down):
        return None

    net_fast = fast_up - fast_down
    net_slow = slow_up - slow_down
    acceleration = net_fast - net_slow

    if abs(net_fast) < p["min_ofi_fast"] or acceleration * net_fast < p["min_ofi_acceleration"]:
        return None

    side = "up" if net_fast > 0 else "down"
    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if ask is None or bid is None:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or ask - bid > p["max_spread"]:
        return None

    implied_fair = 0.50 + min(abs(net_fast) * 0.20 + acceleration * 0.10, 0.30)
    if implied_fair - ask < p["max_price_lag_gap"]:
        return None

    return {
        "side": side,
        "hold_to_settlement": False,
        "reason": "ofi_acceleration_snipe",
        "metadata": {"net_fast": round(net_fast, 3), "acc": round(acceleration, 3)}
    }

def should_exit(context):
    if context["net_profit"] >= 0.20:
        return "ofi_snipe_target_hit"
    if context["remaining"] <= 40:
        return "time_exit_with_profit" if context["net_profit"] > 0 else "mandatory_time_exit"
    return None