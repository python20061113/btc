# -*- coding: utf-8 -*-
"""H2.2_尾盘高胜率狙击加仓版
在 H2.1（+28.67U, 90.1% 胜率, 仅 6.91U 回撤, 15胜/4负天）基础上迭代加深：
1. 新增 60s 全程零跨线与绝对安全距线 >= 20U 护栏（防止低波日最后几秒微小点差翻盘）；
2. 提升保守胜率门槛至 >= 92%，买价聚焦 [0.78, 0.93]（含费边际 >= +1.5%）；
3. 基于“高胜率+低回撤”实测底座，按胜率与边际自适应加仓至 [1.5, 2.5]U 持有结算。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "H2.2_尾盘高胜率狙击加仓版",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 220,
    "entry_end": 265,
    "lookback": 10,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.78,
    "max_entry_ask": 0.93,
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
    "version": "2.2",
    "source_family": "H2_Sniper_2.2",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.02,
    "depth_multiplier": 1.2,
    "family_principle": "临近交割高确定性与盘口倾斜狙击",
    "engine_revision": "H2.1升级：零跨线+绝对距线>=20U+胜率>=92%提仓至1.5-2.5U",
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
    if not pv.has_continuous(120) or not sp.has_continuous(60):
        return None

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

    vals60 = [float(ref)] + [pv.at(i, max_age_seconds=4) for i in range(5, 61, 5)]
    if any(not _finite(v) for v in vals60):
        return None
    if any(direction * (v - float(target)) <= 0.0 for v in vals60):
        return None

    chg3 = sp.change(3)
    if _finite(chg3) and float(chg3) * direction < -4.0:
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
    if not ((_finite(obi) and float(obi) >= 0.12) or (_finite(ofi10) and float(ofi10) >= 0.08)):
        return None

    rv120 = pv.realized_volatility(window_seconds=120, min_samples=15)
    rv30 = pv.realized_volatility(window_seconds=30, min_samples=8)
    if not _finite(rv120) or not _finite(rv30):
        return None
    sigma = max(float(rv120), float(rv30))
    if not (0.10 <= sigma <= 7.0):
        return None

    p_cons = _t4_cdf(cons_dist / (sigma * math.sqrt(float(rem))) * _SCALE_T4)
    if p_cons < 0.92:
        return None

    be = fees.break_even_probability(float(ask))
    if not _finite(be):
        return None
    edge = p_cons - float(be)
    if edge < 0.015:
        return None

    kelly_f = 0.25 * edge / max(0.06, 1.0 - float(be))
    strength = 0.5 * min(1.0, (p_cons - 0.92) / 0.06) + 0.5 * min(1.0, kelly_f / 0.14)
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
        "reason": f"H2.2_p={p_cons:.3f}_dist={cons_dist:.0f}_amt={amount:.2f}",
        "metadata": {"p_cons": round(p_cons, 4), "dist": round(cons_dist, 1), "edge": round(edge, 4)},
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
