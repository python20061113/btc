# -*- coding: utf-8 -*-
"""05_全自动抢单放大器：信任高胜率，直接上仓位"""
ENABLED = True

STRATEGY = {
    "name": "05_全自动抢单放大器", "mode": "momentum", 
    
    # 🚨 核心：既然胜率高，直接上 3.0 甚至 5.0 的仓位（取决于你的本金承受力）
    # 你手动赚 0.2，现在一局赚 0.6 到 1.0
    "stake": 3.0, 
    
    "entry_start": 60, "entry_end": 120, "lookback": 8,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120, 
    
    # 🚨 彻底释放：不限制最高价，只要你看准了，0.99 也敢买，只要底层换边快
    "max_entry_ask": 0.99, "min_entry_ask": 0.01, 
    "max_spread": 1.0, "tp": None, "exit_remaining": 45,
    "stop_loss": None,
    
    # 🚨 触发极速：稍微加点敏感度，比底层默认稍微快一点
    "flip_multiple": 1.0, "flip_min_impulse": 2.0, 
    
    "take_profit": 0.20,  # 就是吃 0.20！
}


def _value(context, key):
    value = context.get(key)
    return float(value) if value is not None else 0.0


def decide(context):
    price = context["price"]
    r5, r15, r30 = price.change(5), price.change(15), price.change(30)
    
    # 完全信任你的基础动量打分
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
    
    return {"side": side, "hold_to_settlement": False, "reason": "mandatory_round_entry",
            "metadata": {"selection_score": score}}


def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    
    # 只要利润达标，立刻落袋，绝不拖泥带水
    if profit >= p["take_profit"]:
        return "amplified_take_profit_0.20"
        
    # 尾盘有利润带利润跑，没利润强制平
    if context["remaining"] <= p["exit_remaining"]:
        if profit > 0:
            return "time_exit_with_profit"
        return "mandatory_time_exit"
        
    return None
