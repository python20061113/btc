# -*- coding: utf-8 -*-
"""B7.1_双源路径稳态精选版
在 B7.0（+21.93U, 77.6% 胜率）基础上进一步提纯升级：
1. 增加极低波横盘滤网（sigma >= 0.35）避开类似 12-12/13 的小幅拉锯损盘，并拦截 3s 现货急反杀；
2. 买入带从 [0.50, 0.82] 收精到 [0.54, 0.80] 高盈亏比热门区，入场窗延展到 165-215s；
3. 将凯利基准仓从 1.0-2.5U 上移至 1.5-2.5U，放大高胜率稳态收益。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "B7.1_双源路径稳态精选版",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 165,
    "entry_end": 215,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.54,
    "max_entry_ask": 0.80,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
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
    "min_screen_sigma": 0.35,
    "max_screen_sigma": 6.5,
    "series": "B",
    "category": "趋势/路径",
    "version": "7.1",
    "source_family": "07_v14_Kelly_7.1",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.2,
    "family_principle": "路径稳定与趋势延续",
    "engine_revision": "B7.0升级：低波防锯(sig>=0.35)+热门带[0.54,0.80]+1/4凯利[1.5-2.5U]",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}

_SCALE_T4 = math.sqrt(2.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _t4_cdf(x):
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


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
    if not (context.get("data_quality") or {}).get("ready", True) or context.get("position"):
        return None
    state = context["state"]["round"]
    if state.get("screen_blocked"):
        return None
    p = context["params"]
    elapsed = context.get("elapsed")
    rem = context.get("remaining")
    target = context.get("target")
    reference = context.get("reference")
    if not all(_finite(v) for v in (elapsed, rem, target, reference)) or rem < 35.0:
        return None
    if not p["entry_start"] <= elapsed <= p["entry_end"]:
        return None

    pv = context.get("price")
    sp = context.get("spot")
    fees = context.get("fees")
    if pv is None or sp is None or fees is None:
        return None

    if not state.get("screened"):
        start_ms = int(context["round"]["start"] * 1000)
        cutoff_ms = start_ms + int(p["screen_seconds"] * 1000)
        points = [(stamp, price) for stamp, price in pv.points(elapsed + 1) if start_ms <= stamp <= cutoff_ms]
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
        if not (float(p["min_screen_sigma"]) <= sigma <= float(p["max_screen_sigma"])):
            state["screen_blocked"] = True
            return None
        near_band = max(p["minimum_near_band"], min(p["maximum_near_band"], p["near_band_vol_multiple"] * sigma * math.sqrt(10.0)))
        crossings, near_duration = _strict_path_metrics(points, target, near_band, start_ms)
        limits = (p["max_danger_1"], p["max_danger_2"], p["max_danger_3"])
        if not (all(v <= lim for v, lim in zip(crossings, limits)) and near_duration <= p["max_near_duration"]):
            state["screen_blocked"] = True
            return None
        state.update(screened=True, sigma=sigma)

    fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _finite(fair_sp):
        return None
    d_ref = float(reference) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref == 0 or d_ref * d_sp <= 0.0:
        return None

    side = "up" if d_ref > 0 else "down"
    direction = 1.0 if side == "up" else -1.0

    chg3 = sp.change(3)
    if _finite(chg3) and float(chg3) * direction < -3.0:
        return None
    slope_60 = pv.slope(60)
    if slope_60 is None or slope_60 * direction < 0:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1:
        return None
    if ask - bid > p["max_spread"] + 1e-9 or not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]):
        return None

    sigma = float(state.get("sigma") or 1.0)
    cons_dist = min(abs(d_ref), abs(d_sp))
    p_t4 = _t4_cdf(cons_dist / (sigma * math.sqrt(float(rem))) * _SCALE_T4)
    be = fees.break_even_probability(float(ask))
    if not _finite(be) or be >= 0.99:
        return None
    edge = max(0.0, p_t4 - float(be))
    kelly_f = 0.25 * edge / max(0.08, 1.0 - float(be))
    desired = float(p["min_stake"]) + (float(p["max_stake"]) - float(p["min_stake"])) * min(1.0, kelly_f / 0.15)

    acct = context.get("account") or {}
    limits = [desired, float(p["max_stake"])]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - float(p["daily_safety_buffer"])))
    amount = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amount < float(p["min_stake"]) or float(depth) * float(ask) < float(p["depth_multiplier"]) * amount:
        return None

    return {
        "side": side,
        "amount": amount,
        "hold_to_settlement": True,
        "reason": f"B7.1_edge={edge:+.3f}_amt={amount:.2f}_ask={ask:.2f}",
        "metadata": {"sigma": round(sigma, 3), "edge": round(edge, 4)},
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
