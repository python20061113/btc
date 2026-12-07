# -*- coding: utf-8 -*-
"""合并四个 OFI 版本后的单一实现。

短窗 OFI 负责触发，长窗 OFI 与三秒价格方向负责确认。只做开局前 65 秒、
价格不极端且盘口价差较小的机会。参数是风险约束，不代表未来收益保证。
"""

ENABLED = True

STRATEGY = {
    "name": "09_OFI双窗共识V1",
    "mode": "momentum",
    "stake": 0.5,
    "entry_start": 10,
    "entry_end": 65,
    "lookback": 10,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.20,
    "max_entry_ask": 0.78,
    "max_spread": 0.03,
    "tp": None,
    "exit_remaining": 45,
    "stop_loss": None,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "fast_ofi_window": 5,
    "slow_ofi_window": 15,
    "fast_ofi_threshold": 0.20,
    "slow_ofi_threshold": 0.08,
    "min_mispricing_gap": 0.05,
    "take_profit": 0.20,
}


def decide(context):
    if context.get("position"):
        return None

    p = context["params"]
    price_change = context["price"].change(3)
    if price_change is None or abs(price_change) < 0.10:
        return None

    book = context["book"]
    fast_up = book.order_flow_imbalance("up", window_seconds=p["fast_ofi_window"])
    fast_down = book.order_flow_imbalance("down", window_seconds=p["fast_ofi_window"])
    slow_up = book.order_flow_imbalance("up", window_seconds=p["slow_ofi_window"])
    slow_down = book.order_flow_imbalance("down", window_seconds=p["slow_ofi_window"])
    if None in (fast_up, fast_down, slow_up, slow_down):
        return None
    fast = fast_up - fast_down
    slow = slow_up - slow_down
    if abs(fast) < p["fast_ofi_threshold"] or abs(slow) < p["slow_ofi_threshold"]:
        return None
    if fast * slow <= 0 or fast * price_change <= 0:
        return None

    side = "up" if fast > 0 else "down"
    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if ask is None or bid is None:
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"]:
        return None
    if ask < bid or ask - bid > p["max_spread"]:
        return None

    implied_fair = 0.50 + min(abs(fast) * 0.25, 0.35)
    gap = implied_fair - ask
    if gap < p["min_mispricing_gap"]:
        return None

    return {
        "side": side,
        "amount": p["stake"],
        "hold_to_settlement": False,
        "reason": "ofi_fast_slow_price_consensus",
        "metadata": {
            "fast_ofi": round(fast, 4),
            "slow_ofi": round(slow, 4),
            "mispricing_gap": round(gap, 4),
        },
    }


def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    if profit >= p["take_profit"]:
        return "ofi_consensus_take_profit"
    if context["remaining"] <= p["exit_remaining"]:
        return "ofi_consensus_time_profit" if profit > 0 else "ofi_consensus_time_exit"
    return None
