# -*- coding: utf-8 -*-
"""H5_末段极致确定性收割：在最后28~12秒（remaining<=28s）锁定Z>=2.15的超高确定性终盘时间价值。"""
import math

ENABLED = True

STRATEGY = {
    "name": "H5_末段极致确定性收割",
    "mode": "late_hold",
    "stake": 5.0,
    "entry_start": 272,
    "entry_end": 288,
    "lookback": 10,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.78,
    "max_entry_ask": 0.90,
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
                    break
        session["open_pos"] = None

    return session


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    session = _sync_daily_ledger(context)
    daily_pnl = session.get("daily_pnl", 0.0)
    if daily_pnl <= -4.5:
        return None

    ref, target, rem = context.get("reference"), context.get("target"), context.get("remaining")
    price = context.get("price")
    if not all(_finite(x) for x in (ref, target, rem)) or price is None or rem <= 10.0:
        return None

    vol = context.get("volatility_per_s") or 12.0
    if not _finite(vol) or vol <= 0:
        vol = 12.0

    z = max(min((ref - target) / (vol * math.sqrt(float(rem))), 8.0), -8.0)
    prob_up = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))

    chg_5 = price.change(5) or 0.0
    slope_15 = price.slope(15) or 0.0
    fees = context.get("fees")
    p = context["params"]

    side, ask, bid, model_p = None, None, None, 0.0
    if z >= 2.15 and chg_5 >= -1.0 and slope_15 >= -0.05:
        side = "up"
        ask, bid = context.get("up_ask"), context.get("up_bid")
        model_p = prob_up
    elif z <= -2.15 and chg_5 <= 1.0 and slope_15 <= 0.05:
        side = "down"
        ask, bid = context.get("down_ask"), context.get("down_bid")
        model_p = 1.0 - prob_up

    if side is None or not _finite(ask) or not _finite(bid):
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"]:
        return None

    be = fees.break_even_probability(ask) if fees else ask
    if (model_p - be) < 0.03:
        return None

    max_safe_stake = max(0.0, 4.90 + daily_pnl)
    stake = round(min(p["stake"], max_safe_stake), 2)
    if stake < 1.0:
        return None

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
        "reason": f"H5_rem={rem:.0f}s_z={z:.2f}",
    }