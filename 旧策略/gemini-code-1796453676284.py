# -*- coding: utf-8 -*-
"""H3_中段高赔率趋势延续：专攻0.50~0.64高赔率区间（赢一单赚2.6~4.5U），利用盘口定价滞后吃超额赔率。"""
import math

ENABLED = True

STRATEGY = {
    "name": "H3_中段高赔率趋势延续",
    "mode": "momentum",
    "stake": 4.5,
    "entry_start": 120,
    "entry_end": 185,
    "lookback": 15,
    "trend_lookback": 240,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.50,
    "max_entry_ask": 0.64,
    "max_spread": 0.03,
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
    if daily_pnl <= -4.0:
        return None

    ref, target, twap = context.get("reference"), context.get("target"), context.get("twap_60")
    price = context.get("price")
    if not all(_finite(x) for x in (ref, target, twap)) or price is None:
        return None

    chg_20 = price.change(20)
    chg_5 = price.change(5)
    slope_60 = price.slope(60)
    if any(x is None for x in (chg_20, chg_5, slope_60)):
        return None

    dist = ref - target
    # 现价已经大幅领先目标线(>16美元)且20秒冲量>18美元、顺势斜率强，但盘口报价还在0.64以下（做市商未及时调价）
    side = None
    if dist >= 16.0 and ref > twap + 5.0 and chg_20 >= 18.0 and chg_5 >= 2.0 and slope_60 >= 0.35:
        side = "up"
    elif dist <= -16.0 and ref < twap - 5.0 and chg_20 <= -18.0 and chg_5 <= -2.0 and slope_60 <= -0.35:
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

    max_safe_stake = max(0.0, 4.65 + daily_pnl)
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
        "reason": f"H3_misprice_d={dist:.1f}_ask={ask:.2f}",
    }