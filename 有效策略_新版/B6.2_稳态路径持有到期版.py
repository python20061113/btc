# -*- coding: utf-8 -*-
"""B6.2_稳态路径持有到期版
与 B6.1 采用同一套严格前半程路径稳态筛选（[0.50, 0.80] 热门区间 + 极高波过滤），
但改用 hold_to_settlement=True 持有至结算，免除盘中塌方砍仓带来的双边吃单摩擦与洗盘误杀。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "B6.2_稳态路径持有到期版",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 180,
    "entry_end": 185,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.50,
    "max_entry_ask": 0.80,
    "max_spread": 0.03,
    "tp": None,
    "exit_remaining": 0,
    "stop_loss": None,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "screen_seconds": 150,
    "max_danger_1": 3,
    "max_danger_2": 2,
    "max_danger_3": 1,
    "max_near_duration": 30.0,
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    "max_screen_sigma": 6.5,
    "strict_max_ask": 0.80,
    "strict_stake": 1.5,
    "hold_to_settlement": True,
    "series": "B",
    "category": "趋势/路径",
    "version": "6.2",
    "source_family": "07_v14",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.5,
    "family_principle": "路径稳定与趋势延续",
    "engine_revision": "在B6.1严格路径稳态+热门校准[0.50,0.80]基础上改用持有到期结算，避免盘中洗盘砍仓",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _sample(points):
    sampled = []
    last_stamp = 0
    for stamp, price in points:
        if stamp - last_stamp >= 3000:
            sampled.append((stamp, price))
            last_stamp = stamp
    return sampled


def _strict_path_metrics(points, target, near_band, start_ms):
    crossings = [0, 0, 0]
    last_line_side = 0
    near_duration = 0.0
    previous_elapsed = None
    for stamp, price in _sample(points):
        elapsed = (stamp - start_ms) / 1000.0
        if elapsed > 150:
            break
        index = 0 if elapsed < 60 else 1 if elapsed < 120 else 2
        distance = price - target
        line_side = 1 if distance >= 0 else -1
        if abs(distance) <= near_band and previous_elapsed is not None:
            near_duration += max(0.0, elapsed - previous_elapsed)
        if last_line_side and line_side != last_line_side:
            crossings[index] += 1
        last_line_side = line_side
        previous_elapsed = elapsed
    return tuple(crossings), near_duration


def _safe_budget(context, p):
    acct = context.get("account") or {}
    limits = [float(p["max_stake"])]
    cash = acct.get("available_cash")
    if _finite(cash):
        limits.append(float(cash))
    cap = acct.get("max_order_usdt")
    if _finite(cap):
        limits.append(float(cap))
    rem_risk = acct.get("daily_remaining_risk")
    if _finite(rem_risk):
        limits.append(max(0.0, float(rem_risk) - float(p["daily_safety_buffer"])))
    return min(limits)


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", True):
        return None
    state = context["state"]["round"]
    if state.get("screen_blocked"):
        return None
    p = context["params"]
    elapsed = context.get("elapsed")
    target = context.get("target")
    reference = context.get("reference")
    if not all(_finite(value) for value in (elapsed, target, reference)):
        return None
    if elapsed < p["entry_start"]:
        return None

    if not state.get("screened"):
        start_ms = int(context["round"]["start"] * 1000)
        cutoff_ms = start_ms + int(p["screen_seconds"] * 1000)
        points = [
            (stamp, price)
            for stamp, price in context["price"].points(elapsed + 1)
            if start_ms <= stamp <= cutoff_ms
        ]
        if len(points) < p["screen_seconds"] * 0.80:
            state["screen_blocked"] = True
            return None
        squared = 0.0
        steps = 0
        for (t0, x0), (t1, x1) in zip(points, points[1:]):
            seconds = (t1 - t0) / 1000.0
            if 0 < seconds <= 5:
                squared += (x1 - x0) ** 2 / seconds
                steps += 1
        sigma = math.sqrt(squared / steps) if steps else 0.0
        if sigma > float(p["max_screen_sigma"]):
            state["screen_blocked"] = True
            return None
        near_band = max(
            p["minimum_near_band"],
            min(p["maximum_near_band"], p["near_band_vol_multiple"] * sigma * math.sqrt(10.0)),
        )
        crossings, near_duration = _strict_path_metrics(points, target, near_band, start_ms)
        limits = (p["max_danger_1"], p["max_danger_2"], p["max_danger_3"])
        strict_pass = (
            all(value <= limit for value, limit in zip(crossings, limits))
            and near_duration <= p["max_near_duration"]
        )
        if not strict_pass:
            state["screen_blocked"] = True
            return None
        state.update(screened=True, sigma=sigma, crossings=crossings, near_duration=near_duration)

    distance = reference - target
    if distance == 0:
        return None
    side = "up" if distance > 0 else "down"
    direction = 1 if side == "up" else -1
    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or not (0.0 < bid <= ask < 1.0) or ask - bid > p["max_spread"] + 1e-9:
        return None
    if not (p["min_entry_ask"] <= ask <= p["strict_max_ask"]):
        return None

    slope_60 = context["price"].slope(60)
    if slope_60 is None or slope_60 * direction < 0:
        return None

    safe_budget = _safe_budget(context, p)
    amount = math.floor((min(float(p["strict_stake"]), safe_budget) + 1e-9) * 100) / 100
    if amount < float(p["min_stake"]):
        return None
    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and ask_size * ask < float(p["depth_multiplier"]) * amount:
        return None

    return {
        "side": side,
        "amount": amount,
        "hold_to_settlement": True,
        "reason": f"B6.2_hold_ask={ask:.2f}",
        "metadata": {
            "sigma": round(state["sigma"], 3),
            "crossings": list(state["crossings"]),
            "near_duration": round(state["near_duration"], 3),
            "slope_60": round(slope_60, 5),
        },
    }

# [UNIFIED_FAIR_KELLY_HOOK]
def _attach_unified_fair_kelly():
    import importlib.util as _ilu, sys as _sys
    from pathlib import Path as _Path
    _fk_path = _Path(__file__).resolve().with_name("_fair_kelly.py")
    _mod = _sys.modules.get("_btc_new_fair_kelly")
    if _mod is None or getattr(_mod, "__file__", None) != str(_fk_path):
        _spec = _ilu.spec_from_file_location("_btc_new_fair_kelly", str(_fk_path))
        _mod = _ilu.module_from_spec(_spec)
        _sys.modules["_btc_new_fair_kelly"] = _mod
        _spec.loader.exec_module(_mod)
    return _mod.wrap_fair_strategy(decide, STRATEGY)


decide = _attach_unified_fair_kelly()
