# -*- coding: utf-8 -*-
"""08_极值突破_死拿结算版 (修复报错)"""
ENABLED = True

STRATEGY = {
    "name": "08_极值突破_死拿结算", "mode": "momentum", 
    "stake": 1.5, 
    
    "entry_start": 10, 
    "entry_end": 180, 
    
    "lookback": 60,          
    "trend_lookback": 300,
    
    "min_speed": 0.0, 
    "min_impulse": 3.0,      
    "min_distance": 15.0,    
    "max_entry_ask": 0.85,   
    "min_entry_ask": 0.30,   
    "max_spread": 0.05, 
    
    "tp": None, 
    "exit_remaining": 0, 
    "stop_loss": None,
    
    # 🚨 修复报错：补全底层框架强制要求的参数
    # 既然是死拿到结算，绝不让底层换边，所以把 multiple 设为 0，impulse 设为极大值
    "flip_multiple": 0,
    "flip_min_impulse": 9999,
    
    # 核心参数
    "max_direction_changes": 8, 
    "breakout_threshold": 0.005 
}


def _value(context, key):
    value = context.get(key)
    return float(value) if value is not None else 0.0


def decide(context):
    # 防重复开仓
    if context.get("position"):
        return None

    # 1. 复杂局过滤：如果过去 60 秒变向次数太多，说明是震荡局，直接不玩
    changes = context["price"].direction_changes(60, deadband=0.5)
    if changes is not None and changes > context["params"]["max_direction_changes"]:
        return None

    # 2. 获取价格和多周期动量
    price = context["price"]
    r5 = price.change(5)
    r15 = price.change(15)
    r60 = price.change(60)
    impulse = context.get("impulse", 0.0)
    
    if r5 is None or r60 is None or impulse is None:
        return None

    # 3. 获取最近 60 秒的极值
    extrema = price.extrema(60)
    if extrema is None:
        return None
    
    current_price = price.current
    max_p = extrema.get("max", 0)
    min_p = extrema.get("min", 0)
    
    # 4. 突破逻辑判断
    # 向上突破：当前价贴近最高价，且动量向上，距离满足
    breakout_up = (max_p - current_price) / max_p < context["params"]["breakout_threshold"]
    momentum_up = (r5 > 0 and r15 > 0 and r60 > 0 and impulse > context["params"]["min_impulse"])
    distance_ok = abs(context.get("distance", 0)) >= context["params"]["min_distance"]

    # 向下突破：当前价贴近最低价，且动量向下
    breakout_down = (current_price - min_p) / min_p < context["params"]["breakout_threshold"]
    momentum_down = (r5 < 0 and r15 < 0 and r60 < 0 and impulse < -context["params"]["min_impulse"])

    # 5. 执行交易逻辑
    if breakout_up and momentum_up and distance_ok:
        ask = context.get("up_ask")
        if ask and context["params"]["min_entry_ask"] <= ask <= context["params"]["max_entry_ask"]:
            # 🚨 核心：hold_to_settlement 死拿到结算
            return {
                "side": "up",
                "hold_to_settlement": True,
                "reason": "upward_extrema_breakout",
                "metadata": {"extrema_max": max_p, "r5": r5}
            }

    elif breakout_down and momentum_down and distance_ok:
        ask = context.get("down_ask")
        if ask and context["params"]["min_entry_ask"] <= ask <= context["params"]["max_entry_ask"]:
            return {
                "side": "down",
                "hold_to_settlement": True,
                "reason": "downward_extrema_breakout",
                "metadata": {"extrema_min": min_p, "r5": r5}
            }

    return None


def position_size(context):
    """动态仓位"""
    spread = context.get("spread", 1.0)
    ask_depth = context.get("ask_depth", 0.0)
    bid_depth = context.get("bid_depth", 0.0)
    
    if spread <= 0.02 and ask_depth > 5.0 and bid_depth > 5.0:
        return 2.0
    return 1.5


def should_exit(context):
    """彻底不干预，把命运交给结算"""
    return None 