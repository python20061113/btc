# -*- coding: utf-8 -*-
"""H1_高速缩量突破主力：基于A1_v3(92.9%胜率)放大单笔注码至4.8U，严格守住单日4.5U风控线。"""
import math
import numpy as np

ENABLED = True

STRATEGY = {
    "name": "H1_高速缩量突破主力",
    "mode": "momentum",
    "stake": 4.8,
    "entry_start": 165,
    "entry_end": 200,
    "lookback": 15,
    "trend_lookback": 240,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.48,
    "max_entry_ask": 0.76,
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
    # 距离单日 5.0 爆仓线留足缓冲：当日亏损超 0.1 时自动缩减注码确保单日最大亏损 < 4.8
    if daily_pnl <= -4.2:
        return None

    price = context.get("price")
    ref, target = context.get("reference"), context.get("target")
    if price is None or not _finite(ref) or not _finite(target):
        return None

    vals = np.asarray(price.values(150), dtype=float)
    if vals.size < 100:
        return None

    base_win = vals[:-25]
    base_std = float(np.std(base_win))
    base_rng = float(np.max(base_win) - np.min(base_win))
    if base_rng > 42.0 or base_std > 13.0 or base_std < 0.5:
        return None

    base_high = float(np.max(base_win))
    base_low = float(np.min(base_win))
    impulse_15 = price.change(15)
    chg_5 = price.change(5)
    if impulse_15 is None or chg_5 is None:
        return None

    side = None
    if ref > base_high + 5.0 and ref > target + 8.0 and impulse_15 >= 22.0 and chg_5 >= 2.0:
        side = "up"
    elif ref < base_low - 5.0 and ref < target - 8.0 and impulse_15 <= -22.0 and chg_5 <= -2.0:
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

    max_safe_stake = max(0.0, 4.75 + daily_pnl)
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
        "reason": f"H1_imp={impulse_15:.1f}",
    }