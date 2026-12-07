# -*- coding: utf-8 -*-
"""P5_双频尾盘确定性收割：238~284s尾盘扩散概率套利，放宽Z>=1.65提升尾盘成交频次，严格单日1败即停。"""
import math

ENABLED = True

STRATEGY = {
    "name": "P5_双频尾盘确定性收割",
    "mode": "late_hold",
    "stake": 4.85,
    "entry_start": 238,
    "entry_end": 284,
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

    ref, target, rem = context.get("reference"), context.get("target"), context.get("remaining")
    price = context.get("price")
    if not all(_finite(x) for x in (ref, target, rem)) or price is None or rem <= 14.0:
        return None

    vol = context.get("volatility_per_s") or 12.0
    if not _finite(vol) or vol <= 0:
        vol = 12.0

    z = max(min((ref - target) / (vol * math.sqrt(float(rem))), 8.0), -8.0)
    prob_up = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))

    chg_10 = price.change(10) or 0.0
    slope_30 = price.slope(30) or 0.0
    fees = context.get("fees")
    p = context["params"]

    side, ask, bid, model_p = None, None, None, 0.0
    if z >= 1.65 and chg_10 >= -1.5 and slope_30 >= -0.10:
        side = "up"
        ask, bid = context.get("up_ask"), context.get("up_bid")
        model_p = prob_up
    elif z <= -1.65 and chg_10 <= 1.5 and slope_30 <= 0.10:
        side = "down"
        ask, bid = context.get("down_ask"), context.get("down_bid")
        model_p = 1.0 - prob_up

    if side is None or not _finite(ask) or not _finite(bid):
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"]:
        return None

    be = fees.break_even_probability(ask) if fees else ask
    if (model_p - be) < 0.035:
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
        "reason": f"P5_z={z:.2f}",
    }