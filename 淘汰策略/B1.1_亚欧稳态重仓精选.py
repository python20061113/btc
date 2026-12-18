# -*- coding: utf-8 -*-
"""B1.1_亚欧稳态重仓精选
将 ROI 全榜第一（+21.8% ROI, 最大回撤仅 5.38U, 12胜/4负天）的“B1.0_亚欧盘路径稳态精选”放大至旗舰重仓级：
1. 完整保留亚欧盘（08:00-21:00 BJT）、前 150s 严格路径稳态、短长波比 <= 2.0、去偏现货双源同侧与 60s 斜率一致核心信号；
2. 买入带调整为黄金效率带 [0.45, 0.78]，[0.48, 0.72] 自动重仓至 4.0-4.5U，接近 0.78 平滑过渡至 3.0U；
3. 全程持有到期结算，用高 ROI 底座直接冲击绝对收益。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "B1.1_亚欧稳态重仓精选",
    "mode": "momentum",
    "stake": 4.0,
    "entry_start": 180,
    "entry_end": 188,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.45,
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
    "version": "1.1",
    "source_family": "B1_Scale_1.1",
    "min_stake": 1.5,
    "max_stake": 4.5,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.15,
    "family_principle": "路径稳定与趋势延续",
    "engine_revision": "B1.0高ROI底座(21.8%ROI)重仓升级：[0.48,0.72]重仓4.0-4.5U",
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _bjt_hour(context):
    st = (context.get("round") or {}).get("start")
    return int((float(st) + 28800.0) // 3600) % 24 if _finite(st) else None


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
        if sigma <= 0.05 or sigma > float(p["max_screen_sigma"]):
            state["screen_blocked"] = True
            return None
        near_band = max(p["minimum_near_band"], min(p["maximum_near_band"], p["near_band_vol_multiple"] * sigma * math.sqrt(10.0)))
        crossings, near_dur = _strict_path_metrics(points, target, near_band, start_ms)
        limits = (p["max_danger_1"], p["max_danger_2"], p["max_danger_3"])
        if not (all(v <= lim for v, lim in zip(crossings, limits)) and near_dur <= p["max_near_duration"]):
            state["screen_blocked"] = True
            return None
        state["screened"] = True

    vr = pv.volatility_ratio(short_window=15, long_window=180, short_min_samples=5, long_min_samples=20)
    if _finite(vr) and float(vr) > float(p["max_vol_ratio"]):
        return None

    fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _finite(fair_sp):
        return None
    d_ref = float(reference) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref == 0.0 or d_ref * d_sp <= 0.0:
        return None

    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0
    sl60 = pv.slope(60)
    if sl60 is None or sl60 * direction < 0.0:
        state["screen_blocked"] = True
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(x) for x in (ask, bid, depth)) or not 0 < bid <= ask < 1:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"] + 1e-9:
        return None

    if 0.48 <= ask <= 0.72:
        desired = float(p["max_stake"])
    elif ask > 0.72:
        desired = 3.0 + (float(p["max_stake"]) - 3.0) * max(0.0, min(1.0, (0.78 - float(ask)) / 0.06))
    else:
        desired = 3.5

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
        "reason": f"B1.1_ae_ask={ask:.2f}_u={amount:.2f}",
        "metadata": {"ask": round(float(ask), 4), "amount": amount},
    }
