# -*- coding: utf-8 -*-
"""以现货逐秒变化衡量结算前剩余风险，仅在局内采样。"""
import math

ENABLED = True
STRATEGY = {
    "name": "Q1.0_现货波动余距", "mode": "momentum", "stake": 1.0,
    "entry_start": 120, "entry_end": 289, "lookback": 1, "trend_lookback": 90,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "min_entry_ask": 0.84, "max_entry_ask": 0.99, "max_spread": 0.03,
    "tp": None, "stop_loss": None, "exit_remaining": 3,
    "flip_multiple": 0.0, "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 90, "history_lookback_seconds": 300,
    "min_clean_rounds": 0, "allow_reentry": False,
}


def decide(context):
    second = int(context["elapsed"])
    state = context["state"]["round"]
    if state.get("sent") or not 120 <= second <= 288:
        return None
    spot = context.get("spot")
    current = context.get("spot_price")
    if spot is None or current is None or not math.isfinite(current) or current <= 0:
        return None
    quotes = state.setdefault("quotes", {})
    quotes[second] = current
    if second < 210 or spot.at(0, max_age_seconds=3) is None:
        return None
    target = context["target"]
    delta = current - target
    if target <= 0 or not math.isfinite(delta) or delta == 0:
        return None
    side = "up" if delta > 0 else "down"
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    size = context.get(side + "_ask_size")
    if None in (ask, bid, size) or not (
            0.84 - 1e-9 <= ask <= 0.99 + 1e-9 and 0 < ask - bid <= 0.030000001
            and size * ask >= 1.0):
        return None
    # 优先使用每秒决策时已见的报价。若某秒未触发决策，仅用当前可见的历史补点。
    path = []
    for offset in range(91):
        value = quotes.get(second - offset)
        if value is None:
            value = spot.at(offset)
        if value is None or not math.isfinite(value) or value <= 0:
            return None
        path.append(value)
    sigma = math.sqrt(sum((a - b) ** 2 for a, b in zip(path, path[1:])) / 90.0)
    if sigma > target * 0.0002:
        return None
    width = max(sigma, 1.0) * math.sqrt(context["remaining"])
    if abs(delta) < 2.5 * width:
        return None
    account = context["account"]
    risk = account.get("daily_remaining_risk")
    limit = account.get("max_order_usdt")
    if (account["available_cash"] < 1.0 or (risk is not None and risk < 1.25)
            or (limit is not None and limit < 1.0)):
        return None
    state["sent"] = True
    return {"side": side, "amount": 1.0, "hold_to_settlement": True,
            "reason": "spot_distance_vs_realized_volatility",
            "metadata": {"distance_multiple": abs(delta) / width}}


STRATEGY.update(series='Q',version="1.0",category='尾盘/定价')
