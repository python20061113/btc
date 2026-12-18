# -*- coding: utf-8 -*-
"""G2.0_折价翻转极稳旗舰

核心逻辑（G1.0 亚欧去噪折价 + 夜盘翻转双核的基础上，叠加全天 0.80~0.88 高胜率冷静折价第三核）：
1. 亚欧盘（08:00–21:00 BJT，180~248s）：G1.0 的 H3 升级折价核（ask ∈ [0.58, 0.80]）；
2. 夜盘（21:00–08:00 BJT，120~245s）：E1.0 的现货领先 V 型翻转 + 三连胜跨线反转；
3. 全天第三核（HighFav_80_88，170~248s，ask ∈ [0.80, 0.88]，完全位于 B5.0 上限 0.80 之外）：
   低波单边零跨线（c60 == 0, VR <= 1.55, spread <= 0.015, OFI10 >= 0），t4 物理模型要求 z >= 1.45(亚欧)/1.60(夜盘) 且 Edge >= 2.5%，真实 0.25x 凯利；
4. 全程统一 0.25x 凯利（1.5~3.0U，锚定 40U）并持有到期。
"""
import importlib.util
import math
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_E1_PATH = Path(__file__).resolve().with_name("E1.0_夜盘翻转衰竭旗舰.py")
_E1_SPEC = importlib.util.spec_from_file_location("_btc_e10_g2_ref", str(_E1_PATH))
_E1 = importlib.util.module_from_spec(_E1_SPEC)
_E1_SPEC.loader.exec_module(_E1)

_G1_PATH = Path(__file__).resolve().with_name("G1.0_折价翻转双体制旗舰.py")
_G1_SPEC = importlib.util.spec_from_file_location("_btc_g10_ref", str(_G1_PATH))
_G1 = importlib.util.module_from_spec(_G1_SPEC)
_G1_SPEC.loader.exec_module(_G1)

ENABLED = True

STRATEGY = {
    "name": "G2.0_折价翻转极稳旗舰",
    "series": "G",
    "version": "2.0",
    "category": "折价/翻转",
    "source_family": "DualRegime_H3_58_E10NT_HighFav",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.25,
    "entry_start": 120,
    "entry_end": 248,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "history_lookback_seconds": 2400,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.30,
    "max_entry_ask": 0.88,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "min_discount": 0.055,
    "min_edge": 0.030,
    "max_vol_ratio": 2.0,
    "family_principle": "G1.0去噪折价翻转双核 + 0.80~0.88高胜率冷静折价第三核",
    "engine_revision": "G1.0双核 + HighFav(170-248s, ask 0.80-0.88, spread<=0.015, VR<=1.55, t4_edge>=2.5%)，0.25x凯利",
}


def eval_high_fav(context, p, hour, tag_prefix="G2.0"):
    el = float(context["elapsed"])
    rem = float(context["remaining"])
    if rem <= 50.0 or not (170.0 <= el <= 248.0):
        return None
    ref = float(context["reference"])
    target = float(context["target"])
    pv = context["price"]
    sp = context.get("spot")
    book = context.get("book")
    fees = context["fees"]
    if sp is None or not sp.has_continuous(60) or not pv.has_continuous(180):
        return None

    fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair_sp):
        return None
    d_ref = ref - target
    d_sp = float(fair_sp) - target
    if d_ref * d_sp <= 0.0:
        return None
    side = "up" if d_ref > 0.0 else "down"
    sgn = 1.0 if side == "up" else -1.0

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if (
        not _KS.finite(ask) or not _KS.finite(bid)
        or not (0.0 < float(bid) <= float(ask) < 1.0)
        or not (0.80 <= float(ask) <= 0.88)
        or float(ask) - float(bid) > 0.015 + 1e-9
    ):
        return None

    sp3 = sp.change(3)
    if not _KS.finite(sp3) or float(sp3) * sgn < 0.0:
        return None

    vr = _KS.vol_ratio(pv, 15, 180)
    if not _KS.finite(vr) or float(vr) > 1.55:
        return None
    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv15 = pv.realized_volatility(window_seconds=15, min_samples=5)
    if not _KS.finite(rv180) or not _KS.finite(rv15):
        return None
    sigma = max(float(rv180), float(rv15))
    if sigma <= 0.10:
        return None

    z = min(abs(d_ref), abs(d_sp)) / (sigma * math.sqrt(rem))
    z_min = 1.45 if (8 <= hour < 21) else 1.60
    if z < z_min:
        return None
    p_t4 = _KS.t4_cdf(z * _KS.SCALE_T4)
    be = fees.break_even_probability(float(ask))
    if not _KS.finite(be) or (p_t4 - float(be)) < 0.025:
        return None
    if _E1._count_crossings_60(pv, ref, target) > 0:
        return None
    if book is not None:
        ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
        if _KS.finite(ofi10) and float(ofi10) < 0.0:
            return None

    sized = _KS.kelly_stake(context, side, ask, p_t4, params=p, depth_multiplier=1.20, require_positive_edge=True)
    if sized is not None:
        amt, be_p, edge, f_star = sized
        return {
            "side": side,
            "amount": amt,
            "hold_to_settlement": True,
            "reason": f"{tag_prefix}_HF_z={z:.2f}_a={float(ask):.2f}_s={amt:.2f}",
            "metadata": {"core": "G2_HighFav", "z": round(z, 3), "edge": round(edge, 4), "bjt_hour": hour},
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
        plan = _G1.eval_ae_h3_58(context, p, hour, tag_prefix="G2.0")
    else:
        plan = _E1.eval_night_cores(context, p, hour, tag_prefix="G2.0")
    if plan is not None:
        return plan
    return eval_high_fav(context, p, hour, tag_prefix="G2.0")
