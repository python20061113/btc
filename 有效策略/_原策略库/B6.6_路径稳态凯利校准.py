# -*- coding: utf-8 -*-
"""B6.6_路径稳态凯利校准

核心逻辑（全天候 v13 稳态 + 统一 0.25x 凯利）：
1. 前 150 秒执行 v13 路径稳态筛选（d1<=3, d2<=2, d3<=1, 贴线<=30s, sigma<=6.5），剔除双边锯齿与极高波插针；
2. 入场窗口 180~186s，要求 60s 斜率与当前偏移同向，买价锁定热门区间 [0.48, 0.80]；
3. 保留跨线反转塌陷风控止损，并采用按失败率比例校准的 0.25x 凯利（锚定 40U，消除高价反加仓）1.5~3.0U 下注。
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
    "name": "B6.6_路径稳态凯利校准",
    "series": "B",
    "version": "6.6",
    "category": "趋势/路径",
    "source_family": "B6.1_v14",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.15,
    "entry_start": 180,
    "entry_end": 186,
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
    "screen_seconds": 150,
    "max_danger_1": 3,
    "max_danger_2": 2,
    "max_danger_3": 1,
    "max_near_duration": 30.0,
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    "max_screen_sigma": 6.5,
    "cross_confirm_seconds": 3.0,
    "cross_exit_max_bid": 0.15,
    "family_principle": "路径稳定与趋势延续",
    "engine_revision": "全天候v13热门校准[0.48,0.80] + 反转塌陷止损 + 比例0.25x凯利(1.5-3.0U, 锚定40U)",
}


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", True):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    target = context.get("target")
    ref = context.get("reference")
    pv = context.get("price")
    fees = context.get("fees")
    if pv is None or fees is None or not all(_KS.finite(v) for v in (el, rem, target, ref)):
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None

    scr = _KS.screen_v13(context, p, state_prefix="v13")
    if scr is None:
        return None

    distance = float(ref) - float(target)
    if distance == 0.0:
        return None
    side = "up" if distance > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0):
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    slope_60 = pv.slope(60)
    if not _KS.finite(slope_60) or float(slope_60) * direction < 0.0:
        context["state"]["round"]["v13_blocked"] = True
        return None

    d3 = scr["crossings"][2]
    alpha = 0.26 if (d3 == 0 and scr["near_duration"] <= 15.0) else (0.22 if d3 == 0 else 0.16)

    sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=p["depth_multiplier"])
    if sized is None:
        return None
    amt, be_p, edge, eff_alpha = sized
    p_win = min(0.95, be_p + eff_alpha * (1.0 - be_p))

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": False,
        "reason": f"B6.6_v13_ask={ask:.2f}_s={amt:.2f}",
        "metadata": {
            "sigma": round(scr["sigma"], 3),
            "crossings": list(scr["crossings"]),
            "near_duration": round(scr["near_duration"], 3),
            "slope_60": round(float(slope_60), 5),
            "p_win": round(p_win, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "f_star": round(eff_alpha, 4),
        },
    }


def should_exit(context):
    """Exit only after a target-line crossing is confirmed as a real reversal collapse."""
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
    if distance * direction > 0.0:
        state.pop("cross_armed_ms", None)
        return None

    pv = context.get("price")
    if pv is None:
        return None
    now_ms = pv.now_ms
    armed_ms = state.setdefault("cross_armed_ms", now_ms)
    if (now_ms - armed_ms) / 1000.0 < float(p["cross_confirm_seconds"]):
        return None

    impulse_5 = pv.change(5)
    slope_15 = pv.slope(15)
    continuing = (
        (_KS.finite(impulse_5) and float(impulse_5) * direction < 0.0)
        or (_KS.finite(slope_15) and float(slope_15) * direction < 0.0)
    )
    chosen_bid = context.get(side + "_bid")
    if continuing and _KS.finite(chosen_bid) and float(chosen_bid) <= float(p["cross_exit_max_bid"]):
        return "cross_and_market_collapse_stop"
    return None
