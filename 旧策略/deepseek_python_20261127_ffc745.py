# -*- coding: utf-8 -*-
"""09_OFI净流错价狙击"""
ENABLED = True

STRATEGY = {
    "name": "09_OFI净流错价狙击", "mode": "momentum",
    "stake": 1.0,
    "entry_start": 5, "entry_end": 200,
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.80, "min_entry_ask": 0.15, "max_spread": 0.05,
    "tp": None, "exit_remaining": 45, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,

    "ofi_window": 15,          # OFI计算窗口（秒）
    "min_ofi_threshold": 0.20, # OFI净流绝对值超过此值才视为“资金流已发生”
    "min_mispricing_gap": 0.06 # 理论方向token价格与实际ask的最小gap
}


def decide(context):
    if context.get("position"):
        return None

    book = context["book"]
    price = context["price"]
    p = context["params"]

    # 1. 计算真OFI净流方向
    ofi_up = book.order_flow_imbalance("up", window_seconds=p["ofi_window"])
    ofi_down = book.order_flow_imbalance("down", window_seconds=p["ofi_window"])
    if ofi_up is None or ofi_down is None:
        return None

    net_ofi = ofi_up - ofi_down
    if abs(net_ofi) < p["min_ofi_threshold"]:
        return None  # 资金流不够明确

    ofi_direction = "up" if net_ofi > 0 else "down"
    ask = context.get(ofi_direction + "_ask")
    if ask is None:
        return None

    # 2. 错价检测：OFI方向明确，但该方向ask还比较便宜（价格未跟上）
    # 用简易隐含概率估算：OFI越强，理论公允价越高
    implied_fair = 0.50 + min(abs(net_ofi) * 0.25, 0.35)
    gap = implied_fair - ask
    if gap < p["min_mispricing_gap"]:
        return None  # 价格已经跟上，没有错价空间

    # 3. 基础盘口过滤
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]):
        return None
    bid = context.get(ofi_direction + "_bid")
    if bid is None or ask - bid > p["max_spread"]:
        return None

    # 4. 极速止盈：错价修复后立刻走，不参与后续随机游走
    return {"side": ofi_direction, "hold_to_settlement": False,
            "reason": "ofi_mispricing_snipe",
            "metadata": {"net_ofi": round(net_ofi, 3), "gap": round(gap, 3)}}


def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    if profit >= 0.18:
        return "ofi_gap_closed"
    if context["remaining"] <= p["exit_remaining"]:
        return "time_exit_with_profit" if profit > 0 else "mandatory_time_exit"
    return None