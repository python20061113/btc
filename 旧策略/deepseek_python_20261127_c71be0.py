# -*- coding: utf-8 -*-
"""05_全自动抢单放大器_防重复版"""
ENABLED = True

STRATEGY = {
    "name": "05_全自动抢单放大器_防重复版", "mode": "momentum", 
    
    # 死死锁定 1.0 下注金额
    "stake": 1.0, 
    
    "entry_start": 3, "entry_end": 45, "lookback": 8,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120, 
    
    # 🚨 理智上限：只买到 0.84，放弃高价毒药
    "max_entry_ask": 0.84, 
    "min_entry_ask": 0.01, 
    
    "max_spread": 1.0, "tp": None, "exit_remaining": 45,
    "stop_loss": None,
    
    "flip_multiple": 1.0, "flip_min_impulse": 3.0, 
    
    # 🚨 回归你的神级逻辑：赚 0.20 立刻跑，绝不多拿
    "take_profit": 0.20,  
}


def _value(context, key):
    value = context.get(key)
    return float(value) if value is not None else 0.0


def decide(context):
    # 🚨 核心补丁：如果当前已经有持仓，直接返回 None，绝对不加仓！
    if context.get("position") or context.get("up_position") or context.get("down_position"):
        return None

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
    
    # 赚 0.20 直接平仓
    if profit >= p["take_profit"]:
        return "fast_take_profit_0.20"
        
    # 尾盘保护
    if context["remaining"] <= p["exit_remaining"]:
        if profit > 0:
            return "time_exit_with_profit"
        return "mandatory_time_exit"
        
    return None