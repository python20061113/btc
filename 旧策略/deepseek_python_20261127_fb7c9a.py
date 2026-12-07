# -*- coding: utf-8 -*-
"""09_OFI_v3：极速响应 + 极低回撤"""
ENABLED = True

STRATEGY = {
    "name": "09_OFI_v3", 
    "mode": "momentum",
    "stake": 1.0,
    "entry_start": 10, "entry_end": 240,
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.82, "min_entry_ask": 0.15, "max_spread": 0.03, # 收紧价差
    "tp": None, "exit_remaining": 45, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,

    "ofi_window": 10,           # 降低回溯窗口，减轻计算量
    "min_ofi_threshold": 0.25,  # 提高阈值，只抓大资金异动
    "min_mispricing_gap": 0.05
}

def decide(context):
    if context.get("position"):
        return None

    p = context["params"]
    price = context["price"]

    # 🚨 降本增效第一刀：如果最近 3 秒价格几乎没动，直接跳过，不算 OFI！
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
    
    if ask is None or bid is None:
        return None
        
    # 盘口价差死锁
    if ask - bid > p["max_spread"] or not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]):
        return None

    # 极简错价公式
    implied_fair = 0.50 + min(abs(net_ofi) * 0.30, 0.35)
    if implied_fair - ask < p["min_mispricing_gap"]:
        return None  

    return {"side": ofi_direction, "hold_to_settlement": False,
            "reason": "ofi_mispricing",
            "metadata": {"net_ofi": round(net_ofi, 3)}}

def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    if profit >= 0.18:
        return "ofi_gap_closed"
    if context["remaining"] <= p["exit_remaining"]:
        return "time_exit_with_profit" if profit > 0 else "mandatory_time_exit"
    return None