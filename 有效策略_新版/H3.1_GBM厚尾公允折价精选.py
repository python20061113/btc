# -*- coding: utf-8 -*-
"""H3.1_GBM厚尾公允折价精选
GBM 正态 + Student-t4 厚尾双保险公允价值折价精选版：
1. 同时计算零漂移 BS 胜率与 t4 厚尾胜率，取更保守最小值作为理论公允概率；
2. 仅打热门校准带 [0.50, 0.82] 且 60s 跨线 <= 1、现货 3s 未急逆向，要求相对卖一价折价 >= 0.055；
3. 按 1/4 凯利公式在 [1.0, 2.0]U 调仓并持有到期。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "H3.1_GBM厚尾公允折价精选",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 120,
    "entry_end": 260,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.50,
    "max_entry_ask": 0.82,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "series": "H",
    "category": "公允价值",
    "version": "3.1",
    "source_family": "H3_FatTail_Fav",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.02,
    "depth_multiplier": 1.3,
    "family_principle": "正态与厚尾双保险公允定价折价捕捉",
    "engine_revision": "min(GBM,t4)保守定价+热门区折价>=0.055+60s稳态+1/4凯利",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}

_SQRT2 = 1.4142135623730951


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _gauss_cdf(x):
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def _t4_cdf(x):
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", False) or context.get("position"):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_finite(v) for v in (el, rem, ref, target)) or rem < 35.0 or ref <= 0 or target <= 0:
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
    if not _finite(fair_sp) or fair_sp <= 0:
        return None
    d_ref = float(ref) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref * d_sp <= 0.0:
        return None

    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    chg3 = sp.change(3)
    if _finite(chg3) and float(chg3) * direction < -3.0:
        return None

    vals60 = [float(ref)] + [pv.at(i, max_age_seconds=4) for i in range(5, 61, 5)]
    if any(not _finite(v) for v in vals60):
        return None
    signed = [direction * (v - float(target)) for v in vals60]
    if sum((x > 0.0) != (y > 0.0) for x, y in zip(signed, signed[1:])) > 1:
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _finite(rv180) or not _finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60))
    if not (0.15 <= sigma <= 6.0):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or ask - bid > p["max_spread"] + 1e-9:
        return None

    cons_dist = min(abs(d_ref), abs(d_sp))
    cons_spot = float(target) + direction * cons_dist
    z_log = direction * math.log(cons_spot / float(target)) / ((sigma / float(target)) * math.sqrt(float(rem)))
    z_norm = cons_dist / (sigma * math.sqrt(float(rem)))
    p_cons = min(_gauss_cdf(z_log), _t4_cdf(z_norm * _SQRT2))

    if p_cons - float(ask) < 0.055:
        return None
    be = fees.break_even_probability(float(ask))
    if not _finite(be) or be >= 0.99:
        return None
    edge = p_cons - float(be)
    if edge < 0.030:
        return None

    kelly_f = 0.25 * edge / max(0.08, 1.0 - float(be))
    desired = float(p["min_stake"]) + (float(p["max_stake"]) - float(p["min_stake"])) * min(1.0, kelly_f / 0.15)

    acct = context.get("account") or {}
    limits = [desired, float(p["max_stake"])]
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
        "reason": f"H3.1_disc={p_cons-float(ask):+.3f}_edge={edge:+.3f}_amt={amount:.2f}",
        "metadata": {"p_cons": round(p_cons, 4), "edge": round(edge, 4)},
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
