# -*- coding: utf-8 -*-
"""H1.0_现货急冲延迟套利
源自“延迟套利 (Latency Arbitrage)”框架：
1. 捕捉币安 BTC 现货 10 秒剧烈脉冲（|change_10s| >= 40U 且 >= 2.2 * sigma * sqrt(10)）；
2. 去偏现货领先预言机同向冲刺，而预测市场盘口尚在调整中；
3. 按去偏现货位置计算的 t4 公允胜率相对含费盈亏平衡点仍有 >= +4.0% 折价空间时入场持有到期。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "H1.0_现货急冲延迟套利",
    "mode": "momentum",
    "stake": 1.5,
    "entry_start": 30,
    "entry_end": 265,
    "lookback": 10,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.35,
    "max_entry_ask": 0.84,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "min_clean_rounds": 0,
    "series": "H",
    "category": "延迟套利",
    "version": "1.0",
    "source_family": "H1_LatencyArb",
    "min_stake": 1.0,
    "max_stake": 1.5,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.02,
    "depth_multiplier": 1.3,
    "family_principle": "现货领先脉冲与盘口定价滞后",
    "engine_revision": "10s现货剧烈脉冲+去偏领先t4定价折价>=4%持有到期",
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
    if not all(_finite(v) for v in (el, rem, ref, target)) or rem <= 15.0:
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

    chg10 = sp.change(10)
    chg3 = sp.change(3)
    if not _finite(chg10) or not _finite(chg3):
        return None

    rv120 = pv.realized_volatility(window_seconds=120, min_samples=15)
    sv60 = sp.realized_volatility(window_seconds=60, min_samples=12)
    if not _finite(rv120) or not _finite(sv60):
        return None
    sigma = max(float(rv120), float(sv60))
    if not (0.20 <= sigma <= 8.0):
        return None

    min_shock = max(40.0, 2.2 * sigma * math.sqrt(10.0))
    if abs(float(chg10)) < min_shock or float(chg10) * float(chg3) <= 0.0:
        return None

    side = "up" if chg10 > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _finite(fair_sp):
        return None

    spot_lead = direction * (float(fair_sp) - float(ref))
    if spot_lead < 4.0:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or ask - bid > p["max_spread"] + 1e-9:
        return None

    dist_sp = direction * (float(fair_sp) - float(target))
    if dist_sp <= 0.0:
        return None

    # Use slightly conservative blend of fair_spot & ref to avoid overfitting transient ticks
    eff_dist = direction * (0.75 * float(fair_sp) + 0.25 * float(ref) - float(target))
    p_est = _t4_cdf(eff_dist / (sigma * math.sqrt(float(rem))) * _SCALE_T4)
    be = fees.break_even_probability(float(ask))
    if not _finite(be):
        return None
    edge = p_est - float(be)
    if edge < 0.040:
        return None

    acct = context.get("account") or {}
    limits = [float(p["stake"])]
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
        "reason": f"H1.0_lat_chg10={float(chg10):+.0f}_lead={spot_lead:+.1f}_edge={edge:+.3f}",
        "metadata": {"chg10": round(float(chg10), 2), "lead": round(spot_lead, 2), "edge": round(edge, 4)},
    }
