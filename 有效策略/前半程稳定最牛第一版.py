# -*- coding: utf-8 -*-
"""07_前半程稳定_v13（提高资金效率，限制高价合约尾部风险）。"""
import math

ENABLED = True

STRATEGY = {
    "name": "07_前半程稳定_v13_高效平衡",
    "mode": "momentum",
    "stake": 2.0,
    
    "entry_start": 170,
    "entry_end": 195,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.20,
    # 高于 0.80 时赢一单的利润过薄，而错一单仍损失整仓。
    "max_entry_ask": 0.80,
    "max_spread": 0.04,
    "tp": None,
    "exit_remaining": 20,
    "stop_loss": None,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    
    "screen_seconds": 150,
    
    # 🚨 回归 v6 的温和分段计数
    "max_danger_1": 3, 
    "max_danger_2": 2, 
    "max_danger_3": 1, 
    
    # 🚨 逗留时间放宽到 30 秒
    "max_danger_duration": 30.0, 
    
    "minimum_near_band": 8.0, 
    "maximum_near_band": 30.0, 
    "near_band_vol_multiple": 0.80,
    # 🚨 去掉距离限制，贴线也买
    "minimum_entry_lead_multiple": 0.0, 
    
    "hold_to_settlement": False,
    "take_profit": 0.15, 
}


def _finite(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def _danger_count_segmented(points, target, near_band, start_ms):
    # 3秒滑动降噪
    filtered_points = []
    last_stamp = 0
    for stamp, price in points:
        if stamp - last_stamp >= 3000:
            filtered_points.append((stamp, price))
            last_stamp = stamp

    dangers_1 = 0
    dangers_2 = 0
    dangers_3 = 0
    total_danger_time = 0.0 
    
    last_side = 0 
    last_stamp_sec = 0.0

    for stamp, price in filtered_points:
        elapsed_sec = (stamp - start_ms) / 1000.0
        if elapsed_sec > 150:
            break

        distance = abs(price - target)
        current_side = 1 if price >= target else -1

        # 统计逗留时间
        if distance <= near_band:
            if last_stamp_sec > 0:
                total_danger_time += (elapsed_sec - last_stamp_sec)
            
        # 危险穿越计数
        if last_side != 0 and current_side != last_side:
            if elapsed_sec < 60:
                dangers_1 += 1
            elif elapsed_sec < 120:
                dangers_2 += 1
            else:
                dangers_3 += 1

        last_side = current_side
        last_stamp_sec = elapsed_sec

    return dangers_1, dangers_2, dangers_3, total_danger_time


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
        
        d1, d2, d3, d_time = _danger_count_segmented(points, target, near_band, start_ms)
        
        state["danger_events"] = d1 + d2 + d3 
        state["near_band"] = near_band
        
        # 判定
        if d1 > p["max_danger_1"] or d2 > p["max_danger_2"] or d3 > p["max_danger_3"]:
            state["screen_blocked"] = True
            return None
            
        if d_time > p["max_danger_duration"]:
            state["screen_blocked"] = True
            return None
            
        state["screened"] = True
            
    distance = reference - target
    
    # 移除距离限制（或者倍数设为0），直接按方向买
    side = "up" if distance > 0 else "down"
    
    # 🚨 宽松的斜率过滤：只要过去 60 秒大趋势不和咱们作对就行
    slope_60 = context["price"].slope(60)
    if slope_60 is not None:
        if side == "up" and slope_60 < 0:
            state["screen_blocked"] = True
            return None
        if side == "down" and slope_60 > 0:
            state["screen_blocked"] = True
            return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid): return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"]: return None
    if ask < bid or ask - bid > p["max_spread"]: return None

    return {
        "side": side, 
        "amount": p["stake"], 
        "hold_to_settlement": bool(p["hold_to_settlement"]), 
        "reason": "stable_path_v12", 
        "metadata": {"danger_events": state["danger_events"]}
    }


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
        
    # 过线止损
    side = position.get("side")
    distance = context.get("distance")
    if _finite(distance):
        if (side == "up" and distance <= 0) or (side == "down" and distance >= 0):
            session["daily_pnl"] = session.get("daily_pnl", 0.0) + profit
            session["loss_streak"] = session.get("loss_streak", 0) + 1
            if session["loss_streak"] >= 3:
                session["cooldown"] = 3
                session["loss_streak"] = 0
            return "reversal_crossed_stop"
            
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
