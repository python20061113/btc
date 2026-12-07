# -*- coding: utf-8 -*-
"""11_MultiFactor_v3：斩断高价毒药，极致共振"""
ENABLED = True

STRATEGY = {
    "name": "11_MultiFactor_v3",
    "mode": "momentum",
    "stake": 1.0,
    "entry_start": 15, "entry_end": 180, # 缩短到180秒，尾盘不玩
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.72, # 🚨 核心：只买便宜的，绝不接盘高价单
    "min_entry_ask": 0.15, "max_spread": 0.04,
    "tp": None, "exit_remaining": 45, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,

    "min_votes": 5,       # 🚨 必须 5 票极度共振才出手
    "slope_window": 60,
    "percentile_window": 90
}

def decide(context):
    if context.get("position"):
        return None

    p = context["params"]
    price = context["price"]
    book = context["book"]

    r5 = price.change(5)
    r15 = price.change(15)
    r30 = price.change(30)
    if None in (r5, r15, r30): return None

    slope = price.slope(p["slope_window"])
    pct = price.percentile(window_seconds=p["percentile_window"])
    imb_up = book.imbalance("up")
    imb_down = book.imbalance("down")
    ofi_up = book.order_flow_imbalance("up", 10)
    ofi_down = book.order_flow_imbalance("down", 10)
    distance = context.get("distance")

    if None in (slope, pct, imb_up, imb_down, ofi_up, ofi_down, distance): return None

    factors = []
    factors.append(1 if r5 > 0 else -1)
    factors.append(1 if r15 > 0 else -1)
    factors.append(1 if r30 > 0 else -1)
    factors.append(1 if slope > 0 else -1)
    factors.append(1 if pct < 0.80 else -1)      
    factors.append(1 if imb_up > imb_down else -1)
    factors.append(1 if ofi_up > ofi_down else -1)
    factors.append(1 if distance > 0 else -1)

    up_votes = sum(1 for f in factors if f > 0)
    down_votes = sum(1 for f in factors if f < 0)

    if up_votes >= p["min_votes"] and up_votes > down_votes:
        side = "up"
    elif down_votes >= p["min_votes"] and down_votes > up_votes:
        side = "down"
    else:
        return None

    ask = context.get(side + "_ask")
    if ask is None or not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]):
        return None
    bid = context.get(side + "_bid")
    if bid is None or ask - bid > p["max_spread"]:
        return None

    return {"side": side, "hold_to_settlement": False,
            "reason": "consensus_v3",
            "metadata": {"up_votes": up_votes, "down_votes": down_votes}}

def should_exit(context):
    profit = context["net_profit"]
    if profit >= 0.20:
        return "consensus_tp"
    if context["remaining"] <= 45:
        return "time_exit_with_profit" if profit > 0 else "mandatory_time_exit"
    return None