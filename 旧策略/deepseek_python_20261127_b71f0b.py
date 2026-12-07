# -*- coding: utf-8 -*-
"""09_OFI_v5：真实环境满血版"""
ENABLED = True

STRATEGY = {
    "name": "09_OFI_v5", 
    "mode": "momentum",
    # 🚨 恢复 1.0 仓位，不再降维，全力出击
    "stake": 1.0, 
    
    "entry_start": 10, "entry_end": 230,
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.82, "min_entry_ask": 0.15, "max_spread": 0.03, 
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
            "reason": "ofi_mispricing",
            "metadata": {"net_ofi": round(net_ofi, 3)}}

def should_exit(context):
    profit = context["net_profit"]
    remaining = context["remaining"]
    
    if profit >= 0.20:
        return "take_profit_0.20"
        
    # 🚨 防单日连环爆仓的防线：只要有单子亏损达到 -0.40，立刻主动斩仓
    # 绝不能让它慢慢拖到强制平仓，导致当天累计亏损迅速逼近 5U
    if profit <= -0.40:
        return "active_hard_stop"
        
    if remaining <= 45:
        return "time_exit_with_profit" if profit > 0 else "mandatory_time_exit"
    return None