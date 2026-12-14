# -*- coding: utf-8 -*-
"""B6.3_路径稳态先知双核版
借鉴榜单第一“旧1.0_Q4双核高胜率”双核互补架构，使用更稳健的 B6.1 + A2.1 参数重建（控回撤双核 2.0U 版）：
1. 引擎 A（隐含Z偏离先知核，120-270s）：|z_opt - z_chain| >= 0.85，ask ∈ [0.55, 0.82]，低波过滤(sig>=0.30) + 现货防反杀；
2. 引擎 B（严格路径稳态核，180-188s）：继承 B6.1 前 150s 严格跨线与近线时长 + sigma<=6.5 极高波过滤，ask ∈ [0.50, 0.80]；
3. 双引擎正交互补、统一 2.0U 持有到期，降低单核空档与单边回撤。
"""
import math
import statistics

ENABLED = True

_NORM_INV = statistics.NormalDist().inv_cdf

STRATEGY = {
    "name": "B6.3_路径稳态先知双核版",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 120,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.50,
    "max_entry_ask": 0.82,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "screen_seconds": 150,
    "max_danger_1": 3,
    "max_danger_2": 2,
    "max_danger_3": 1,
    "max_near_duration": 30.0,
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    "max_screen_sigma": 6.5,
    "series": "B",
    "category": "趋势/路径",
    "version": "6.3",
    "source_family": "B6_DualCore_6.3",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.015,
    "depth_multiplier": 1.2,
    "family_principle": "路径稳态与盘口先知正交双核",
    "engine_revision": "Q1隐含Z先知(2.0U) + B6.1路径稳态(2.0U) 双核正交互补",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _sample(points):
    sampled = []
    last_stamp = 0
    for stamp, price in points:
        if stamp - last_stamp >= 3000:
            sampled.append((stamp, price))
            last_stamp = stamp
    return sampled


def _strict_path_metrics(points, target, near_band, start_ms):
    crossings = [0, 0, 0]
    last_line_side = 0
    near_duration = 0.0
    previous_elapsed = None
    for stamp, price in _sample(points):
        elapsed = (stamp - start_ms) / 1000.0
        if elapsed > 150:
            break
        index = 0 if elapsed < 60 else 1 if elapsed < 120 else 2
        distance = price - target
        line_side = 1 if distance >= 0 else -1
        if abs(distance) <= near_band and previous_elapsed is not None:
            near_duration += max(0.0, elapsed - previous_elapsed)
        if last_line_side and line_side != last_line_side:
            crossings[index] += 1
        last_line_side = line_side
        previous_elapsed = elapsed
    return tuple(crossings), near_duration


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
    if not (context.get("data_quality") or {}).get("ready", True) or context.get("position"):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    target = context.get("target")
    ref = context.get("reference")
    if not all(_finite(v) for v in (el, rem, target, ref)) or rem < 35.0:
        return None
    if not p["entry_start"] <= el <= p["entry_end"]:
        return None

    pv = context.get("price")
    sp = context.get("spot")
    if pv is None or not pv.has_continuous(180):
        return None

    # Engine A: Q1 Implied-Z Dislocation with low-vol and spot guard
    ua = context.get("up_ask")
    ub = context.get("up_bid")
    if _finite(ua) and _finite(ub) and ua >= ub and (ua - ub) <= 0.02 + 1e-9:
        mid_up = 0.5 * (float(ua) + float(ub))
        if 0.04 < mid_up < 0.96:
            sig = pv.realized_volatility(window_seconds=180, min_samples=20)
            if _finite(sig) and float(sig) >= 0.30:
                z_chain = (float(ref) - float(target)) / (float(sig) * math.sqrt(float(rem)))
                z_diff = _NORM_INV(mid_up) - z_chain
                if abs(z_diff) >= 0.85:
                    side = "up" if z_diff > 0.0 else "down"
                    direction = 1.0 if side == "up" else -1.0
                    sp_ok = True
                    if sp is not None and sp.has_continuous(30):
                        chg3 = sp.change(3)
                        if _finite(chg3) and float(chg3) * direction < -3.0:
                            sp_ok = False
                    if sp_ok:
                        ask = context.get(side + "_ask")
                        bid = context.get(side + "_bid")
                        depth = context.get(side + "_ask_size")
                        if all(_finite(v) for v in (ask, bid, depth)) and 0 < bid <= ask < 1:
                            if 0.55 <= ask <= 0.82 and (ask - bid) <= 0.02 + 1e-9:
                                s_dyn = float(p["min_stake"]) + (float(p["max_stake"]) - float(p["min_stake"])) * min(1.0, max(0.0, (abs(z_diff) - 0.85) / 0.85))
                                amt = _capped_stake(context, p, s_dyn)
                                if amt >= float(p["min_stake"]) and float(depth) * float(ask) >= float(p["depth_multiplier"]) * amt:
                                    return {
                                        "side": side,
                                        "amount": amt,
                                        "hold_to_settlement": True,
                                        "reason": f"B6.3_A_zdiff={z_diff:+.2f}_ask={ask:.2f}",
                                        "metadata": {"engine": "Q1", "z_diff": round(z_diff, 3)},
                                    }

    # Engine B: B6.1 Strict First-150s Steady Path Core (180-188s)
    if 180.0 <= el <= 188.0:
        state = context["state"]["round"]
        if state.get("b63_blocked"):
            return None
        if not state.get("b63_screened"):
            start_ms = int(context["round"]["start"] * 1000)
            cutoff_ms = start_ms + int(p["screen_seconds"] * 1000)
            points = [(st, pr) for st, pr in pv.points(el + 1) if start_ms <= st <= cutoff_ms]
            if len(points) < p["screen_seconds"] * 0.80:
                state["b63_blocked"] = True
                return None
            sq = 0.0
            steps = 0
            for (t0, x0), (t1, x1) in zip(points, points[1:]):
                sec = (t1 - t0) / 1000.0
                if 0 < sec <= 5:
                    sq += (x1 - x0) ** 2 / sec
                    steps += 1
            sigma = math.sqrt(sq / steps) if steps else 0.0
            if sigma <= 0.05 or sigma > float(p["max_screen_sigma"]):
                state["b63_blocked"] = True
                return None
            near_band = max(p["minimum_near_band"], min(p["maximum_near_band"], p["near_band_vol_multiple"] * sigma * math.sqrt(10.0)))
            crossings, near_dur = _strict_path_metrics(points, target, near_band, start_ms)
            limits = (p["max_danger_1"], p["max_danger_2"], p["max_danger_3"])
            if not (all(v <= lim for v, lim in zip(crossings, limits)) and near_dur <= p["max_near_duration"]):
                state["b63_blocked"] = True
                return None
            state["b63_screened"] = True

        dist = float(ref) - float(target)
        if dist != 0.0:
            side = "up" if dist > 0.0 else "down"
            direction = 1.0 if side == "up" else -1.0
            sl60 = pv.slope(60)
            if sl60 is not None and sl60 * direction >= 0.0:
                ask = context.get(side + "_ask")
                bid = context.get(side + "_bid")
                depth = context.get(side + "_ask_size")
                if all(_finite(v) for v in (ask, bid, depth)) and 0 < bid <= ask < 1:
                    if 0.50 <= ask <= 0.80 and (ask - bid) <= 0.03 + 1e-9:
                        s_dyn = float(p["min_stake"]) + (float(p["max_stake"]) - float(p["min_stake"])) * min(1.0, max(0.0, (float(ask) - 0.50) / 0.25))
                        amt = _capped_stake(context, p, s_dyn)
                        if amt >= float(p["min_stake"]) and float(depth) * float(ask) >= float(p["depth_multiplier"]) * amt:
                            return {
                                "side": side,
                                "amount": amt,
                                "hold_to_settlement": True,
                                "reason": f"B6.3_B_steady_ask={ask:.2f}",
                                "metadata": {"engine": "B61"},
                            }
    return None

# [UNIFIED_FAIR_KELLY_HOOK]
def _attach_unified_fair_kelly():
    import importlib.util as _ilu, sys as _sys
    from pathlib import Path as _Path
    _fk_path = _Path(__file__).resolve().with_name("_fair_kelly.py")
    _mod = _sys.modules.get("_btc_new_fair_kelly")
    if _mod is None or getattr(_mod, "__file__", None) != str(_fk_path):
        _spec = _ilu.spec_from_file_location("_btc_new_fair_kelly", str(_fk_path))
        _mod = _ilu.module_from_spec(_spec)
        _sys.modules["_btc_new_fair_kelly"] = _mod
        _spec.loader.exec_module(_mod)
    return _mod.wrap_fair_strategy(decide, STRATEGY)


decide = _attach_unified_fair_kelly()
