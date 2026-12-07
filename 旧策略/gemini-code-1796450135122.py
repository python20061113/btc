# -*- coding: utf-8 -*-
"""A2_尾盘时间衰减确定性：最后65~25秒利用时间价值急速坍塌收割高安全垫折价单。"""
import math

ENABLED = True

STRATEGY = {
    "name": "A2_尾盘时间衰减确定性",
    "mode": "late_hold",
    "stake": 1.5,
    "entry_start": 235,
    "entry_end": 272,
    "lookback": 10,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.65,
    "max_entry_ask": 0.85,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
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
                                if session["loss_streak"] >= 1:
                                    session["cooldown"] = 3
                                    session["loss_streak"] = 0
                    break
        session["open_pos"] = None

    if session.get("cooldown", 0) > 0 and rid and session.get("last_cool_id") != rid:
        session["cooldown"] -= 1
        session["last_cool_id"] = rid

    return session


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    session = _sync_daily_ledger(context)
    if session.get("daily_pnl", 0.0) <= -3.0 or session.get("cooldown", 0) > 0:
        return None

    ref, target, rem = context.get("reference"), context.get("target"), context.get("remaining")
    price = context.get("price")
    if not all(_finite(x) for x in (ref, target, rem)) or price is None or rem <= 15.0:
        return None

    vol = context.get("volatility_per_s") or 12.0
    if not _finite(vol) or vol <= 0:
        vol = 12.0

    # 计算剩余时间的扩散标准差，要求领先至少 1.65 倍剩余标准差
    sigma_rem = vol * math.sqrt(float(rem))
    z = (ref - target) / sigma_rem
    prob_up = 0.5 * (1.0 + math.erf(max(min(z, 8.0), -8.0) / math.sqrt(2.0)))

    # 尾盘加速检查：最近 10 秒不能出现大幅反向回吐
    chg_10 = price.change(10) or 0.0
    fees = context.get("fees")
    p = context["params"]

    side, ask, bid, model_p = None, None, None, 0.0
    if z >= 1.65 and chg_10 >= -4.0:
        side = "up"
        ask, bid = context.get("up_ask"), context.get("up_bid")
        model_p = prob_up
    elif z <= -1.65 and chg_10 <= 4.0:
        side = "down"
        ask, bid = context.get("down_ask"), context.get("down_bid")
        model_p = 1.0 - prob_up

    if side is None or not _finite(ask) or not _finite(bid):
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"]:
        return None

    be = fees.break_even_probability(ask) if fees else ask
    if (model_p - be) < 0.05:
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
        "reason": f"A2_theta_z={z:.2f}_edge={model_p-be:.2f}",
    }