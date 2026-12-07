# -*- coding: utf-8 -*-
"""05_全自动抢单放大器_利润拉满版"""
ENABLED = True

STRATEGY = {
    "name": "05_全自动抢单放大器_利润拉满", "mode": "momentum", 
    
    # 如果你外部没有乘以倍数，并且本金够，可以改成 1.5
    "stake": 1.0, 
    
    "entry_start": 3, "entry_end": 45, "lookback": 8,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120, 
    
    # 保持理智锁：最高只买到 0.88
    "max_entry_ask": 0.88, "min_entry_ask": 0.01, 
    "max_spread": 1.0, "tp": None, "exit_remaining": 45,
    "stop_loss": None,
    
    "flip_multiple": 1.0, "flip_min_impulse": 3.0, 
    
    # ── 新增：动态止盈参数 ──
    "trailing_activation": 0.15, # 赚到 0.15 激活追踪
    "trailing_giveback": 0.05,   # 回落 0.05 就跑（保底锁住 0.10 的利润）
    "absolute_tp": 0.50,         # 如果真冲到 0.50，直接落袋，不等回落
}


def _value(context, key):
    value = context.get(key)
    return float(value) if value is not None else 0.0


def decide(context):
    price = context["price"]
    r5, r15, r30 = price.change(5), price.change(15), price.change(30)
    
    score = (r5 or 0.0) * 2.2 + (r15 or 0.0) * 1.0 + (r30 or 0.0) * 0.55
    score += _value(context, "trend") * 0.20 + _value(context, "prior_trend") * 0.10
    score += _value(context, "distance") * 0.08
    
    preferred = "up" if score > 0 else "down" if score < 0 else None

    candidates = []
    for side in ("up", "down"):
        ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
        if ask is None or bid is None:
            continue
        if context["params"]["min_entry_ask"] <= ask <= context["params"]["max_entry_ask"] and ask - bid <= context["params"]["max_spread"]:
            candidates.append((side, ask))
            
    if not candidates:
        return None
        
    sides = {side for side, _ in candidates}
    side = preferred if preferred in sides else min(candidates, key=lambda item: item[1])[0]
    
    return {"side": side, "hold_to_settlement": False, "reason": "mandatory_round_entry",
            "metadata": {"selection_score": score}}


def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    peak = context.get("peak_net_profit")
    
    # 1. 极限落袋：如果真吃到 0.50，直接跑，不贪了
    if profit >= p["absolute_tp"]:
        return "absolute_take_profit"

    # 2. 追踪止盈：如果曾经赚过 0.15，回落 0.05 就走，锁住大肉
    if peak is not None and peak >= p["trailing_activation"]:
        if profit <= peak - p["trailing_giveback"]:
            return "trailing_profit_lock"

    # 3. 尾盘保护：最后 45 秒，有利润就跑，没利润强平
    if context["remaining"] <= p["exit_remaining"]:
        if profit > 0:
            return "time_exit_with_profit"
        return "mandatory_time_exit"
        
    return None