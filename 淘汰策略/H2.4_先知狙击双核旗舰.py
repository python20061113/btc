# -*- coding: utf-8 -*-
"""H2.4_先知狙击双核旗舰
把中尾盘隐含先知“Q1（+52.38U）”与尾盘狙击“H2.1（+51.46U, 90.2% 胜率）”合成为双核旗舰：
1. 核心一（中尾盘 Q1 隐含Z偏离先知，120-250s，ask ∈ [0.55, 0.82]）：
   |z_opt - z_chain| >= 0.85 且 sig >= 0.25、现货 3s 防反杀，3.0-4.5U 持有到期；
2. 核心二（尾盘 H2.1 高胜率狙击兜底，255-287s，ask ∈ [0.76, 0.91]）：
   核心一未进场时，双源同侧且保守 t4 胜率 >= 90%、OBI/OFI 顺向时用 1/4 凯利下单 3.0-4.8U（封顶 0.91 避开 0.94 亏损区）。
"""
import math
import statistics

ENABLED = True

_NORM_INV = statistics.NormalDist().inv_cdf
_SCALE_T4 = math.sqrt(2.0)

STRATEGY = {
    "name": "H2.4_先知狙击双核旗舰",
    "mode": "momentum",
    "stake": 3.5,
    "entry_start": 120,
    "entry_end": 287,
    "lookback": 10,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.55,
    "max_entry_ask": 0.91,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "series": "H",
    "category": "动量狙击",
    "version": "2.4",
    "source_family": "H2_Q1_DualCore_2.4",
    "min_stake": 1.5,
    "max_stake": 4.8,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.02,
    "depth_multiplier": 1.2,
    "family_principle": "盘口隐含先知 + 尾盘高胜率狙击双核",
    "engine_revision": "Q1先知(120-250s,3.0-4.5U) + H2.1尾盘狙击(255-287s<=0.91,3.0-4.8U)双核全持有",
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _t4_cdf(x):
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


def _capped_stake(context, p, target_u):
    acct = context.get("account") or {}
    limits = [float(target_u), float(p["max_stake"])]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - float(p["daily_safety_buffer"])))
    return math.floor((min(limits) + 1e-9) * 100.0) / 100.0


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", False) or context.get("position"):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_finite(v) for v in (el, rem, ref, target)) or rem < 12.0:
        return None
    if not p["entry_start"] <= el <= p["entry_end"]:
        return None

    pv = context.get("price")
    sp = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if pv is None or not pv.has_continuous(180):
        return None

    # Core 1: Q1 Implied-Z Dislocation (120-250s)
    if 120.0 <= el <= 250.0:
        ua = context.get("up_ask")
        ub = context.get("up_bid")
        if _finite(ua) and _finite(ub) and ua >= ub and (ua - ub) <= 0.02 + 1e-9:
            mid_up = 0.5 * (float(ua) + float(ub))
            if 0.04 < mid_up < 0.96:
                sig = pv.realized_volatility(window_seconds=180, min_samples=20)
                if _finite(sig) and float(sig) >= 0.25:
                    z_chain = (float(ref) - float(target)) / (float(sig) * math.sqrt(float(rem)))
                    z_diff = _NORM_INV(mid_up) - z_chain
                    if abs(z_diff) >= 0.85:
                        side = "up" if z_diff > 0.0 else "down"
                        direction = 1.0 if side == "up" else -1.0
                        sp_ok = True
                        if sp is not None and sp.has_continuous(30):
                            chg3 = sp.change(3)
                            if _finite(chg3) and float(chg3) * direction < -4.0:
                                sp_ok = False
                        if sp_ok:
                            ask = context.get(side + "_ask")
                            bid = context.get(side + "_bid")
                            depth = context.get(side + "_ask_size")
                            if all(_finite(v) for v in (ask, bid, depth)) and 0 < bid <= ask < 1:
                                if 0.55 <= ask <= 0.82 and (ask - bid) <= 0.02 + 1e-9:
                                    s_dyn = 3.0 + (4.5 - 3.0) * min(1.0, max(0.0, (abs(z_diff) - 0.85) / 0.80))
                                    amt = _capped_stake(context, p, s_dyn)
                                    if amt >= float(p["min_stake"]) and float(depth) * float(ask) >= float(p["depth_multiplier"]) * amt:
                                        return {
                                            "side": side,
                                            "amount": amt,
                                            "hold_to_settlement": True,
                                            "reason": f"H2.4_C1_Q1_zd={z_diff:+.2f}_u={amt:.2f}",
                                            "metadata": {"core": "Q1", "z_diff": round(z_diff, 3)},
                                        }

    # Core 2: H2.1 Endgame Sniper (255-287s, ask <= 0.91)
    if 255.0 <= el <= 287.0 and sp is not None and book is not None and fees is not None and sp.has_continuous(60):
        fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=12, max_age_ms=2000)
        if _finite(fair_sp):
            d_ref = float(ref) - float(target)
            d_sp = float(fair_sp) - float(target)
            if d_ref * d_sp > 0.0:
                side = "up" if d_ref > 0.0 else "down"
                direction = 1.0 if side == "up" else -1.0
                chg3 = sp.change(3)
                if not (_finite(chg3) and float(chg3) * direction < -5.0):
                    ask = context.get(side + "_ask")
                    bid = context.get(side + "_bid")
                    depth = context.get(side + "_ask_size")
                    if all(_finite(v) for v in (ask, bid, depth)) and 0 < bid <= ask < 1:
                        if 0.76 <= ask <= 0.91 and (ask - bid) <= 0.03 + 1e-9:
                            obi = book.imbalance(side)
                            ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
                            if (_finite(obi) and float(obi) >= 0.15) or (_finite(ofi10) and float(ofi10) >= 0.10):
                                rv120 = pv.realized_volatility(window_seconds=120, min_samples=15)
                                rv30 = pv.realized_volatility(window_seconds=30, min_samples=8)
                                if _finite(rv120) and _finite(rv30):
                                    sigma = max(float(rv120), float(rv30))
                                    if 0.10 <= sigma <= 7.0:
                                        p_cons = _t4_cdf(min(abs(d_ref), abs(d_sp)) / (sigma * math.sqrt(float(rem))) * _SCALE_T4)
                                        be = fees.break_even_probability(float(ask))
                                        if p_cons >= 0.90 and _finite(be) and (p_cons - float(be)) >= 0.015:
                                            edge = p_cons - float(be)
                                            kf = 0.25 * edge / max(0.06, 1.0 - float(be))
                                            s_dyn = 3.0 + (float(p["max_stake"]) - 3.0) * min(1.0, kf / 0.14)
                                            amt = _capped_stake(context, p, s_dyn)
                                            if amt >= float(p["min_stake"]) and float(depth) * float(ask) >= float(p["depth_multiplier"]) * amt:
                                                return {
                                                    "side": side,
                                                    "amount": amt,
                                                    "hold_to_settlement": True,
                                                    "reason": f"H2.4_C2_snp_p={p_cons:.3f}_u={amt:.2f}",
                                                    "metadata": {"core": "H21", "p_cons": round(p_cons, 4)},
                                                }
    return None
