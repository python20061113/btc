# -*- coding: utf-8 -*-
"""前半程路径稳定入场。

仅检查本局开始后的前 150 秒：穿越目标线，以及靠近目标线后又退回原侧，
都记为一次危险事件。危险事件过多则整局放弃；否则在约第 180 秒买入
当前领先方向。全部判断只使用决策时已经发生的价格与盘口。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "07_前半程路径稳定入场V1",
    "mode": "momentum",
    "stake": 0.5,
    "entry_start": 180,
    "entry_end": 185,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.20,
    "max_entry_ask": 0.78,
    "max_spread": 0.03,
    "tp": None,
    "exit_remaining": 20,
    "stop_loss": None,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "screen_seconds": 150,
    "max_danger_events": 3,
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    "safe_band_multiple": 2.5,
    "minimum_entry_lead_multiple": 1.25,
    # The path filter predicts settlement stability. Tests showed that ordinary
    # intraround exits destroyed that edge, so a passed entry is held to settlement.
    "hold_to_settlement": True,
    "take_profit": 0.10,
    "hard_stop": 0.18,
}


def _finite(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def _danger_count(points, target, near_band, safe_band):
    """Count separate target crossings and same-side near misses."""
    last_safe_side = 0
    inside_danger = False
    events = 0

    for _stamp, price in points:
        distance = price - target
        safe_side = 1 if distance >= safe_band else -1 if distance <= -safe_band else 0
        near = abs(distance) <= near_band

        if near:
            inside_danger = True

        if safe_side:
            if last_safe_side and safe_side != last_safe_side:
                # A complete crossing counts once, even if it passed through the
                # danger band for several samples.
                events += 1
                inside_danger = False
            elif inside_danger and last_safe_side == safe_side:
                # It approached the target closely and recovered on the same side.
                events += 1
                inside_danger = False
            last_safe_side = safe_side

    # Being left close to the line at the screening cutoff is itself dangerous.
    if inside_danger:
        events += 1
    return events


def decide(context):
    state = context["state"]["round"]
    if state.get("screen_blocked"):
        return None

    elapsed = context.get("elapsed")
    target = context.get("target")
    reference = context.get("reference")
    if not all(_finite(value) for value in (elapsed, target, reference)):
        return None

    p = context["params"]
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
            state["screen_reason"] = "insufficient_causal_path"
            return None

        squared = 0.0
        valid_steps = 0
        for (t0, x0), (t1, x1) in zip(points, points[1:]):
            seconds = (t1 - t0) / 1000.0
            if 0 < seconds <= 5:
                squared += (x1 - x0) ** 2 / seconds
                valid_steps += 1
        sigma = math.sqrt(squared / valid_steps) if valid_steps else 0.0
        near_band = max(
            p["minimum_near_band"],
            min(
                p["maximum_near_band"],
                p["near_band_vol_multiple"] * sigma * math.sqrt(10.0),
            ),
        )
        safe_band = near_band * p["safe_band_multiple"]
        dangers = _danger_count(points, target, near_band, safe_band)
        state.update(
            screened=True,
            danger_events=dangers,
            near_band=near_band,
            safe_band=safe_band,
            screen_blocked=dangers > p["max_danger_events"],
        )
        if state["screen_blocked"]:
            return None

    distance = reference - target
    near_band = state["near_band"]
    if abs(distance) < near_band * p["minimum_entry_lead_multiple"]:
        state["screen_blocked"] = True
        state["screen_reason"] = "lead_too_close_at_entry"
        return None

    side = "up" if distance > 0 else "down"
    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid):
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"]:
        return None
    if ask < bid or ask - bid > p["max_spread"]:
        return None

    return {
        "side": side,
        "amount": p["stake"],
        "hold_to_settlement": bool(p["hold_to_settlement"]),
        "reason": "stable_first_half_path",
        "metadata": {
            "danger_events": state["danger_events"],
            "near_band": round(near_band, 3),
            "entry_lead": round(distance, 3),
        },
    }


def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    if profit >= p["take_profit"]:
        return "path_take_profit"
    if profit <= -p["hard_stop"]:
        return "path_hard_stop"

    position = context.get("position") or {}
    side = position.get("side")
    distance = context.get("distance")
    if _finite(distance):
        if (side == "up" and distance <= 0) or (side == "down" and distance >= 0):
            return "path_target_crossed"
    if context["remaining"] <= p["exit_remaining"]:
        return "path_time_exit"
    return None
