# -*- coding: utf-8 -*-
"""A2.1_隐含偏离双源护栏版
基于“旧3.0_Q1期权隐含偏离套利”核心隐含概率差（z_opt - z_chain）迭代深化：
1. 保留盘口先知方 Z 值偏离引擎（|z_opt - z_chain| >= 0.80 顺势跟随做市商方向）；
2. 新增去偏币安现货 3s 防逆向护栏（spot_change(3)*dir >= -3.0）及去偏现货不明显背离，并剔除极低波横盘局（sig_180 >= 0.30）；
3. 买入区收紧为 [0.55, 0.88]，并将单笔固定 5U（一亏即接近锁死日损线）拆解为稳健 2.0U 持有到期。
"""
import math
import statistics

ENABLED = True

_NORM_INV = statistics.NormalDist().inv_cdf

STRATEGY = {
    "name": "A2.1_隐含偏离双源护栏版",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 120,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.55,
    "max_entry_ask": 0.88,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "z_diff_threshold": 0.80,
    "min_sigma": 0.30,
    "series": "A",
    "category": "定价/现货",
    "version": "2.1",
    "source_family": "Q1_Guard_2.1",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.02,
    "depth_multiplier": 1.25,
    "family_principle": "隐含Z偏离先知跟随与双源防逆向",
    "engine_revision": "Q1隐含Z偏离+低波过滤(sig>=0.30)+现货3s防反杀+2.0U减震持有到期",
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

    fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    if _finite(fair_sp) and (float(fair_sp) - float(ref)) * direction < -6.0:
        return None
    chg3 = sp.change(3)
    if _finite(chg3) and float(chg3) * direction < -3.0:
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
        "reason": f"A2.1_zdiff={z_diff:+.2f}_sig={float(sig):.2f}_ask={ask:.2f}",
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
