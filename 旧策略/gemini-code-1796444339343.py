# -*- coding: utf-8 -*-
"""07_前半程稳定_v14_安全垫融合版（修复hold_to_settlement跳过退出Bug + 注入Z-Score安全垫与真熔断）。"""
import math

ENABLED = True

STRATEGY = {
    "name": "07_前半程稳定_v14_安全垫融合",
    "mode": "momentum",
    "stake": 1.5,
    "entry_start": 175,
    "entry_end": 195,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.52,
    "max_entry_ask": 0.78,
    "max_spread": 0.035,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    # 沿用 v13 核心分段过滤参数
    "screen_seconds": 150,
    "max_danger_1": 3,
    "max_danger_2": 2,
    "max_danger_3": 1,
    "max_danger_duration": 28.0,
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    # 融合安全垫与风控参数
    "min_z_score": 0.45,
    "tp_bid_price": 0.96,
    "stop_ema_prob": 0.48,
    "daily_loss_limit": -2.8,
}


def _finite(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def _get(obj, k, d=None):
    return d if obj is None else (obj.get(k, d) if isinstance(obj, dict) else getattr(obj, k, d))


def _update_ema(context):
    cstate = context["state"]["continuous"]
    rstate = context["state"]["round"]
    elapsed = context.get("elapsed")
    ua, ub, da, db = context.get("up_ask"), context.get("up_bid"), context.get("down_ask"), context.get("down_bid")
    if not all(_finite(x) for x in (elapsed, ua, ub, da, db)):
        return None
    um, dm = 0.5 * (ua + ub), 0.5 * (da + db)
    if "ema_up" not in cstate:
        cstate["ema_up"], cstate["ema_down"] = um, dm
        rstate["last_ema_t"] = elapsed
    elif abs(elapsed - rstate.get("last_ema_t", -1.0)) >= 0.2:
        cstate["ema_up"] = 0.30 * um + 0.70 * cstate["ema_up"]
        cstate["ema_down"] = 0.30 * dm + 0.70 * cstate["ema_down"]
        rstate["last_ema_t"] = elapsed
    return cstate


def _calc_z_score(context):
    ref, target, rem = context.get("reference"), context.get("target"), context.get("remaining")
    if not all(_finite(x) for x in (ref, target, rem)):
        return None
    if rem <= 1.0:
        return 8.0 if ref >= target else -8.0
    vol = context.get("volatility_per_s") or 12.0
    if not _finite(vol) or vol <= 0:
        vol = 12.0
    return max(min((ref - target) / (vol * math.sqrt(float(rem))), 8.0), -8.0)


def _danger_count_segmented(points, target, near_band, start_ms):
    filtered_points = []
    last_stamp = 0
    for stamp, price in points:
        if stamp - last_stamp >= 3000:
            filtered_points.append((stamp, price))
            last_stamp = stamp

    dangers_1, dangers_2, dangers_3 = 0, 0, 0
    total_danger_time = 0.0
    last_side = 0
    last_stamp_sec = 0.0

    for stamp, price in filtered_points:
        elapsed_sec = (stamp - start_ms) / 1000.0
        if elapsed_sec > 150.0:
            break

        distance = abs(price - target)
        current_side = 1 if price >= target else -1

        if distance <= near_band and last_stamp_sec > 0:
            total_danger_time += (elapsed_sec - last_stamp_sec)

        if last_side != 0 and current_side != last_side:
            if elapsed_sec < 60.0:
                dangers_1 += 1
            elif elapsed_sec < 120.0:
                dangers_2 += 1
            else:
                dangers_3 += 1

        last_side = current_side
        last_stamp_sec = elapsed_sec

    return dangers_1, dangers_2, dangers_3, total_danger_time


def _sync_session_day_and_cooldown(context):
    session = context["state"]["session"]
    r_info = context.get("round") or {}
    round_id = _get(r_info, "id", "")
    current_start = _get(r_info, "start", 0) or 0

    current_day = int((current_start + 8 * 3600) // 86400) if current_start else 0
    if session.get("current_day") != current_day:
        session["current_day"] = current_day
        session["daily_pnl"] = 0.0
        session["loss_streak"] = 0
        session["cooldown_rounds"] = 0
        session["last_cooled_round"] = ""

    # 按局号去重扣减冷却局数（修复原版每秒减1导致3秒失效的Bug）
    if session.get("cooldown_rounds", 0) > 0 and round_id and session.get("last_cooled_round") != round_id:
        session["cooldown_rounds"] -= 1
        session["last_cooled_round"] = round_id

    return session


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    cstate = _update_ema(context)
    if cstate is None:
        return None

    session = _sync_session_day_and_cooldown(context)
    p = context["params"]

    # 真正的单日亏损前置熔断（防止触发软件单日爆仓红线）
    if session.get("daily_pnl", 0.0) <= p["daily_loss_limit"]:
        return None
    if session.get("cooldown_rounds", 0) > 0:
        return None

    state = context["state"]["round"]
    if state.get("screen_blocked"):
        return None

    elapsed = context.get("elapsed")
    target = context.get("target")
    reference = context.get("reference")
    if not all(_finite(v) for v in (elapsed, target, reference)):
        return None
    if not (p["entry_start"] <= elapsed <= p["entry_end"]):
        return None

    # 1. 前150秒路径稳定性筛选（保留 v13 精华）
    if not state.get("screened"):
        r_info = context.get("round") or {}
        start_sec = _get(r_info, "start", 0) or 0
        if start_sec <= 0:
            return None
        start_ms = int(start_sec * 1000)
        cutoff_ms = start_ms + int(p["screen_seconds"] * 1000)
        points = [(s, px) for s, px in context["price"].points(elapsed + 1) if start_ms <= s <= cutoff_ms]

        if len(points) < p["screen_seconds"] * 0.80:
            state["screen_blocked"] = True
            return None

        squared = 0.0
        valid_steps = 0
        for (t0, x0), (t1, x1) in zip(points, points[1:]):
            sec = (t1 - t0) / 1000.0
            if 0 < sec <= 5.0:
                squared += (x1 - x0) ** 2 / sec
                valid_steps += 1
        sigma = math.sqrt(squared / valid_steps) if valid_steps else 0.0

        near_band = max(
            p["minimum_near_band"],
            min(p["maximum_near_band"], p["near_band_vol_multiple"] * sigma * math.sqrt(10.0))
        )
        d1, d2, d3, d_time = _danger_count_segmented(points, target, near_band, start_ms)

        if d1 > p["max_danger_1"] or d2 > p["max_danger_2"] or d3 > p["max_danger_3"]:
            state["screen_blocked"] = True
            return None
        if d_time > p["max_danger_duration"]:
            state["screen_blocked"] = True
            return None

        state["danger_events"] = d1 + d2 + d3
        state["screened"] = True

    # 2. 融合 Z-Score 安全垫过滤贴线硬币局
    z_score = _calc_z_score(context)
    if z_score is None:
        return None

    distance = reference - target
    if distance > 0 and z_score >= p["min_z_score"]:
        side = "up"
    elif distance < 0 and z_score <= -p["min_z_score"]:
        side = "down"
    else:
        return None

    # 3. 趋势与平滑一致性校验
    slope_60 = context["price"].slope(60)
    slope_15 = context["price"].slope(15)
    if slope_60 is not None:
        if (side == "up" and slope_60 < 0) or (side == "down" and slope_60 > 0):
            return None
    if slope_15 is not None:
        if (side == "up" and slope_15 < -0.4) or (side == "down" and slope_15 > 0.4):
            return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid):
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]):
        return None
    if ask < bid or (ask - bid) > p["max_spread"]:
        return None

    ema_prob = cstate["ema_up"] if side == "up" else cstate["ema_down"]
    if ema_prob < ask - 0.02:
        return None

    return {
        "side": side,
        "amount": p["stake"],
        # 关键修复：设为 False 让 should_exit 真正生效执行止盈与反转止损！
        "hold_to_settlement": False,
        "reason": f"v14_stable_z={z_score:.2f}",
        "metadata": {"danger_events": state.get("danger_events", 0), "entry_z": z_score}
    }


