# -*- coding: utf-8 -*-
"""09_OFI_v4：极速计算，胜率优先"""
ENABLED = True

STRATEGY = {
    "name": "09_OFI_v4", 
    "mode": "momentum",
    "stake": 1.0,
    "entry_start": 10, "entry_end": 230,
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.82, "min_entry_ask": 0.15, "max_spread": 0.03, 
    "tp": None, "exit_remaining": 45, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,

    # 把时间窗口极度缩短，计算量骤降
    "ofi_window": 5,           
    "min_ofi_threshold": 0.20, # 稍微下调阈值，增加出单率
    "min_mispricing_gap": 0.04 # 降低错价要求，多抓机会
}

def decide(context):
    if context.get("position"):
        return None

    p = context["params"]
    price = context["price"]

    # 极简前置：3秒内动都没动过，直接不看盘口
    r3 = price.change(3)
    if r3 is None or abs(r3) < 0.1:
        return None

    book = context["book"]
    # 计算极速 OFI (只回溯5秒，极快)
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

    # 简化版错价公式
    implied_fair = 0.50 + min(abs(net_ofi) * 0.25, 0.35)
    if implied_fair - ask < p["min_mispricing_gap"]:
        return None  

    return {"side": ofi_direction, "hold_to_settlement": False,
            "reason": "ofi_mispricing",
            "metadata": {"net_ofi": round(net_ofi, 3)}}

def should_exit(context):
    if context["net_profit"] >= 0.20:
        return "take_profit_0.20"
    if context["remaining"] <= 45:
        return "time_exit_with_profit" if context["net_profit"] > 0 else "mandatory_time_exit"
    return None