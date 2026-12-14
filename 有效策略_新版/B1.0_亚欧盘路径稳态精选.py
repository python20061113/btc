# -*- coding: utf-8 -*-
"""B1.0_亚欧盘路径稳态精选
在 B6.1 路径稳态热门校准基础上针对实盘优化：
1. 限定北京时间 08:00-21:00 亚欧盘黄金时段，入场窗稍微放宽至 180-188s 提升成交率；
2. 盘口深度倍率降为 1.15 减少 FOK 深度取消，叠加去偏现货同侧确认与短长波比 <= 2.0 防插针；
3. 买价锁定热门区 [0.48, 0.78]，按 1.5U-2.0U 稳态轻仓持有到期。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "B1.0_亚欧盘路径稳态精选",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 180,
    "entry_end": 188,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.48,
    "max_entry_ask": 0.78,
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
    "max_vol_ratio": 2.0,
    "series": "B",
    "category": "趋势/路径",
    "version": "1.0",
    "source_family": "B6.1_AE",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.15,
    "family_principle": "路径稳定与趋势延续",
    "engine_revision": "亚欧盘(08-21)路径稳态核心，放宽至188s并降深度要求为1.15以减少FOK取消",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _bjt_hour(context):
    r = context.get("round") or {}
    st = r.get("start")
    return int((float(st) + 28800.0) // 3600) % 24 if _finite(st) else None


def _fair_spot(context):
    sp, pv = context.get("spot"), context.get("price")
    if sp is None or pv is None:
        return None
    if hasattr(pv, "fair_spot"):
        return pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    current = context.get("spot_price")
    if not _finite(current):
        return None
    diffs = []
    last_sec = None
    for stamp, val in sp.points(60):
        sec = int(stamp) // 1000
        if sec == last_sec:
            continue
        last_sec = sec
        ref = pv.value_at_ms(stamp, max_age_ms=2000)
        if _finite(val) and _finite(ref):
            diffs.append(float(val) - float(ref))
    if len(diffs) < 15:
        return None
    diffs.sort()
    n = len(diffs)
    med = diffs[n // 2] if n % 2 else 0.5 * (diffs[n // 2 - 1] + diffs[n // 2])
    return float(current) - med


def _vol_ratio(pv, short_w=15, long_w=180):
    if hasattr(pv, "volatility_ratio"):
        return pv.volatility_ratio(short_window=short_w, long_window=long_w, short_min_samples=5, long_min_samples=20)
    rv_s = pv.realized_volatility(window_seconds=short_w, min_samples=5)
    rv_l = pv.realized_volatility(window_seconds=long_w, min_samples=20)
    if not _finite(rv_s) or not _finite(rv_l) or rv_l <= 0:
        return None
    return float(rv_s) / float(rv_l)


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


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", True):
        return None
    if context.get("position"):
        return None
    hour = _bjt_hour(context)
    if hour is None or not (8 <= hour < 21):
        return None
    state = context["state"]["round"]
    if state.get("screen_blocked"):
        return None
    p = context["params"]
    elapsed = context.get("elapsed")
    target = context.get("target")
    reference = context.get("reference")
    if not all(_finite(x) for x in (elapsed, target, reference)):
        return None
    if not p["entry_start"] <= elapsed <= p["entry_end"]:
        return None

    pv = context.get("price")
    sp = context.get("spot")
    if pv is None or sp is None or not sp.has_continuous(p["continuous_lookback_seconds"]):
        return None

    if not state.get("screened"):
        start_ms = int(context["round"]["start"] * 1000)
        cutoff_ms = start_ms + int(p["screen_seconds"] * 1000)
        points = [(stamp, px) for stamp, px in pv.points(elapsed + 1) if start_ms <= stamp <= cutoff_ms]
        if len(points) < p["screen_seconds"] * 0.80:
            state["screen_blocked"] = True
            return None
        squared = 0.0
        steps = 0
        for (t0, x0), (t1, x1) in zip(points, points[1:]):
            sec = (t1 - t0) / 1000.0
            if 0 < sec <= 5:
                squared += (x1 - x0) ** 2 / sec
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
        if not (all(v <= lim for v, lim in zip(crossings, limits)) and near_duration <= p["max_near_duration"]):
            state["screen_blocked"] = True
            return None
        state.update(screened=True, sigma=sigma, crossings=crossings, near_duration=near_duration)

    fair_spot = _fair_spot(context)
    if not _finite(fair_spot):
        return None
    distance = float(reference) - float(target)
    dist_spot = float(fair_spot) - float(target)
    if distance * dist_spot <= 0:
        return None

    side = "up" if distance > 0 else "down"
    direction = 1.0 if side == "up" else -1.0

    slope_60 = pv.slope(60)
    if not _finite(slope_60) or float(slope_60) * direction <= 0:
        return None
    sp_chg3 = sp.change(3)
    if not _finite(sp_chg3) or float(sp_chg3) * direction < 0:
        return None
    vr = _vol_ratio(pv, 15, 180)
    if not _finite(vr) or float(vr) > float(p["max_vol_ratio"]):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(x) for x in (ask, bid, depth)) or not 0 < bid <= ask < 1 or depth <= 0:
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"] or ask - bid > p["max_spread"] + 1e-9:
        return None

    desired = 2.0 if state["crossings"][2] == 0 and abs(distance) >= 15.0 else 1.5
    acct = context.get("account") or {}
    cash, cap, risk = acct.get("available_cash"), acct.get("max_order_usdt"), acct.get("daily_remaining_risk")
    if not _finite(cash):
        return None
    limits = [float(cash), float(p["max_stake"]), desired]
    if _finite(cap):
        limits.append(float(cap))
    if _finite(risk):
        limits.append(max(0.0, float(risk) - float(p["daily_safety_buffer"])))
    amount = math.floor((min(limits) + 1e-9) * 100) / 100
    if amount < float(p["min_stake"]) or depth * ask < float(p["depth_multiplier"]) * amount:
        return None

    return {
        "side": side,
        "amount": amount,
        "hold_to_settlement": True,
        "reason": f"B1.0_ae_stable_ask={ask:.2f}",
        "metadata": {
            "sigma": round(state["sigma"], 3),
            "crossings": list(state["crossings"]),
            "near_duration": round(state["near_duration"], 3),
            "vol_ratio": round(float(vr), 3),
            "bjt_hour": hour,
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
