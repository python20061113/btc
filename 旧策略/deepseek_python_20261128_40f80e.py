# -*- coding: utf-8 -*-
"""07_前半程稳定_v4 (降噪过滤 + 尖峰识别 + 限制4次)"""
import math

ENABLED = True

STRATEGY = {
    "name": "07_前半程稳定_v4_精准降噪",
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
    "max_entry_ask": 0.78,
    "max_spread": 0.03,
    "tp": None,
    "exit_remaining": 20,
    "stop_loss": None,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    
    "screen_seconds": 150,
    # 🚨 核心放宽：因为有降噪，危险次数放宽到 4 次
    "max_danger_events": 4, 
    
    "minimum_near_band": 5.0,
    "maximum_near_band": 20.0,
    "near_band_vol_multiple": 0.60,
    "safe_band_multiple": 1.5,
    "minimum_entry_lead_multiple": 1.80, 
    
    # 🚨 新增：噪音消除阈值（价格波动小于此值的视为噪音，不作数）
    "noise_deadband": 2.5, 
    
    "hold_to_settlement": True,
    "take_profit": 0.15, 
    "hard_stop": 0.12, 
}

def _finite(value):
    return isinstance(value, (int, float)) and math.isfinite(value)

def _danger_count(points, target, near_band, safe_band, noise_deadband):
    # 1. 降噪处理：一阶差分滤波
    filtered_points = []
    for stamp, price in points:
        if not filtered_points:
            filtered_points.append((stamp, price))
            continue
        # 如果当前价格与上一个保留点差距过小，直接忽略（视为噪音）
        if abs(price - filtered_points[-1][1]) < noise_deadband:
            continue
        filtered_points.append((stamp, price))
        
    events = 0
    last_safe_side = 0
    inside_danger = False
    
    # 2. 识别尖峰与穿越
    for stamp, price in filtered_points:
        distance = price - target
        abs_dist = abs(distance)
        
        # 判断所处区域
        safe_side = 1 if distance >= safe_band else -1 if distance <= -safe_band else 0
        near = abs_dist <= near_band
        
        if near:
            # 猛然扎入危险区（尖峰），立刻记录
            if not inside_danger:
                inside_danger = True
                events += 1 
        else:
            # 离开危险区
            if inside_danger:
                inside_danger = False
                
        # 完全越过目标线（翻转）
        if safe_side:
            if last_safe_side and safe_side != last_safe_side:
                events += 1
                inside_danger = False
            last_safe_side = safe_side
            
    # 如果最后还在危险区，额外重罚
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
        
        # 调用新版降噪危险计数
        dangers = _danger_count(points, target, near_band, safe_band, p["noise_deadband"])
        
        state.update(screened=True, danger_events=dangers, near_band=near_band, safe_band=safe_band, screen_blocked=dangers > p["max_danger_events"])
        if state["screen_blocked"]:
            return None
            
    distance = reference - target
    near_band = state["near_band"]
    
    if abs(distance) < near_band * p["minimum_entry_lead_multiple"]:
        state["screen_blocked"] = True
        return None
        
    side = "up" if distance > 0 else "down"
    
    # 入场瞬间防反抽
    r15 = context["price"].change(15)
    if r15 is not None:
        if side == "up" and r15 < -2.0:
            state["screen_blocked"] = True
            return None
        if side == "down" and r15 > 2.0:
            state["screen_blocked"] = True
            return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid): return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"]: return None
    if ask < bid or ask - bid > p["max_spread"]: return None

    return {"side": side, "amount": p["stake"], "hold_to_settlement": bool(p["hold_to_settlement"]), "reason": "stable_path_v4", "metadata": {"danger_events": state["danger_events"]}}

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