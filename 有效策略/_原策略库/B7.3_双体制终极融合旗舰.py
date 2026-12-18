# -*- coding: utf-8 -*-
"""B7.3_双体制终极融合旗舰

核心逻辑（B5.0 亚欧最强纯三核 + B7.2 夜盘最强含箱体四核）：
1. 亚欧稳态扩散时段 (08:00-21:00 BJT)：完全采用 B5.0 亚欧高胜率纯三核（B1.2_v13 稳态 + A3.1 双源 t4 校准 + C1.0 回撤恢复，<=248s），无箱体核、纯持有到期（hold_to_settlement=True）保高胜率；
2. 欧美夜盘高波时段 (21:00-08:00 BJT)：完全采用 B7.2 夜盘四核共振（v13+VR120共振 180~185s + C2.0 黄金回撤 145~188s + D5.2 时间箱体突破 155~205s + Q1_V2 隐含偏离 180~245s），搭配 B6.6 三秒确认跨线塌陷止损（bid<=0.15）；
3. 全天统一采用 0.25x 分数凯利（锚定 40U）1.5~3.0U 下注。
"""
import importlib.util
import math
import statistics
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_NORM_INV = statistics.NormalDist().inv_cdf

ENABLED = True

STRATEGY = {
    "name": "B7.3_双体制终极融合旗舰",
    "series": "B",
    "version": "7.3",
    "category": "趋势/路径",
    "source_family": "DualRegime_B50AE_B72NT",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.2,
    "entry_start": 145,
    "entry_end": 248,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.48,
    "max_entry_ask": 0.80,
    "max_spread": 0.04,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "screen_seconds": 150,
    "max_danger_1": 3,
    "max_danger_2": 2,
    "max_danger_3": 1,
    "max_near_duration": 30.0,
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    "cross_confirm_seconds": 3.0,
    "cross_exit_max_bid": 0.15,
    "family_principle": "亚欧B5.0纯稳态三核与夜盘B7.2四核含箱体共振的双体制最优拼接",
    "engine_revision": "08-21 BJT用B5.0亚欧三核(持有到期) + 21-08 BJT用B7.2夜盘四核(含C2.0/D5.2/VR120/止损)，统一0.25x凯利",
}


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _variance_ratio(pv, window_seconds=120):
    pts = pv.points(window_seconds)
    if not pts or len(pts) < 24:
        return None
    sampled = []
    last_t = None
    for ts, px in pts:
        if not _KS.finite(px):
            continue
        if last_t is None or ts - last_t >= 950:
            sampled.append(float(px))
            last_t = ts
    if len(sampled) < 20:
        return None
    r1 = [sampled[i] - sampled[i - 1] for i in range(1, len(sampled))]
    r5 = [sampled[i] - sampled[i - 5] for i in range(5, len(sampled))]
    if len(r1) < 10 or len(r5) < 6:
        return None
    v1 = sum(x * x for x in r1) / len(r1)
    v5 = sum(x * x for x in r5) / len(r5)
    if v1 <= 1e-9:
        return None
    return v5 / (5.0 * v1)


def _time_weighted_base(context):
    quality = context.get("data_quality")
    continuous = _get(quality, "continuous_seconds")
    if not _KS.finite(continuous) or float(continuous) < 140.0:
        return None
    start_ts = _get(context.get("round"), "start")
    if not _KS.finite(start_ts):
        return None
    now_ms = (float(start_ts) + float(context["elapsed"])) * 1000.0
    begin, end = now_ms - 140000.0, now_ms - 20000.0
    pv = context["price"]
    anchor = pv.value_at_ms(begin, max_age_ms=1500)
    if not _KS.finite(anchor):
        return None
    points = pv.points(140)
    if points is None:
        return None
    rows = [(begin, float(anchor))]
    for stamp, value in points:
        if not (_KS.finite(stamp) and _KS.finite(value)):
            return None
        if begin < stamp < end:
            if stamp <= rows[-1][0]:
                return None
            rows.append((stamp, float(value)))
    if len(rows) < 30:
        return None
    high = max(v for _, v in rows)
    low = min(v for _, v in rows)
    weights, first, second = [], [], []
    for i, (stamp, value) in enumerate(rows):
        right = rows[i + 1][0] if i + 1 < len(rows) else end
        weight = right - stamp
        if weight <= 0.0:
            return None
        delta = value - float(anchor)
        weights.append(weight)
        first.append(weight * delta)
        second.append(weight * delta * delta)
    total = math.fsum(weights)
    mean_delta = math.fsum(first) / total
    variance = max(0.0, math.fsum(second) / total - mean_delta * mean_delta)
    return high, low, math.sqrt(variance)


