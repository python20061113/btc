# -*- coding: utf-8 -*-
"""B5.0_全天候双体制旗舰

核心逻辑（24小时体制自适应：亚欧用 B6.8 三核，欧美夜盘用 B3.0 三核 + 统一 0.25x 凯利）：
1. 亚欧稳态扩散时段 (08:00-21:00 BJT)：运行 B6.8 亚欧高胜率三核（B1.2_v13 稳态 + A3.1 双源 t4 校准 + C1.0 回撤恢复，<=248s）；
2. 欧美高波夜盘时段 (21:00-08:00 BJT)：自动切换 B3.0 夜盘高胜率三核（v13 放宽波动上限 + C1.0 150-188s 黄金窗 + Q1_V2 180-245s 隐含偏离，<=245s）；
3. 全天统一采用 0.25x 分数凯利（锚定 40U）1.5~3.0U 下注并持有到期。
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
    "name": "B5.0_全天候双体制旗舰",
    "series": "B",
    "version": "5.0",
    "category": "趋势/路径",
    "source_family": "AllDay_DualRegime_B68_B30",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.2,
    "entry_start": 150,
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
    "family_principle": "亚欧稳态扩散与欧美夜盘跳跃折价的24小时双体制自适应融合",
    "engine_revision": "08-21 BJT运行B6.8三核 + 21-08 BJT切换B3.0三核，统一0.25x凯利(1.5-3.0U, 锚定40U)",
}


def _decide_ae(context, p, hour):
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
    sc = _KS.price_scale(target)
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
                and _KS.t4_fair_floor_ok(context, side, ask, floor_edge=-0.03, high_ask_floor=-0.01)
            ):
                d3 = scr["crossings"][2]
                alpha = 0.28 if (d3 == 0 and abs(d_ref) >= 15.0 * sc) else (0.24 if d3 == 0 else 0.18)
                sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.15)
                if sized is not None:
                    amt, be_p, edge, eff_alpha = sized
                    return {
                        "side": side,
                        "amount": amt,
                        "hold_to_settlement": True,
                        "reason": f"B5.0_AE_v13_ask={float(ask):.2f}_s={amt:.2f}",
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
                if 0.12 * sc <= sigma <= 5.50 * sc:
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
                                    "reason": f"B5.0_AE_A31_z={z:.2f}_ask={float(ask):.2f}_s={amt:.2f}",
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
                                    "reason": f"B5.0_AE_C10_ret={retrace60:.2f}_ask={float(ask):.2f}_s={amt:.2f}",
                                    "metadata": {"regime": "AE", "core": "C1.0_resume", "retrace60": round(retrace60, 3), "edge": round(edge, 4), "f_star": round(f_star, 4), "bjt_hour": hour},
                                }
    return None


def _decide_night(context, p, hour):
    el = float(context["elapsed"])
    rem = float(context["remaining"])
    ref = float(context["reference"])
    target = float(context["target"])
    pv = context["price"]
    sp = context.get("spot")
    book = context.get("book")
    fees = context["fees"]

    if rem <= 54.0 or not (150.0 <= el <= 245.0):
        return None

    # Night Core 1: v13 (180~185s, ask ∈ [0.48, 0.80], spread <= 0.04)
    sc = _KS.price_scale(target)
    if 180.0 <= el <= 185.0:
        # P1-7 修复：设宏观插针波动上限 (11.0 * sc) + 不因单帧瞬时负斜率永久锁死整窗 + 去偏现货同侧校验
        p_nt = dict(p, max_screen_sigma=11.0)
        scr = _KS.screen_v13(context, p_nt, state_prefix="v13_nt")
        if scr is not None:
            dist = ref - target
            if dist != 0.0:
                side = "up" if dist > 0.0 else "down"
                direction = 1.0 if side == "up" else -1.0
                slope_60 = pv.slope(60)
                spot_ok = False
                if sp is not None and sp.has_continuous(60):
                    fair_sp_nt = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
                    sp_chg3_nt = sp.change(3)
                    if (
                        _KS.finite(fair_sp_nt)
                        and (float(fair_sp_nt) - target) * direction > 0.0
                        and (not _KS.finite(sp_chg3_nt) or float(sp_chg3_nt) * direction >= -4.0 * sc)
                    ):
                        spot_ok = True
                if spot_ok and not (_KS.finite(slope_60) and float(slope_60) * direction < 0.0):
                    ask = context.get(side + "_ask")
                    bid = context.get(side + "_bid")
                    if (
                        _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0
                        and 0.48 <= float(ask) <= 0.80
                        and float(ask) - float(bid) <= 0.04 + 1e-9
                        and _KS.t4_fair_floor_ok(context, side, ask, floor_edge=-0.03, high_ask_floor=-0.01)
                    ):
                        d3 = scr["crossings"][2]
                        alpha = 0.29 if d3 == 0 else 0.20
                        sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.10)
                        if sized is not None:
                            amt, be_p, edge, eff_alpha = sized
                            return {
                                "side": side,
                                "amount": amt,
                                "hold_to_settlement": True,
                                "reason": f"B5.0_NT_v13_ask={float(ask):.2f}_s={amt:.2f}",
                                "metadata": {"regime": "NT", "core": "v13", "edge": round(edge, 4), "f_star": round(eff_alpha, 4), "bjt_hour": hour},
                            }

    # Night Core 2: C1.0 黄金窗 (150~188s, ask ∈ [0.54, 0.80], spread <= 0.025)
    if (
        150.0 <= el <= 188.0
        and sp is not None and book is not None
        and pv.has_continuous(180) and sp.has_continuous(120)
    ):
        fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
        if _KS.finite(fair_sp):
            d_ref = ref - target
            d_sp = float(fair_sp) - target
            if d_ref * d_sp > 0.0:
                side = "up" if d_ref > 0.0 else "down"
                direction = 1.0 if side == "up" else -1.0
                ask = context.get(side + "_ask")
                bid = context.get(side + "_bid")
                if (
                    _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0
                    and 0.54 <= float(ask) <= 0.80
                    and float(ask) - float(bid) <= 0.025 + 1e-9
                ):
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
                                                "reason": f"B5.0_NT_C10_ret={retrace60:.2f}_ask={float(ask):.2f}_s={amt:.2f}",
                                                "metadata": {"regime": "NT", "core": "C1.0_resume", "retrace60": round(retrace60, 3), "edge": round(edge, 4), "f_star": round(f_star, 4), "bjt_hour": hour},
                                            }

    # Night Core 3: Q1_V2 (180~245s, ask ∈ [0.55, 0.80], spread <= 0.02)
    if 180.0 <= el <= 245.0:
        ua = context.get("up_ask")
        ub = context.get("up_bid")
        if _KS.finite(ua) and _KS.finite(ub) and 0.0 < float(ub) <= float(ua) < 1.0 and float(ua) - float(ub) <= 0.02 + 1e-9:
            mid_up = 0.5 * (float(ua) + float(ub))
            if 0.04 < mid_up < 0.96:
                sig = pv.realized_volatility(window_seconds=180, min_samples=20)
                if _KS.finite(sig) and 0.15 * sc <= float(sig) <= 9.0 * sc:
                    z_chain = (ref - target) / (float(sig) * math.sqrt(rem))
                    z_opt = _NORM_INV(mid_up)
                    z_diff = z_opt - z_chain
                    if abs(z_diff) >= 0.80:
                        side = "up" if z_diff > 0.0 else "down"
                        direction = 1.0 if side == "up" else -1.0
                        # P1-4 修复：现货断流 fail-closed，且真正用 fair_sp 校验现货未显著背离信号方向
                        spot_ok = False
                        if sp is not None and sp.has_continuous(60):
                            fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
                            if _KS.finite(fair_sp):
                                sp_chg3 = sp.change(3)
                                div_ok = (float(fair_sp) - ref) * direction >= -6.0 * sc
                                chg_ok = (not _KS.finite(sp_chg3)) or (float(sp_chg3) * direction >= -3.0 * sc)
                                if div_ok and chg_ok:
                                    spot_ok = True
                        if spot_ok:
                            ask = context.get(side + "_ask")
                            bid = context.get(side + "_bid")
                            if (
                                _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0
                                and 0.55 <= float(ask) <= 0.80
                                and float(ask) - float(bid) <= 0.02 + 1e-9
                            ):
                                alpha = min(0.32, 0.20 + 0.16 * max(0.0, abs(z_diff) - 0.80))
                                sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.15)
                                if sized is not None:
                                    amt, be_p, edge, eff_alpha = sized
                                    return {
                                        "side": side,
                                        "amount": amt,
                                        "hold_to_settlement": True,
                                        "reason": f"B5.0_NT_Q1_zd={z_diff:+.2f}_ask={float(ask):.2f}_s={amt:.2f}",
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
