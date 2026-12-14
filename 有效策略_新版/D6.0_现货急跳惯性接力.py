# -*- coding: utf-8 -*-
"""D6.0_现货急跳惯性接力
基于 4,872 局实证微结构 Edge #2：
币安现货 1-2 秒急跳 >= 25U（且 1 秒脉冲 >= 20U）后，尽管盘口当秒跟调大部分价格，
在 1-2 秒实盘延迟下仍存在可观的短时动量惯性延续；
叠加热门校准报价区 [0.45, 0.80] 与持仓到期（免去双边吃单摩擦）。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "D6.0_现货急跳惯性接力",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 90,
    "entry_end": 255,
    "lookback": 15,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.45,
    "max_entry_ask": 0.80,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 0,
    "min_jump_2s": 25.0,
    "min_jump_1s": 20.0,
    "max_rv_180": 7.0,
    "series": "D",
    "category": "突破/接力",
    "version": "6.0",
    "source_family": "Edge2_SpotJump",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.5,
    "family_principle": "突破与信息传导接力",
    "engine_revision": "基于全库验证的币安现货1-2秒急跳(>=25U)动量惯性，叠加热门校准区[0.45,0.80]与持仓到期免双边费",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _ab_fair_spot(context):
    sp, pv = context.get("spot"), context.get("price")
    if sp is None or pv is None:
        return None
    if hasattr(pv, "fair_spot"):
        return pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    current = context.get("spot_price")
    if not _finite(current):
        return None
    diffs = []
    last_second = None
    for stamp, value in sp.points(60):
        second = int(stamp) // 1000
        if second == last_second:
            continue
        last_second = second
        ref = pv.value_at_ms(stamp, max_age_ms=2000)
        if _finite(value) and _finite(ref):
            diffs.append(float(value) - float(ref))
    if len(diffs) < 15:
        return None
    ordered = sorted(diffs)
    n = len(ordered)
    median = ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2
    return float(current) - median


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", False):
        return None
    if context.get("position"):
        return None
    p = context["params"]
    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    target = context.get("target")
    ref = context.get("reference")
    if not all(_finite(x) for x in (elapsed, remaining, target, ref)):
        return None
    if not p["entry_start"] <= elapsed <= p["entry_end"] or remaining < 35.0:
        return None

    rstate = context["state"]["round"]
    if rstate.get("d6_triggered"):
        return None

    sp = context.get("spot")
    pv = context.get("price")
    fees = context.get("fees")
    if sp is None or pv is None or fees is None:
        return None
    if not sp.has_continuous(p["continuous_lookback_seconds"]) or not _finite(sp.at(0, max_age_seconds=3)):
        return None

    c1 = sp.change(1)
    c2 = sp.change(2)
    if not _finite(c1) or not _finite(c2):
        return None
    jump = c2 if abs(c2) >= abs(c1) else c1
    if abs(jump) < float(p["min_jump_2s"]) or abs(c1) < float(p["min_jump_1s"]):
        return None
    if c1 * jump <= 0:
        return None

    fair_spot = _ab_fair_spot(context)
    if not _finite(fair_spot):
        return None

    side = "up" if jump > 0 else "down"
    direction = 1.0 if side == "up" else -1.0
    if (fair_spot - float(target)) * direction <= 0:
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    if _finite(rv180) and rv180 > float(p["max_rv_180"]):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(x) for x in (ask, bid, depth)) or not 0 < bid <= ask < 1 or depth <= 0:
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"] or ask - bid > p["max_spread"] + 1e-9:
        return None

    account = context.get("account") or {}
    cash = account.get("available_cash")
    cap = account.get("max_order_usdt")
    risk = account.get("daily_remaining_risk")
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

    rstate["d6_triggered"] = True
    return {
        "side": side,
        "amount": amount,
        "hold_to_settlement": True,
        "reason": f"D6.0_spot_jump={jump:+.1f}_ask={ask:.2f}",
        "metadata": {
            "jump_1s": round(c1, 2),
            "jump_2s": round(c2, 2),
            "fair_spot": round(fair_spot, 2),
            "rv180": round(rv180, 3) if _finite(rv180) else None,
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
