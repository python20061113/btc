# -*- coding: utf-8 -*-
"""D1.0_亚欧盘箱体首破确认
升级 D5.0 箱体突破思路的轻快亚欧版（无需 3 局预热等待，立即可跑）：
1. 仅跑北京时间 08:00-21:00 亚欧盘，135-220s 捕捉前 60s 横盘蓄势（60s振幅 <= 0.75 * 180s振幅 且 180s振幅 >= 15U）；
2. 预言机突破过去 60s 箱体极值 >= 4.0U 且站上目标线同侧，去偏现货与 3 秒现货动量同步确认，短长波比 <= 2.2；
3. 在热门区 [0.50, 0.76] 且厚尾 EV >= 2.0% 时 1.5U 跟进突破并持有到期。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "D1.0_亚欧盘箱体首破确认",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 135,
    "entry_end": 220,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.50,
    "max_entry_ask": 0.76,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 0,
    "min_box_break": 4.0,
    "min_range_180": 15.0,
    "max_compress_ratio": 0.75,
    "min_edge": 0.020,
    "max_vol_ratio": 2.2,
    "series": "D",
    "category": "突破/冲击",
    "version": "1.0",
    "source_family": "D5.0_AE",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.2,
    "family_principle": "突破与信息传导接力",
    "engine_revision": "亚欧盘(08-21)免3局等待版：60s箱体收敛破箱>=4U+去偏现货同侧+t4 EV>=2%持有到期",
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
    hour = _bjt_hour(context)
    if hour is None or not (8 <= hour < 21):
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

    pv = context.get("price")
    sp = context.get("spot")
    fees = context.get("fees")
    if pv is None or sp is None or fees is None:
        return None
    if not sp.has_continuous(p["continuous_lookback_seconds"]) or not _finite(sp.at(0, max_age_seconds=3)):
        return None

    ext180 = pv.extrema(180)
    r180 = ext180.get("range")
    if not _finite(r180) or float(r180) < float(p["min_range_180"]):
        return None

    now_ms = pv.now_ms
    prior_60 = [px for st, px in pv.points(65) if st <= now_ms - 5000]
    if len(prior_60) < 15:
        return None
    hi60, lo60 = max(prior_60), min(prior_60)
    if (hi60 - lo60) > float(p["max_compress_ratio"]) * float(r180):
        return None

    fair_spot = _fair_spot(context)
    if not _finite(fair_spot):
        return None

    dist_ref = float(ref) - float(target)
    dist_spot = float(fair_spot) - float(target)
    if dist_ref * dist_spot <= 0:
        return None

    brk = float(p["min_box_break"])
    if dist_ref > 0 and float(ref) >= hi60 + brk and float(fair_spot) >= hi60 + 1.0:
        side, direction = "up", 1.0
    elif dist_ref < 0 and float(ref) <= lo60 - brk and float(fair_spot) <= lo60 - 1.0:
        side, direction = "down", -1.0
    else:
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
    sigma = max(float(rv180), float(rv60), 0.1)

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

    acct = context.get("account") or {}
    cash, cap, risk = acct.get("available_cash"), acct.get("max_order_usdt"), acct.get("daily_remaining_risk")
    if not _finite(cash):
        return None
    limits = [float(cash), float(p["max_stake"]), float(p["stake"])]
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
        "reason": f"D1.0_box_brk_edge={edge:+.3f}_ask={ask:.2f}",
        "metadata": {
            "hi60": round(hi60, 2),
            "lo60": round(lo60, 2),
            "edge": round(edge, 4),
            "bjt_hour": hour,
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
