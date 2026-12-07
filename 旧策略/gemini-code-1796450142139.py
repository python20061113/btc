# -*- coding: utf-8 -*-
"""A4_Kalman卡尔曼状态估计：用位置-速度双状态卡尔曼滤波器剥离高频噪声，追踪真实趋势。"""
import math
import numpy as np

ENABLED = True

STRATEGY = {
    "name": "A4_Kalman卡尔曼状态估计",
    "mode": "momentum",
    "stake": 1.5,
    "entry_start": 155,
    "entry_end": 225,
    "lookback": 15,
    "trend_lookback": 240,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.45,
    "max_entry_ask": 0.76,
    "max_spread": 0.035,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 150,
}


def _finite(v):
    return isinstance(v, (int, float)) and math.isfinite(v)


def _get(obj, k, d=None):
    return d if obj is None else (obj.get(k, d) if isinstance(obj, dict) else getattr(obj, k, d))


def _sync_daily_ledger(context):
    session = context["state"]["session"]
    r_info = context.get("round") or {}
    rid = _get(r_info, "id", "")
    start_ts = _get(r_info, "start", 0) or 0
    day_id = int((start_ts + 8 * 3600) // 86400) if start_ts else 0

    if session.get("day_id") != day_id:
        session["day_id"] = day_id
        session["daily_pnl"] = 0.0
        session["loss_streak"] = 0
        session["cooldown"] = 0
        session["last_cool_id"] = ""
        session["open_pos"] = None

    open_pos = session.get("open_pos")
    if open_pos and rid and rid != open_pos["round_id"]:
        rounds = context.get("rounds")
        if rounds is not None:
            rows = rounds.at_elapsed(295, lookback_seconds=1800) or []
            for row in rows:
                if _get(row, "id") == open_pos["round_id"] or _get(row, "round_id") == open_pos["round_id"]:
                    r_ref, r_tgt = _get(row, "reference"), _get(row, "target")
                    if _finite(r_ref) and _finite(r_tgt):
                        won = (r_ref >= r_tgt) if open_pos["side"] == "up" else (r_ref < r_tgt)
                        pnl = (open_pos["stake"] * (1.0 - open_pos["ask"]) / open_pos["ask"]) if won else (-open_pos["stake"])
                        if open_pos["day_id"] == day_id:
                            session["daily_pnl"] = session.get("daily_pnl", 0.0) + pnl
                            if won:
                                session["loss_streak"] = 0
                            else:
                                session["loss_streak"] = session.get("loss_streak", 0) + 1
                                if session["loss_streak"] >= 2:
                                    session["cooldown"] = 2
                                    session["loss_streak"] = 0
                    break
        session["open_pos"] = None

    if session.get("cooldown", 0) > 0 and rid and session.get("last_cool_id") != rid:
        session["cooldown"] -= 1
        session["last_cool_id"] = rid

    return session


def _run_kalman(points):
    """对 (timestamp_ms, price) 序列运行一维恒速卡尔曼滤波，返回过滤后价格与真实速度。"""
    x = np.array([points[0][1], 0.0], dtype=float)
    P = np.array([[10.0, 0.0], [0.0, 2.0]], dtype=float)
    R = 25.0  # 观测噪声方差
    q = 0.25  # 过程加速度噪声

    for i in range(1, len(points)):
        dt = max((points[i][0] - points[i - 1][0]) / 1000.0, 0.2)
        if dt > 5.0:
            dt = 1.0
        F = np.array([[1.0, dt], [0.0, 1.0]], dtype=float)
        Q = q * np.array([[0.25 * dt**4, 0.5 * dt**3], [0.5 * dt**3, dt**2]], dtype=float)
        H = np.array([[1.0, 0.0]], dtype=float)

        # 预测步
        x = F @ x
        P = F @ P @ F.T + Q

        # 更新步
        z = points[i][1]
        y = z - (H @ x)[0]
        S = (H @ P @ H.T)[0, 0] + R
        K = (P @ H.T)[:, 0] / S
        x = x + K * y
        P = (np.eye(2) - np.outer(K, H)) @ P

    return float(x[0]), float(x[1])


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    session = _sync_daily_ledger(context)
    if session.get("daily_pnl", 0.0) <= -3.0 or session.get("cooldown", 0) > 0:
        return None

    price = context.get("price")
    target, ref = context.get("target"), context.get("reference")
    if price is None or not _finite(target) or not _finite(ref):
        return None

    pts = price.points(120)
    if len(pts) < 60:
        return None

    kf_price, kf_vel = _run_kalman(pts)
    kf_dist = kf_price - target

    # 要求卡尔曼平滑后的真实位置与原始现价同时站稳目标线，且滤波速度同向稳定推进
    side = None
    if kf_dist > 10.0 and ref > target + 8.0 and 0.25 <= kf_vel <= 3.5:
        side = "up"
    elif kf_dist < -10.0 and ref < target - 8.0 and -3.5 <= kf_vel <= -0.25:
        side = "down"

    if side is None:
        return None

    p = context["params"]
    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid):
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"]:
        return None

    stake = p["stake"] if session.get("daily_pnl", 0.0) >= 0 else 1.0
    r_info = context.get("round") or {}
    session["open_pos"] = {
        "round_id": _get(r_info, "id", ""),
        "day_id": session.get("day_id", 0),
        "side": side,
        "ask": float(ask),
        "stake": float(stake),
    }

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": True,
        "reason": f"A4_kf_v={kf_vel:.2f}_d={kf_dist:.1f}",
    }