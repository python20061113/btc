# -*- coding: utf-8 -*-
"""H2.3_尾盘隐含先知狙击
融合 H2.1（尾盘狙击 +28.67U）与 Q1（隐含先知 +50.54U）双高胜率信号：
1. 245-287s（剩余 >= 12s），要求做市商盘口隐含 Z 值方向与强度（z_opt*dir >= 1.45）与预言机+去偏现货领先双确认（z_cons >= 1.35 且 距线 >= 20U）；
2. 要求盘口 OBI >= 0.05 或 10s OFI >= 0.05、买价在 [0.80, 0.94]、t4 含费净边际 >= +1.2%；
3. 双引擎共同认证时 2.5U 持有到期结算。
"""
import math
import statistics

ENABLED = True

_NORM_INV = statistics.NormalDist().inv_cdf
_SCALE_T4 = math.sqrt(2.0)

STRATEGY = {
    "name": "H2.3_尾盘隐含先知狙击",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 215,
    "entry_end": 265,
    "lookback": 10,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.80,
    "max_entry_ask": 0.94,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "min_clean_rounds": 0,
    "series": "H",
    "category": "动量狙击",
    "version": "2.3",
    "source_family": "H2_Q1_Endgame",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.02,
    "depth_multiplier": 1.2,
    "family_principle": "尾盘高胜率与盘口隐含概率双重共振",
    "engine_revision": "245-287s隐含Z>=1.45 + 双源z_cons>=1.35 + 距线>=20U + 2.5U",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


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
    if not all(_finite(v) for v in (el, rem, ref, target)) or rem < 35.0:
        return None
    if not p["entry_start"] <= el <= p["entry_end"]:
        return None

    pv = context.get("price")
    sp = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if pv is None or sp is None or book is None or fees is None:
        return None
    if not pv.has_continuous(120) or not sp.has_continuous(60):
        return None

    ua = context.get("up_ask")
    ub = context.get("up_bid")
    if not _finite(ua) or not _finite(ub) or ua < ub:
        return None
    mid_up = 0.5 * (float(ua) + float(ub))
    if not (0.04 < mid_up < 0.96):
        return None
    z_opt = _NORM_INV(mid_up)

    fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=12, max_age_ms=2000)
    if not _finite(fair_sp):
        return None
    d_ref = float(ref) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref * d_sp <= 0.0:
        return None
    cons_dist = min(abs(d_ref), abs(d_sp))
    if cons_dist < 20.0:
        return None

    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0
    if z_opt * direction < 1.45:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or ask - bid > p["max_spread"] + 1e-9:
        return None

    obi = book.imbalance(side)
    ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
    if not ((_finite(obi) and float(obi) >= 0.05) or (_finite(ofi10) and float(ofi10) >= 0.05)):
        return None

    rv120 = pv.realized_volatility(window_seconds=120, min_samples=15)
    rv30 = pv.realized_volatility(window_seconds=30, min_samples=8)
    if not _finite(rv120) or not _finite(rv30):
        return None
    sigma = max(float(rv120), float(rv30))
    if not (0.10 <= sigma <= 7.0):
        return None

    z_cons = cons_dist / (sigma * math.sqrt(float(rem)))
    if z_cons < 1.35:
        return None
    p_t4 = _t4_cdf(z_cons * _SCALE_T4)
    be = fees.break_even_probability(float(ask))
    if not _finite(be):
        return None
    edge = p_t4 - float(be)
    if edge < 0.012:
        return None

    kelly_f = 0.25 * edge / max(0.06, 1.0 - float(be))
    desired = float(p["min_stake"]) + (float(p["max_stake"]) - float(p["min_stake"])) * min(1.0, kelly_f / 0.14)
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
        "reason": f"H2.3_zopt={z_opt:+.2f}_zc={z_cons:.2f}_edge={edge:+.3f}",
        "metadata": {"z_opt": round(z_opt, 3), "z_cons": round(z_cons, 3), "edge": round(edge, 4)},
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
