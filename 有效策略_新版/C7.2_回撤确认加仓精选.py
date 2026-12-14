# -*- coding: utf-8 -*-
"""C7.2_回撤确认加仓精选
在“全场零爆仓、最大回撤仅 3.77U、胜率 80.6%”的 C7.1 基础上扩容深化：
1. 延续 120s 单边同向零跨线、回撤后现货 5s 拐头与正 OFI 二次确认核心逻辑；
2. 适当放宽入场窗至 135-260s 并增加距线 >= 15U 护栏，让优质回踩拐点覆盖率更高；
3. 按边缘强度在 [1.5, 2.5]U 自适应加仓，改善原 1.5U 下注偏小导致总量偏低的问题。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "C7.2_回撤确认加仓精选",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 135,
    "entry_end": 260,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.54,
    "max_entry_ask": 0.80,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "series": "C",
    "category": "反转/回归",
    "version": "7.2",
    "source_family": "C7_Resume_Scale_7.2",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.25,
    "family_principle": "衰竭或错价后的均值回归",
    "engine_revision": "C7.1扩窗扩容版：135-260s+距线>=15U+按Edge加仓[1.5-2.5U]",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}

_SCALE_T4 = math.sqrt(2.0)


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
    if not pv.has_continuous(180) or not sp.has_continuous(120):
        return None

    fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _finite(fair_sp):
        return None
    d_ref = float(ref) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref * d_sp <= 0.0:
        return None
    cons_dist = min(abs(d_ref), abs(d_sp))
    if cons_dist < 15.0:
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

    vals120 = [float(ref)] + [pv.at(i, max_age_seconds=4) for i in range(5, 121, 5)]
    if any(not _finite(v) for v in vals120):
        return None
    signed120 = [direction * (v - float(target)) for v in vals120]
    deltas = [direction * (x - y) for x, y in zip(vals120, vals120[1:])]
    vol120 = math.sqrt(sum(d * d for d in deltas) / 120.0)
    if vol120 <= 0.05:
        return None

    eff120 = (signed120[0] - signed120[-1]) / max(0.01, sum(abs(d) for d in deltas))
    above120 = sum(x > 0.0 for x in signed120) / len(signed120)
    cross60 = sum((x > 0.0) != (y > 0.0) for x, y in zip(signed120[:13], signed120[1:13]))
    retrace60 = (max(signed120[:13]) - signed120[0]) / (vol120 * math.sqrt(60.0))
    if eff120 < 0.32 or above120 < 0.75 or cross60 > 0 or retrace60 < 0.22:
        return None

    sp5 = sp.change(5)
    ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
    if not _finite(sp5) or float(sp5) * direction <= 0.0:
        return None
    if _finite(ofi10) and float(ofi10) < 0.0:
        return None

    p_t4 = _t4_cdf(cons_dist / (vol120 * math.sqrt(float(rem))) * _SCALE_T4)
    be = fees.break_even_probability(float(ask))
    if not _finite(be):
        return None
    edge = p_t4 - float(be)
    if edge < 0.012:
        return None

    kelly_f = 0.25 * edge / max(0.08, 1.0 - float(be))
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
        "reason": f"C7.2_ret={retrace60:.2f}_edge={edge:+.3f}_amt={amount:.2f}",
        "metadata": {"eff120": round(eff120, 3), "retrace60": round(retrace60, 3), "edge": round(edge, 4)},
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
