# -*- coding: utf-8 -*-
import math

ENABLED = True
STRATEGY = {
    "name": "Y1.0_静区跨距结算", "mode": "momentum", "stake": 1.5,
    "entry_start": 55, "entry_end": 289, "lookback": 2, "trend_lookback": 10,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "min_entry_ask": 0.50, "max_entry_ask": 0.95, "max_spread": 0.021,
    "tp": None, "stop_loss": None, "exit_remaining": 3, "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0, "continuous_lookback_seconds": 10,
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
    spot = c["spot_price"]
    if spot is None or not math.isfinite(spot):
        return
    hist = c["state"]["round"].setdefault("spots", {})
    hist[sec] = spot
    if sec < 120 or sec > 288 or not _present(c):
        return
    dist = spot - c["target"]
    side = "up" if dist > 0 else "down"
    ask, bid = c[side+"_ask"], c[side+"_bid"]
    if ask is None or bid is None or not (0.50 <= ask <= 0.95 and 0 < ask-bid < 0.021):
        return
    # 每个决策秒权重相同，断档后重新积累。
    if any(k not in hist for k in range(sec-60, sec+1)):
        return
    variance = sum((hist[k]-hist[k-1])**2 for k in range(sec-59, sec+1)) / 60
    if abs(dist) <= 2.5 * math.sqrt(variance*(300-sec)):
        return
    amount = _budget(c["account"])
    if amount >= 0.20:
        return {"side": side, "amount": amount, "hold_to_settlement": True,
                "reason": "静区跨距覆盖余时波幅"}


STRATEGY.update(series='Y',version="1.0",category='波动/结算')
