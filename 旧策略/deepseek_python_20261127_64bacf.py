# -*- coding: utf-8 -*-
"""11_多因子自适应共振"""

ENABLED = True

STRATEGY = {
    "name": "11_多因子自适应共振",
    "mode": "momentum",
    "stake": 1.5,
    "entry_start": 15, "entry_end": 200,
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.78, "min_entry_ask": 0.15, "max_spread": 0.04,
    "tp": None, "exit_remaining": 45, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,

    "min_votes_normal": 4,
    "min_votes_choppy": 5,
    "chop_threshold": 0.70
}

def decide(context):
    if context.get("position"):
        return None

    p = context["params"]
    price = context["price"]
    book = context["book"]

    r15 = price.change(15)
    r30 = price.change(30)
    slope = price.slope(60)
    pct = price.percentile(window_seconds=90)
    imb_up = book.imbalance("up")
    imb_down = book.imbalance("down")
    ofi_up = book.order_flow_imbalance("up", 10)
    ofi_down = book.order_flow_imbalance("down", 10)
    distance = context.get("distance")

    if None in (r15, r30, slope, pct, imb_up, imb_down, ofi_up, ofi_down, distance):
        return None

    # 计算方向效率比（Chop 代理指标）
    net_movement = abs(price.change(30) or 0.0)
    values = price.values(30)
    travel = 0.0
    if values and len(values) > 1:
        travel = sum(abs(values[i] - values[i - 1]) for i in range(1, len(values)))
    efficiency = net_movement / travel if travel > 0 else 1.0
    chop = 1.0 - efficiency

    required_votes = p["min_votes_choppy"] if chop > p["chop_threshold"] else p["min_votes_normal"]

    up_votes = 0
    down_votes = 0

    # 核心因子加权计票
    if r15 > 0: up_votes += 1
    elif r15 < 0: down_votes += 1

    if r30 > 0: up_votes += 1
    elif r30 < 0: down_votes += 1

    if slope > 0: up_votes += 1
    elif slope < 0: down_votes += 1

    if pct < 0.75: up_votes += 1
    elif pct > 0.25: down_votes += 1

    if imb_up > imb_down: up_votes += 1
    elif imb_down > imb_up: down_votes += 1

    if ofi_up > ofi_down: up_votes += 1
    elif ofi_down > ofi_up: down_votes += 1

    if distance > 0: up_votes += 1
    elif distance < 0: down_votes += 1

    if up_votes >= required_votes and down_votes <= 1:
        side = "up"
    elif down_votes >= required_votes and up_votes <= 1:
        side = "down"
    else:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if ask is None or bid is None:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or ask - bid > p["max_spread"]:
        return None

    return {
        "side": side,
        "hold_to_settlement": False,
        "reason": "adaptive_consensus",
        "metadata": {"votes": up_votes if side == "up" else down_votes, "chop": round(chop, 2)}
    }

def should_exit(context):
    if context["net_profit"] >= 0.20:
        return "consensus_target_hit"
    if context["remaining"] <= 45:
        return "time_exit_with_profit" if context["net_profit"] > 0 else "mandatory_time_exit"
    return None