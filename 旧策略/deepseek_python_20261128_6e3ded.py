# -*- coding: utf-8 -*-
"""07_前半程稳定_v5 (回归原版骨骼 + 滑动采样降噪)"""
import math

ENABLED = True

STRATEGY = {
    "name": "07_前半程稳定_v5_真降噪",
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
    "max_entry_ask": 0.85, # 放宽一点，防错杀
    "max_spread": 0.04,
    "tp": None,
    "exit_remaining": 20,
    "stop_loss": None,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    
    "screen_seconds": 150,
    # 🚨 核心放宽：因为排除了杂音，危险次数放到 4 次
    "max_danger_events": 4, 
    
    # 回归宽幅危险带
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    "safe_band_multiple": 2.5,
    "minimum_entry_lead_multiple": 1.25, 
    
    "hold_to_settlement": True,
    "take_profit": 0.15, 
    "hard_stop": 0.12, 
}

def _finite(value):
    return isinstance(value, (int, float)) and math.isfinite(value)

def _danger_count(points, target, near_band, safe_band):
    # 🚨 核心修复：用时间窗口降噪，每 3 秒取一个点，无视期间的毛刺
    filtered_points = []
    last_stamp = 0
    for stamp, price in points:
        if stamp - last_stamp >= 3000: # 每3000毫秒(3秒)采样一次
            filtered_points.append((stamp, price))
            last_stamp = stamp

    events = 0
    last_safe_side = 0
    inside_danger = False

    for stamp, price in filtered_points:
        distance = price - target
        # 进入危险区（离目标线很近）
        near = abs(distance) <= near_band
        # 处于安全带（离目标线较远，且判断方向）
        safe_side = 1 if distance >= safe_band else -1 if distance <= -safe_band else 0

        # 1. 记录尖峰接触：只要从外面扎入危险区，立马算一次！
        if near and not inside_danger:
            events += 1
            inside_danger = True
        elif not near:
            inside_danger = False

        # 2. 记录翻转：如果从上方安全区直接干到下方安全区（或者反过来）
        if safe_side != 0:
            if last_safe_side != 0 and safe_side != last_safe_side:
                events += 1 # 发生有效穿越，重罚！
            last_safe_side = safe_side

    # 如果最后一次采样还在危险区里，说明没逃出来
    if inside_danger:
        events += 1

    return events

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
        
        # 调用基于时间采样的降噪计数
        dangers = _danger_count(points, target, near_band, safe_band)
        
        state.update(screened=True, danger_events=dangers, near_band=near_band, safe_band=safe_band, screen_blocked=dangers > p["max_danger_events"])
        if state["screen_blocked"]:
            return None
            
    distance = reference - target
    near_band = state["near_band"]
    
    # 回归原始的距离倍数
    if abs(distance) < near_band * p["minimum_entry_lead_multiple"]:
        state["screen_blocked"] = True
        return None
        
    side = "up" if distance > 0 else "down"
    
    # 🚨 移除了 r15 反抽过滤，拥抱真正的趋势

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid): return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"]: return None
    if ask < bid or ask - bid > p["max_spread"]: return None

    return {"side": side, "amount": p["stake"], "hold_to_settlement": bool(p["hold_to_settlement"]), "reason": "stable_path_v5", "metadata": {"danger_events": state["danger_events"]}}

def should_exit(context):
    p = context["params"]
    profit = context["net_profit"]
    position = context.get("position") or {}
    session = context.get("state", {}).get("session", {})
    
    if not position:
        return None
        
    if profit >= p["take_profit"]:
        session["daily_pnl"] = session.get("daily_pnl", 0.0) + profit
        session["loss_streak"] = 0
        return "path_take_profit"
        
    if profit <= -p["hard_stop"]:
        session["daily_pnl"] = session.get("daily_pnl", 0.0) + profit
        session["loss_streak"] = session.get("loss_streak", 0) + 1
        if session["loss_streak"] >= 3:
            session["cooldown"] = 3
            session["loss_streak"] = 0
        return "path_hard_stop"

    side = position.get("side")
    distance = context.get("distance")
    if _finite(distance):
        if (side == "up" and distance <= 0) or (side == "down" and distance >= 0):
            session["daily_pnl"] = session.get("daily_pnl", 0.0) + profit
            session["loss_streak"] = session.get("loss_streak", 0) + 1
            if session["loss_streak"] >= 3:
                session["cooldown"] = 3
                session["loss_streak"] = 0
            return "path_target_crossed"
            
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