def _eval_c20_pullback(context, p, pv, sp, book, fees, ref, target, rem, d_ref, d_sp, side, direction, ask, bid, tag_prefix, hour):
    if rem <= 110.0 or sp is None or book is None:
        return None
    if not pv.has_continuous(180) or not sp.has_continuous(120):
        return None
    if not (0.54 <= float(ask) <= 0.80 and float(ask) - float(bid) <= 0.025 + 1e-9):
        return None
    vr = _KS.vol_ratio(pv, 15, 180)
    if not _KS.finite(vr) or float(vr) > 2.2:
        return None
    vals120 = [float(ref)] + [pv.at(i, max_age_seconds=4) for i in range(5, 121, 5)]
    if any(not _KS.finite(v) for v in vals120):
        return None
    signed120 = [direction * (float(v) - float(target)) for v in vals120]
    deltas = [direction * (float(x) - float(y)) for x, y in zip(vals120, vals120[1:])]
    vol120 = math.sqrt(sum(d * d for d in deltas) / 120.0)
    if vol120 <= 0.05:
        return None
    eff120 = (signed120[0] - signed120[-1]) / max(0.01, sum(abs(d) for d in deltas))
    above120 = sum(x > 0.0 for x in signed120) / len(signed120)
    cross60 = sum((x > 0.0) != (y > 0.0) for x, y in zip(signed120[:13], signed120[1:13]))
    retrace60 = (max(signed120[:13]) - signed120[0]) / (vol120 * math.sqrt(60.0))
    if eff120 < 0.35 or above120 < 0.75 or cross60 > 0 or retrace60 < 0.25:
        return None
    sp5 = sp.change(5)
    ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
    if not _KS.finite(sp5) or float(sp5) * direction <= 0.0:
        return None
    if _KS.finite(ofi10) and float(ofi10) < 0.0:
        return None
    cons_dist = min(abs(d_ref), abs(d_sp))
    p_t4 = _KS.t4_cdf(cons_dist / (vol120 * math.sqrt(float(rem))) * _KS.SCALE_T4)
    be = fees.break_even_probability(float(ask))
    if not _KS.finite(be) or (p_t4 - float(be)) < 0.015:
        return None
    sized = _KS.kelly_stake(context, side, ask, p_t4, params=p, depth_multiplier=1.3, require_positive_edge=True)
    if sized is None:
        return None
    amt, be_p, edge, f_star = sized
    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": False,
        "reason": f"{tag_prefix}_C20_ret={retrace60:.2f}_ask={float(ask):.2f}_s={amt:.2f}",
        "metadata": {"regime": "NT", "core": "C2.0", "retrace60": round(retrace60, 3), "edge": round(edge, 4), "f_star": round(f_star, 4), "bjt_hour": hour},
    }


