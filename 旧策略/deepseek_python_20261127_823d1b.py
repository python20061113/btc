# -*- coding: utf-8 -*-
"""05_真神抢救版_v6：防滑点极速止损 + 冷却"""
ENABLED = True

STRATEGY = {
    "name": "05_真神抢救版_v6", 
    "mode": "momentum", 
    "stake": 1.0, 
    
    "entry_start": 3, "entry_end": 45, "lookback": 8,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120, 
    
    # 🚨 核心1：压低买入限价，只买便宜的，拒绝高价滑点
    "max_entry_ask": 0.75, 
    "min_entry_ask": 0.01, 
    
    "max_spread": 0.05, "tp": None, "exit_remaining": 45,
    "stop_loss": None,
    
    # 🚨 核心2：关掉换边，防止底层换边卡死
    "flip_multiple": 0, 
    "flip_min_impulse": 9999, 
    
    "take_profit": 0.20,  
}


def _value(context, key):
    value = context.get(key)
    return float(value) if value is not None else 0.0


def decide(context):
    if context.get("position"):
        return None

    # 🛡️ 护甲：安全读取 state
    state = context.get("state", {}).get("session", {})
    current_start = context.get("round", {}).get("start", 0) if context.get("round") else 0
    current_day = int(current_start // 86400) if current_start else 0
    
    if "current_day" not in state:
        state["current_day"] = current_day
        state["daily_pnl"] = 0.0
        state["loss_streak"] = 0
        state["cooldown"] = 0
        
    if state["current_day"] != current_day:
        state["current_day"] = current_day
        state["daily_pnl"] = 0.0
        state["loss_streak"] = 0
        state["cooldown"] = 0
        
    # 单日软熔断
    if state["daily_pnl"] <= -3.5:
        return None

    # 连败冷却
    if state["cooldown"] > 0:
        state["cooldown"] -= 1
        return None

    # 原汁原味的动量打分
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
    
    return {"side": side, "hold_to_settlement": False, "reason": "momentum_entry_v6",
            "metadata": {"selection_score": score}}


def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    remaining = context["remaining"]
    position = context.get("position") or {}
    
    state = context.get("state", {}).get("session", {})
    if not position:
        return None
        
    # 正常止盈
    if profit >= p["take_profit"]:
        state["daily_pnl"] = state.get("daily_pnl", 0.0) + profit
        state["loss_streak"] = 0 
        return "take_profit_0.20"
        
    # 🚨 核心3：极速防滑点止损（追高被套立刻跑）
    # 如果已经买进去了，而且持仓时间超过了3秒，但价格不仅没涨，反而反向跌了（比如r3反向，或者浮亏超过 -0.3U）
    age = position.get("age_seconds", 0)
    if age > 3 and profit <= -0.30:
        state["daily_pnl"] = state.get("daily_pnl", 0.0) + profit
        state["loss_streak"] = state.get("loss_streak", 0) + 1
        if state["loss_streak"] >= 3:
            state["cooldown"] = 5
            state["loss_streak"] = 0
        return "fast_stop_loss" # 极速割肉，不等强平！
        
    # 尾盘强平
    if remaining <= p["exit_remaining"]:
        state["daily_pnl"] = state.get("daily_pnl", 0.0) + profit
        if profit > 0:
            state["loss_streak"] = 0
            return "time_exit_with_profit"
        else:
            state["loss_streak"] = state.get("loss_streak", 0) + 1
            if state["loss_streak"] >= 3:
                state["cooldown"] = 5
                state["loss_streak"] = 0 
            return "mandatory_time_exit"
            
    return None