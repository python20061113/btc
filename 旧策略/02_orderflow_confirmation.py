# -*- coding: utf-8 -*-
"""盘口资金流确认：价格方向、顶档深度和多窗口订单流必须共同确认。"""
ENABLED = True

STRATEGY = {
    "name": "02_盘口资金流确认", "mode": "momentum", "stake": 1.0,
    "entry_start": 20, "entry_end": 175, "lookback": 10,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 120, "max_entry_ask": 0.66, "min_entry_ask": 0.08,
    "max_spread": 0.045, "tp": None, "exit_remaining": 90,
    "stop_loss": None, "flip_multiple": 0, "flip_min_impulse": 9999,
    "min_ofi_fast": 0.15, "min_ofi_slow": 0.08,
}


def _sign(value):
    return 1 if value is not None and value > 0 else -1 if value is not None and value < 0 else 0


def decide(context):
    p, price, book = context["params"], context["price"], context["book"]
    r5, r15, r30 = price.change(5), price.change(15), price.change(30)
    if None in (r5, r15, r30) or not r15 or not r30:
        return None
    direction = _sign(r30)
    if _sign(r15) != direction or _sign(context.get("distance")) != direction:
        return None
    sigma = context.get("volatility_per_s")
    if sigma is not None and abs(r30) < 0.70 * sigma * (30 ** 0.5):
        return None
    side, other = (("up", "down") if direction > 0 else ("down", "up"))
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    if ask is None or bid is None or not p["min_entry_ask"] <= ask <= p["max_entry_ask"] or ask - bid > p["max_spread"]:
        return None
    fast = book.order_flow_imbalance(side, 10)
    slow = book.order_flow_imbalance(side, 30)
    opposing = book.order_flow_imbalance(other, 10)
    imbalance = book.imbalance(side)
    if fast < p["min_ofi_fast"] or slow < p["min_ofi_slow"] or opposing >= 0 or imbalance < 0:
        return None
    # 5秒价格可以横盘或同向，但不能与资金流明显相反。
    if r5 * direction < -max(1.0, abs(r15) * 0.30):
        return None
    return {"side": side, "reason": "price_orderflow_confirmation",
            "metadata": {"ofi_fast": fast, "ofi_slow": slow, "imbalance": imbalance}}


def position_size(context):
    depth = min(context.get("ask_depth") or 0.0, context.get("bid_depth") or 0.0)
    return 2.0 if context["spread"] <= 0.02 and context["ask"] <= 0.60 and depth >= 5 else 1.0


def should_exit(context):
    cost, profit, peak = context["gross_cost"], context["net_profit"], context.get("peak_net_profit")
    activation, giveback = max(0.07, cost * 0.07), max(0.035, cost * 0.035)
    if profit <= -max(0.10, cost * 0.11):
        return "orderflow_risk_exit"
    if peak is not None and peak >= activation and profit <= peak - giveback:
        return "orderflow_trailing_exit"
    if profit >= max(0.11, cost * 0.10):
        return "orderflow_take_profit"
    return None
