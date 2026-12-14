# -*- coding: utf-8 -*-
"""A4.1_双源稳态校准精选
替代 A4.0 全天候双源校准：
1. 保留全天候（亚欧/美盘分体制）双源同侧（预言机+去偏现货）t4 概率定价；
2. 补齐路径稳态过滤（60s 跨线 <= 1、同侧占比 >= 78%、15s/180s 短长波比受控），避开拉锯插针盘；
3. 收紧至热门校准带 [0.52, 0.78] 且 145-250s 持有到期结算。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "A4.1_双源稳态校准精选",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 155,
    "entry_end": 250,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.60,
    "max_entry_ask": 0.78,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "series": "A",
    "category": "定价/现货",
    "version": "4.1",
    "source_family": "A4_Regime_Steady",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.2,
    "family_principle": "终值概率与盘口定价锚",
    "engine_revision": "在双源t4定价基础上叠加60s路径稳态过滤与美盘严选降仓",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}

_SCALE_T4 = math.sqrt(2.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _t4_cdf(x):
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


def _bjt_hour(context):
    st = (context.get("round") or {}).get("start")
    return int((float(st) + 28800.0) // 3600) % 24 if _finite(st) else None


def _path_metrics_60(pv, ref, target, direction):
    vals = [float(ref)] + [pv.at(i, max_age_seconds=4) for i in range(5, 61, 5)]
    if any(not _finite(v) for v in vals):
        return None
    signed = [direction * (v - float(target)) for v in vals]
    crossings = sum((x > 0.0) != (y > 0.0) for x, y in zip(signed, signed[1:]))
    above = sum(x > 0.0 for x in signed) / len(signed)
    return crossings, above


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", False) or context.get("position"):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_finite(v) for v in (el, rem, ref, target)) or rem < 35.0:
        return None
    if not p["entry_start"] <= el <= p["entry_end"]:
        return None

    pv = context.get("price")
    sp = context.get("spot")
    fees = context.get("fees")
    if pv is None or sp is None or fees is None:
        return None
    if not pv.has_continuous(180) or not sp.has_continuous(120):
        return None
    fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _finite(fair_sp):
        return None

    d_ref = float(ref) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref * d_sp <= 0.0:
        return None
    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or ask - bid > p["max_spread"] + 1e-9:
        return None

    hr = _bjt_hour(context)
    is_us = hr is not None and (hr >= 21 or hr < 4)
    min_edge = 0.050 if is_us else 0.025
    max_vr = 1.50 if is_us else 1.75
    cap_u = 3.0 if is_us else float(p["max_stake"])

    vr = pv.volatility_ratio(short_window=15, long_window=180, short_min_samples=5, long_min_samples=20)
    if _finite(vr) and float(vr) > max_vr:
        return None

    pm = _path_metrics_60(pv, ref, target, direction)
    if pm is None or pm[0] > 0 or pm[1] < 0.85:
        return None

    chg3 = sp.change(3)
    if _finite(chg3) and float(chg3) * direction < -0.5:
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _finite(rv180) or not _finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60))
    if not (0.15 <= sigma <= 5.5):
        return None

    cons_dist = min(abs(d_ref), abs(d_sp))
    p_t4 = _t4_cdf(cons_dist / (sigma * math.sqrt(float(rem))) * _SCALE_T4)
    be = fees.break_even_probability(float(ask))
    if not _finite(be):
        return None
    edge = p_t4 - float(be)
    if edge < min_edge:
        return None

    kelly_f = 0.25 * edge / max(0.08, 1.0 - float(be))
    desired = float(p["min_stake"]) + (cap_u - float(p["min_stake"])) * min(1.0, kelly_f / 0.14)
    acct = context.get("account") or {}
    limits = [desired, cap_u]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - float(p["daily_safety_buffer"])))
    amount = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amount < float(p["min_stake"]) or float(depth) * float(ask) < float(p["depth_multiplier"]) * amount:
        return None

    return {
        "side": side,
        "amount": amount,
        "hold_to_settlement": True,
        "reason": f"A4.1_{'US' if is_us else 'AE'}_edge={edge:+.3f}_ask={ask:.2f}",
        "metadata": {"edge": round(edge, 4), "sigma": round(sigma, 4), "above60": round(pm[1], 3), "cap_mult": 0.75 if is_us else 1.0},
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