def _eval_d52_box(context, p, pv, sp, ref, target, tag_prefix, hour):
    if sp is None:
        return None
    rid = _get(context.get("round"), "id")
    sess = context["state"]["session"].setdefault(STRATEGY["name"], {})
    if not rid or sess.get("last_box_round") == rid:
        return None
    c15, c5 = pv.change(15), pv.change(5)
    if not (_KS.finite(c15) and _KS.finite(c5)):
        return None
    side = None
    if float(ref) > float(target) + 8.0 and float(c15) >= 20.0 and float(c5) >= 2.0:
        side = "up"
    elif float(ref) < float(target) - 8.0 and float(c15) <= -20.0 and float(c5) <= -2.0:
        side = "down"
    if side is None:
        return None
    direction = 1.0 if side == "up" else -1.0
    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0):
        return None
    if not (0.48 <= float(ask) <= 0.77 and float(ask) - float(bid) <= 0.03 + 1e-9):
        return None
    if not sp.has_continuous(120) or not _KS.finite(sp.at(0, max_age_seconds=3)):
        return None
    fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair_sp) or (float(fair_sp) - float(target)) * direction <= 0.0:
        return None
    vr120 = _variance_ratio(pv, 120)
    if vr120 is None or vr120 < 1.15:
        return None
    base = _time_weighted_base(context)
    if base is None:
        return None
    high, low, std = base
    if (high - low) > 52.0 or not (0.5 <= std <= 16.0):
        return None
    if side == "up" and float(ref) <= high + 4.0:
        return None
    if side == "down" and float(ref) >= low - 4.0:
        return None
    alpha = min(0.28, 0.20 + 0.08 * min(1.0, max(0.0, vr120 - 1.15)))
    sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.3)
    if sized is None:
        return None
    amt, be_p, edge, eff_alpha = sized
    sess["last_box_round"] = rid
    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": False,
        "reason": f"{tag_prefix}_D52_vr={vr120:.2f}_ask={float(ask):.2f}_s={amt:.2f}",
        "metadata": {"regime": "NT", "core": "D5.2_box", "vr120": round(vr120, 3), "edge": round(edge, 4), "f_star": round(eff_alpha, 4), "bjt_hour": hour},
    }


