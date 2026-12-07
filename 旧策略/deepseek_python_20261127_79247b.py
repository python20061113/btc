# -*- coding: utf-8 -*-
"""13_波动率压缩突破"""
ENABLED = True

STRATEGY = {
    "name": "13_波动率压缩突破", "mode": "momentum",
    "stake": 1.0,
    "entry_start": 20, "entry_end": 180,
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.78, "min_entry_ask": 0.15, "max_spread": 0.05,
    "tp": None, "exit_remaining": 45, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,

    "vol_compress_ratio": 0.60,   # 近期波动率低于更早窗口的此比例，视为压缩
    "range_threshold": 0.002,     # 压缩后极差小于此值（0.2%）
    "breakout_buffer": 0.001      # 突破极值外的小缓冲，确认非假突破
}


def decide(context):
    if context.get("position"):
        return None

    p = context["params"]
    price = context["price"]

    # 1. 波动率压缩检测
    vol_recent = price.realized_volatility(30)
    vol_before = price.realized_volatility(120)
    if vol_recent is None or vol_before is None or vol_before <= 0:
        return None
    if vol_recent / vol_before > p["vol_compress_ratio"]:
        return None  # 波动率还不够压缩

    # 2. 极差压缩检测
    extrema = price.extrema(30)
    if extrema is None:
        return None
    current = price.current
    range_pct = extrema.get("range", 0) / max(current, 1e-9)
    if range_pct > p["range_threshold"]:
        return None  # 区间还不够窄

    # 3. 突破方向判定
    r5 = price.change(5)
    if r5 is None:
        return None

    upper = extrema.get("max", 0)
    lower = extrema.get("min", 0)

    if current > upper * (1 + p["breakout_buffer"]) and r5 > 0:
        side = "up"
        reason = "vol_compress_up_break"
    elif current < lower * (1 - p["breakout_buffer"]) and r5 < 0:
        side = "down"
        reason = "vol_compress_down_break"
    else:
        return None

    ask = context.get(side + "_ask")
    if ask is None or not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]):
        return None
    bid = context.get(side + "_bid")
    if bid is None or ask - bid > p["max_spread"]:
        return None

    return {"side": side, "hold_to_settlement": False,
            "reason": reason,
            "metadata": {"vol_ratio": round(vol_recent / vol_before, 2),
                         "range_pct": round(range_pct, 4)}}


def should_exit(context):
    profit = context["net_profit"]
    peak = context.get("peak_net_profit")
    if profit >= 0.25:
        return "vol_breakout_tp"
    if peak is not None and peak >= 0.15 and profit <= peak - 0.08:
        return "vol_breakout_trail"
    if context["remaining"] <= 45:
        return "time_exit_with_profit" if profit > 0 else "mandatory_time_exit"
    return None