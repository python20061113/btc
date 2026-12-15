# -*- coding: utf-8 -*-
"""J1.0_折价高胜率稳态旗舰

核心逻辑（专为低回撤、高胜率、近7天爆发力打造的纯定价错位双核，不含高波动夜盘V型翻转）：
1. 亚欧盘（08:00–21:00 BJT，180~248s，ask ∈ [0.58, 0.80]）：
   复用 G1.0 的 H3 升级去噪 GBM/t4 折价核（剔除 <0.58 硬币噪音陷阱，精准收割 0.58~0.80 稳态折价）；
2. 全天（170~248s，ask ∈ [0.80, 0.88]，完全位于 B5.0 价格上限之外）：
   复用 G2.0 的 HighFav_80_88 高胜率冷静折价核（c60 == 0, VR <= 1.55, spread <= 0.015, OFI10 >= 0）；
3. 全程统一 0.25x 凯利（1.5~3.0U，锚定 40U）并持有到期。
"""
import importlib.util
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_G1_PATH = Path(__file__).resolve().with_name("G1.0_折价翻转双体制旗舰.py")
_G1_SPEC = importlib.util.spec_from_file_location("_btc_g10_j_ref", str(_G1_PATH))
_G1 = importlib.util.module_from_spec(_G1_SPEC)
_G1_SPEC.loader.exec_module(_G1)

_G2_PATH = Path(__file__).resolve().with_name("G2.0_折价翻转极稳旗舰.py")
_G2_SPEC = importlib.util.spec_from_file_location("_btc_g20_j_ref", str(_G2_PATH))
_G2 = importlib.util.module_from_spec(_G2_SPEC)
_G2_SPEC.loader.exec_module(_G2)

ENABLED = True

STRATEGY = {
    "name": "J1.0_折价高胜率稳态旗舰",
    "series": "J",
    "version": "1.0",
    "category": "折价/稳态",
    "source_family": "PureDiscount_H3_58_HighFav_80_88",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.25,
    "entry_start": 170,
    "entry_end": 248,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.58,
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
    "family_principle": "亚欧H3去噪折价(0.58~0.80)与全天冷静高胜率折价(0.80~0.88)的纯定价错位双核",
    "engine_revision": "亚欧H3>=0.58核(180-248s) + 全天HighFav 0.80-0.88核(170-248s)，0.25x凯利",
}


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
        plan = _G1.eval_ae_h3_58(context, p, hour, tag_prefix="J1.0")
        if plan is not None:
            return plan
    return _G2.eval_high_fav(context, p, hour, tag_prefix="J1.0")