def _decide_ae(context, p, hour):
    """Verbatim B5.0 Asia-Europe pure 3-core (hold_to_settlement=True)."""
    el = float(context["elapsed"])
    rem = float(context["remaining"])
    ref = float(context["reference"])
    target = float(context["target"])
    pv = context["price"]
    sp = context.get("spot")
    book = context.get("book")
    fees = context["fees"]

    if rem <= 50.0 or not (150.0 <= el <= 248.0):
        return None
    if sp is None or not sp.has_continuous(120) or not _KS.finite(sp.at(0, max_age_seconds=3)):
        return None

    fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair_sp):
        return None
    d_ref = ref - target
    d_sp = float(fair_sp) - target
    if d_ref * d_sp <= 0.0:
        return None
    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0):
        return None

    # AE Core 1: B1.2 v13 亚欧路径稳态 (180~188s, ask ∈ [0.48, 0.78])
    if 180.0 <= el <= 188.0 and sp.has_continuous(180) and 0.48 <= float(ask) <= 0.78 and float(ask) - float(bid) <= 0.03 + 1e-9:
        p_ae = dict(p, max_screen_sigma=6.5)
        scr = _KS.screen_v13(context, p_ae, state_prefix="v13_ae")
        if scr is not None:
            slope_60 = pv.slope(60)
            sp_chg3 = sp.change(3)
            vr = _KS.vol_ratio(pv, 15, 180)
            if (
                _KS.finite(slope_60) and float(slope_60) * direction > 0.0
                and _KS.finite(sp_chg3) and float(sp_chg3) * direction >= 0.0
                and _KS.finite(vr) and float(vr) <= 2.0
            ):
                d3 = scr["crossings"][2]
                alpha = 0.28 if (d3 == 0 and abs(d_ref) >= 15.0) else (0.24 if d3 == 0 else 0.18)
                sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.15)
                if sized is not None:
                    amt, be_p, edge, eff_alpha = sized
                    return {
                        "side": side,
                        "amount": amt,
                        "hold_to_settlement": True,
                        "reason": f"B7.3_AE_v13_ask={float(ask):.2f}_s={amt:.2f}",
                        "metadata": {"regime": "AE", "core": "B1.2_v13", "edge": round(edge, 4), "f_star": round(eff_alpha, 4), "bjt_hour": hour},
                    }

    # AE Core 2: A3.1 双源防毒流 t4 定价校准 (185~248s, ask ∈ [0.55, 0.78])
    if 185.0 <= el <= 248.0 and sp.has_continuous(180) and 0.55 <= float(ask) <= 0.78 and float(ask) - float(bid) <= 0.02 + 1e-9:
        sp_chg3 = sp.change(3)
        vr = _KS.vol_ratio(pv, 15, 180)
        ofi_ok = True
        if book is not None:
            ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
            if _KS.finite(ofi10) and float(ofi10) < -0.15:
                ofi_ok = False
        if (
            ofi_ok
            and _KS.finite(sp_chg3) and float(sp_chg3) * direction >= 0.0
            and _KS.finite(vr) and float(vr) <= 1.85
        ):
            rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
            rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
            if _KS.finite(rv180) and _KS.finite(rv60):
                sigma = max(float(rv180), float(rv60))
                if 0.12 <= sigma <= 5.50:
                    z = min(abs(d_ref), abs(d_sp)) / (sigma * math.sqrt(rem))
                    if z >= 1.10:
                        p_t4 = _KS.t4_cdf(z * _KS.SCALE_T4)
                        be = fees.break_even_probability(float(ask))
                        if _KS.finite(be) and (p_t4 - float(be)) >= 0.035:
                            sized = _KS.kelly_stake(context, side, ask, p_t4, params=p, depth_multiplier=1.2, require_positive_edge=True)
                            if sized is not None:
                                amt, be_p, edge, f_star = sized
                                return {
                                    "side": side,
                                    "amount": amt,
                                    "hold_to_settlement": True,
                                    "reason": f"B7.3_AE_A31_z={z:.2f}_ask={float(ask):.2f}_s={amt:.2f}",
                                    "metadata": {"regime": "AE", "core": "A3.1_t4", "z": round(z, 3), "edge": round(edge, 4), "f_star": round(f_star, 4), "bjt_hour": hour},
                                }

    # AE Core 3: C1.0 单边回撤二次确认 (150~248s, ask ∈ [0.54, 0.80])
    if 150.0 <= el <= 248.0 and book is not None and pv.has_continuous(180) and 0.54 <= float(ask) <= 0.80 and float(ask) - float(bid) <= 0.025 + 1e-9:
        vals120 = [ref] + [pv.at(i, max_age_seconds=4) for i in range(5, 121, 5)]
        if all(_KS.finite(v) for v in vals120):
            signed120 = [direction * (float(v) - target) for v in vals120]
            deltas = [direction * (float(x) - float(y)) for x, y in zip(vals120, vals120[1:])]
            vol120 = math.sqrt(sum(d * d for d in deltas) / 120.0)
            if vol120 > 0.05:
                eff120 = (signed120[0] - signed120[-1]) / max(0.01, sum(abs(d) for d in deltas))
                above120 = sum(x > 0.0 for x in signed120) / len(signed120)
                cross60 = sum((x > 0.0) != (y > 0.0) for x, y in zip(signed120[:13], signed120[1:13]))
                retrace60 = (max(signed120[:13]) - signed120[0]) / (vol120 * math.sqrt(60.0))
                if eff120 >= 0.35 and above120 >= 0.75 and cross60 == 0 and retrace60 >= 0.25:
                    sp5 = sp.change(5)
                    ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
                    if _KS.finite(sp5) and float(sp5) * direction > 0.0 and (not _KS.finite(ofi10) or float(ofi10) >= 0.0):
                        cons_dist = min(abs(d_ref), abs(d_sp))
                        p_t4 = _KS.t4_cdf(cons_dist / (vol120 * math.sqrt(rem)) * _KS.SCALE_T4)
                        be = fees.break_even_probability(float(ask))
                        if _KS.finite(be) and (p_t4 - float(be)) >= 0.015:
                            sized = _KS.kelly_stake(context, side, ask, p_t4, params=p, depth_multiplier=1.3, require_positive_edge=True)
                            if sized is not None:
                                amt, be_p, edge, f_star = sized
                                return {
                                    "side": side,
                                    "amount": amt,
                                    "hold_to_settlement": True,
                                    "reason": f"B7.3_AE_C10_ret={retrace60:.2f}_ask={float(ask):.2f}_s={amt:.2f}",
                                    "metadata": {"regime": "AE", "core": "C1.0_resume", "retrace60": round(retrace60, 3), "edge": round(edge, 4), "f_star": round(f_star, 4), "bjt_hour": hour},
                                }
    return None


