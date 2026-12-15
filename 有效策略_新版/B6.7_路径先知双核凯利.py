# -*- coding: utf-8 -*-
"""B6.7_路径先知双核凯利

核心逻辑（还原 旧1.0_Q4 原汁双核高收益 + 去 >245s 尾盘毒流 + 比例 0.25x 凯利）：
1. 核心一（v13 稳态，180~185s，ask ∈ [0.25, 0.80]，价差 <= 0.04，放开波动率误杀，深度倍率 1.05）：
   完整保留 旧1.0_Q4 前 150 秒路径稳态筛选 + 60s 斜率同向，采用比例凯利避免 0.78U 反加仓；
2. 核心二（Q1_V2 隐含偏离，120~245s，ask ∈ [0.55, 0.80]，价差 <= 0.02）：
   完整保留 旧1.0_Q4 的 |z_opt - z_chain| >= 0.80 原信号（移除误杀现货过滤），硬砍 >245s 负期望尾盘；
3. 双核统一使用比例 0.25x 分数凯利（锚定 40U）按 1.5~3.0U 下注并持有到期。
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
    "name": "B6.7_路径先知双核凯利",
    "series": "B",
    "version": "6.7",
    "category": "趋势/路径",
    "source_family": "Q4_v13_Q1V2",
    "mode": "momentum",
    "stake": 1.8,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.05,
    "entry_start": 120,
    "entry_end": 245,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.25,
    "max_entry_ask": 0.80,
    "max_spread": 0.04,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    # v13 parameters (faithful to 旧1.0_Q4, without sigma choke)
    "v13_start": 180,
    "v13_end": 185,
    "screen_seconds": 150,
    "max_danger_1": 3,
    "max_danger_2": 2,
    "max_danger_3": 1,
    "max_near_duration": 30.0,
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    "max_screen_sigma": None,
    "v13_ask_min": 0.25,
    "v13_ask_max": 0.80,
    "v13_max_spread": 0.04,
    # Q1_V2 parameters (hard stop 245s)
    "q1_ask_min": 0.55,
    "q1_ask_max": 0.80,
    "q1_max_spread": 0.02,
    "q1_z_diff": 0.80,
    "q1_vol_window": 180,
    "q1_min_sigma": 0.10,
    "q1_max_sigma": 9.0,
    "family_principle": "路径稳态与隐含偏离正交双核",
    "engine_revision": "还原旧1.0_Q4原版v13+Q1信号，硬砍>245s尾盘并用比例0.25x凯利(1.5-3.0U, 锚定40U)",
}


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", True):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    pv = context.get("price")
    fees = context.get("fees")
    if pv is None or fees is None or not all(_KS.finite(x) for x in (el, rem, ref, target)):
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]) or rem <= 54.0:
        return None

    # Core 1: v13 前半程稳态单边 (180~185s)
    if p["v13_start"] <= el <= p["v13_end"]:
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
                        _KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0
                        and p["v13_ask_min"] <= float(ask) <= p["v13_ask_max"]
                        and float(ask) - float(bid) <= p["v13_max_spread"] + 1e-9
                    ):
                        d3 = scr["crossings"][2]
                        alpha = 0.29 if d3 == 0 else 0.20
                        sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=p["depth_multiplier"])
                        if sized is not None:
                            amt, be_p, edge, eff_alpha = sized
                            return {
                                "side": side,
                                "amount": amt,
                                "hold_to_settlement": True,
                                "reason": f"B6.7_v13_ask={ask:.2f}_s={amt:.2f}",
                                "metadata": {
                                    "core": "v13",
                                    "be_prob": round(be_p, 4),
                                    "edge": round(edge, 4),
                                    "f_star": round(eff_alpha, 4),
                                },
                            }

    # Core 2: Q1_V2 期权隐含偏离 (120~245s)
    ua = context.get("up_ask")
    ub = context.get("up_bid")
    if _KS.finite(ua) and _KS.finite(ub) and 0.0 < ub <= ua < 1.0 and float(ua) - float(ub) <= p["q1_max_spread"] + 1e-9:
        mid_up = 0.5 * (float(ua) + float(ub))
        if 0.04 < mid_up < 0.96:
            sig = pv.realized_volatility(window_seconds=int(p["q1_vol_window"]), min_samples=20)
            if _KS.finite(sig) and p["q1_min_sigma"] <= float(sig) <= p["q1_max_sigma"]:
                z_chain = (float(ref) - float(target)) / (float(sig) * math.sqrt(float(rem)))
                z_opt = _NORM_INV(mid_up)
                z_diff = z_opt - z_chain
                if abs(z_diff) >= float(p["q1_z_diff"]):
                    side = "up" if z_diff > 0.0 else "down"
                    ask = context.get(side + "_ask")
                    bid = context.get(side + "_bid")
                    if (
                        _KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0
                        and p["q1_ask_min"] <= float(ask) <= p["q1_ask_max"]
                        and float(ask) - float(bid) <= p["q1_max_spread"] + 1e-9
                    ):
                        alpha = min(0.30, 0.20 + 0.16 * max(0.0, abs(z_diff) - float(p["q1_z_diff"])))
                        sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=p["depth_multiplier"])
                        if sized is not None:
                            amt, be_p, edge, eff_alpha = sized
                            return {
                                "side": side,
                                "amount": amt,
                                "hold_to_settlement": True,
                                "reason": f"B6.7_Q1_zd={z_diff:+.2f}_ask={ask:.2f}_s={amt:.2f}",
                                "metadata": {
                                    "core": "Q1_V2",
                                    "z_diff": round(z_diff, 4),
                                    "be_prob": round(be_p, 4),
                                    "edge": round(edge, 4),
                                    "f_star": round(eff_alpha, 4),
                                },
                            }
    return None
