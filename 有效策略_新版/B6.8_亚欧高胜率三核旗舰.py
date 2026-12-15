# -*- coding: utf-8 -*-
"""B6.8_亚欧高胜率三核旗舰

核心逻辑（三引擎互补融合，仅亚欧盘 08:00-21:00 + 零尾盘毒流 + 统一 0.25x 凯利）：
聚合第二轮实测中 ROI 最高、且各自正交的三个亚欧核心引擎（互不重合，先触发先得）：
1. 核心一（B1.2 亚欧路径稳态，180~188s，ask ∈ [0.48, 0.78]）：前 150s v13 稳态 + 去偏现货 + 60s 斜率 + 波比 <= 2.0，比例凯利下注；
2. 核心二（A3.1 亚欧双源定价校准，185~248s，ask ∈ [0.55, 0.78]）：双源保守 z >= 1.10 + OFI_10 >= -0.15 + Edge >= 3.5%；
3. 核心三（C1.0 单边回撤二次确认，150~248s，ask ∈ [0.54, 0.80]）：120s 零跨线回撤 >= 0.25 sigma 后现货 5s 拐头恢复；
全部核心统一截止 <= 248s、ask <= 0.80，按 0.25x 分数凯利（锚定 40U）1.5~3.0U 下注并持有到期。
"""
import importlib.util
import math
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

ENABLED = True

STRATEGY = {
    "name": "B6.8_亚欧高胜率三核旗舰",
    "series": "B",
    "version": "6.8",
    "category": "趋势/路径",
    "source_family": "AE_B12_A31_C10_Trio",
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
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    # v13 settings
    "screen_seconds": 150,
    "max_danger_1": 3,
    "max_danger_2": 2,
    "max_danger_3": 1,
    "max_near_duration": 30.0,
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    "max_screen_sigma": 6.5,
    "family_principle": "亚欧高胜率三核互补融合",
    "engine_revision": "亚欧(08-21) B1.2稳态 + A3.1双源校准 + C1.0回撤确认，截止248s并用0.25x凯利(1.5-3.0U, 锚定40U)",
}


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    hour = _KS.bjt_hour(context)
    if hour is None or not (8 <= hour < 21):
        return None

    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_KS.finite(v) for v in (el, rem, ref, target)) or rem <= 50.0:
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None

    pv = context.get("price")
    sp = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if pv is None or sp is None or fees is None:
        return None
    if not sp.has_continuous(120) or not _KS.finite(sp.at(0, max_age_seconds=3)):
        return None

    fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair_sp):
        return None
    d_ref = float(ref) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref * d_sp <= 0.0:
        return None
    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0):
        return None

    # Core 1: B1.2 v13 亚欧路径稳态 (180~188s, ask ∈ [0.48, 0.78])
    if 180.0 <= el <= 188.0 and sp.has_continuous(180) and 0.48 <= float(ask) <= 0.78 and float(ask) - float(bid) <= 0.03 + 1e-9:
        scr = _KS.screen_v13(context, p, state_prefix="v13")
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
                        "reason": f"B6.8_C1_v13_ask={ask:.2f}_s={amt:.2f}",
                        "metadata": {"core": "B1.2_v13", "edge": round(edge, 4), "f_star": round(eff_alpha, 4), "bjt_hour": hour},
                    }

    # Core 2: A3.1 双源防毒流 t4 定价校准 (185~248s, ask ∈ [0.55, 0.78])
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
                    z = min(abs(d_ref), abs(d_sp)) / (sigma * math.sqrt(float(rem)))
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
                                    "reason": f"B6.8_C2_A31_z={z:.2f}_ask={ask:.2f}_s={amt:.2f}",
                                    "metadata": {"core": "A3.1_t4", "z": round(z, 3), "edge": round(edge, 4), "f_star": round(f_star, 4), "bjt_hour": hour},
                                }

    # Core 3: C1.0 单边回撤二次确认 (150~248s, ask ∈ [0.54, 0.80])
    if 150.0 <= el <= 248.0 and book is not None and pv.has_continuous(180) and 0.54 <= float(ask) <= 0.80 and float(ask) - float(bid) <= 0.025 + 1e-9:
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
                    if _KS.finite(sp5) and float(sp5) * direction > 0.0 and (not _KS.finite(ofi10) or float(ofi10) >= 0.0):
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
                                    "reason": f"B6.8_C3_C10_ret={retrace60:.2f}_ask={ask:.2f}_s={amt:.2f}",
                                    "metadata": {"core": "C1.0_resume", "retrace60": round(retrace60, 3), "edge": round(edge, 4), "f_star": round(f_star, 4), "bjt_hour": hour},
                                }
    return None
