# -*- coding: utf-8 -*-
"""11_多因子趋势共识"""
ENABLED = True

STRATEGY = {
    "name": "11_多因子趋势共识", "mode": "momentum",
    "stake": 1.0,
    "entry_start": 15, "entry_end": 180,
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.82, "min_entry_ask": 0.15, "max_spread": 0.05,
    "tp": None, "exit_remaining": 45, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,

    "min_votes": 3,           # 至少3个因子同向才开仓
    "slope_window": 60,
    "percentile_window": 90
}


def decide(context):
    if context.get("position"):
        return None

    p = context["params"]
    price = context["price"]
    book = context["book"]

    # 因子1-3：价格动量
    r5 = price.change(5)
    r15 = price.change(15)
    r30 = price.change(30)
    if None in (r5, r15, r30):
        return None

    # 因子4：线性趋势斜率
    slope = price.slope(p["slope_window"])
    # 因子5：价格分位（强趋势中不应在极端反向端）
    pct = price.percentile(window_seconds=p["percentile_window"])
    # 因子6：盘口深度不平衡
    imb_up = book.imbalance("up")
    imb_down = book.imbalance("down")
    # 因子7：短期OFI
    ofi_up = book.order_flow_imbalance("up", 10)
    ofi_down = book.order_flow_imbalance("down", 10)
    # 因子8：距离方向
    distance = context.get("distance")

    if None in (slope, pct, imb_up, imb_down, ofi_up, ofi_down, distance):
        return None

    factors = []
    # up方向投票
    factors.append(1 if r5 > 0 else -1)
    factors.append(1 if r15 > 0 else -1)
    factors.append(1 if r30 > 0 else -1)
    factors.append(1 if slope > 0 else -1)
    factors.append(1 if pct < 0.80 else -1)      # 分位太高时对up投反对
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
            "reason": "consensus_vote",
            "metadata": {"up_votes": up_votes, "down_votes": down_votes}}


def should_exit(context):
    profit = context["net_profit"]
    if profit >= 0.20:
        return "consensus_tp"
    if context["remaining"] <= 45:
        return "time_exit_with_profit" if profit > 0 else "mandatory_time_exit"
    return None