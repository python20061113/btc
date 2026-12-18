# -*- coding: utf-8 -*-
import math

ENABLED = True
STRATEGY = {
    "name": "Z1.0_急跌止步回补", "mode": "momentum", "stake": 1.0,
    "entry_start": 2, "entry_end": 261, "lookback": 2, "trend_lookback": 2,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "min_entry_ask": 0.50, "max_entry_ask": 0.90, "max_spread": 0.021,
    "tp": None, "stop_loss": None, "exit_remaining": 3, "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0, "continuous_lookback_seconds": 2,
    "history_lookback_seconds": 60, "min_clean_rounds": 0, "allow_reentry": False,
}


def _budget(account):
    risk = account.get("daily_remaining_risk")
    cap = account.get("max_order_usdt")
    value = min(STRATEGY["stake"], account["available_cash"],
                cap if cap is not None else 5, risk - 0.20 if risk is not None else 4.8)
    return math.floor(value * 100 + 1e-8) / 100


def _present(c):
    for key, age in (("spot", 2500), ("price", 4500)):
        v = c[key]
        if v.value_at_ms(v.now_ms, max_age_ms=age) is None:
            return False
    return True



def decide(context):
    c = context
    sec = int(c["elapsed"])
    a,b,p = c["up_ask"], c["up_bid"], c["spot_price"]
    if any(x is None or not math.isfinite(x) for x in (a,b,p)) or a <= b:
        return
    hist = c["state"]["round"].setdefault("tape", {})
    mid = (a+b)/2
    hist[sec] = (mid,p)
    if sec-10 not in hist or sec-2 not in hist or not _present(c):
        return
    delta = hist[sec-10][0] - mid
    if abs(delta) < 0.22 - 1e-9:
        return
    sign = 1 if delta > 0 else -1
    # 二元报价急跌，现货尚未失守且两秒内已停止逆向移动。
    if sign*(p-c["target"]) <= 0 or sign*(p-hist[sec-2][1]) < 0:
        return
    side = "up" if sign > 0 else "down"
    ask, bid = c[side+"_ask"], c[side+"_bid"]
    if ask is None or bid is None or not (0.50 <= ask <= 0.90 and 0 < ask-bid < 0.021):
        return
    amount = _budget(c["account"])
    if amount >= 0.20:
        return {"side": side, "amount": amount, "hold_to_settlement": False,
                "reason": "急跌后现货停止回撤"}


def should_exit(context):
    if context["position"]["age_seconds"] >= 45 or context["remaining"] <= 4:
        return {"action": "sell", "reason": "回补观察期结束"}
    return {"action": "hold"}

STRATEGY.update(series='Z',version="1.0",category='反转/回补')
