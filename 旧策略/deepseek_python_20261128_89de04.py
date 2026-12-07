# -*- coding: utf-8 -*-
"""07_前半程稳定_v7 (分段容忍 + 纯过线反转止损)"""
import math

ENABLED = True

STRATEGY = {
    "name": "07_前半程稳定_v7_过线斩仓",
    "mode": "momentum",
    "stake": 1.5, 
    
    "entry_start": 180,
    "entry_end": 185,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.20,
    "max_entry_ask": 0.85, 
    "max_spread": 0.04,
    "tp": None,
    "exit_remaining": 20,
    "stop_loss": None,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    
    "screen_seconds": 150,
    
    # 分段容忍
    "max_danger_1": 3, 
    "max_danger_2": 2, 
    "max_danger_3": 1, 
    
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    "safe_band_multiple": 2.5,
    "minimum_entry_lead_multiple": 1.25, 
    
    "hold_to_settlement": True,
    "take_profit": 0.15, 
    # 🚨 彻底删除 hard_stop，不再根据亏损比例止损
}


def _finite(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def _danger_count_segmented(points, target, near_band, safe_band, start_ms):
    # 滑动窗口降噪 (每3秒采1个样)
    filtered_points = []
    last_stamp = 0
    for stamp, price in points:
        if stamp - last_stamp >= 3000:
            filtered_points.append((stamp, price))
            last_stamp = stamp

    dangers_1 = 0
    dangers_2 = 0
    dangers_3 = 0
    
    last_safe_side = 0
    inside_danger = False

    for stamp, price in filtered_points:
        elapsed_sec = (stamp - start_ms) / 1000.0
        if elapsed_sec > 150:
            break

        distance = price - target
        near = abs(distance) <= near_band
        safe_side = 1 if distance >= safe_band else -1 if distance <= -safe_band else 0

        is_danger = False
        if near and not inside_danger:
            is_danger = True
            inside_danger = True
        elif not near:
            inside_danger = False

        if safe_side != 0:
            if last_safe_side != 0 and safe_side != last_safe_side:
                is_danger = True
            last_safe_side = safe_side

        if is_danger:
            if elapsed_sec < 60:
                dangers_1 += 1
            elif elapsed_sec < 120:
                dangers_2 += 1
            else:
                dangers_3 += 1

    if inside_danger:
        dangers_3 += 1

    return dangers_1, dangers_2, dangers_3


def decide(context):
    state = context["state"]["round"]
    session = context.get("state", {}).get("session", {})
    
    current_start = context.get("round", {}).get("start", 0) if context.get("round") else 0
    if current_start:
        beijing_time = current_start + 8 * 3600
        current_day = int(beijing_time // 86400)
    else:
        current_day = 0
    
    if "current_day" not in session:
        session["current_day"] = current_day
        session["daily_pnl"] = 0.0
        session["loss_streak"] = 0
        session["cooldown"] = 0
        
    if session["current_day"] != current_day:
        session["current_day"] = current_day
        session["daily_pnl"] = 0.0
        session["loss_streak"] = 0
        session["cooldown"] = 0
        
    if session["daily_pnl"] <= -3.5:
        return None
    if session["cooldown"] > 0:
        session["cooldown"] -= 1
        return None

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
        points = [(stamp, price) for stamp, price in context["price"].points(elapsed + 1) if start_ms <= stamp <= cutoff_ms]
        
        if len(points) < p["screen_seconds"] * 0.80:
            state["screen_blocked"] = True
            return None
            
        squared = 0.0
        valid_steps = 0
        for (t0, x0), (t1, x1) in zip(points, points[1:]):
            seconds = (t1 - t0) / 1000.0
            if 0 < seconds <= 5:
                squared += (x1 - x0) ** 2 / seconds
                valid_steps += 1
        sigma = math.sqrt(squared / valid_steps) if valid_steps else 0.0
        
        near_band = max(p["minimum_near_band"], min(p["maximum_near_band"], p["near_band_vol_multiple"] * sigma * math.sqrt(10.0)))
        safe_band = near_band * p["safe_band_multiple"]
        
        d1, d2, d3 = _danger_count_segmented(points, target, near_band, safe_band, start_ms)
        
        state["danger_events"] = d1 + d2 + d3 
        state["near_band"] = near_band
        
        if d1 > p["max_danger_1"] or d2 > p["max_danger_2"] or d3 > p["max_danger_3"]:
            state["screen_blocked"] = True
            return None
            
        state["screened"] = True
            
    distance = reference - target
    near_band = state["near_band"]
    
    if abs(distance) < near_band * p["minimum_entry_lead_multiple"]:
        state["screen_blocked"] = True
        return None
        
    side = "up" if distance > 0 else "down"

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid): return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"]: return None
    if ask < bid or ask - bid > p["max_spread"]: return None

    return {
        "side": side, 
        "amount": p["stake"], 
        "hold_to_settlement": bool(p["hold_to_settlement"]), 
        "reason": "stable_path_v7", 
        "metadata": {"danger_events": state["danger_events"]}
    }


def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    position = context.get("position") or {}
    session = context.get("state", {}).get("session", {})
    
    if not position:
        return None
        
    # 1. 止盈：赚到 0.15 跑路
    if profit >= p["take_profit"]:
        session["daily_pnl"] = session.get("daily_pnl", 0.0) + profit
        session["loss_streak"] = 0
        return "path_take_profit"
        
    # 🚨 2. 核心逻辑：过线反转斩仓
    # 如果是买涨(UP)，此时价格跌破了目标线(distance < 0)，说明大势已去，立刻止损。
    # 如果是买跌(DOWN)，此时价格突破了目标线(distance > 0)，说明反转了，立刻止损。
    # 注意：这里只要过线（distance 穿过 0）就斩，没穿过就算跌再多也不管。
    side = position.get("side")
    distance = context.get("distance")
    if _finite(distance):
        if (side == "up" and distance <= 0) or (side == "down" and distance >= 0):
            session["daily_pnl"] = session.get("daily_pnl", 0.0) + profit
            session["loss_streak"] = session.get("loss_streak", 0) + 1
            # 连败保护
            if session["loss_streak"] >= 3:
                session["cooldown"] = 3
                session["loss_streak"] = 0
            return "reversal_crossed_stop"
            
    # 3. 尾盘兜底
    if context["remaining"] <= p["exit_remaining"]:
        session["daily_pnl"] = session.get("daily_pnl", 0.0) + profit
        if profit > 0:
            session["loss_streak"] = 0
            return "path_time_exit"
        else:
            session["loss_streak"] = session.get("loss_streak", 0) + 1
            if session["loss_streak"] >= 3:
                session["cooldown"] = 3
                session["loss_streak"] = 0 
            return "path_time_exit"
    return None