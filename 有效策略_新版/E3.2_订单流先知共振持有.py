# -*- coding: utf-8 -*-
"""E3.2_订单流先知共振持有
基于 E3.1（+12.59U, 75.0% 胜率, 10胜/7负天, 仅 1 天爆仓）深化升级：
1. 延续多窗订单流（10s/30s OFI + 静态失衡 OBI）与预言机+去偏现货双源同向；
2. 叠加盘口隐含 Z 偏离与深度支撑共振认证，筛选出先知做市商同步挂单的主升段；
3. 买入区间扩至 [0.56, 0.82]、仓位提至 [1.25, 2.0]U 持有到期，提升资金效率。
"""
import math
import statistics

ENABLED = True

_NORM_INV = statistics.NormalDist().inv_cdf
_SCALE_T4 = math.sqrt(2.0)

STRATEGY = {
    "name": "E3.2_订单流先知共振持有",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 135,
    "entry_end": 260,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.56,
    "max_entry_ask": 0.82,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "series": "E",
    "category": "盘口/短线",
    "version": "3.2",
    "source_family": "E3_OFI_Q1_3.2",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.015,
    "depth_multiplier": 1.25,
    "family_principle": "盘口订单流与先知隐含Z共振",
    "engine_revision": "E3.1多窗OFI+Q1隐含先知同向/强OBI认证+[1.25-2.0U]持有到期",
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
    asz = context.get(side + "_ask_size")
    bsz = context.get(side + "_bid_size")
    if not all(_finite(v) for v in (ask, bid, asz, bsz)) or not 0 < bid <= ask < 1 or asz + bsz <= 0:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or ask - bid > p["max_spread"] + 1e-9:
        return None

    ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
    ofi30 = book.order_flow_imbalance(side, window_seconds=30, normalized=True)
    obi = book.imbalance(side)
    if not all(_finite(v) for v in (ofi10, ofi30, obi)):
        return None
    if float(ofi10) < 0.12 and not (float(ofi30) >= 0.08 and float(obi) >= 0.08):
        return None
    if float(obi) < 0.05:
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _finite(rv180) or not _finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60))
    if not (0.20 <= sigma <= 6.0):
        return None

    ua, ub = context.get("up_ask"), context.get("up_bid")
    z_boost = 0.0
    if _finite(ua) and _finite(ub) and ua >= ub:
        mid_up = 0.5 * (float(ua) + float(ub))
        if 0.04 < mid_up < 0.96:
            z_chain = (float(ref) - float(target)) / (sigma * math.sqrt(float(rem)))
            z_diff_dir = (_NORM_INV(mid_up) - z_chain) * direction
            z_boost = max(0.0, z_diff_dir)
            if z_diff_dir < 0.25 and float(obi) < 0.15:
                return None

    cons_dist = min(abs(d_ref), abs(d_sp))
    p_t4 = _t4_cdf(cons_dist / (sigma * math.sqrt(float(rem))) * _SCALE_T4)
    be = fees.break_even_probability(float(ask))
    if not _finite(be):
        return None
    edge = p_t4 - float(be)
    if edge < 0.010:
        return None

    score = min(1.0, 0.5 * max(0.0, float(ofi10)) + 0.3 * max(0.0, float(obi)) + 0.2 * z_boost)
    desired = float(p["min_stake"]) + (float(p["max_stake"]) - float(p["min_stake"])) * score

    acct = context.get("account") or {}
    limits = [desired, float(p["max_stake"])]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - float(p["daily_safety_buffer"])))
    amount = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amount < float(p["min_stake"]) or float(asz) * float(ask) < float(p["depth_multiplier"]) * amount:
        return None

    return {
        "side": side,
        "amount": amount,
        "hold_to_settlement": True,
        "reason": f"E3.2_ofi={ofi10:+.2f}_obi={obi:+.2f}_amt={amount:.2f}",
        "metadata": {"ofi10": round(float(ofi10), 3), "obi": round(float(obi), 3), "edge": round(edge, 4)},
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