def _record_exit_pnl(context, reason):
    session = context["state"]["session"]
    rstate = context["state"]["round"]
    if rstate.get("pnl_recorded"):
        return
    profit = context.get("net_profit")
    if _finite(profit):
        session["daily_pnl"] = session.get("daily_pnl", 0.0) + float(profit)
        if profit > 0:
            session["loss_streak"] = 0
        else:
            session["loss_streak"] = session.get("loss_streak", 0) + 1
            if session["loss_streak"] >= 2:
                session["cooldown_rounds"] = 2
                session["loss_streak"] = 0
        rstate["pnl_recorded"] = True


def should_exit(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    cstate = _update_ema(context)
    pos = context.get("position")
    if not pos or cstate is None:
        return None

    p = context["params"]
    side = _get(pos, "side")
    if side not in ("up", "down"):
        return None

    age = _get(pos, "age_seconds", 0.0) or 0.0
    if age < 2.0:
        return {"action": "hold"}

    curr_bid = context.get(side + "_bid")
    curr_ema = cstate["ema_up"] if side == "up" else cstate["ema_down"]
    distance = context.get("distance")
    slope_10 = context["price"].slope(10) if context.get("price") else 0.0
    slope_10 = 0.0 if slope_10 is None else slope_10

    # 1. 高位锁定止盈（bid >= 0.96 落袋为安，避开最后几秒缺口）
    if _finite(curr_bid) and curr_bid >= p["tp_bid_price"]:
        _record_exit_pnl(context, "tp_96")
        return {"action": "sell", "reason": "v14_tp_96"}

    # 2. 盘口平滑概率跌破 0.48 止损
    if curr_ema < p["stop_ema_prob"]:
        _record_exit_pnl(context, "ema_stop")
        return {"action": "sell", "reason": f"v14_ema_stop={curr_ema:.3f}"}

    # 3. 过线反转提前抢跑止损（防盘口延迟大滑点）
    if _finite(distance):
        if side == "up" and distance <= -2.0 and slope_10 < -0.3:
            _record_exit_pnl(context, "cross_stop")
            return {"action": "sell", "reason": "v14_cross_down_stop"}
        if side == "down" and distance >= 2.0 and slope_10 > 0.3:
            _record_exit_pnl(context, "cross_stop")
            return {"action": "sell", "reason": "v14_cross_up_stop"}

    return {"action": "hold"}