def _decide_night(context, p, hour):
    """Verbatim B7.2 Night 4-core (v13+VR120 + C2.0 + D5.2_box + Q1_V2, with should_exit protection)."""
    el = float(context["elapsed"])
    rem = float(context["remaining"])
    ref = float(context["reference"])
    target = float(context["target"])
    pv = context["price"]
    sp = context.get("spot")
    book = context.get("book")
    fees = context["fees"]
    if rem <= 54.0 or not (145.0 <= el <= 245.0):
        return None

    # Night Core 1: v13 + VR120 resonance boost (180~185s)
    if 180.0 <= el <= 185.0:
        scr = _KS.screen_v13(context, dict(p, max_screen_sigma=None), state_prefix="v13_nt")
        if scr is not None:
            dist = ref - target
            if dist != 0.0:
                side = "up" if dist > 0.0 else "down"
                direction = 1.0 if side == "up" else -1.0
                slope_60 = pv.slope(60)
                if _KS.finite(slope_60) and float(slope_60) * direction < 0.0:
                    context["state"]["round"]["v13_nt_blocked"] = True
                else:
                    ask = context.get(side + "_ask")
                    bid = context.get(side + "_bid")
                    if _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0 and 0.48 <= float(ask) <= 0.80 and float(ask) - float(bid) <= 0.04 + 1e-9:
                        d3 = scr["crossings"][2]
                        alpha = 0.29 if d3 == 0 else 0.20
                        vr120 = _variance_ratio(pv, 120)
                        if vr120 is not None and vr120 >= 1.15:
                            alpha = min(0.32, alpha + 0.03)
                        sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.10)
                        if sized is not None:
                            amt, be_p, edge, eff_alpha = sized
                            return {
                                "side": side,
                                "amount": amt,
                                "hold_to_settlement": False,
                                "reason": f"B7.3_NT_v13_ask={float(ask):.2f}_s={amt:.2f}",
                                "metadata": {"regime": "NT", "core": "v13", "edge": round(edge, 4), "f_star": round(eff_alpha, 4), "bjt_hour": hour},
                            }

    # Night Core 2: C2.0 golden pullback (145~188s)
    if 145.0 <= el <= 188.0 and sp is not None and sp.has_continuous(120):
        fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
        if _KS.finite(fair_sp):
            d_ref = ref - target
            d_sp = float(fair_sp) - target
            if d_ref * d_sp > 0.0:
                side = "up" if d_ref > 0.0 else "down"
                direction = 1.0 if side == "up" else -1.0
                ask = context.get(side + "_ask")
                bid = context.get(side + "_bid")
                if _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0:
                    res_c20 = _eval_c20_pullback(context, p, pv, sp, book, fees, ref, target, rem, d_ref, d_sp, side, direction, ask, bid, "B7.3_NT", hour)
                    if res_c20 is not None:
                        return res_c20

    # Night Core 3: D5.2 time-weighted box breakout (155~205s)
    if 155.0 <= el <= 205.0:
        res_box = _eval_d52_box(context, p, pv, sp, ref, target, "B7.3_NT", hour)
        if res_box is not None:
            return res_box

    # Night Core 4: Q1_V2 implied deviation (180~245s)
    if 180.0 <= el <= 245.0:
        ua = context.get("up_ask")
        ub = context.get("up_bid")
        if _KS.finite(ua) and _KS.finite(ub) and 0.0 < float(ub) <= float(ua) < 1.0 and float(ua) - float(ub) <= 0.02 + 1e-9:
            mid_up = 0.5 * (float(ua) + float(ub))
            if 0.04 < mid_up < 0.96:
                sig = pv.realized_volatility(window_seconds=180, min_samples=20)
                if _KS.finite(sig) and 0.15 <= float(sig) <= 9.0:
                    z_chain = (ref - target) / (float(sig) * math.sqrt(rem))
                    z_opt = _NORM_INV(mid_up)
                    z_diff = z_opt - z_chain
                    if abs(z_diff) >= 0.80:
                        side = "up" if z_diff > 0.0 else "down"
                        direction = 1.0 if side == "up" else -1.0
                        spot_ok = True
                        if sp is not None and sp.has_continuous(60):
                            fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
                            if _KS.finite(fair_sp):
                                sp_chg3 = sp.change(3)
                                if _KS.finite(sp_chg3) and float(sp_chg3) * direction < -3.0:
                                    spot_ok = False
                        if spot_ok:
                            ask = context.get(side + "_ask")
                            bid = context.get(side + "_bid")
                            if _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0 and 0.55 <= float(ask) <= 0.80 and float(ask) - float(bid) <= 0.02 + 1e-9:
                                alpha = min(0.32, 0.20 + 0.16 * max(0.0, abs(z_diff) - 0.80))
                                sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.15)
                                if sized is not None:
                                    amt, be_p, edge, eff_alpha = sized
                                    return {
                                        "side": side,
                                        "amount": amt,
                                        "hold_to_settlement": False,
                                        "reason": f"B7.3_NT_Q1_zd={z_diff:+.2f}_ask={float(ask):.2f}_s={amt:.2f}",
                                        "metadata": {"regime": "NT", "core": "Q1_V2", "z_diff": round(z_diff, 4), "edge": round(edge, 4), "f_star": round(eff_alpha, 4), "bjt_hour": hour},
                                    }
    return None


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    hour = _KS.bjt_hour(context)
    if hour is None:
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    pv = context.get("price")
    fees = context.get("fees")
    if pv is None or fees is None or not all(_KS.finite(v) for v in (el, rem, ref, target)):
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None
    if 8 <= hour < 21:
        return _decide_ae(context, p, hour)
    return _decide_night(context, p, hour)


