# -*- coding: utf-8 -*-
"""A3_盘口失衡与大单墙推进：纯微观流动性驱动，捕捉盘口买盘厚度压制且现货共振的窗口。"""
import math

ENABLED = True

STRATEGY = {
    "name": "A3_盘口失衡与大单墙推进",
    "mode": "momentum",
    "stake": 1.5,
    "entry_start": 140,
    "entry_end": 230,
    "lookback": 10,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.42,
    "max_entry_ask": 0.74,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 90,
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


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    session = _sync_daily_ledger(context)
    if session.get("daily_pnl", 0.0) <= -3.0 or session.get("cooldown", 0) > 0:
        return None

    book, price = context.get("book"), context.get("price")
    ref, target = context.get("reference"), context.get("target")
    if None in (book, price) or not _finite(ref) or not _finite(target):
        return None

    ub_sz, ua_sz = context.get("up_bid_size"), context.get("up_ask_size")
    db_sz, da_sz = context.get("down_bid_size"), context.get("down_ask_size")
    if not all(_finite(x) for x in (ub_sz, ua_sz, db_sz, da_sz)):
        return None

    rstate = context["state"]["round"]
    slope_20 = price.slope(20) or 0.0
    dist = ref - target

    # 检测买方护盘墙：本侧 bid_size 显著大于对手盘 bid_size 且大于本侧 ask_size
    up_wall = (ub_sz > 2.2 * max(db_sz, 1.0)) and (ub_sz > 1.5 * max(ua_sz, 1.0)) and (dist > 8.0) and (slope_20 > 0.15)
    dn_wall = (db_sz > 2.2 * max(ub_sz, 1.0)) and (db_sz > 1.5 * max(da_sz, 1.0)) and (dist < -8.0) and (slope_20 < -0.15)

    if up_wall:
        rstate["up_wall_ticks"] = rstate.get("up_wall_ticks", 0) + 1
        rstate["dn_wall_ticks"] = 0
    elif dn_wall:
        rstate["dn_wall_ticks"] = rstate.get("dn_wall_ticks", 0) + 1
        rstate["up_wall_ticks"] = 0
    else:
        rstate["up_wall_ticks"] = 0
        rstate["dn_wall_ticks"] = 0
        return None

    # 连续 3 秒确认大单护盘墙真实存在，排除瞬间晃单诱多/诱空
    side = None
    if rstate["up_wall_ticks"] >= 3:
        side = "up"
    elif rstate["dn_wall_ticks"] >= 3:
        side = "down"
    else:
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
        "reason": f"A3_wall_{side}",
    }