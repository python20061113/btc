# -*- coding: utf-8 -*-
"""H1.1_现货大波动延迟精狙
“狩猎大波动 + 1/4 凯利动态仓位”延迟套利加强版：
1. 仅在现货 15 秒急冲 >= 65U（或 >= 2.8 倍波动率）的大波动时刻出手；
2. 要求预言机未明显逆向且去偏现货领先，同时盘口热门区 [0.45, 0.85] 仍存在 >= +3.5% 公允边际；
3. 按 1/4 凯利公式在 [1.0, 2.5] U 内自适应下注并持有到期。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "H1.1_现货大波动延迟精狙",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 45,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.45,
    "max_entry_ask": 0.85,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "min_clean_rounds": 0,
    "series": "H",
    "category": "延迟套利",
    "version": "1.1",
    "source_family": "H1_ShockKelly",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.02,
    "depth_multiplier": 1.3,
    "family_principle": "现货领先脉冲与盘口定价滞后",
    "engine_revision": "15s大波动脉冲>=65U+双源同向+1/4凯利[1.0-2.5U]持有到期",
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
    fees = context.get("fees")
    if pv is None or sp is None or fees is None:
        return None
    if not pv.has_continuous(120) or not sp.has_continuous(120):
        return None

    chg15 = sp.change(15)
    chg5 = sp.change(5)
    if not _finite(chg15) or not _finite(chg5):
        return None

    rv120 = pv.realized_volatility(window_seconds=120, min_samples=15)
    sv60 = sp.realized_volatility(window_seconds=60, min_samples=12)
    if not _finite(rv120) or not _finite(sv60):
        return None
    sigma = max(float(rv120), float(sv60))
    if not (0.20 <= sigma <= 8.0):
        return None

    if abs(float(chg15)) < max(65.0, 2.8 * sigma * math.sqrt(15.0)) and abs(float(chg15)) < 85.0:
        return None
    if float(chg15) * float(chg5) <= 0.0:
        return None

    side = "up" if chg15 > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _finite(fair_sp):
        return None

    d_ref = direction * (float(ref) - float(target))
    d_sp = direction * (float(fair_sp) - float(target))
    if d_sp <= 0.0 or d_ref < -5.0:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or ask - bid > p["max_spread"] + 1e-9:
        return None

    eff_dist = min(abs(d_sp), max(1.0, d_ref + 5.0))
    p_est = _t4_cdf(eff_dist / (sigma * math.sqrt(float(rem))) * _SCALE_T4)
    be = fees.break_even_probability(float(ask))
    if not _finite(be) or be >= 0.99:
        return None
    edge = p_est - float(be)
    if edge < 0.035:
        return None

    kelly_f = 0.25 * edge / max(0.08, 1.0 - float(be))
    desired = float(p["min_stake"]) + (float(p["max_stake"]) - float(p["min_stake"])) * min(1.0, kelly_f / 0.16)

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
        "reason": f"H1.1_shock15={float(chg15):+.0f}_edge={edge:+.3f}_amt={amount:.2f}",
        "metadata": {"chg15": round(float(chg15), 2), "edge": round(edge, 4), "kelly_f": round(kelly_f, 4)},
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
