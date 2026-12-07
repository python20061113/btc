# -*- coding: utf-8 -*-
"""A1_波动率压缩瞬时突破：捕捉前段极度缩量横盘后的真突破单边行情。"""
import math
import numpy as np

ENABLED = True

STRATEGY = {
    "name": "A1_波动率压缩瞬时突破",
    "mode": "momentum",
    "stake": 1.5,
    "entry_start": 165,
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
    "continuous_lookback_seconds": 180,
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

    price = context.get("price")
    ref, target = context.get("reference"), context.get("target")
    if price is None or not _finite(ref) or not _finite(target):
        return None

    # 取过去 150 秒价格序列，前 120 秒作为压缩基准期，最近 30 秒作为突破期
    vals = np.asarray(price.values(150), dtype=float)
    if vals.size < 100:
        return None

    base_win = vals[:-25]
    curr_win = vals[-25:]
    base_std = float(np.std(base_win))
    base_rng = float(np.max(base_win) - np.min(base_win))

    # 要求前期处于低波动压缩状态（振幅小于 45 美元且标准差小于 14 美元）
    if base_rng > 45.0 or base_std > 14.0 or base_std < 0.5:
        return None

    base_high = float(np.max(base_win))
    base_low = float(np.min(base_win))
    impulse_15 = float(curr_win[-1] - curr_win[0])

    side = None
    if ref > base_high + 4.0 and ref > target + 6.0 and impulse_15 > 10.0:
        side = "up"
    elif ref < base_low - 4.0 and ref < target - 6.0 and impulse_15 < -10.0:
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
        "reason": f"A1_squeeze_imp={impulse_15:.1f}",
    }