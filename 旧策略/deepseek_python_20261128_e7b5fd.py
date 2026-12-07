# -*- coding: utf-8 -*-
"""09_OFI_v11：真实滑点生存者（死磕低价 + 极速跑路）"""
ENABLED = True

STRATEGY = {
    "name": "09_OFI_v11", 
    "mode": "momentum",
    # 🚨 绝对不搞动态加仓，死死固定 1.0
    "stake": 1.0, 
    
    "entry_start": 10, "entry_end": 230,
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    
    # 🚨 核心保命锁：最高只买 0.75。吃不到便宜货宁愿不进。
    "max_entry_ask": 0.75, 
    "min_entry_ask": 0.15, 
    
    # 滑点模拟器里，价差稍微大一点就说明流动性不好，直接不玩
    "max_spread": 0.03, 
    
    "tp": None, "exit_remaining": 45, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,

    "ofi_window": 5,           
    "min_ofi_threshold": 0.20, 
    "min_mispricing_gap": 0.04 
}

def decide(context):
    if context.get("position"):
        return None

    p = context["params"]
    
    # 🛡️ 护甲读取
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
        
    # 单日 -3.5U 软熔断
    if state["daily_pnl"] <= -3.5:
        return None

    # 连败冷却
    if state["cooldown"] > 0:
        state["cooldown"] -= 1
        return None

    price = context["price"]
    r3 = price.change(3)
    if r3 is None or abs(r3) < 0.1:
        return None

    book = context["book"]
    ofi_up = book.order_flow_imbalance("up", window_seconds=p["ofi_window"])
    ofi_down = book.order_flow_imbalance("down", window_seconds=p["ofi_window"])
    
    if ofi_up is None or ofi_down is None:
        return None

    net_ofi = ofi_up - ofi_down
    if abs(net_ofi) < p["min_ofi_threshold"]:
        return None  

    ofi_direction = "up" if net_ofi > 0 else "down"
    ask = context.get(ofi_direction + "_ask")
    bid = context.get(ofi_direction + "_bid")
    
    if ask is None or bid is None: return None
    if ask - bid > p["max_spread"] or not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]): return None

    implied_fair = 0.50 + min(abs(net_ofi) * 0.25, 0.35)
    if implied_fair - ask < p["min_mispricing_gap"]:
        return None  

    return {"side": ofi_direction, "hold_to_settlement": False,
            "reason": "ofi_mispricing_v11",
            "metadata": {"net_ofi": round(net_ofi, 3)}}


def should_exit(context):
    profit = context["net_profit"]
    remaining = context["remaining"]
    position = context.get("position") or {}
    
    state = context.get("state", {}).get("session", {})
    if not position:
        return None
        
    # 正常止盈
    if profit >= 0.20:
        state["daily_pnl"] = state.get("daily_pnl", 0.0) + profit
        state["loss_streak"] = 0 
        return "take_profit_0.20"

    # 🚨 核心保命锁：极速时间止损！
    # 既然进场了，如果过了 6 秒钟，它连 0.05 都没赚到，说明这股力量是虚的，或者被滑点吃掉了。
    # 不要等它跌成 -1.0，直接平仓跑路！
    age = position.get("age_seconds", 0)
    if age >= 6 and profit < 0.05:
        state["daily_pnl"] = state.get("daily_pnl", 0.0) + profit
        state["loss_streak"] = state.get("loss_streak", 0) + 1
        if state["loss_streak"] >= 3:
            state["cooldown"] = 5
            state["loss_streak"] = 0
        return "time_stop_loss"
        
    # 尾盘强平
    if remaining <= 45:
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