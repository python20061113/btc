# -*- coding: utf-8 -*-
"""只用当前盘口判断高价一侧是否有较强买盘支撑。"""
ENABLED = True
STRATEGY = {
    "name": "X1.0_尾盘买盘支撑", "mode": "momentum", "stake": 1.0,
    "entry_start": 240, "entry_end": 289, "lookback": 1, "trend_lookback": 1,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "min_entry_ask": 0.95, "max_entry_ask": 0.99, "max_spread": 0.03,
    "tp": None, "stop_loss": None, "exit_remaining": 3,
    "flip_multiple": 0.0, "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 1, "history_lookback_seconds": 300,
    "min_clean_rounds": 0, "allow_reentry": False,
}


def decide(context):
    state = context["state"]["round"]
    if state.get("sent") or not 240 <= int(context["elapsed"]) <= 288:
        return None
    if not (context.get("order_count") or 0) >= 1000:
        return None
    account = context["account"]
    risk = account.get("daily_remaining_risk")
    limit = account.get("max_order_usdt")
    if (account["available_cash"] < 1.0 or (risk is not None and risk < 1.25)
            or (limit is not None and limit < 1.0)):
        return None
    for side in ("up", "down"):
        ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
        ask_qty = context.get(side + "_ask_size")
        bid_qty = context.get(side + "_bid_size")
        if None in (ask, bid, ask_qty, bid_qty):
            continue
        if (0.95 - 1e-9 <= ask <= 0.99 + 1e-9 and 0 < ask - bid <= 0.030000001
                and ask * ask_qty >= 1.0 and bid_qty >= 2.0 * ask_qty):
            state["sent"] = True
            return {"side": side, "amount": 1.0, "hold_to_settlement": True,
                    "reason": "dense_book_bid_support",
                    "metadata": {"depth_ratio": bid_qty / ask_qty}}
    return None


STRATEGY.update(series='X',version="1.0",category='盘口/支撑')
