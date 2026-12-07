# -*- coding: utf-8 -*-
"""07_前半程稳定_v15_终极熔断版（完整保留v13持有到期76%胜率内核 + 修复单日统计与阶梯风控）。"""
import math

ENABLED = True

STRATEGY = {
    "name": "07_前半程稳定_v15_终极熔断",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 180,
    "entry_end": 185,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.22,
    "max_entry_ask": 0.78,
    "max_spread": 0.04,
    "tp": None,
    "exit_remaining": 3,
    "stop_loss": None,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    # 完全保留 v13 黄金路径筛选参数
    "screen_seconds": 150,
    "max_danger_1": 3,
    "max_danger_2": 2,
    "max_danger_3": 1,
    "max_danger_duration": 30.0,
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    # 核心：保留持有到期结算，靠前150秒路径筛选抗住中间洗盘
    "hold_to_settlement": True,
    "daily_loss_limit": -3.2,
}


def _finite(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def _get(obj, k, d=None):
    return d if obj is None else (obj.get(k, d) if isinstance(obj, dict) else getattr(obj, k, d))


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


def _settle_previous_trade_in_session(context, session):
    """
    由于 hold_to_settlement=True 不会调用 should_exit，
    在跨局进入 decide 时通过上一局的实际结局精确核算单日盈亏与连亏冷却。
    """
    pending = session.get("pending_trade")
    if not pending:
        return

    curr_round_id = _get(context.get("round"), "id", "")
    if not curr_round_id or curr_round_id == pending.get("round_id"):
        return

    # 尝试从已结束的 recent_rounds 或 rounds 历史记录中核对上一局结局
    rounds_obj = context.get("rounds")
    settled = False
    won = False

    if rounds_obj is not None:
        past_rows = rounds_obj.at_elapsed(295, lookback_seconds=1800) or []
        for row in past_rows:
            if _get(row, "id") == pending["round_id"] or _get(row, "round_id") == pending["round_id"]:
                r_ref = _get(row, "reference")
                r_tgt = _get(row, "target")
                if _finite(r_ref) and _finite(r_tgt):
                    won = (r_ref >= r_tgt) if pending["side"] == "up" else (r_ref < r_tgt)
                    settled = True
                    break

    # 若历史列表未命中（例如上一局有缺口），按保守风控计入亏损或中性处理
    if settled:
        stake = pending["stake"]
        ask = pending["ask"]
        pnl = (stake * (1.0 - ask) / ask) if won else (-stake)
    else:
        # 未知缺口局保守按半仓风险预估，防止缺口连亏穿透风控
        pnl = -0.5 * pending["stake"]
        won = False

    if pending.get("day") == session.get("current_day"):
        session["daily_pnl"] = session.get("daily_pnl", 0.0) + pnl
        if won:
            session["loss_streak"] = 0
        else:
            session["loss_streak"] = session.get("loss_streak", 0) + 1
            if session["loss_streak"] >= 2:
                session["cooldown_rounds"] = 2
                session["loss_streak"] = 0

    session["pending_trade"] = None


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    state = context["state"]["round"]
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
        session["pending_trade"] = None

    # 结算上一笔持仓到单日账本
    _settle_previous_trade_in_session(context, session)

    # 按局号扣减冷却期
    if session.get("cooldown_rounds", 0) > 0 and round_id and session.get("last_cooled_round") != round_id:
        session["cooldown_rounds"] -= 1
        session["last_cooled_round"] = round_id

    p = context["params"]
    # 单日亏损熔断保护
    if session.get("daily_pnl", 0.0) <= p["daily_loss_limit"]:
        return None
    if session.get("cooldown_rounds", 0) > 0:
        return None

    if state.get("screen_blocked"):
        return None

    elapsed = context.get("elapsed")
    target = context.get("target")
    reference = context.get("reference")
    if not all(_finite(v) for v in (elapsed, target, reference)):
        return None
    if not (p["entry_start"] <= elapsed <= p["entry_end"]):
        return None

    # 前150秒路径稳定性筛选（100% 保留 v13 黄金逻辑）
    if not state.get("screened"):
        if current_start <= 0:
            return None
        start_ms = int(current_start * 1000)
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

    distance = reference - target
    side = "up" if distance > 0 else "down"

    slope_60 = context["price"].slope(60)
    if slope_60 is not None:
        if (side == "up" and slope_60 < 0) or (side == "down" and slope_60 > 0):
            state["screen_blocked"] = True
            return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid):
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]):
        return None
    if ask < bid or (ask - bid) > p["max_spread"]:
        return None

    # 阶梯仓位：当天盈利时用满仓 2.0，当天处于亏损状态时自动减半为 1.0 防守
    daily_pnl = session.get("daily_pnl", 0.0)
    actual_stake = p["stake"] if daily_pnl >= 0 else max(1.0, p["stake"] * 0.5)

    session["pending_trade"] = {
        "round_id": round_id,
        "day": current_day,
        "side": side,
        "ask": float(ask),
        "stake": float(actual_stake),
    }

    return {
        "side": side,
        "amount": actual_stake,
        "hold_to_settlement": True,
        "reason": f"v15_hold_pnl={daily_pnl:.2f}",
        "metadata": {"danger_events": state.get("danger_events", 0)}
    }