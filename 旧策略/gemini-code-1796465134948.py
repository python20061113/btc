# -*- coding: utf-8 -*-
"""P4_早中段阶梯动量接力：不依赖死水横盘，专吃开盘确立单边方向后95~150s二浪加速的常态趋势局。"""
import math

ENABLED = True

STRATEGY = {
    "name": "P4_早中段阶梯动量接力",
    "mode": "momentum",
    "stake": 4.85,
    "entry_start": 95,
    "entry_end": 150,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.55,
    "max_entry_ask": 0.72,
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


def _check_daily_guard(context):
    session = context["state"]["session"]
    r_info = context.get("round") or {}
    start_ts = _get(r_info, "start", 0) or 0
    day_id = int((start_ts + 8 * 3600) // 86400) if start_ts else 0

    if session.get("day_id") != day_id:
        session["day_id"] = day_id
        session["daily_losses"] = 0
        session["last_trade_info"] = None

    risk = _get(context["state"], "risk") or {}
    if _get(risk, "daily_pnl", 0.0) <= -4.2 or _get(risk, "stopped", False):
        return False

    last = session.get("last_trade_info")
    rid = _get(r_info, "id", "")
    if last and rid and rid != last["round_id"]:
        rounds = context.get("rounds")
        if rounds is not None:
            for row in (rounds.at_elapsed(295, lookback_seconds=3600) or []):
                if _get(row, "id") == last["round_id"] or _get(row, "round_id") == last["round_id"]:
                    r_ref, r_tgt = _get(row, "reference"), _get(row, "target")
                    if _finite(r_ref) and _finite(r_tgt):
                        won = (r_ref >= r_tgt) if last["side"] == "up" else (r_ref < r_tgt)
                        if not won and last["day_id"] == day_id:
                            session["daily_losses"] = session.get("daily_losses", 0) + 1
                        session["last_trade_info"] = None
                    break

    return session.get("daily_losses", 0) < 1


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None
    if not _check_daily_guard(context):
        return None

    ref, target, twap = context.get("reference"), context.get("target"), context.get("twap_60")
    price = context.get("price")
    if not all(_finite(x) for x in (ref, target, twap)) or price is None:
        return None

    chg_60 = price.change(60)
    chg_20 = price.change(20)
    chg_5 = price.change(5)
    slope_60 = price.slope(60)
    if any(x is None for x in (chg_60, chg_20, chg_5, slope_60)):
        return None

    dist = ref - target
    side = None
    # 60s -> 20s -> 5s 三级阶梯同向推进，且距离处于14~30美元健康趋势带
    if 14.0 <= dist <= 30.0 and ref > twap + 4.0 and chg_60 >= 22.0 and chg_20 >= 12.0 and chg_5 >= 2.0 and slope_60 >= 0.30:
        side = "up"
    elif -30.0 <= dist <= -14.0 and ref < twap - 4.0 and chg_60 <= -22.0 and chg_20 <= -12.0 and chg_5 <= -2.0 and slope_60 <= -0.30:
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

    session = context["state"]["session"]
    r_info = context.get("round") or {}
    session["last_trade_info"] = {
        "round_id": _get(r_info, "id", ""),
        "day_id": session.get("day_id", 0),
        "side": side,
    }

    return {
        "side": side,
        "amount": p["stake"],
        "hold_to_settlement": True,
        "reason": f"P4_step_d={dist:.1f}_c20={chg_20:.1f}",
    }