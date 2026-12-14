# -*- coding: utf-8 -*-
"""A2.2_隐含偏离高置信精选
在 A2.1 基础上提高偏离门槛与路径稳定性（高胜率重仓 2.5U 精选版）：
1. 要求盘口隐含 Z 偏离 >= 1.00、60s 跨线 <= 1 且近 3 秒现货未逆冲；
2. 买价收窄到热门核心区 [0.58, 0.84]（规避 0.85+ 输一笔抵六笔尾部风险）；
3. 单笔 2.5U 持有到期，兼顾单笔利润体量与日内抗回撤能力。
"""
import math
import statistics

ENABLED = True

_NORM_INV = statistics.NormalDist().inv_cdf

STRATEGY = {
    "name": "A2.2_隐含偏离高置信精选",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 120,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.58,
    "max_entry_ask": 0.84,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "z_diff_threshold": 1.00,
    "min_sigma": 0.30,
    "series": "A",
    "category": "定价/现货",
    "version": "2.2",
    "source_family": "Q1_HiConf_2.2",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.02,
    "depth_multiplier": 1.25,
    "family_principle": "高置信隐含Z偏离与稳态精选",
    "engine_revision": "隐含Z偏离>=1.0+60s跨线<=1+热门带[0.58,0.84]+2.5U持有到期",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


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
    if pv is None or sp is None or not pv.has_continuous(180) or not sp.has_continuous(90):
        return None

    ua = context.get("up_ask")
    ub = context.get("up_bid")
    if not _finite(ua) or not _finite(ub) or ua < ub or (ua - ub) > p["max_spread"] + 1e-9:
        return None
    mid_up = 0.5 * (float(ua) + float(ub))
    if not (0.04 < mid_up < 0.96):
        return None

    sig = pv.realized_volatility(window_seconds=180, min_samples=20)
    if not _finite(sig) or float(sig) < float(p["min_sigma"]):
        return None

    z_chain = (float(ref) - float(target)) / (float(sig) * math.sqrt(float(rem)))
    z_opt = _NORM_INV(mid_up)
    z_diff = z_opt - z_chain
    if abs(z_diff) < float(p["z_diff_threshold"]):
        return None

    side = "up" if z_diff > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    vals60 = [float(ref)] + [pv.at(i, max_age_seconds=4) for i in range(5, 61, 5)]
    if any(not _finite(v) for v in vals60):
        return None
    signed = [direction * (v - float(target)) for v in vals60]
    if sum((x > 0.0) != (y > 0.0) for x, y in zip(signed, signed[1:])) > 1:
        return None

    chg3 = sp.change(3)
    if _finite(chg3) and float(chg3) * direction < -2.0:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"] + 1e-9:
        return None

    strength = max(0.0, min(1.0, (abs(z_diff) - float(p["z_diff_threshold"])) / 0.80))
    desired = float(p["min_stake"]) + (float(p["max_stake"]) - float(p["min_stake"])) * strength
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
        "reason": f"A2.2_zdiff={z_diff:+.2f}_ask={ask:.2f}",
        "metadata": {"z_opt": round(z_opt, 3), "z_chain": round(z_chain, 3), "z_diff": round(z_diff, 3)},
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
