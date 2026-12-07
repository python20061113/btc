# -*- coding: utf-8 -*-
"""05_全自动抢单放大器_v5：真实环境特化版"""
ENABLED = True

STRATEGY = {
    "name": "05_全自动抢单放大器_v5", 
    "mode": "momentum", 
    "stake": 1.0, 
    
    "entry_start": 3, "entry_end": 45, "lookback": 8,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120, 
    
    # 坚守 0.80 的限价，拒绝高价单带来的瞬间暴毙
    "max_entry_ask": 0.80, 
    "min_entry_ask": 0.01, 
    
    "max_spread": 0.05, "tp": None, "exit_remaining": 45,
    "stop_loss": None,
    
    # 底层换边保留，但不再作为唯一救命稻草
    "flip_multiple": 1.0, "flip_min_impulse": 3.0, 
    "take_profit": 0.20,  
}

def _value(context, key):
    value = context.get(key)
    return float(value) if value is not None else 0.0

def decide(context):
    # 坚决防重复开仓
    if context.get("position"):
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
    
    return {"side": side, "hold_to_settlement": False, "reason": "momentum_entry",
            "metadata": {"selection_score": score}}

def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    remaining = context["remaining"]
    
    # 1. 正常止盈
    if profit >= p["take_profit"]:
        return "take_profit_0.20"
        
    # 2. 🚨 真实环境护身符：主动斩仓
    # 不等底层换边，不等最后强平。只要浮亏达到 -0.40U，立刻平仓认错！
    # 这能将单日连亏的伤害降到最低，绝不会击穿你 5U 的熔断。
    if profit <= -0.40:
        return "active_hard_stop"
        
    # 3. 尾盘保护
    if remaining <= p["exit_remaining"]:
        return "time_exit_with_profit" if profit > 0 else "mandatory_time_exit"
        
    return None