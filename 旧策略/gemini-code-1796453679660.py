# -*- coding: utf-8 -*-
"""H4_短周期压缩瞬时加速：缩短前期压缩观测窗至80秒，捕捉110~165秒早段高速突破，与H1时间正交。"""
import math
import numpy as np

ENABLED = True

STRATEGY = {
    "name": "H4_短周期压缩瞬时加速",
    "mode": "momentum",
    "stake": 4.5,
    "entry_start": 110,
    "entry_end": 164,
    "lookback": 10,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.48,
    "max_entry_ask": 0.76,
    "max_spread": 0.025,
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

    price = context.get("price")
    ref, target = context.get("reference"), context.get("target")
    if price is None or not _finite(ref) or not _finite(target):
        return None

    vals = np.asarray(price.values(95), dtype=float)
    if vals.size < 65:
        return None

    base_win = vals[:-15]
    base_std = float(np.std(base_win))
    base_rng = float(np.max(base_win) - np.min(base_win))
    if base_rng > 32.0 or base_std > 10.0 or base_std < 0.5:
        return None

    base_high = float(np.max(base_win))
    base_low = float(np.min(base_win))
    chg_10 = price.change(10)
    chg_5 = price.change(5)
    if chg_10 is None or chg_5 is None:
        return None

    side = None
    if ref > base_high + 6.0 and ref > target + 10.0 and chg_10 >= 18.0 and chg_5 >= 3.0:
        side = "up"
    elif ref < base_low - 6.0 and ref < target - 10.0 and chg_10 <= -18.0 and chg_5 <= -3.0:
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
        "reason": f"H4_c10={chg_10:.1f}",
    }