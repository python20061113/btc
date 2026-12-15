# -*- coding: utf-8 -*-
"""B1.2_亚欧路径稳态凯利

核心逻辑（亚欧盘高夏普路径稳态 + 统一 0.25x 凯利）：
1. 限定北京时间 08:00-21:00 亚欧盘，入场窗 180~188s，前置 v13 稳态筛（d1<=3, d2<=2, d3<=1, sigma<=6.5）；
2. 叠加去偏现货同侧、60s 斜率同向、现货 3s 不反向、短长波比 <= 2.0 四重微结构过滤；
3. 买价锁定 [0.48, 0.78]，按比例 0.25x 凯利（锚定 40U，消除高价反加仓偏差）1.5~3.0U 下注并持有到期。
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
    "name": "B1.2_亚欧路径稳态凯利",
    "series": "B",
    "version": "1.2",
    "category": "趋势/路径",
    "source_family": "B1.0_AE",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.15,
    "entry_start": 180,
    "entry_end": 188,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.48,
    "max_entry_ask": 0.78,
    "max_spread": 0.03,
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
    "max_screen_sigma": 6.5,
    "max_vol_ratio": 2.0,
    "family_principle": "路径稳定与趋势延续",
    "engine_revision": "亚欧盘(08-21)v13稳态+去偏现货+波比<=2.0 + 比例0.25x凯利(1.5-3.0U, 锚定40U)",
}


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", True):
        return None
    hour = _KS.bjt_hour(context)
    if hour is None or not (8 <= hour < 21):
        return None

    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    target = context.get("target")
    ref = context.get("reference")
    if not all(_KS.finite(x) for x in (el, rem, target, ref)):
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None

    pv = context.get("price")
    sp = context.get("spot")
    fees = context.get("fees")
    if pv is None or sp is None or fees is None or not sp.has_continuous(p["continuous_lookback_seconds"]):
        return None

    scr = _KS.screen_v13(context, p, state_prefix="v13")
    if scr is None:
        return None

    fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair_sp):
        return None
    dist_ref = float(ref) - float(target)
    dist_spot = float(fair_sp) - float(target)
    if dist_ref * dist_spot <= 0.0:
        return None

    side = "up" if dist_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    slope_60 = pv.slope(60)
    if not _KS.finite(slope_60) or float(slope_60) * direction <= 0.0:
        return None
    sp_chg3 = sp.change(3)
    if not _KS.finite(sp_chg3) or float(sp_chg3) * direction < 0.0:
        return None
    vr = _KS.vol_ratio(pv, 15, 180)
    if not _KS.finite(vr) or float(vr) > float(p["max_vol_ratio"]):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0):
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    d3 = scr["crossings"][2]
    alpha = 0.28 if (d3 == 0 and abs(dist_ref) >= 15.0) else (0.24 if d3 == 0 else 0.18)

    sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=p["depth_multiplier"])
    if sized is None:
        return None
    amt, be_p, edge, eff_alpha = sized
    p_win = min(0.95, be_p + eff_alpha * (1.0 - be_p))

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": True,
        "reason": f"B1.2_ae_ask={ask:.2f}_s={amt:.2f}",
        "metadata": {
            "sigma": round(scr["sigma"], 3),
            "crossings": list(scr["crossings"]),
            "near_duration": round(scr["near_duration"], 3),
            "vol_ratio": round(float(vr), 3),
            "bjt_hour": hour,
            "p_win": round(p_win, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "f_star": round(eff_alpha, 4),
        },
    }
