# -*- coding: utf-8 -*-
"""05_暴利纯策略版：高盈亏比 + 抛硬币过滤 + 动态止盈"""
ENABLED = True

STRATEGY = {
    "name": "05_每局必入反应换边_暴利版", "mode": "momentum", 
    
    # 固定仓位，纯靠策略胜率和盈亏比打
    "stake": 3.0, 
    
    "entry_start": 3, "entry_end": 45, "lookback": 8,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120, 
    
    # 核心过滤：拒绝 0.94 以上的天价局，保留合理的暴利空间
    "max_entry_ask": 0.94, "min_entry_ask": 0.20, 
    "max_spread": 1.0, "tp": None, "exit_remaining": 45,
    "stop_loss": None,
    
    # 底层换边机制完全保留
    "flip_multiple": 1.0, "flip_min_impulse": 3.0,
    
    # 动态止盈参数
    "take_profit_normal": 0.20,  # 普通局目标
    "take_profit_super": 0.40,   # 单边暴利局目标
}


def _value(context, key):
    value = context.get(key)
    return float(value) if value is not None else 0.0


def decide(context):
    price = context["price"]
    r5, r15, r30 = price.change(5), price.change(15), price.change(30)
    
    # 多周期共振打分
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
        
    # 🚨 关键过滤：如果两边价格极近（< 0.10），说明是纯震荡的抛硬币局，直接放弃
    if len(candidates) == 2:
        ask_up = next(a for s, a in candidates if s == "up")
        ask_down = next(a for s, a in candidates if s == "down")
        if abs(ask_up - ask_down) < 0.10: 
            return None
            
    sides = {side for side, _ in candidates}
    side = preferred if preferred in sides else min(candidates, key=lambda item: item[1])[0]
    
    return {"side": side, "hold_to_settlement": False, "reason": "mandatory_round_entry",
            "metadata": {"selection_score": score}}


def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    peak = context.get("peak_net_profit")
    
    # 1. 暴利局追踪：如果曾冲到 0.40，只要回落 0.10 立刻跑，锁住大头利润
    if peak is not None and peak >= p["take_profit_super"]:
        if profit <= peak - 0.10:
            return "super_trailing_exit"
        return None  # 没回落就继续拿
        
    # 2. 普通局止盈
    if profit >= p["take_profit_normal"]:
        return "normal_take_profit"
        
    # 3. 尾盘强制结算：最后 45 秒只要盈利就跑，绝不留给系统结算
    if context["remaining"] <= p["exit_remaining"]:
        if profit > 0:
            return "time_exit_with_profit"
        return "mandatory_time_exit"
        
    return None