# -*- coding: utf-8 -*-
"""09_OFI_v7：带连败冷却的唯一真神"""
ENABLED = True

STRATEGY = {
    "name": "09_OFI_v7", 
    "mode": "momentum",
    "stake": 1.0, 
    
    "entry_start": 10, "entry_end": 230,
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.82, "min_entry_ask": 0.15, 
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
    
    # 🚨 核心机制：连败冷却
    state = context["state"]["session"]
    if "loss_streak" not in state: state["loss_streak"] = 0
    if "cooldown_rounds" not in state: state["cooldown_rounds"] = 0
    
    # 如果还在冷却期，直接休息
    if state["cooldown_rounds"] > 0:
        state["cooldown_rounds"] -= 1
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

    # 如果能走到这里，说明要开仓了。如果是开仓，记录一下当前状态
    return {"side": ofi_direction, "hold_to_settlement": False,
            "reason": "ofi_mispricing",
            "metadata": {"net_ofi": round(net_ofi, 3)}}


def should_exit(context):
    profit = context["net_profit"]
    remaining = context["remaining"]
    state = context["state"]["session"]
    
    if "loss_streak" not in state: state["loss_streak"] = 0
    if "cooldown_rounds" not in state: state["cooldown_rounds"] = 0
    
    # 只有在平仓的那一刻（即当前有持仓），才更新连败记录
    if context.get("position"):
        # 如果触发止盈，连败清零
        if profit >= 0.20:
            state["loss_streak"] = 0
            return "take_profit_0.20"
            
        if remaining <= 45:
            if profit > 0:
                state["loss_streak"] = 0
                return "time_exit_with_profit"
            else:
                # 亏损平仓，连败 +1
                state["loss_streak"] += 1
                # 🚨 如果连亏 3 局，强制休息 5 局（25分钟不交易）
                if state["loss_streak"] >= 3:
                    state["cooldown_rounds"] = 5
                    state["loss_streak"] = 0 # 冷却完毕后重新计数
                return "mandatory_time_exit"
                
    return None