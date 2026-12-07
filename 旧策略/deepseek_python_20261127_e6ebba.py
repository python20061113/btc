# -*- coding: utf-8 -*-
"""12_流动性扫单反转"""
ENABLED = True

STRATEGY = {
    "name": "12_流动性扫单反转", "mode": "reversal",
    "stake": 1.0,
    "entry_start": 10, "entry_end": 200,
    "lookback": 10, "trend_lookback": 120,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "max_entry_ask": 0.76, "min_entry_ask": 0.20, "max_spread": 0.05,
    "tp": None, "exit_remaining": 45, "stop_loss": None,
    "flip_multiple": 0, "flip_min_impulse": 9999,

    "sweep_window": 30,       # 用30秒窗口定义“近期极值”
    "sweep_threshold": 0.0015, # 价格穿刺极值的最小幅度
    "reclaim_bars": 5         # 穿刺后必须在5秒内收回
}


def decide(context):
    if context.get("position"):
        return None

    p = context["params"]
    price = context["price"]
    extrema = price.extrema(p["sweep_window"])
    if extrema is None:
        return None

    max_p = extrema.get("max", 0)
    min_p = extrema.get("min", 0)
    current = price.current
    r3 = price.change(3)
    if r3 is None:
        return None

    # 向下扫单：价格刚跌破近期低点，但3秒内已收回
    swept_down = (min_p - current) / min_p < p["sweep_threshold"] and r3 > 0
    # 向上扫单：价格刚突破近期高点，但3秒内已回落
    swept_up = (current - max_p) / max_p < p["sweep_threshold"] and r3 < 0

    if swept_down:
        side = "up"
        reason = "down_sweep_reclaim"
    elif swept_up:
        side = "down"
        reason = "up_sweep_reject"
    else:
        return None

    ask = context.get(side + "_ask")
    if ask is None or not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]):
        return None
    bid = context.get(side + "_bid")
    if bid is None or ask - bid > p["max_spread"]:
        return None

    # 盘口确认：扫单方向上的深度不能太厚（否则可能是真突破）
    imb = context["book"].imbalance(side)
    if imb is not None and imb < -0.30:
        return None

    return {"side": side, "hold_to_settlement": False,
            "reason": reason,
            "metadata": {"extrema_low": min_p, "extrema_high": max_p}}


def should_exit(context):
    profit = context["net_profit"]
    if profit >= 0.22:
        return "sweep_reversal_tp"
    if profit <= -0.30:
        return "sweep_failed_stop"   # 扫单失败，反向继续走
    if context["remaining"] <= 45:
        return "time_exit_with_profit" if profit > 0 else "mandatory_time_exit"
    return None