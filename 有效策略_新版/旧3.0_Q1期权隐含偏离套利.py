# -*- coding: utf-8 -*-
"""Q1_期权隐含偏离套利（API v3 版）：纯金融量化微观结构模型（完全独立于 P3）。

核心原理（Implied-Spot vs Oracle Dislocation Stat-Arb）：
1. 期权盘口隐含 Z 值 z_opt = Phi^{-1}(p_mid_up)，反映做市商基于交易所实时现货与资金流给出的概率位置；
2. 预言机已实现 Z 值 z_chain = (reference - target) / (sigma_180 * sqrt(remaining))；
3. 当 |z_opt - z_chain| >= 0.80 时，顺势跟随盘口先知方（ask ∈ [0.55, 0.92]，点差 <= 0.02），持有到期结算；
4. 直接读取 API v3 统一的 context["account"] 真实日内盈亏与剩余风控额度，三盘行为 100% 一致，绝不越过 7.0U (~¥50) 红线。
"""
import math
import statistics

ENABLED = True

_NORM_INV = statistics.NormalDist().inv_cdf

STRATEGY = {
    "name": "旧3.0_Q1期权隐含偏离套利",
    "series": "旧",
    "version": "1.0",
    "source_family": "Q1_期权隐含偏离套利",
    "category": "定价/现货",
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
    "max_entry_ask": 0.92,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "z_diff_threshold": 0.80,
    "vol_window": 180,
    "daily_safety_buffer": 0.5,
    "min_stake": 1.0,
    "max_stake": 4.0,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, k, d=None):
    return d if obj is None else (obj.get(k, d) if isinstance(obj, dict) else getattr(obj, k, d))


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = acct.get("max_order_usdt") or 5.0
    safe_budget = (float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else float(p["stake"])
    if safe_budget < float(p["min_stake"]):
        return None

    ref = context.get("reference")
    target = context.get("target")
    remaining = context.get("remaining")
    price = context.get("price")
    if not all(_finite(x) for x in (ref, target, remaining)) or remaining < 35.0 or price is None:
        return None

    ua = context.get("up_ask")
    ub = context.get("up_bid")
    if not _finite(ua) or not _finite(ub) or ua < ub or (ua - ub) > p["max_spread"] + 1e-9:
        return None
    mid_up = 0.5 * (ua + ub)
    if not (0.04 < mid_up < 0.96):
        return None

    sig = price.realized_volatility(window_seconds=int(p["vol_window"]), min_samples=20)
    if not _finite(sig) or sig <= 0.1:
        return None

    z_chain = (ref - target) / (sig * math.sqrt(remaining))
    z_opt = _NORM_INV(mid_up)
    z_diff = z_opt - z_chain
    if abs(z_diff) < float(p["z_diff_threshold"]):
        return None

    side = "up" if z_diff > 0 else "down"
    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid):
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"] + 1e-9:
        return None

    stake = math.floor((min(float(p["stake"]), safe_budget, float(max_order)) + 1e-9) * 100.0) / 100.0
    if stake < float(p["min_stake"]):
        return None

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": True,
        "reason": f"Q1_v3_zd={z_diff:+.2f}_ask={ask:.2f}_s={stake:.2f}",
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
