# -*- coding: utf-8 -*-
"""B3.0_欧美夜盘趋势三核旗舰

核心逻辑（欧美夜盘 21:00-08:00 BJT 专属三核融合，与 B6.8 亚欧旗舰 0% 重叠）：
1. 核心一（v13 路径稳态，180~185s，ask ∈ [0.48, 0.80]，价差 <= 0.04）：
   前 150s 路径低抖动过滤 + 60s 斜率不逆行，剔除 <0.48 盲区，采用比例 0.25x 凯利下注；
2. 核心二（C1.0 单边回撤黄金窗，150~188s，ask ∈ [0.54, 0.80]，价差 <= 0.025）：
   捕捉中段强势单边回撤 >= 0.25 sigma 后现货 5s 拐头与正 OFI 的夜盘高胜率恢复；
3. 核心三（Q1_V2 期权隐含偏离，180~245s，ask ∈ [0.55, 0.80]，价差 <= 0.02）：
   |z_opt - z_chain| >= 0.80 + 现货 3s 防滞后护栏 + 比例 0.25x 凯利；
全核心硬截止 <= 245s、统一 0.25x 分数凯利（锚定 40U）1.5~3.0U 下注并持有到期。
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
    "name": "B3.0_欧美夜盘趋势三核旗舰",
    "series": "B",
    "version": "3.0",
    "category": "趋势/路径",
    "source_family": "US_Night_C10_v13_Q1V2",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.15,
    "entry_start": 150,
    "entry_end": 245,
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
    # v13 parameters
    "screen_seconds": 150,
    "max_danger_1": 3,
    "max_danger_2": 2,
    "max_danger_3": 1,
    "max_near_duration": 30.0,
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    "max_screen_sigma": None,
    "family_principle": "欧美夜盘高波动时段的路径稳态、回撤二次确认与隐含偏离三核互补",
    "engine_revision": "仅欧美夜盘(21-08 BJT) v13(180-185) + C1.0(150-188) + Q1_V2(180-245)，统一0.25x凯利",
}


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    hour = _KS.bjt_hour(context)
    if hour is None or not (hour < 8 or hour >= 21):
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
    if not (p["entry_start"] <= el <= p["entry_end"]) or float(rem) <= 54.0:
        return None

    sp = context.get("spot")
    book = context.get("book")

    # Core 1: v13 路径稳态 (180~185s, ask ∈ [0.48, 0.80], spread <= 0.04)
    if 180.0 <= float(el) <= 185.0:
        scr = _KS.screen_v13(context, p, state_prefix="v13")
        if scr is not None:
            dist = float(ref) - float(target)
            if dist != 0.0:
                side = "up" if dist > 0.0 else "down"
                direction = 1.0 if side == "up" else -1.0
                slope_60 = pv.slope(60)
                if _KS.finite(slope_60) and float(slope_60) * direction < 0.0:
                    context["state"]["round"]["v13_blocked"] = True
                else:
                    ask = context.get(side + "_ask")
                    bid = context.get(side + "_bid")
                    if (
                        _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0
                        and 0.48 <= float(ask) <= 0.80
                        and float(ask) - float(bid) <= 0.04 + 1e-9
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
                                "reason": f"B3.0_C1_v13_ask={float(ask):.2f}_s={amt:.2f}",
                                "metadata": {
                                    "core": "v13",
                                    "be_prob": round(be_p, 4),
                                    "edge": round(edge, 4),
                                    "f_star": round(eff_alpha, 4),
                                    "bjt_hour": hour,
                                },
                            }

    # Core 2: C1.0 单边回撤黄金窗 (150~188s, ask ∈ [0.54, 0.80], spread <= 0.025)
    if (
        150.0 <= float(el) <= 188.0
        and sp is not None and book is not None
        and pv.has_continuous(180) and sp.has_continuous(120)
    ):
        fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
        if _KS.finite(fair_sp):
            d_ref = float(ref) - float(target)
            d_sp = float(fair_sp) - float(target)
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
                    vals120 = [float(ref)] + [pv.at(i, max_age_seconds=4) for i in range(5, 121, 5)]
                    if all(_KS.finite(v) for v in vals120):
                        signed120 = [direction * (float(v) - float(target)) for v in vals120]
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
                                if (
                                    _KS.finite(sp5) and float(sp5) * direction > 0.0
                                    and (not _KS.finite(ofi10) or float(ofi10) >= 0.0)
                                ):
                                    cons_dist = min(abs(d_ref), abs(d_sp))
                                    p_t4 = _KS.t4_cdf(cons_dist / (vol120 * math.sqrt(float(rem))) * _KS.SCALE_T4)
                                    be = fees.break_even_probability(float(ask))
                                    if _KS.finite(be) and (p_t4 - float(be)) >= 0.015:
                                        sized = _KS.kelly_stake(context, side, ask, p_t4, params=p, depth_multiplier=1.3, require_positive_edge=True)
                                        if sized is not None:
                                            amt, be_p, edge, f_star = sized
                                            return {
                                                "side": side,
                                                "amount": amt,
                                                "hold_to_settlement": True,
                                                "reason": f"B3.0_C2_C10_ret={retrace60:.2f}_ask={float(ask):.2f}_s={amt:.2f}",
                                                "metadata": {
                                                    "core": "C1.0_resume",
                                                    "retrace60": round(retrace60, 3),
                                                    "be_prob": round(be_p, 4),
                                                    "edge": round(edge, 4),
                                                    "f_star": round(f_star, 4),
                                                    "bjt_hour": hour,
                                                },
                                            }

    # Core 3: Q1_V2 期权隐含偏离 (180~245s, ask ∈ [0.55, 0.80], spread <= 0.02)
    if 180.0 <= float(el) <= 245.0:
        ua = context.get("up_ask")
        ub = context.get("up_bid")
        if _KS.finite(ua) and _KS.finite(ub) and 0.0 < float(ub) <= float(ua) < 1.0 and float(ua) - float(ub) <= 0.02 + 1e-9:
            mid_up = 0.5 * (float(ua) + float(ub))
            if 0.04 < mid_up < 0.96:
                sig = pv.realized_volatility(window_seconds=180, min_samples=20)
                if _KS.finite(sig) and 0.15 <= float(sig) <= 9.0:
                    z_chain = (float(ref) - float(target)) / (float(sig) * math.sqrt(float(rem)))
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
                                        "reason": f"B3.0_C3_Q1_zd={z_diff:+.2f}_ask={float(ask):.2f}_s={amt:.2f}",
                                        "metadata": {
                                            "core": "Q1_V2",
                                            "z_diff": round(z_diff, 4),
                                            "be_prob": round(be_p, 4),
                                            "edge": round(edge, 4),
                                            "f_star": round(eff_alpha, 4),
                                            "bjt_hour": hour,
                                        },
                                    }
    return None
