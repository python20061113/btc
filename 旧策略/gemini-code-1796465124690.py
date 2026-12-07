# -*- coding: utf-8 -*-
"""P1_缩量瞬爆满仓王：低波压缩后瞬时放量突破，放宽压缩阈值提升2倍交易局数，严格单日1败即停。"""
import math
import numpy as np

ENABLED = True

STRATEGY = {
    "name": "P1_缩量瞬爆满仓王",
    "mode": "momentum",
    "stake": 4.9,
    "entry_start": 155,
    "entry_end": 205,
    "lookback": 15,
    "trend_lookback": 240,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.48,
    "max_entry_ask": 0.77,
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


def _check_daily_guard(context):
    session = context["state"]["session"]
    r_info = context.get("round") or {}
    start_ts = _get(r_info, "start", 0) or 0
    day_id = int((start_ts + 8 * 3600) // 86400) if start_ts else 0

    if session.get("day_id") != day_id:
        session["day_id"] = day_id
        session["daily_losses"] = 0
        session["traded_rounds"] = []
        session["last_trade_info"] = None

    # 优先读取引擎自带的风控状态，双重保障绝不爆仓
    risk = _get(context["state"], "risk") or {}
    if _get(risk, "daily_pnl", 0.0) <= -4.2 or _get(risk, "stopped", False):
        return False

    # 核对上一笔交易盈亏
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

    price = context.get("price")
    ref, target = context.get("reference"), context.get("target")
    if price is None or not _finite(ref) or not _finite(target):
        return None

    vals = np.asarray(price.values(140), dtype=float)
    if vals.size < 90:
        return None

    base_win = vals[:-20]
    base_std = float(np.std(base_win))
    base_rng = float(np.max(base_win) - np.min(base_win))
    if base_rng > 52.0 or base_std > 16.0 or base_std < 0.5:
        return None

    base_high = float(np.max(base_win))
    base_low = float(np.min(base_win))
    impulse_15 = price.change(15)
    chg_5 = price.change(5)
    if impulse_15 is None or chg_5 is None:
        return None

    side = None
    if ref > base_high + 4.0 and ref > target + 8.0 and impulse_15 >= 20.0 and chg_5 >= 2.0:
        side = "up"
    elif ref < base_low - 4.0 and ref < target - 8.0 and impulse_15 <= -20.0 and chg_5 <= -2.0:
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
    if 0.65 < ask < 0.70:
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
        "reason": f"P1_imp={impulse_15:.1f}",
    }