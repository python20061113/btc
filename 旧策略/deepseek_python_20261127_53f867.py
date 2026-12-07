# -*- coding: utf-8 -*-
"""05_极简终极版：1.5仓 / 0.80限价 / 极高胜率"""
ENABLED = True

STRATEGY = {
    "name": "05_全自动抢单放大器_唯一真神版", "mode": "momentum", 
    
    # 🚨 最终平衡点：1.5 仓位。
    # 既不会像 1.0 那样赚得太少，也不会像 2.0 那样在恶劣行情下击穿 5U 熔断。
    "stake": 1.5, 
    
    "entry_start": 3, "entry_end": 45, "lookback": 8,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120, 
    
    # 🚨 死神防线：最高 0.80。超过绝对不买，彻底杜绝 -0.9 的亏损单。
    "max_entry_ask": 0.80, 
    "min_entry_ask": 0.01, 
    
    "max_spread": 1.0, "tp": None, "exit_remaining": 45,
    "stop_loss": None,
    
    "flip_multiple": 1.0, "flip_min_impulse": 3.0, 
    
    # 赚 0.20（乘以1.5等于实赚 0.3U）立刻平仓
    "take_profit": 0.20,  
}


def _value(context, key):
    value = context.get(key)
    return float(value) if value is not None else 0.0


def decide(context):
    # 🚨 防重复锁：有了仓位就不加仓，防止仓位意外变成 3.0 击穿熔断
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
        if context["params"]["min_entry_ask"] <= ask <= context["params"]["max_entry_ask"]:
            candidates.append((side, ask))
            
    if not candidates:
        return None
        
    sides = {side for side, _ in candidates}
    side = preferred if preferred in sides else min(candidates, key=lambda item: item[1])[0]
    
    return {"side": side, "hold_to_settlement": False, "reason": "final_entry",
            "metadata": {"selection_score": score}}


def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    
    if profit >= p["take_profit"]:
        return "take_profit_0.20"
        
    if context["remaining"] <= p["exit_remaining"]:
        if profit > 0:
            return "time_exit_with_profit"
        return "mandatory_time_exit"
        
    return None