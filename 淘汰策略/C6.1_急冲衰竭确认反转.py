# -*- coding: utf-8 -*-
"""C6.1_急冲衰竭确认反转
右侧确认型短线反转策略（拒绝盲目左侧接飞刀）：
当参考价 20 秒内急冲 >= 35U 且偏离目标线 >= 25U 形成过伸后，
必须等待币安现货 5 秒变化明确反向回吐 >= 8U（衰竭确认），
再以小仓 (1.0U) 在合理赔率区 [0.35, 0.62] 入场对侧，配合 +0.20U 止盈与 20U 新高失效止损。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "C6.1_急冲衰竭确认反转",
    "mode": "momentum",
    "stake": 1.0,
    "entry_start": 150,
    "entry_end": 245,
    "lookback": 20,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.35,
    "max_entry_ask": 0.62,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 10,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 0,
    "min_run_20s": 35.0,
    "min_dist": 25.0,
    "min_spot_turn_5s": 8.0,
    "tp_net_usdt": 0.20,
    "invalid_new_extreme": 20.0,
    "max_hold_seconds": 35.0,
    "series": "C",
    "category": "反转/回归",
    "version": "6.1",
    "source_family": "P3_Exhaustion",
    "min_stake": 1.0,
    "max_stake": 1.5,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.5,
    "family_principle": "衰竭或错价后的均值回归",
    "engine_revision": "急冲过伸(20s>=35U且偏离>=25U)后等待现货5s反向>=8U确认才做反转短线",
}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _ab_fair_spot(context):
    sp, pv = context.get("spot"), context.get("price")
    current = context.get("spot_price")
    if sp is None or pv is None or not _finite(current):
        return None
    diffs = []
    last_second = None
    for stamp, value in sp.points(60):
        second = int(stamp) // 1000
        if second == last_second:
            continue
        last_second = second
        ref = pv.value_at_ms(stamp, max_age_ms=2000)
        if _finite(value) and _finite(ref):
            diffs.append(float(value) - float(ref))
    if len(diffs) < 15:
        return None
    ordered = sorted(diffs)
    n = len(ordered)
    median = ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2
    return float(current) - median


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", False):
        return None
    if context.get("position"):
        return None
    p = context["params"]
    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_finite(x) for x in (elapsed, remaining, ref, target)):
        return None
    if not p["entry_start"] <= elapsed <= p["entry_end"] or remaining <= float(p["exit_remaining"]) + 10.0:
        return None

    rstate = context["state"]["round"]
    if rstate.get("c61_triggered"):
        return None

    pv = context.get("price")
    sp = context.get("spot")
    if pv is None or sp is None:
        return None
    if not sp.has_continuous(p["continuous_lookback_seconds"]) or not _finite(sp.at(0, max_age_seconds=3)):
        return None

    c20 = pv.change(20)
    dist = float(ref) - float(target)
    if not _finite(c20) or abs(float(c20)) < float(p["min_run_20s"]) or abs(dist) < float(p["min_dist"]):
        return None
    if float(c20) * dist <= 0:
        return None

    sp5 = sp.change(5)
    if not _finite(sp5) or float(sp5) * float(c20) >= 0 or abs(float(sp5)) < float(p["min_spot_turn_5s"]):
        return None

    fair_spot = _ab_fair_spot(context)
    if not _finite(fair_spot):
        return None

    run_dir = 1 if float(c20) > 0 else -1
    side = "down" if run_dir > 0 else "up"
    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(x) for x in (ask, bid, depth)) or not 0 < bid <= ask < 1 or depth <= 0:
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"] or ask - bid > p["max_spread"] + 1e-9:
        return None

    account = context.get("account") or {}
    cash = account.get("available_cash")
    cap = account.get("max_order_usdt")
    risk = account.get("daily_remaining_risk")
    if not _finite(cash):
        return None
    limits = [float(cash), float(p["max_stake"]), float(p["stake"])]
    if _finite(cap):
        limits.append(float(cap))
    if _finite(risk):
        limits.append(max(0.0, float(risk) - float(p["daily_safety_buffer"])))
    amount = math.floor((min(limits) + 1e-9) * 100) / 100
    if amount < float(p["min_stake"]) or depth * ask < float(p["depth_multiplier"]) * amount:
        return None

    rstate["c61_triggered"] = True
    return {
        "side": side,
        "amount": amount,
        "hold_to_settlement": False,
        "reason": f"C6.1_exhaust_c20={c20:+.1f}_sp5={sp5:+.1f}_ask={ask:.2f}",
        "metadata": {
            "entry_spot": round(fair_spot, 2),
            "run_dir": run_dir,
        },
    }


def should_exit(context):
    p = context["params"]
    pos = context.get("position") or {}
    net_profit = context.get("net_profit")
    age = pos.get("age_seconds")
    remaining = context.get("remaining")
    meta = pos.get("metadata") or {}

    if _finite(net_profit) and float(net_profit) >= float(p["tp_net_usdt"]):
        return "C6.1_reversion_tp"

    fair_spot = _ab_fair_spot(context)
    entry_spot = meta.get("entry_spot")
    run_dir = meta.get("run_dir")
    if _finite(fair_spot) and _finite(entry_spot) and run_dir in (1, -1):
        if (float(fair_spot) - float(entry_spot)) * float(run_dir) >= float(p["invalid_new_extreme"]):
            return "C6.1_new_extreme_stop"

    if _finite(age) and float(age) >= float(p["max_hold_seconds"]):
        return "C6.1_timeout_exit"

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return "C6.1_pre_expiry_exit"

    return None
