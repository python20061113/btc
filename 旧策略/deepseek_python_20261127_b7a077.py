# -*- coding: utf-8 -*-
"""11_MultiFactor_v4：瘦身版，只抓大趋势"""
ENABLED = True

STRATEGY = {
    "name": "11_MultiFactor_v4",
    "mode": "momentum",
    "stake": 1.0,
    "entry_start": 15, "entry_end": 200, 
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.76, # 提升到0.76，给好单留点空间
    "min_entry_ask": 0.15, "max_spread": 0.04,
    "tp": None, "exit_remaining": 45, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,
    "min_votes": 3,       # 降到 3 票，但因子变强了
}

def decide(context):
    if context.get("position"):
        return None

    p = context["params"]
    price = context["price"]
    book = context["book"]

    # 只保留三大核心因子：斜率、短动量、盘口
    r15 = price.change(15)
    slope = price.slope(60)
    imb_up = book.imbalance("up")
    imb_down = book.imbalance("down")
    distance = context.get("distance")

    if None in (r15, slope, imb_up, imb_down, distance): return None

    factors = []
    factors.append(1 if r15 > 0 else -1)
    factors.append(1 if slope > 0 else -1)
    factors.append(1 if imb_up > imb_down else -1)
    factors.append(1 if distance > 0 else -1)

    up_votes = sum(1 for f in factors if f > 0)
    down_votes = sum(1 for f in factors if f < 0)

    if up_votes >= 3 and down_votes <= 1:
        side = "up"
    elif down_votes >= 3 and up_votes <= 1:
        side = "down"
    else:
        return None

    ask = context.get(side + "_ask")
    if ask is None or not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]): return None
    bid = context.get(side + "_bid")
    if bid is None or ask - bid > p["max_spread"]: return None

    return {"side": side, "hold_to_settlement": False,
            "reason": "consensus_v4",
            "metadata": {"votes": up_votes if side == "up" else down_votes}}

def should_exit(context):
    if context["net_profit"] >= 0.20:
        return "take_profit_0.20"
    if context["remaining"] <= 45:
        return "time_exit_with_profit" if context["net_profit"] > 0 else "mandatory_time_exit"
    return None