def should_exit(context):
    """Confirmed reversal collapse stop inherited from B6.6 (applies to Night regime)."""
    p = context["params"]
    position = context.get("position") or {}
    side = position.get("side")
    distance = context.get("distance")
    if not _KS.finite(distance):
        return None
    direction = 1 if side == "up" else -1 if side == "down" else 0
    if not direction:
        return None
    state = context["state"]["round"]
    if float(distance) * direction > 0.0:
        state.pop("cross_armed_ms", None)
        return None
    pv = context.get("price")
    if pv is None:
        return None
    now_ms = pv.now_ms
    armed_ms = state.setdefault("cross_armed_ms", now_ms)
    if (now_ms - armed_ms) / 1000.0 < float(p.get("cross_confirm_seconds", 3.0)):
        return None
    impulse_5 = pv.change(5)
    slope_15 = pv.slope(15)
    continuing = (
        (_KS.finite(impulse_5) and float(impulse_5) * direction < 0.0)
        or (_KS.finite(slope_15) and float(slope_15) * direction < 0.0)
    )
    chosen_bid = context.get(side + "_bid")
    if continuing and _KS.finite(chosen_bid) and float(chosen_bid) <= float(p.get("cross_exit_max_bid", 0.15)):
        return "cross_and_market_collapse_stop"
    return None
