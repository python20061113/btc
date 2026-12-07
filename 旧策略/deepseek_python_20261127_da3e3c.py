# -*- coding: utf-8 -*-
"""05_极端风控_高盈亏比反击版"""
ENABLED = True

STRATEGY = {
    "name": "05_极端风控_反击版", "mode": "momentum", 
    
    # 基础仓位1.0，特殊局系统会自动加成2.0
    "stake": 1.0, 
    
    "entry_start": 3, "entry_end": 45, "lookback": 8,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120, 
    
    # 🚨 致命防线：最高只买 0.80！
    # 超过 0.80 的单子，赔率太差（赢了赚点芝麻，输了亏大钱），全部不要！
    "max_entry_ask": 0.80, 
    "min_entry_ask": 0.20, 
    
    "max_spread": 1.0, "tp": None, "exit_remaining": 45,
    "stop_loss": None,
    
    "flip_multiple": 1.0, "flip_min_impulse": 3.0, 
    
    # 死板止盈
    "take_profit": 0.20,  
}

def _value(context, key):
    value = context.get(key)
    return float(value) if value is not None else 0.0

def decide(context):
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
    side = preferred if preferred in sides else None
    
    if side is None:
        return None
    
    # 获取当前方向的具体买价
    current_ask = next(ask for s, ask in candidates if s == side)
    
    # 🚨 动态仓位引擎：如果买价极度安全（<0.75），并且打分极强，自动加码到 2.0
    # 这样即使爆仓，单局最多亏 1.5U，绝杀不了 5U 熔断线。
    weight = 1.0
    if current_ask <= 0.75 and abs(score) > 5.0:
        weight = 2.0
        
    return {"side": side, "hold_to_settlement": False, "reason": "safe_sniper",
            "metadata": {"selection_score": score, "weight": weight, "ask": current_ask}}

# 如果你的系统支持 weight 动态调整，这里可以返回。如果不支持，会在外部计算。
def position_size(context):
    return 1.0

def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    
    if profit >= p["take_profit"]:
        return "amplified_take_profit_0.20"
        
    if context["remaining"] <= p["exit_remaining"]:
        if profit > 0:
            return "time_exit_with_profit"
        return "mandatory_time_exit"
        
    return None