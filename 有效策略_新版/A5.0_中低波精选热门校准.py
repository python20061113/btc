# -*- coding: utf-8 -*-
"""A5.0_中低波精选热门校准
中低波段专精版（剔除横盘死水与狂暴插针行情）：
1. 严格卡在 sigma ∈ [0.35, 2.20] 的“有结构、无暴走”黄金中低波段，叠加短长波比 <= 1.80；
2. 热门校准带 [0.52, 0.74] + 双源同侧 + 60s斜率一致 + 3秒现货不反向；
3. 美盘时段自动轻仓至 1.0U，其余时段 1.5U，持有到期。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "A5.0_中低波精选热门校准",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 120,
    "entry_end": 235,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.52,
    "max_entry_ask": 0.74,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 0,
    "min_edge": 0.030,
    "min_sigma": 0.35,
    "max_sigma": 2.20,
    "max_vol_ratio": 1.80,
    "series": "A",
    "category": "定价/现货",
    "version": "5.0",
    "source_family": "A_MidLowVol",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.2,
    "family_principle": "终值概率与盘口定价锚",
    "engine_revision": "聚焦sigma∈[0.35,2.20]中低波稳定段与短长波比<=1.80，避开死水与剧烈插针",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}

_SCALE_T4 = math.sqrt(2.0)


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _t4_cdf(x):
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


def _bjt_hour(context):
    r = context.get("round") or {}
    st = r.get("start")
    return int((float(st) + 28800.0) // 3600) % 24 if _finite(st) else None


def _fair_spot(context):
    sp, pv = context.get("spot"), context.get("price")
    if sp is None or pv is None:
        return None
    if hasattr(pv, "fair_spot"):
        return pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    current = context.get("spot_price")
    if not _finite(current):
        return None
    diffs = []
    last_sec = None
    for stamp, val in sp.points(60):
        sec = int(stamp) // 1000
        if sec == last_sec:
            continue
        last_sec = sec
        ref = pv.value_at_ms(stamp, max_age_ms=2000)
        if _finite(val) and _finite(ref):
            diffs.append(float(val) - float(ref))
    if len(diffs) < 15:
        return None
    diffs.sort()
    n = len(diffs)
    med = diffs[n // 2] if n % 2 else 0.5 * (diffs[n // 2 - 1] + diffs[n // 2])
    return float(current) - med


def _vol_ratio(pv, short_w=15, long_w=180):
    if hasattr(pv, "volatility_ratio"):
        return pv.volatility_ratio(short_window=short_w, long_window=long_w, short_min_samples=5, long_min_samples=20)
    rv_s = pv.realized_volatility(window_seconds=short_w, min_samples=5)
    rv_l = pv.realized_volatility(window_seconds=long_w, min_samples=20)
    if not _finite(rv_s) or not _finite(rv_l) or rv_l <= 0:
        return None
    return float(rv_s) / float(rv_l)


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", False):
        return None
    if context.get("position"):
        return None
    p = context["params"]
    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_finite(x) for x in (elapsed, remaining, ref, target)):
        return None
    if not p["entry_start"] <= elapsed <= p["entry_end"] or remaining < 35.0:
        return None

    sp = context.get("spot")
    pv = context.get("price")
    fees = context.get("fees")
    if sp is None or pv is None or fees is None:
        return None
    if not sp.has_continuous(p["continuous_lookback_seconds"]) or not _finite(sp.at(0, max_age_seconds=3)):
        return None

    fair_spot = _fair_spot(context)
    if not _finite(fair_spot):
        return None

    dist_ref = float(ref) - float(target)
    dist_spot = float(fair_spot) - float(target)
    if dist_ref * dist_spot <= 0:
        return None

    side = "up" if dist_ref > 0 else "down"
    direction = 1.0 if side == "up" else -1.0

    slope_60 = pv.slope(60)
    if not _finite(slope_60) or float(slope_60) * direction <= 0:
        return None
    sp_chg3 = sp.change(3)
    if not _finite(sp_chg3) or float(sp_chg3) * direction < 0:
        return None

    vr = _vol_ratio(pv, 15, 180)
    if not _finite(vr) or float(vr) > float(p["max_vol_ratio"]):
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _finite(rv180) or not _finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60))
    if not float(p["min_sigma"]) <= sigma <= float(p["max_sigma"]):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(x) for x in (ask, bid, depth)) or not 0 < bid <= ask < 1 or depth <= 0:
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"] or ask - bid > p["max_spread"] + 1e-9:
        return None

    conservative_dist = min(abs(dist_ref), abs(dist_spot))
    z = conservative_dist / (sigma * math.sqrt(float(remaining)))
    p_t4 = _t4_cdf(z * _SCALE_T4)
    be_prob = fees.break_even_probability(float(ask))
    if not _finite(be_prob):
        return None
    edge = p_t4 - float(be_prob)
    if edge < float(p["min_edge"]):
        return None

    hour = _bjt_hour(context)
    is_us = hour is not None and (hour >= 21 or hour < 4)
    desired = 1.0 if is_us else 1.5

    account = context.get("account") or {}
    cash = account.get("available_cash")
    cap = account.get("max_order_usdt")
    risk = account.get("daily_remaining_risk")
    if not _finite(cash):
        return None
    limits = [float(cash), float(p["max_stake"]), desired]
    if _finite(cap):
        limits.append(float(cap))
    if _finite(risk):
        limits.append(max(0.0, float(risk) - float(p["daily_safety_buffer"])))
    amount = math.floor((min(limits) + 1e-9) * 100) / 100
    if amount < float(p["min_stake"]) or depth * ask < float(p["depth_multiplier"]) * amount:
        return None

    return {
        "side": side,
        "amount": amount,
        "hold_to_settlement": True,
        "reason": f"A5.0_midvol_sigma={sigma:.2f}_edge={edge:+.3f}_ask={ask:.2f}",
        "metadata": {
            "p_t4": round(p_t4, 4),
            "be_prob": round(float(be_prob), 4),
            "edge": round(edge, 4),
            "sigma": round(sigma, 3),
            "vol_ratio": round(float(vr), 3),
            "is_us": is_us,
        },
    }

# [UNIFIED_FAIR_KELLY_HOOK]
def _attach_unified_fair_kelly():
    import importlib.util as _ilu, sys as _sys
    from pathlib import Path as _Path
    _fk_path = _Path(__file__).resolve().with_name("_fair_kelly.py")
    _mod = _sys.modules.get("_btc_new_fair_kelly")
    if _mod is None or getattr(_mod, "__file__", None) != str(_fk_path):
        _spec = _ilu.spec_from_file_location("_btc_new_fair_kelly", str(_fk_path))
        _mod = _ilu.module_from_spec(_spec)
        _sys.modules["_btc_new_fair_kelly"] = _mod
        _spec.loader.exec_module(_mod)
    return _mod.wrap_fair_strategy(decide, STRATEGY)


decide = _attach_unified_fair_kelly()
